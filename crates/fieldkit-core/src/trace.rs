//! Traces: which actors and files may a seed event have reached?
//!
//! The flow scan gives single steps: a transfer says that a read event saw the version of a
//! file that a write event of another actor made. A trace joins the steps of one run over
//! time. An actor that read something may put it into everything it writes later, so the
//! join goes through actors.
//!
//! # The model
//!
//! Each event has the span of the flow scan, on the clock of the run: the time, or the
//! sequence number when an event that the scan uses has no time. A seed, and an event of
//! [`sources_of`], count as events the scan uses.
//!
//! The spans are closed, as in the scan. "X is before Y" means that X ended before Y began.
//! Two events that overlap, or that meet at one instant, have no settled order. What is
//! certain needs a settled order. What is possible needs only an order that the log does
//! not rule out.
//!
//! An actor holds the seed from a moment on, at two levels:
//!
//! - `possible_from`: the earliest moment at which the actor may hold it;
//! - `certain_from`: the earliest moment from which the order of the log settles that the
//!   actor holds it.
//!
//! The rules:
//!
//! 1. The actor of a seed event `s` may hold the seed from the start of `s` and certainly
//!    holds it from the end of `s`. Every file that `s` writes carries the seed, at both
//!    levels.
//! 2. A write event `w` carries the seed possibly unless it ended before its actor may
//!    hold the seed: when `possible_from <= w.end`. It carries it from the moment
//!    `max(w.start, possible_from)`. It carries the seed certainly when its actor certainly
//!    holds the seed before `w` begins (`certain_from < w.start`).
//! 3. A transfer from `w` to a read event `r` of another actor is possible when `w` carries
//!    possibly, from a moment that is not after `r` (`moment <= r.end`). The reader then
//!    may hold the seed from `max(r.start, moment)`. The transfer is certain when `w`
//!    carries certainly and `w` is the only version that `r` can have seen. The reader then
//!    certainly holds the seed from the end of `r`.
//! 4. The result is the least solution of the rules. With several seeds it is the result
//!    for the set of seeds.
//!
//! A write event is an event with a change that the scan follows: an applied write, of the
//! chosen origins, to a path that is not a pattern.
//!
//! "The only version that `r` can have seen" asks more than a transfer that is not
//! `concurrent`. That flag marks the settled source, the last change that ended before the
//! read began. The read can still have seen another version: a write of another actor or
//! of the reader that overlaps the read or the settled source, or no version after a delete
//! that does. A change that begins at the instant the read ends is in reach of the read.
//! And an event that reads a file and changes it may have read its own version. In each of
//! these cases the transfer is possible and not certain.
//!
//! # Limits
//!
//! - The order inside one event is not recorded. An event that reads a file and writes
//!   another (`cp tainted out`) carries the seed possibly and never certainly: its read
//!   did not end before its write began. `mv tainted out` reads and deletes `tainted` in
//!   one event. The transfer into that event is not certain either, because the event
//!   changes the file it reads.
//! - A trace follows the file transfers of the scan and nothing else. It does not cover
//!   channels that keep every message, the network, or writes to a pattern.
//! - A trace does not say that the content was used. It is an upper bound on what the seed
//!   reached through files, not a finding of influence. `certain` is about the order of
//!   the events, under the assumption that an actor puts what it holds into all it writes.
//!
//! # Witnesses
//!
//! For each actor the trace names the first event at which the actor may hold the seed,
//! and the first event from which it certainly does. Each comes with a witness: a seed and
//! the chain of transfers from the seed to that event, which an assessor can check step by
//! step against the rules.
//!
//! Several chains can give the same moment, also in a circle: two actors with long
//! overlapping events can each explain the other. The witness is therefore chosen by a
//! rule on the data and not by the order of the search. Each event that may receive the
//! seed has a label: its earliest moment, then the number of steps that the chain needs at
//! that moment. The first event of an actor has the least label, then the lowest sequence
//! number and id. A chain reaches an event through the transfer that gives the least
//! label; among equal ones, through the transfer that comes first in the scan result. It
//! continues at the first event of the writer. A seed event has the empty chain.
//!
//! # How it is computed
//!
//! The possible level is a shortest-path search (Dijkstra) over the events. It is exact
//! because a step never gives a smaller label than it starts from, and a smaller start
//! never gives a larger result. The certain level is one pass over the transfers in the
//! order of the end of their read: a certain transfer ends after everything it depends
//! on. Both need spans that do not end before they begin, so a trace refuses a negative
//! `ts_error_s`.
//!
//! `tests/reference_trace.py` in the Python package computes the same by repeating the
//! rules until nothing changes; the test suite compares the two.

