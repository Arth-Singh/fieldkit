//! The search of the forward trace: from seed events to the actors and file versions that
//! they may have reached. The documentation of the parent module states the rules.

use std::cmp::Ordering;
use std::collections::hash_map::Entry;
use std::collections::{BinaryHeap, HashMap, HashSet};
use std::sync::Arc;

use super::{CarryingVersion, Reach, ReachedActor, Step, Trace};
use crate::flow::run::{Followed, Link, Occurrence, RunRows, compare_times};

/// An event that may hold the seed: from when, and after how many steps at that moment.
#[derive(Clone, Copy)]
struct Label {
    moment: f64,
    depth: u32,
    /// The transfer through which the event got the label, by its place in the scan
    /// result. `None` for a seed.
    via: Option<usize>,
}

/// An event that waits for its turn in the search, with the label it had when it was put
/// in line.
struct Waiting {
    moment: f64,
    depth: u32,
    rank: usize,
    event: u32,
}

impl Waiting {
    /// The order of the search: the least label first, then the lowest sequence number
    /// and id.
    fn turn(&self, other: &Self) -> Ordering {
        compare_times(self.moment, other.moment)
            .then(self.depth.cmp(&other.depth))
            .then(self.rank.cmp(&other.rank))
    }
}

impl PartialEq for Waiting {
    fn eq(&self, other: &Self) -> bool {
        self.turn(other) == Ordering::Equal
    }
}

impl Eq for Waiting {}

impl PartialOrd for Waiting {
    fn partial_cmp(&self, other: &Self) -> Option<Ordering> {
        Some(self.cmp(other))
    }
}

impl Ord for Waiting {
    /// `BinaryHeap` gives its greatest element first, so the first turn is the greatest.
    fn cmp(&self, other: &Self) -> Ordering {
        other.turn(self)
    }
}

/// The possible level: the label of each event that may hold the seed.
struct Possible {
    labels: HashMap<u32, Label>,
    /// The first event of each reached actor.
    first: HashMap<u32, u32>,
    /// The write events that carry the seed possibly.
    carrying: HashSet<u32>,
}

/// The certain level.
struct Certain {
    /// The first event from which each actor certainly holds the seed.
    first: HashMap<u32, u32>,
    /// The certain transfer through which each read event got the seed.
    via: HashMap<u32, usize>,
}

/// The transfers of one run, arranged for the search.
pub(super) struct Graph<'a> {
    rows: &'a RunRows,
    links: &'a [Link],
    /// What the rows say about each event that takes part.
    events: HashMap<u32, Occurrence>,
    /// The place of each event in the order of sequence number and id.
    ranks: HashMap<u32, usize>,
    seeds: Vec<u32>,
    /// The transfers out of each write event, in the order of the scan result.
    links_of_write: HashMap<u32, Vec<usize>>,
    write_events_of_actor: HashMap<u32, Vec<u32>>,
    files_of_write: HashMap<u32, Vec<u32>>,
}

impl<'a> Graph<'a> {
    pub(super) fn new(
        rows: &'a RunRows,
        followed: &'a Followed,
        seeds: &[Occurrence],
    ) -> Result<Self, String> {
        let mut events: HashMap<u32, Occurrence> = HashMap::new();
        let occurrences = (followed.links.iter())
            .flat_map(|link| [link.read, link.write])
            .chain(followed.writes.iter().map(|write| write.at))
            .chain(seeds.iter().copied());
        for occurrence in occurrences {
            let name = rows.event_name(occurrence.event);
            if occurrence.end < occurrence.start {
                return Err(format!(
                    "event '{name}' ends before it begins: its ts_error_s is negative"
                ));
            }
            let known = events.entry(occurrence.event).or_insert(occurrence);
            if *known != occurrence {
                return Err(format!(
                    "the rows of event '{name}' do not agree on its actor or its sequence number"
                ));
            }
        }

        let mut by_rank: Vec<u32> = events.keys().copied().collect();
        by_rank.sort_by(|a, b| {
            (events[a].seq, rows.event_name(*a)).cmp(&(events[b].seq, rows.event_name(*b)))
        });
        let ranks: HashMap<u32, usize> = by_rank.iter().copied().zip(0..).collect();

        let mut links_of_write: HashMap<u32, Vec<usize>> = HashMap::new();
        for (index, link) in followed.links.iter().enumerate() {
            links_of_write
                .entry(link.write.event)
                .or_default()
                .push(index);
        }
        let mut write_events_of_actor: HashMap<u32, Vec<u32>> = HashMap::new();
        let mut files_of_write: HashMap<u32, Vec<u32>> = HashMap::new();
        for write in &followed.writes {
            let files = match files_of_write.entry(write.at.event) {
                Entry::Occupied(files) => files.into_mut(),
                Entry::Vacant(files) => {
                    write_events_of_actor
                        .entry(write.at.actor)
                        .or_default()
                        .push(write.at.event);
                    files.insert(Vec::new())
                }
            };
            files.push(write.resource);
        }
        // An event can write a file through several footprints.
        for files in files_of_write.values_mut() {
            files.sort_unstable();
            files.dedup();
        }

        let mut seeds: Vec<u32> = seeds.iter().map(|seed| seed.event).collect();
        seeds.sort_by_key(|seed| ranks[seed]);
        seeds.dedup();
        Ok(Self {
            rows,
            links: &followed.links,
            events,
            ranks,
            seeds,
            links_of_write,
            write_events_of_actor,
            files_of_write,
        })
    }

