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
//! chosen origins, to a path that is not a pattern, and not a write that only makes a
//! directory. An event whose writes only make directories passes nothing on.
//!
//! A trace can also start from files. A seed file stands for its write events: every write
//! of the file that the scan follows is a seed event, whoever wrote it. Rule 1 then holds
//! for each of these events, so the other files that such an event writes carry the seed
//! as well.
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
//!   channels that keep every message, the network, writes to a pattern, or the names in a
//!   directory.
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
//! # The trace backward
//!
//! An incident starts at the other end: an event is bad, and the question is which
//! earlier events of other actors can have fed it. [`trace_backward`] answers with the
//! same rules, read the other way. A write event `S` of another actor is an origin of an
//! event `E`
//!
//! - possibly, when the trace forward from `S` lets the actor of `E` hold the seed from a
//!   moment that is not after `E` (`possible_from <= E.end`);
//! - certainly, when it lets the actor of `E` hold the seed certainly before `E` begins
//!   (`certain_from < E.start`).
//!
//! The result does not list the origins: an actor can have many, also write events whose
//! files nobody read, because the actor wrote something else later. It gives, for each
//! actor with an origin, one moment for each level, and the file versions that lie on a
//! chain of transfers into `E`. They state the same relation:
//!
//! - a write event of the actor is a possible origin when it began at the moment of the
//!   possible level, or earlier;
//! - a write event of the actor is a certain origin when it ended before the moment of the
//!   certain level, or when it wrote a version that is marked certain.
//!
//! An example: `a` wrote `notes` at second 1 and `report` from second 4 to second 5, and
//! the actor of `E` read `report` at second 7, before `E`. The moments of `a` are second 5
//! and second 4. The write of `notes` began before second 5 and ended before second 4, so
//! it is an origin at both levels, and nobody read `notes`: what `a` held when it wrote
//! `notes`, it held when it wrote `report`. The versions list `report` only.
//!
//! The witness of an actor at a level is one chain of transfers from a write event of the
//! actor to a read of the actor of `E`. It is the chain that leaves the actor last: at the
//! possible level through the transfer that gives the latest moment, then the fewest
//! steps at that moment, then the transfer that comes first in the scan result; at the
//! certain level through the transfer whose write began last, then the first in the scan
//! result. The trace forward from the first write event of the chain holds step by step.
//!
//! Writes of the actor of `E` are no origins and no versions of the result: what that
//! actor wrote and read again, it held before.
//!
//! # How it is computed
//!
//! The possible level of the trace forward is a shortest-path search (Dijkstra) over the
//! events. It is exact because a step never gives a smaller label than it starts from,
//! and a smaller start never gives a larger result. The certain level is one pass over
//! the transfers in the order of the end of their read: a certain transfer ends after
//! everything it depends on.
//!
//! The trace backward is one search over the actors for each level, from the actor of
//! `E`. An actor has a deadline: the latest moment at which it can get something that may
//! still reach `E`. A transfer hands a deadline from its reader to its writer, and never
//! a later one, so the actors are settled in the order of their deadlines. The trace
//! backward is not computed by traces forward: that takes one trace for each write event.
//!
//! All of this needs spans that do not end before they begin, so a trace refuses a
//! negative `ts_error_s`.
//!
//! `tests/reference_trace.py` in the Python package computes the trace forward by
//! repeating the rules until nothing changes, and `tests/reference_backward.py` computes
//! the trace backward from its definition, by a trace forward from every write event. The
//! test suite compares each with the core.

mod backward;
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

/// Where a trace forward starts.
#[derive(Debug, Clone, Copy, Default)]
pub struct Seeds<'a> {
    /// Ids of events of the run.
    pub events: &'a [&'a str],
    /// Files, each named as the store has it in `resource`. Every write of such a file
    /// that the trace follows is a seed event, whoever wrote it.
    pub files: &'a [&'a str],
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
    /// The seed events: the named ones and the write events of the seed files, each once,
    /// in the order of sequence number and id.
    pub seeds: Vec<Arc<str>>,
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

/// What may have fed one event of a run.
///
/// The result has no list of the origins. The moments of the actors and the versions state
/// which write events of other actors are origins, as the module documentation says. So a
/// write whose file nobody read can be an origin: its actor wrote another file later, and
/// that file is on a chain into the event.
#[derive(Debug, Clone, PartialEq)]
pub struct BackwardTrace {
    /// Whether the moments are seconds since the epoch. If not, they are sequence numbers.
    pub timed: bool,
    /// The actors with a write event that is an origin of the event. They are ordered by
    /// the moment of the possible level, the latest first, then by name.
    pub actors: Vec<SourceActor>,
    /// The file versions that lie on a chain of transfers into the event, ordered by the
    /// sequence number of the write, then by file. `certain` says whether the version lies
    /// on a chain that the order of the log settles.
    pub versions: Vec<CarryingVersion>,
}

/// An actor that the event may have its content from.
#[derive(Debug, Clone, PartialEq)]
pub struct SourceActor {
    pub actor: Arc<str>,
    /// How the actor may have fed the event.
    pub possible: Feed,
    /// How the actor fed the actor of the event by the order of the log, if it did.
    pub certain: Option<Feed>,
}

/// How an actor can have fed an event at one level, and the witness.
#[derive(Debug, Clone, PartialEq)]
pub struct Feed {
    /// At the possible level: a write event of the actor that began at this moment or
    /// earlier is a possible origin. At the certain level: a write event of the actor that
    /// ended before this moment is a certain origin.
    pub moment: f64,
    /// The transfers from a write event of the actor to a read of the actor of the event.
    pub steps: Vec<Step>,
}