use std::cmp::Ordering;
use std::collections::hash_map::Entry;
use std::collections::{BinaryHeap, HashMap, HashSet};
use std::path::Path;
use std::sync::Arc;

use crate::error::Error;
use crate::flow::read::{self, NamedRuns, Request};
use crate::flow::run::{Followed, Link, Occurrence, RunRows, compare_times};
use crate::flow::{self, Origin, Transfer};

/// Which footprints count as reads and as writes for a trace.
#[derive(Debug, Clone, Copy)]
pub struct TraceOptions<'a> {
    pub read_origins: &'a [Origin],
    pub write_origins: &'a [Origin],
}

impl Default for TraceOptions<'_> {
    fn default() -> Self {
        Self {
            read_origins: &Origin::ALL,
            write_origins: &Origin::ALL,
        }
    }
}

/// Events of one run, by id.
#[derive(Debug, Clone, Copy)]
pub struct RunEvents<'a> {
    pub run_id: &'a str,
    pub event_ids: &'a [&'a str],
}

/// What a set of seed events may have reached in one run.
#[derive(Debug, Clone, PartialEq)]
pub struct Trace {
    /// Whether the moments are seconds since the epoch. If not, they are sequence numbers.
    pub timed: bool,
    /// The actors that may hold the seed, the actors of the seeds included. They are
    /// ordered by the moment from which they may hold it, then by name.
    pub actors: Vec<ReachedActor>,
    /// The file versions that carry the seed, ordered by the sequence number of the write,
    /// then by file.
    pub versions: Vec<CarryingVersion>,
}

/// An actor that may hold the seed.
#[derive(Debug, Clone, PartialEq)]
pub struct ReachedActor {
    pub actor: Arc<str>,
    /// From when the actor may hold the seed.
    pub possible: Reach,
    /// From when the order of the log settles that the actor holds the seed, if it does.
    pub certain: Option<Reach>,
}

/// The first event at which an actor holds the seed at one level, and the witness.
#[derive(Debug, Clone, PartialEq)]
pub struct Reach {
    /// `possible_from` or `certain_from` of the actor, on the clock of the run.
    pub moment: f64,
    pub event: Arc<str>,
    pub seq: i64,
    /// The seed event at which the witness chain starts.
    pub seed: Arc<str>,
    /// The transfers from the seed to `event`. Empty for a seed event.
    pub steps: Vec<Step>,
}

/// One transfer of a witness chain.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Step {
    pub writer: Arc<str>,
    pub write_event: Arc<str>,
    pub resource: Arc<str>,
    pub reader: Arc<str>,
    pub read_event: Arc<str>,
}

/// A version of a file that carries the seed.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct CarryingVersion {
    pub resource: Arc<str>,
    pub write_event: Arc<str>,
    pub write_seq: i64,
    pub writer: Arc<str>,
    /// Whether the order of the log settles that the writer held the seed.
    pub certain: bool,
}

/// A transfer into the actor of an event, read before the event or possibly before it.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Source {
    pub transfer: Transfer,
    /// Whether the read ended before the event began. If not, the order of the read and
    /// the event is not settled; a read of the event itself is of this kind.
    pub certain: bool,
}

/// Follow the seed events of one run forward through the file transfers of the run.
///
/// The module documentation states the rules.
pub fn trace_forward(
    store_root: &Path,
    options: &TraceOptions<'_>,
    run_id: &str,
    seeds: &[&str],
) -> Result<Trace, Error> {
    if seeds.is_empty() {
        return Err(Error::Argument(
            "seeds must name at least one event".to_string(),
        ));
    }
    let run = RunEvents {
        run_id,
        event_ids: seeds,
    };
    let mut traces = follow_named(store_root, options, &[run], |_, rows, followed, seeds| {
        Ok(Graph::new(rows, followed, seeds)?.trace(followed))
    })?;
    // One run was named, so there is one result.
    traces.pop().ok_or_else(|| no_row_of(run_id))
}