    pub(super) fn trace(&self, followed: &Followed) -> Trace {
        let possible = self.possible();
        let certain = self.certain();

        let mut actors: Vec<ReachedActor> = (possible.first.iter())
            .map(|(actor, event)| ReachedActor {
                actor: Arc::clone(self.rows.actor_name(*actor)),
                possible: self.reach(
                    possible.labels[event].moment,
                    *event,
                    self.possible_chain(&possible, *event),
                ),
                certain: certain.first.get(actor).map(|event| {
                    self.reach(
                        self.events[event].end,
                        *event,
                        self.certain_chain(&certain, *event),
                    )
                }),
            })
            .collect();
        actors.sort_by(|a, b| {
            compare_times(a.possible.moment, b.possible.moment).then(a.actor.cmp(&b.actor))
        });

        let mut versions: Vec<CarryingVersion> = (self.files_of_write.iter())
            .filter(|(event, _)| possible.carrying.contains(*event))
            .flat_map(|(event, files)| {
                let write = self.events[event];
                let certain = self.carries_certainly(&certain, *event);
                files.iter().map(move |file| CarryingVersion {
                    resource: Arc::clone(self.rows.resource_name(*file)),
                    write_event: Arc::clone(self.rows.event_name(write.event)),
                    write_seq: write.seq,
                    writer: Arc::clone(self.rows.actor_name(write.actor)),
                    certain,
                })
            })
            .collect();
        versions.sort_by(|a, b| {
            (a.write_seq, &a.resource, &a.write_event).cmp(&(
                b.write_seq,
                &b.resource,
                &b.write_event,
            ))
        });

        Trace {
            timed: followed.timed,
            actors,
            versions,
        }
    }

    /// The possible level, by a shortest-path search over the events.
    ///
    /// The events leave the line in the order of their labels, and the label of an event
    /// is final when the event leaves the line. That holds because a step from a label
    /// gives a greater label, and a step from a smaller label never gives a greater one.
    fn possible(&self) -> Possible {
        let mut found = Possible {
            labels: HashMap::new(),
            first: HashMap::new(),
            carrying: HashSet::new(),
        };
        let mut line = BinaryHeap::new();
        for seed in &self.seeds {
            let label = Label {
                moment: self.events[seed].start,
                depth: 0,
                via: None,
            };
            found.labels.insert(*seed, label);
            line.push(self.waiting(*seed, &label));
        }
        let mut done: HashSet<u32> = HashSet::new();
        while let Some(next) = line.pop() {
            let event = next.event;
            let label = found.labels[&event];
            let is_current = label.moment == next.moment && label.depth == next.depth;
            if !is_current || !done.insert(event) {
                continue;
            }
            let actor = self.events[&event].actor;
            if let Entry::Vacant(first) = found.first.entry(actor) {
                // The actor may hold the seed from this label on. Each of its write events
                // carries it, unless the write ended before that moment. A later event of
                // the actor adds nothing: its label is not smaller.
                first.insert(event);
                let write_events = self.write_events_of_actor.get(&actor);
                for write_event in write_events.into_iter().flatten() {
                    if label.moment <= self.events[write_event].end {
                        self.pass_on(*write_event, &label, &mut found, &mut line);
                    }
                }
            }
        }
        found
    }

    /// Let a write event carry the seed that its actor holds from `label` on, and offer
    /// the seed to the readers of the versions it writes.
    fn pass_on(
        &self,
        write_event: u32,
        label: &Label,
        found: &mut Possible,
        line: &mut BinaryHeap<Waiting>,
    ) {
        found.carrying.insert(write_event);
        let carried_from = self.events[&write_event].start.max(label.moment);
        for index in self.links_of_write.get(&write_event).into_iter().flatten() {
            let read = self.links[*index].read;
            if carried_from > read.end {
                continue;
            }
            let moment = read.start.max(carried_from);
            let offered = Label {
                moment,
                depth: if moment > label.moment {
                    0
                } else {
                    label.depth + 1
                },
                via: Some(*index),
            };
            let is_better = match found.labels.get(&read.event) {
                None => true,
                Some(kept) => comes_before(&offered, kept),
            };
            if is_better {
                found.labels.insert(read.event, offered);
                line.push(self.waiting(read.event, &offered));
            }
        }
    }

