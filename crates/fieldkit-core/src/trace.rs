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

mod forward;

use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::sync::Arc;

use crate::error::Error;
use crate::flow::read::{self, NamedRuns, Request};
use crate::flow::run::{Followed, Link, Occurrence, RunRows};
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
        Ok(forward::Graph::new(rows, followed, seeds)?.trace(followed))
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