/// The transfers one step back from events: what the actor of an event read before the
/// event, or may have read before it.
///
/// A transfer into the actor counts as read before the event when its read ended before
/// the event began. It may have been read before unless its read began after the event
/// ended. The reads of the event itself are of this second kind.
///
/// `events` names events of any number of runs, and the store is read once for all of
/// them. The result has one list for each run, in the order of `events`, with one list for
/// each event of the run, in the order of its `event_ids`. The transfers of an event come
/// in the order of the scan result.
pub fn sources_of(
    store_root: &Path,
    options: &TraceOptions<'_>,
    events: &[RunEvents<'_>],
) -> Result<Vec<Vec<Vec<Source>>>, Error> {
    follow_named(
        store_root,
        options,
        events,
        |run_id, rows, followed, events| {
            // The transfers into each actor, in the order of the scan result.
            let mut links_of_reader: HashMap<u32, Vec<&Link>> = HashMap::new();
            for link in &followed.links {
                links_of_reader
                    .entry(link.read.actor)
                    .or_default()
                    .push(link);
            }
            let sources_of_event = |event: &Occurrence| {
                (links_of_reader.get(&event.actor).into_iter().flatten())
                    .filter(|link| link.read.start <= event.end)
                    .map(|link| Source {
                        transfer: rows.transfer(run_id, link),
                        certain: link.read.end < event.start,
                    })
                    .collect()
            };
            Ok(events.iter().map(sources_of_event).collect())
        },
    )
}

/// Read the rows of the named runs in one pass over the store and follow their files. Hand
/// each run, with its named events in the order of their ids, to `then`. The results come
/// in the order of `runs`.
fn follow_named<T: Send>(
    store_root: &Path,
    options: &TraceOptions<'_>,
    runs: &[RunEvents<'_>],
    then: impl Fn(&Arc<str>, &RunRows, &Followed, &[Occurrence]) -> Result<T, String> + Sync,
) -> Result<Vec<T>, Error> {
    flow::check_origins(options.read_origins, options.write_origins)?;
    let mut named: NamedRuns<'_> = HashMap::new();
    let mut event_ids_of_run: HashMap<&str, &[&str]> = HashMap::new();
    for run in runs {
        let events: HashSet<&str> = run.event_ids.iter().copied().collect();
        if named.insert(run.run_id, events).is_some() {
            return Err(Error::Argument(format!(
                "run '{}' is named more than once",
                run.run_id
            )));
        }
        event_ids_of_run.insert(run.run_id, run.event_ids);
    }
    let request = Request::new(options.read_origins, options.write_origins, Some(&named));
    let found = read::follow_runs(store_root, &request, |run_id, rows| {
        let event_ids = event_ids_of_run
            .get(&**run_id)
            .ok_or("the pass over the store followed a run that the call does not name")?;
        let followed = rows.follow()?;
        let events = named_events(rows, &followed, event_ids)?;
        then(run_id, rows, &followed, &events)
    })?;
    let mut by_run: HashMap<Arc<str>, T> = found.into_iter().collect();
    runs.iter()
        .map(|run| {
            by_run
                .remove(run.run_id)
                .ok_or_else(|| no_row_of(run.run_id))
        })
        .collect()
}

fn no_row_of(run_id: &str) -> Error {
    Error::Argument(format!("the store holds no row of run '{run_id}'"))
}

/// The events that the caller named, in the order of `event_ids`.
fn named_events(
    rows: &RunRows,
    followed: &Followed,
    event_ids: &[&str],
) -> Result<Vec<Occurrence>, String> {
    let found: HashMap<&str, Occurrence> = (followed.named.iter())
        .map(|named| (&**rows.event_name(named.event), *named))
        .collect();
    event_ids
        .iter()
        .map(|event_id| {
            (found.get(event_id).copied())
                .ok_or_else(|| format!("the table 'events' holds no event '{event_id}'"))
        })
        .collect()
}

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
struct Graph<'a> {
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
    fn new(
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

    fn trace(&self, followed: &Followed) -> Trace {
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
