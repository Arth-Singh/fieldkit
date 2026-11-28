//! The trace on stores that are written here: the rules on small runs, and the errors.
//!
//! The Python test suite compares the trace with a reference on random runs. These tests
//! need no Python.

use std::fs::{self, File};
use std::path::Path;
use std::sync::Arc;

use arrow_array::{
    ArrayRef, Float64Array, Int64Array, RecordBatch, StringArray, TimestampMicrosecondArray,
};
use fieldkit_core::Error;
use fieldkit_core::trace::{Reach, RunEvents, Trace, TraceOptions, sources_of, trace_forward};
use parquet::arrow::ArrowWriter;
use tempfile::TempDir;

const RUN: &str = "r";
const F: &str = "file://shared/n/f";
const G: &str = "file://shared/n/g";

/// One event of the run. Its id is the sequence number as text. `span` is the start and the
/// end in seconds; a footprint is (effect, resource).
struct Event {
    seq: i64,
    actor: &'static str,
    span: Option<(f64, f64)>,
    footprints: &'static [(&'static str, &'static str)],
}

fn event(
    seq: i64,
    actor: &'static str,
    span: Option<(f64, f64)>,
    footprints: &'static [(&'static str, &'static str)],
) -> Event {
    Event {
        seq,
        actor,
        span,
        footprints,
    }
}

fn text<'a>(values: impl Iterator<Item = &'a str>) -> ArrayRef {
    Arc::new(StringArray::from_iter_values(values))
}

fn write_table(path: &Path, columns: Vec<(&str, ArrayRef)>) {
    fs::create_dir_all(path.parent().expect("a table file has a directory"))
        .expect("the directory can be made");
    let rows = RecordBatch::try_from_iter(columns).expect("the columns have one length");
    let file = File::create(path).expect("the file can be made");
    let mut writer = ArrowWriter::try_new(file, rows.schema(), None).expect("the schema is valid");
    writer.write(&rows).expect("the rows can be written");
    writer.close().expect("the file can be closed");
}

fn event_columns(run_id: &'static str, events: &[Event]) -> Vec<(&'static str, ArrayRef)> {
    let ids: Vec<String> = events.iter().map(|event| event.seq.to_string()).collect();
    let middles = events.iter().map(|event| {
        event
            .span
            .map(|(start, end)| ((start + end) * 500_000.0) as i64)
    });
    let errors = events
        .iter()
        .map(|event| event.span.map_or(0.0, |(start, end)| (end - start) / 2.0));
    vec![
        ("run_id", text(events.iter().map(|_| run_id))),
        ("event_id", text(ids.iter().map(String::as_str))),
        (
            "seq",
            Arc::new(Int64Array::from_iter_values(
                events.iter().map(|event| event.seq),
            )),
        ),
        ("actor_id", text(events.iter().map(|event| event.actor))),
        (
            "ts",
            Arc::new(TimestampMicrosecondArray::from_iter(middles).with_timezone("UTC")),
        ),
        (
            "ts_error_s",
            Arc::new(Float64Array::from_iter_values(errors)),
        ),
    ]
}

fn footprint_columns(run_id: &'static str, events: &[Event]) -> Vec<(&'static str, ArrayRef)> {
    let rows: Vec<(&Event, &str, &str)> = events
        .iter()
        .flat_map(|event| {
            event
                .footprints
                .iter()
                .map(move |(effect, resource)| (event, *effect, *resource))
        })
        .collect();
    let ids: Vec<String> = rows
        .iter()
        .map(|(event, _, _)| event.seq.to_string())
        .collect();
    let all = |value: &'static str| text(rows.iter().map(move |_| value));
    vec![
        ("run_id", all(run_id)),
        ("event_id", text(ids.iter().map(String::as_str))),
        (
            "seq",
            Arc::new(Int64Array::from_iter_values(
                rows.iter().map(|(event, _, _)| event.seq),
            )),
        ),
        (
            "actor_id",
            text(rows.iter().map(|(event, _, _)| event.actor)),
        ),
        (
            "resource",
            text(rows.iter().map(|(_, _, resource)| *resource)),
        ),
        ("resource_kind", all("file")),
        ("effect", text(rows.iter().map(|(_, effect, _)| *effect))),
        ("outcome", all("applied")),
        ("origin", all("observed")),
        ("detail", all("{}")),
    ]
}

/// Add a run to a store, in a file of its own for each table.
fn write_run(store: &TempDir, run_id: &'static str, events: &[Event]) {
    write_table(
        &store.path().join(format!("events/{run_id}.parquet")),
        event_columns(run_id, events),
    );
    write_table(
        &store.path().join(format!("footprints/{run_id}.parquet")),
        footprint_columns(run_id, events),
    );
}