/// A transfer into the actor of an event, read before the event or possibly before it.
///
/// A source that is `certain` can be a possible-only origin in the trace backward.
/// `certain` here settles when the actor read, and not what it read: a certain origin also
/// needs that the write is the only version the read can have seen.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Source {
    pub transfer: Transfer,
    /// Whether the read ended before the event began. If not, the order of the read and
    /// the event is not settled; a read of the event itself is of this kind.
    pub certain: bool,
}

/// Follow the seed events of one run forward through the file transfers of the run.
///
/// The module documentation states the rules. A seed file stands for its write events:
/// each of them is a seed event, so rule 1 holds for everything that such an event writes.
/// A seed file that no followed write of the run names is an error.
pub fn trace_forward(
    store_root: &Path,
    options: &TraceOptions<'_>,
    run_id: &str,
    seeds: &Seeds<'_>,
) -> Result<Trace, Error> {
    if seeds.events.is_empty() && seeds.files.is_empty() {
        return Err(Error::Argument(
            "seeds must name at least one event or one file".to_string(),
        ));
    }
    let run = RunEvents {
        run_id,
        event_ids: seeds.events,
    };
    let mut traces = follow_named(store_root, options, &[run], |_, rows, followed, named| {
        let mut events = named.to_vec();
        events.extend(writes_of_files(rows, followed, seeds.files)?);
        Ok(forward::Graph::new(rows, followed, &events)?.trace(followed))
    })?;
    // One run was named, so there is one result.
    traces.pop().ok_or_else(|| no_row_of(run_id))
}

/// The write events of files, for each file every write that the scan follows.
fn writes_of_files(
    rows: &RunRows,
    followed: &Followed,
    files: &[&str],
) -> Result<Vec<Occurrence>, String> {
    let mut found = Vec::new();
    for file in files {
        let known = found.len();
        found.extend(
            (followed.writes.iter())
                .filter(|write| &**rows.resource_name(write.resource) == *file)
                .map(|write| write.at),
        );
        if found.len() == known {
            return Err(no_write_of(rows, followed, file));
        }
    }
    Ok(found)
}

/// The error for a seed file without a followed write. A caller that gave a bare path
/// learns under which names the run writes that path.
fn no_write_of(rows: &RunRows, followed: &Followed, file: &str) -> String {
    let mut same_path: Vec<&str> = (followed.writes.iter())
        .filter(|write| rows.path(write.resource) == file)
        .map(|write| &**rows.resource_name(write.resource))
        .collect();
    same_path.sort_unstable();
    same_path.dedup();
    let mut message = format!("the trace follows no write of the file '{file}'");
    if !same_path.is_empty() {
        message.push_str(
            ". A file is named as the store has it in `resource`; the run writes this path as '",
        );
        message.push_str(&same_path.join("', '"));
        message.push('\'');
    }
    message
}

/// Follow the file transfers of a run backward from an event: which actors and file
/// versions can the event have its content from?
///
/// The module documentation states the definition. `events` names events of any number of
/// runs, and the store is read once for all of them. The result has one list for each
/// run, in the order of `events`, with one trace for each event of the run, in the order
/// of its `event_ids`.
pub fn trace_backward(
    store_root: &Path,
    options: &TraceOptions<'_>,
    events: &[RunEvents<'_>],
) -> Result<Vec<Vec<BackwardTrace>>, Error> {
    follow_named(store_root, options, events, |_, rows, followed, events| {
        let graph = backward::Graph::new(rows, followed, events)?;
        Ok(events.iter().map(|event| graph.trace(event)).collect())
    })
}

/// The transfers one step back from events: what the actor of an event read before the
/// event, or may have read before it.
///
/// A transfer into the actor counts as read before the event when its read ended before
/// the event began. It may have been read before unless its read or its write began after
/// the event ended: the reader may hold the content from `max(r.start, w.start)`, as rule 3
/// says. The reads of the event itself are of this second kind.
///
/// These are the transfers that end a chain of the trace backward from the event. A
/// source that is read before the event is not always a certain origin: that also asks
/// that the write is the only version the read can have seen.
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
                    .filter(|link| link.read.start <= event.end && link.write.start <= event.end)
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

/// What the rows say about each event that takes part in a trace: the events of the
/// transfers, of the followed writes and of `named`.
///
/// Fails when an event ends before it begins, or when its rows do not agree: the searches
/// rely on both.
fn events_of(
    rows: &RunRows,
    followed: &Followed,
    named: &[Occurrence],
) -> Result<HashMap<u32, Occurrence>, String> {
    let mut events: HashMap<u32, Occurrence> = HashMap::new();
    let occurrences = (followed.links.iter())
        .flat_map(|link| [link.read, link.write])
        .chain(followed.writes.iter().map(|write| write.at))
        .chain(named.iter().copied());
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
    Ok(events)
}

/// A transfer as a step of a witness chain.
fn step(rows: &RunRows, link: &Link) -> Step {
    Step {
        writer: Arc::clone(rows.actor_name(link.write.actor)),
        write_event: Arc::clone(rows.event_name(link.write.event)),
        resource: Arc::clone(rows.resource_name(link.resource)),
        reader: Arc::clone(rows.actor_name(link.read.actor)),
        read_event: Arc::clone(rows.event_name(link.read.event)),
    }
}
