//! The search of the backward trace: from one event to the actors and file versions that
//! may have fed it. The documentation of the parent module states the definition.
//!
//! Each level is one search over the actors. An actor has a deadline. At the possible
//! level it is the latest moment at which the actor can get something that may still reach
//! the event. At the certain level, what the actor certainly holds before the deadline
//! certainly reaches the actor of the event before the event begins.

use std::cmp::Ordering;
use std::collections::{BinaryHeap, HashMap, HashSet};
use std::sync::Arc;

use super::{BackwardTrace, CarryingVersion, Feed, SourceActor, Step, events_of, step};
use crate::flow::run::{Followed, Link, Occurrence, RunRows, compare_times};

/// The deadline of an actor at the possible level, and after how many steps at that
/// moment a chain from the actor reaches the event.
#[derive(Clone, Copy)]
struct Label {
    moment: f64,
    depth: u32,
    /// The transfer out of the actor that gives the label, by its place in the scan
    /// result. `None` for the actor of the event.
    via: Option<usize>,
}

/// The deadline of an actor at the certain level.
#[derive(Clone, Copy)]
struct CertainLabel {
    moment: f64,
    via: Option<usize>,
}

/// An actor that waits for its turn in a search, with the label it had when it was put
/// in line.
struct Waiting {
    moment: f64,
    depth: u32,
    rank: usize,
    actor: u32,
}

impl Waiting {
    /// The order of a search: the latest moment first, then the fewest steps, then the
    /// name of the actor.
    fn turn(&self, other: &Self) -> Ordering {
        compare_times(other.moment, self.moment)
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

/// The transfers of one run, arranged for the searches.
pub(super) struct Graph<'a> {
    rows: &'a RunRows,
    timed: bool,
    links: &'a [Link],
    /// The transfers into each actor, in the order of the scan result.
    links_into: HashMap<u32, Vec<usize>>,
    /// The place of each actor in the order of the names.
    ranks: HashMap<u32, usize>,
}

/// The search from one event.
struct Search<'a> {
    graph: &'a Graph<'a>,
    /// The event that the trace starts from.
    event: Occurrence,
}

impl<'a> Graph<'a> {
    /// `events` are the events that traces will start from.
    pub(super) fn new(
        rows: &'a RunRows,
        followed: &'a Followed,
        events: &[Occurrence],
    ) -> Result<Self, String> {
        events_of(rows, followed, events)?;
        let mut links_into: HashMap<u32, Vec<usize>> = HashMap::new();
        for (index, link) in followed.links.iter().enumerate() {
            links_into.entry(link.read.actor).or_default().push(index);
        }
        let mut by_name: Vec<u32> = (followed.links.iter())
            .flat_map(|link| [link.read.actor, link.write.actor])
            .chain(events.iter().map(|event| event.actor))
            .collect();
        by_name.sort_by_key(|actor| rows.actor_name(*actor));
        by_name.dedup();
        Ok(Self {
            rows,
            timed: followed.timed,
            links: &followed.links,
            links_into,
            ranks: by_name.into_iter().zip(0..).collect(),
        })
    }

    /// Follow the transfers of the run backward from `event`.
    pub(super) fn trace(&self, event: &Occurrence) -> BackwardTrace {
        let search = Search {
            graph: self,
            event: *event,
        };
        let possible = search.possible();
        let certain = search.certain();

        let mut actors: Vec<SourceActor> = (possible.iter())
            .filter(|(actor, _)| **actor != event.actor)
            .map(|(actor, label)| SourceActor {
                actor: Arc::clone(self.rows.actor_name(*actor)),
                possible: Feed {
                    moment: label.moment,
                    steps: self.chain(*actor, |actor| possible[&actor].via),
                },
                certain: certain.get(actor).map(|label| Feed {
                    moment: label.moment,
                    steps: self.chain(*actor, |actor| certain[&actor].via),
                }),
            })
            .collect();
        actors.sort_by(|a, b| {
            compare_times(b.possible.moment, a.possible.moment).then(a.actor.cmp(&b.actor))
        });

        BackwardTrace {
            timed: self.timed,
            actors,
            versions: search.versions(&possible, &certain),
        }
    }

    /// The chain of transfers from an actor to a read of the actor of the event. `via`
    /// gives the transfer through which an actor has its label. Each step goes to an
    /// actor with a better label, so the walk ends.
    fn chain(&self, mut actor: u32, via: impl Fn(u32) -> Option<usize>) -> Vec<Step> {
        let mut steps = Vec::new();
        while let Some(index) = via(actor) {
            steps.push(step(self.rows, &self.links[index]));
            actor = self.links[index].read.actor;
        }
        steps
    }
}