/// A store with the run `RUN`.
fn store_of(events: &[Event]) -> TempDir {
    let store = TempDir::new().expect("a temporary directory can be made");
    write_run(&store, RUN, events);
    store
}

fn options() -> TraceOptions<'static> {
    TraceOptions::default()
}

fn trace(events: &[Event], seeds: &[&str]) -> Trace {
    trace_forward(store_of(events).path(), &options(), RUN, seeds).expect("the store is valid")
}

fn trace_error(events: &[Event], seeds: &[&str]) -> String {
    trace_forward(store_of(events).path(), &options(), RUN, seeds)
        .expect_err("the call is not valid")
        .to_string()
}

fn events_of<'a>(run_id: &'a str, event_ids: &'a [&'a str]) -> RunEvents<'a> {
    RunEvents { run_id, event_ids }
}

/// The sources of events as (read event, read before the event), for each run and event.
fn source_facts(store: &TempDir, events: &[RunEvents<'_>]) -> Vec<Vec<Vec<(String, bool)>>> {
    let found = sources_of(store.path(), &options(), events).expect("the store is valid");
    let of_event = |sources: &Vec<fieldkit_core::trace::Source>| {
        sources
            .iter()
            .map(|source| (source.transfer.read_event.to_string(), source.certain))
            .collect()
    };
    found
        .iter()
        .map(|run| run.iter().map(of_event).collect())
        .collect()
}

fn source(read_event: &str, certain: bool) -> (String, bool) {
    (read_event.to_string(), certain)
}

/// A reach as (moment, event, seed, steps as (write event, read event)).
type ReachFacts = (f64, String, String, Vec<(String, String)>);

fn facts(reach: &Reach) -> ReachFacts {
    (
        reach.moment,
        reach.event.to_string(),
        reach.seed.to_string(),
        reach
            .steps
            .iter()
            .map(|step| (step.write_event.to_string(), step.read_event.to_string()))
            .collect(),
    )
}

fn reach(moment: f64, event: &str, seed: &str, steps: &[(&str, &str)]) -> ReachFacts {
    (
        moment,
        event.to_string(),
        seed.to_string(),
        steps
            .iter()
            .map(|(write, read)| (write.to_string(), read.to_string()))
            .collect(),
    )
}

/// a writes f, b reads it and writes g in a later event, c reads g.
fn relay(spans: [Option<(f64, f64)>; 4]) -> Vec<Event> {
    vec![
        event(1, "a", spans[0], &[("write", F)]),
        event(2, "b", spans[1], &[("read", F)]),
        event(3, "b", spans[2], &[("write", G)]),
        event(4, "c", spans[3], &[("read", G)]),
    ]
}

#[test]
fn a_seed_reaches_the_readers_of_what_its_actor_and_their_readers_write() {
    let spans = [(0.0, 1.0), (2.0, 3.0), (4.0, 5.0), (6.0, 7.0)].map(Some);
    let found = trace(&relay(spans), &["1"]);
    assert!(found.timed);
    let actors: Vec<&str> = found.actors.iter().map(|actor| &*actor.actor).collect();
    assert_eq!(actors, ["a", "b", "c"]);
    let last = &found.actors[2];
    let steps = [("1", "2"), ("3", "4")];
    assert_eq!(facts(&last.possible), reach(6.0, "4", "1", &steps));
    assert_eq!(
        last.certain.as_ref().map(facts),
        Some(reach(7.0, "4", "1", &steps))
    );
    let versions: Vec<(&str, &str, bool)> = found
        .versions
        .iter()
        .map(|version| (&*version.write_event, &*version.resource, version.certain))
        .collect();
    assert_eq!(versions, [("1", F, true), ("3", G, true)]);
}

#[test]
fn a_run_without_times_is_traced_on_the_sequence_numbers() {
    let found = trace(&relay([None; 4]), &["1"]);
    assert!(!found.timed);
    assert_eq!(
        facts(&found.actors[2].possible),
        reach(4.0, "4", "1", &[("1", "2"), ("3", "4")])
    );
}

#[test]
fn an_event_that_reads_the_seed_and_writes_carries_it_possibly_and_not_certainly() {
    let events = [
        event(1, "a", None, &[("write", F)]),
        event(2, "b", None, &[("read", F), ("write", G)]),
        event(3, "c", None, &[("read", G)]),
    ];
    let found = trace(&events, &["1"]);
    let last = &found.actors[2];
    assert_eq!(
        facts(&last.possible),
        reach(3.0, "3", "1", &[("1", "2"), ("2", "3")])
    );
    assert_eq!(last.certain, None);
    assert!(!found.versions[1].certain);
}

#[test]
fn a_write_of_another_actor_during_the_read_leaves_the_reader_possible_only() {
    let events = [
        event(1, "a", Some((0.0, 1.0)), &[("write", F)]),
        event(2, "c", Some((4.0, 6.0)), &[("write", F)]),
        event(3, "b", Some((5.0, 9.0)), &[("read", F)]),
    ];
    let found = trace(&events, &["1"]);
    let reader = &found.actors[1];
    assert_eq!(&*reader.actor, "b");
    assert_eq!(facts(&reader.possible), reach(5.0, "3", "1", &[("1", "3")]));
    assert_eq!(reader.certain, None);
}

#[test]
fn a_seed_without_footprints_is_found_in_the_events_table() {
    let events = [
        event(1, "a", None, &[]),
        event(2, "a", None, &[("write", F)]),
        event(3, "b", None, &[("read", F)]),
    ];
    let found = trace(&events, &["1"]);
    assert_eq!(
        found.actors[1].certain.as_ref().map(facts),
        Some(reach(3.0, "3", "1", &[("2", "3")]))
    );
}

#[test]
fn the_sources_of_an_event_are_the_reads_of_its_actor_before_it() {
    let events = [
        event(1, "a", Some((0.0, 1.0)), &[("write", F), ("write", G)]),
        event(2, "b", Some((2.0, 3.0)), &[("read", F)]),
        event(3, "b", Some((4.0, 8.0)), &[("read", G)]),
        event(
            4,
            "b",
            Some((6.0, 7.0)),
            &[("write", "file://shared/n/out")],
        ),
    ];
    let store = store_of(&events);
    // Before event 4, b read f, and it may have read g. Event 2 is the read of f itself.
    assert_eq!(
        source_facts(&store, &[events_of(RUN, &["4", "2"])]),
        [[
            vec![source("2", true), source("3", false)],
            vec![source("2", false)]
        ]]
    );
}

#[test]
fn a_read_that_meets_the_event_at_one_instant_is_a_possible_source() {
    let events = [
        event(1, "a", Some((0.0, 1.0)), &[("write", F), ("write", G)]),
        event(2, "b", Some((2.0, 6.0)), &[("read", F)]),
        event(
            3,
            "b",
            Some((6.0, 7.0)),
            &[("write", "file://shared/n/out")],
        ),
        event(4, "b", Some((7.0, 8.0)), &[("read", G)]),
        event(5, "b", Some((7.5, 8.0)), &[("read", G)]),
    ];
    let store = store_of(&events);
    // The read of f ended at the instant event 3 began, and the first read of g began at
    // the instant it ended: neither order is settled. The second read of g is after it.
    assert_eq!(
        source_facts(&store, &[events_of(RUN, &["3"])]),
        [[vec![source("2", false), source("4", false)]]]
    );
}

#[test]
fn events_at_one_instant_pass_the_seed_on_possibly_and_not_certainly() {
    let found = trace(&relay([Some((5.0, 5.0)); 4]), &["1"]);
    let actors: Vec<(&str, bool)> = found
        .actors
        .iter()
        .map(|actor| (&*actor.actor, actor.certain.is_some()))
        .collect();
    assert_eq!(actors, [("a", true), ("b", false), ("c", false)]);
    assert_eq!(
        facts(&found.actors[2].possible),
        reach(5.0, "4", "1", &[("1", "2"), ("3", "4")])
    );
}

#[test]
fn the_sources_of_events_of_several_runs_come_from_one_call() {
    let store = store_of(&relay([None; 4]));
    let other = [
        event(1, "a", None, &[("write", F)]),
        event(2, "c", None, &[("read", F)]),
        event(3, "c", None, &[]),
    ];
    write_run(&store, "other", &other);
    write_run(&store, "third", &relay([None; 4]));
    // The runs come back in the order of the call. The call does not name `third`.
    assert_eq!(
        source_facts(
            &store,
            &[events_of("other", &["3", "1"]), events_of(RUN, &["4"])]
        ),
        [
            vec![vec![source("2", true)], vec![]],
            vec![vec![source("4", false)]]
        ]
    );
    assert_eq!(
        source_facts(&store, &[events_of(RUN, &[])]),
        [Vec::<Vec<(String, bool)>>::new()]
    );
    assert_eq!(
        source_facts(&store, &[]),
        Vec::<Vec<Vec<(String, bool)>>>::new()
    );
}

#[test]
fn a_run_that_is_named_twice_or_is_not_in_the_store_is_an_argument_error() {
    let store = store_of(&relay([None; 4]));
    let twice = [events_of(RUN, &["1"]), events_of(RUN, &["2"])];
    let error = sources_of(store.path(), &options(), &twice).expect_err("the run is named twice");
    assert!(matches!(error, Error::Argument(_)), "{error:?}");
    assert_eq!(error.to_string(), "run 'r' is named more than once");
    let missing = [events_of(RUN, &["1"]), events_of("other", &["1"])];
    let error = sources_of(store.path(), &options(), &missing).expect_err("the store has one run");
    assert!(matches!(error, Error::Argument(_)), "{error:?}");
    assert_eq!(error.to_string(), "the store holds no row of run 'other'");
}

#[test]
fn a_run_that_the_store_does_not_hold_is_an_argument_error() {
    let store = store_of(&relay([None; 4]));
    let error = trace_forward(store.path(), &options(), "other", &["1"])
        .expect_err("the store does not hold the run");
    assert!(matches!(error, Error::Argument(_)), "{error:?}");
    assert_eq!(error.to_string(), "the store holds no row of run 'other'");
}

#[test]
fn an_event_that_the_run_does_not_hold_is_an_error_that_names_it() {
    let expected = "run 'r': the table 'events' holds no event '9'";
    assert_eq!(trace_error(&relay([None; 4]), &["1", "9"]), expected);
    let store = store_of(&relay([None; 4]));
    let error = sources_of(store.path(), &options(), &[events_of(RUN, &["9"])])
        .expect_err("the run has no such event");
    assert_eq!(error.to_string(), expected);
}

#[test]
fn a_call_without_seeds_or_without_origins_is_an_argument_error() {
    assert_eq!(
        trace_error(&relay([None; 4]), &[]),
        "seeds must name at least one event"
    );
    let store = store_of(&relay([None; 4]));
    let no_reads = TraceOptions {
        read_origins: &[],
        ..options()
    };
    let error = trace_forward(store.path(), &no_reads, RUN, &["1"])
        .expect_err("no origin counts as a read");
    assert!(matches!(error, Error::Argument(_)), "{error:?}");
    let no_origins = "read_origins and write_origins must each name at least one origin";
    assert_eq!(error.to_string(), no_origins);
    let error = sources_of(store.path(), &no_reads, &[events_of(RUN, &["1"])])
        .expect_err("no origin counts as a read");
    assert_eq!(error.to_string(), no_origins);
}

#[test]
fn a_missing_store_directory_is_a_file_system_error() {
    let store = TempDir::new().expect("a temporary directory can be made");
    let error = trace_forward(&store.path().join("missing"), &options(), RUN, &["1"])
        .expect_err("the directory does not exist");
    assert!(error.io_source().is_some(), "{error:?}");
}

#[test]
fn an_events_table_without_the_actor_of_an_event_is_an_error_that_names_file_and_column() {
    let events = relay([None; 4]);
    let store = store_of(&events);
    let file = store.path().join("events/r.parquet");
    let columns = event_columns(RUN, &events)
        .into_iter()
        .filter(|(name, _)| *name != "actor_id")
        .collect();
    write_table(&file, columns);
    let error = trace_forward(store.path(), &options(), RUN, &["1"])
        .expect_err("the table has no column actor_id");
    assert_eq!(
        error.to_string(),
        format!(
            "table 'events', file {}, column 'actor_id': the file does not have this column",
            file.display()
        )
    );
}

#[test]
fn an_event_that_ends_before_it_begins_is_an_error_that_names_it() {
    let events = [
        event(1, "a", Some((0.0, 1.0)), &[("write", F)]),
        event(2, "b", Some((5.0, 3.0)), &[("read", F)]),
    ];
    assert_eq!(
        trace_error(&events, &["1"]),
        "run 'r': event '2' ends before it begins: its ts_error_s is negative"
    );
}

#[test]
fn rows_of_one_event_that_name_two_actors_are_an_error() {
    let events = [
        event(1, "a", None, &[("write", F)]),
        event(2, "b", None, &[("read", F)]),
    ];
    let store = store_of(&events);
    // The table `events` gives event 1 to actor c, its footprint to actor a.
    let moved = [event(1, "c", None, &[]), event(2, "b", None, &[])];
    write_table(
        &store.path().join("events/r.parquet"),
        event_columns(RUN, &moved),
    );
    let error =
        trace_forward(store.path(), &options(), RUN, &["1"]).expect_err("the rows do not agree");
    assert_eq!(
        error.to_string(),
        "run 'r': the rows of event '1' do not agree on its actor or its sequence number"
    );
}