    fn waiting(&self, event: u32, label: &Label) -> Waiting {
        Waiting {
            moment: label.moment,
            depth: label.depth,
            rank: self.ranks[&event],
            event,
        }
    }

    /// The certain level, in one pass over the transfers in the order of the end of their
    /// read.
    ///
    /// A certain transfer needs a writer that certainly held the seed before the write
    /// began. The read that gave the seed to the writer ended before that, and so before
    /// the read of this transfer ended. It was therefore handled earlier in the pass.
    fn certain(&self) -> Certain {
        let mut found = Certain {
            first: HashMap::new(),
            via: HashMap::new(),
        };
        for seed in &self.seeds {
            self.offer_certain(*seed, &mut found);
        }
        let mut in_order: Vec<usize> = (0..self.links.len())
            .filter(|index| self.links[*index].only_source)
            .collect();
        in_order.sort_by(|a, b| {
            compare_times(self.links[*a].read.end, self.links[*b].read.end).then(a.cmp(b))
        });
        for index in in_order {
            let link = &self.links[index];
            if self.carries_certainly(&found, link.write.event) {
                found.via.entry(link.read.event).or_insert(index);
                self.offer_certain(link.read.event, &mut found);
            }
        }
        found
    }

    /// Record that the actor of an event certainly holds the seed from the end of the
    /// event, if no earlier event of the actor says so already.
    fn offer_certain(&self, event: u32, found: &mut Certain) {
        let offered = self.events[&event];
        let order = |event: &u32| (self.events[event].end, self.ranks[event]);
        match found.first.entry(offered.actor) {
            Entry::Vacant(first) => {
                first.insert(event);
            }
            Entry::Occupied(mut first) => {
                let (kept_end, kept_rank) = order(first.get());
                let (end, rank) = order(&event);
                if compare_times(end, kept_end).then(rank.cmp(&kept_rank)) == Ordering::Less {
                    first.insert(event);
                }
            }
        }
    }

    fn carries_certainly(&self, certain: &Certain, write_event: u32) -> bool {
        let write = self.events[&write_event];
        self.seeds.contains(&write_event)
            || (certain.first.get(&write.actor))
                .is_some_and(|first| self.events[first].end < write.start)
    }

    fn reach(&self, moment: f64, event: u32, (seed, steps): (u32, Vec<Step>)) -> Reach {
        Reach {
            moment,
            event: Arc::clone(self.rows.event_name(event)),
            seq: self.events[&event].seq,
            seed: Arc::clone(self.rows.event_name(seed)),
            steps,
        }
    }

    /// The seed and the transfers through which an event may hold the seed. Each step back
    /// goes to the first event of the writer, which has a smaller label, so the walk ends.
    fn possible_chain(&self, possible: &Possible, mut event: u32) -> (u32, Vec<Step>) {
        let mut steps = Vec::new();
        while let Some(index) = possible.labels[&event].via {
            steps.push(self.step(index));
            event = possible.first[&self.links[index].write.actor];
        }
        steps.reverse();
        (event, steps)
    }

    /// The seed and the transfers through which an event certainly holds the seed. Each
    /// step back goes to an event that ended earlier, so the walk ends.
    fn certain_chain(&self, certain: &Certain, mut event: u32) -> (u32, Vec<Step>) {
        let mut steps = Vec::new();
        while !self.seeds.contains(&event) {
            let index = certain.via[&event];
            steps.push(self.step(index));
            let write = self.links[index].write;
            event = if self.seeds.contains(&write.event) {
                write.event
            } else {
                certain.first[&write.actor]
            };
        }
        steps.reverse();
        (event, steps)
    }

    fn step(&self, index: usize) -> Step {
        let link = &self.links[index];
        Step {
            writer: Arc::clone(self.rows.actor_name(link.write.actor)),
            write_event: Arc::clone(self.rows.event_name(link.write.event)),
            resource: Arc::clone(self.rows.resource_name(link.resource)),
            reader: Arc::clone(self.rows.actor_name(link.read.actor)),
            read_event: Arc::clone(self.rows.event_name(link.read.event)),
        }
    }
}

/// Whether a label that a transfer offers to an event replaces the label the event has.
///
/// A seed keeps its label: no chain gives an event an earlier moment than its own start.
/// Between two transfers with equal labels, the one that comes first in the scan result
/// wins.
fn comes_before(offered: &Label, kept: &Label) -> bool {
    let by_label = compare_times(offered.moment, kept.moment).then(offered.depth.cmp(&kept.depth));
    match (by_label, offered.via, kept.via) {
        (Ordering::Less, _, Some(_)) => true,
        (Ordering::Equal, Some(offered), Some(kept)) => offered < kept,
        _ => false,
    }
}