impl Search<'_> {
    /// The transfers into an actor whose writer is not the actor of the event.
    ///
    /// What the actor of the event wrote and read again through others, it held before:
    /// its writes are no origins.
    fn links_from_others(&self, reader: u32) -> impl Iterator<Item = (usize, &Link)> {
        (self.graph.links_into.get(&reader).into_iter().flatten())
            .map(|index| (*index, &self.graph.links[*index]))
            .filter(|(_, link)| link.write.actor != self.event.actor)
    }

    /// The possible level: the deadline of each actor that may have fed the event.
    ///
    /// The actor of the event may hold what it gets until the event ends. A transfer
    /// hands a deadline from its reader to its writer: the writer must hold the seed
    /// before its write ends, before the read ends, and by the deadline of the reader.
    /// The transfer counts only when the write and the read can lie before the deadline of
    /// the reader.
    ///
    /// The actors leave the line in the order of their labels, and the label of an actor
    /// is final when the actor leaves the line. That holds because a transfer never
    /// hands on a better label than the reader has, and a better label of the reader
    /// never gives a worse one to the writer.
    fn possible(&self) -> HashMap<u32, Label> {
        let root = Label {
            moment: self.event.end,
            depth: 0,
            via: None,
        };
        let mut labels = HashMap::from([(self.event.actor, root)]);
        let mut line = BinaryHeap::from([self.waiting(self.event.actor, root.moment, 0)]);
        let mut done: HashSet<u32> = HashSet::new();
        while let Some(next) = line.pop() {
            let reader = next.actor;
            let label = labels[&reader];
            let is_current = label.moment == next.moment && label.depth == next.depth;
            if !is_current || !done.insert(reader) {
                continue;
            }
            for (index, link) in self.links_from_others(reader) {
                if !reaches(link, label.moment) {
                    continue;
                }
                let moment = link.write.end.min(link.read.end).min(label.moment);
                let offered = Label {
                    moment,
                    depth: if moment < label.moment {
                        0
                    } else {
                        label.depth + 1
                    },
                    via: Some(index),
                };
                let is_better = match labels.get(&link.write.actor) {
                    None => true,
                    Some(kept) => leaves_later(&offered, kept),
                };
                if is_better {
                    labels.insert(link.write.actor, offered);
                    line.push(self.waiting(link.write.actor, offered.moment, offered.depth));
                }
            }
        }
        labels
    }

    fn waiting(&self, actor: u32, moment: f64, depth: u32) -> Waiting {
        Waiting {
            moment,
            depth,
            rank: self.graph.ranks[&actor],
            actor,
        }
    }

    /// The certain level: the deadline of each actor that fed the actor of the event by
    /// the order of the log.
    ///
    /// The actor of the event must certainly hold the seed before the event begins. A
    /// certain transfer whose read ended before the deadline of the reader hands the
    /// start of its write to the writer: what the writer certainly held before, the
    /// write carried. That moment is before the deadline of the reader, so the actors
    /// are settled in the order of their deadlines.
    fn certain(&self) -> HashMap<u32, CertainLabel> {
        let root = CertainLabel {
            moment: self.event.start,
            via: None,
        };
        let mut labels = HashMap::from([(self.event.actor, root)]);
        let mut line = BinaryHeap::from([self.waiting(self.event.actor, root.moment, 0)]);
        let mut done: HashSet<u32> = HashSet::new();
        while let Some(next) = line.pop() {
            let reader = next.actor;
            let label = labels[&reader];
            if label.moment != next.moment || !done.insert(reader) {
                continue;
            }
            for (index, link) in self.links_from_others(reader) {
                if !settles(link, label.moment) {
                    continue;
                }
                let offered = CertainLabel {
                    moment: link.write.start,
                    via: Some(index),
                };
                let is_better = match labels.get(&link.write.actor) {
                    None => true,
                    Some(kept) => {
                        compare_times(offered.moment, kept.moment).then(kept.via.cmp(&offered.via))
                            == Ordering::Greater
                    }
                };
                if is_better {
                    labels.insert(link.write.actor, offered);
                    line.push(self.waiting(link.write.actor, offered.moment, 0));
                }
            }
        }
        labels
    }

    /// The file versions that lie on a chain into the event: the versions of the
    /// transfers that count for the deadline of their reader.
    fn versions(
        &self,
        possible: &HashMap<u32, Label>,
        certain: &HashMap<u32, CertainLabel>,
    ) -> Vec<CarryingVersion> {
        let mut found: HashMap<(u32, u32), (Occurrence, bool)> = HashMap::new();
        for (reader, label) in possible {
            for (_, link) in self.links_from_others(*reader) {
                if reaches(link, label.moment) {
                    found
                        .entry((link.resource, link.write.event))
                        .or_insert((link.write, false));
                }
            }
        }
        for (reader, label) in certain {
            for (_, link) in self.links_from_others(*reader) {
                if settles(link, label.moment) {
                    found.insert((link.resource, link.write.event), (link.write, true));
                }
            }
        }
        let mut versions: Vec<CarryingVersion> = found
            .into_iter()
            .map(|((resource, _), (write, certain))| CarryingVersion {
                resource: Arc::clone(self.graph.rows.resource_name(resource)),
                write_event: Arc::clone(self.graph.rows.event_name(write.event)),
                write_seq: write.seq,
                writer: Arc::clone(self.graph.rows.actor_name(write.actor)),
                certain,
            })
            .collect();
        versions.sort_by(|a, b| {
            (a.write_seq, &a.resource, &a.write_event).cmp(&(
                b.write_seq,
                &b.resource,
                &b.write_event,
            ))
        });
        versions
    }
}

/// Whether a transfer can lie before the deadline of its reader at the possible level:
/// neither its write nor its read began after the deadline.
fn reaches(link: &Link, deadline: f64) -> bool {
    link.read.start <= deadline && link.write.start <= deadline
}

/// Whether a transfer gives its reader the seed for certain before the deadline of the
/// reader: its write is the only version the read can have seen, and the read ended
/// before the deadline.
fn settles(link: &Link, deadline: f64) -> bool {
    link.only_source && link.read.end < deadline
}

/// Whether a label that a transfer offers to an actor replaces the label the actor has:
/// a later moment, then fewer steps at that moment, then the transfer that comes first in
/// the scan result.
fn leaves_later(offered: &Label, kept: &Label) -> bool {
    compare_times(offered.moment, kept.moment)
        .then(kept.depth.cmp(&offered.depth))
        .then(kept.via.cmp(&offered.via))
        == Ordering::Greater
}
