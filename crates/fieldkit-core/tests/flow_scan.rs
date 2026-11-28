//! The transfer scan on stores that are written here, in the layouts and with the column
//! types that the writers of a store produce.

use std::fs::{self, File};
use std::path::Path;
use std::sync::Arc;

use arrow_array::types::Int32Type;
use arrow_array::{
    ArrayRef, DictionaryArray, Float32Array, Float64Array, Int32Array, Int64Array,
    LargeStringArray, RecordBatch, StringArray, TimestampMicrosecondArray,
    TimestampMillisecondArray,
};
use fieldkit_core::Error;
use fieldkit_core::flow::{FlowScan, Origin, ScanOptions, scan_transfers};
use parquet::arrow::ArrowWriter;
use parquet::basic::{Compression, ZstdLevel};
use parquet::file::properties::WriterProperties;
use tempfile::TempDir;

/// One row of the table `footprints`. The event id is the sequence number as text.
#[derive(Clone)]
struct Fp {
    run: &'static str,
    seq: i64,
    actor: &'static str,
    resource: &'static str,
    kind: &'static str,
    effect: &'static str,
    outcome: &'static str,
    origin: &'static str,
    detail: Option<&'static str>,
}

fn fp(
    run: &'static str,
    seq: i64,
    actor: &'static str,
    effect: &'static str,
    path: &'static str,
) -> Fp {
    Fp {
        run,
        seq,
        actor,
        resource: path,
        kind: "file",
        effect,
        outcome: "applied",
        origin: "observed",
        detail: Some("{}"),
    }
}

/// One row of the table `events`: the run, the sequence number, and the span in seconds.
#[derive(Clone)]
struct Ev {
    run: &'static str,
    seq: i64,
    span: Option<(i64, i64)>,
}

const X: &str = "file://shared/n/x";
const Y: &str = "file://shared/n/y";

/// Three runs. In `first`, b reads what a wrote, and c what b wrote after it. In `second`,
/// two writes overlap the read. `third` has no time, a pattern read, a pattern write, and a
/// write that only makes a directory of a file name: the read after it sees the file.
fn footprints() -> Vec<Fp> {
    vec![
        fp("first", 1, "a", "write", X),
        fp("first", 2, "b", "read", X),
        fp("first", 3, "b", "write", X),
        fp("first", 4, "c", "execute", X),
        Fp {
            kind: "pool",
            resource: "pool://gpu",
            effect: "consume",
            ..fp("first", 4, "c", "", "")
        },
        Fp {
            outcome: "denied",
            ..fp("first", 5, "a", "write", X)
        },
        fp("first", 6, "c", "read", X),
        fp("second", 1, "a", "write", X),
        fp("second", 2, "c", "write", X),
        fp("second", 3, "b", "read", X),
        fp("third", 1, "a", "write", X),
        fp("third", 2, "c", "write", Y),
        Fp {
            origin: "inferred",
            detail: Some(r#"{"is_glob": true}"#),
            ..fp("third", 3, "b", "read", "file://shared/n/*")
        },
        Fp {
            origin: "declared",
            detail: Some(r#"{"is_glob": true}"#),
            ..fp("third", 4, "b", "write", "file://shared/n/*")
        },
        Fp {
            origin: "inferred",
            detail: Some(r#"{"rule": "cmd.mkdir.path", "makes_directory": true}"#),
            ..fp("third", 4, "b", "write", Y)
        },
        Fp {
            detail: None,
            ..fp("third", 5, "a", "read", Y)
        },
    ]
}

fn events() -> Vec<Ev> {
    let timed = |run, seq, start, end| Ev {
        run,
        seq,
        span: Some((start, end)),
    };
    let mut events: Vec<Ev> = (1..=6)
        .map(|seq| timed("first", seq, seq * 10, seq * 10 + 1))
        .collect();
    events.extend([
        timed("second", 1, 0, 2),
        timed("second", 2, 4, 6),
        timed("second", 3, 5, 9),
    ]);
    events.extend((1..=5).map(|seq| Ev {
        run: "third",
        seq,
        span: None,
    }));
    events
}

/// Each transfer as (run, write event, read event, resource, effect, concurrent, pattern).
type Link = (String, String, String, String, &'static str, bool, bool);

fn links(scan: &FlowScan) -> Vec<Link> {
    scan.transfers
        .iter()
        .map(|t| {
            (
                t.run_id.to_string(),
                t.write_event.to_string(),
                t.read_event.to_string(),
                t.resource.to_string(),
                t.read_effect.name(),
                t.concurrent,
                t.through_pattern,
            )
        })
        .collect()
}

fn link(
    run: &str,
    write_event: &str,
    read_event: &str,
    resource: &str,
    effect: &'static str,
    concurrent: bool,
    through_pattern: bool,
) -> Link {
    (
        run.to_string(),
        write_event.to_string(),
        read_event.to_string(),
        resource.to_string(),
        effect,
        concurrent,
        through_pattern,
    )
}

fn expected_links() -> Vec<Link> {
    vec![
        link("first", "1", "2", X, "read", false, false),
        link("first", "3", "4", X, "execute", false, false),
        link("first", "3", "6", X, "read", false, false),
        link("second", "1", "3", X, "read", false, false),
        link("second", "2", "3", X, "read", true, false),
        link("third", "1", "3", X, "read", false, true),
        link("third", "2", "3", Y, "read", false, true),
        link("third", "2", "5", Y, "read", false, false),
    ]
}

fn write_table(path: &Path, rows: &RecordBatch, rows_per_group: usize) {
    write_table_with(
        path,
        rows,
        rows_per_group,
        Compression::ZSTD(ZstdLevel::default()),
    );
}

fn write_table_with(path: &Path, rows: &RecordBatch, rows_per_group: usize, codec: Compression) {
    fs::create_dir_all(path.parent().expect("a table file has a directory"))
        .expect("the directory can be made");
    let properties = WriterProperties::builder()
        .set_compression(codec)
        .set_max_row_group_row_count(Some(rows_per_group))
        .build();
    let file = File::create(path).expect("the file can be made");
    let mut writer =
        ArrowWriter::try_new(file, rows.schema(), Some(properties)).expect("the schema is valid");
    writer.write(rows).expect("the rows can be written");
    writer.close().expect("the file can be closed");
}

fn text(values: impl Iterator<Item = &'static str>) -> ArrayRef {
    Arc::new(StringArray::from_iter_values(values))
}

fn batch(columns: Vec<(&str, ArrayRef)>) -> RecordBatch {
    RecordBatch::try_from_iter(columns).expect("the columns have one length")
}

/// The footprints with the column types that the Python package writes, and two columns the
/// scan does not read.
fn footprint_columns(rows: &[Fp]) -> Vec<(&'static str, ArrayRef)> {
    vec![
        ("run_id", text(rows.iter().map(|row| row.run))),
        (
            "event_id",
            Arc::new(StringArray::from_iter_values(
                rows.iter().map(|row| row.seq.to_string()),
            )),
        ),
        (
            "seq",
            Arc::new(Int64Array::from_iter_values(rows.iter().map(|row| row.seq))),
        ),
        ("actor_id", text(rows.iter().map(|row| row.actor))),
        ("resource", text(rows.iter().map(|row| row.resource))),
        ("resource_kind", text(rows.iter().map(|row| row.kind))),
        ("scope", text(rows.iter().map(|_| "shared"))),
        ("effect", text(rows.iter().map(|row| row.effect))),
        ("outcome", text(rows.iter().map(|row| row.outcome))),
        ("origin", text(rows.iter().map(|row| row.origin))),
        ("extractor", text(rows.iter().map(|_| "test"))),
        (
            "detail",
            Arc::new(StringArray::from_iter(rows.iter().map(|row| row.detail))),
        ),
    ]
}

fn event_columns(rows: &[Ev]) -> Vec<(&'static str, ArrayRef)> {
    let middles = rows
        .iter()
        .map(|row| row.span.map(|(start, end)| (start + end) * 500_000));
    let errors = rows.iter().map(|row| {
        row.span
            .map_or(0.0, |(start, end)| (end - start) as f64 / 2.0)
    });
    vec![
        ("run_id", text(rows.iter().map(|row| row.run))),
        (
            "event_id",
            Arc::new(StringArray::from_iter_values(
                rows.iter().map(|row| row.seq.to_string()),
            )),
        ),
        (
            "seq",
            Arc::new(Int64Array::from_iter_values(rows.iter().map(|row| row.seq))),
        ),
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

fn replace(columns: &mut [(&'static str, ArrayRef)], name: &str, values: ArrayRef) {
    let column = columns
        .iter_mut()
        .find(|(column, _)| *column == name)
        .expect("the column is in the table");
    column.1 = values;
}

/// A store with one file for each table.
fn store_in_one_file(rows_per_group: usize) -> TempDir {
    let store = TempDir::new().expect("a temporary directory can be made");
    let file = |table: &str| store.path().join(table).join("all.parquet");
    write_table(
        &file("footprints"),
        &batch(footprint_columns(&footprints())),
        rows_per_group,
    );
    write_table(
        &file("events"),
        &batch(event_columns(&events())),
        rows_per_group,
    );
    store
}

fn scan(store: &TempDir) -> FlowScan {
    scan_transfers(store.path(), &ScanOptions::default()).expect("the store is valid")
}

fn scan_error(store: &TempDir) -> String {
    scan_transfers(store.path(), &ScanOptions::default())
        .expect_err("the store is not valid")
        .to_string()
}

#[test]
fn a_store_with_one_file_for_each_table_is_followed() {
    let found = scan(&store_in_one_file(1024));
    assert_eq!(links(&found), expected_links());
    assert_eq!(
        (found.unfollowed_pattern_writes, found.directory_writes),
        (1, 1)
    );
}

#[test]
fn runs_that_are_spread_over_row_groups_are_followed() {
    for rows_per_group in [1, 2, 5] {
        let found = scan(&store_in_one_file(rows_per_group));
        assert_eq!(
            links(&found),
            expected_links(),
            "{rows_per_group} rows in a group"
        );
    }
}

#[test]
fn a_store_with_one_file_for_each_run_is_followed() {
    let store = TempDir::new().expect("a temporary directory can be made");
    for run in ["first", "second", "third"] {
        let footprints: Vec<Fp> = footprints()
            .into_iter()
            .filter(|row| row.run == run)
            .collect();
        let events: Vec<Ev> = events().into_iter().filter(|row| row.run == run).collect();
        let file = |table: &str| store.path().join(table).join(format!("{run}.parquet"));
        write_table(
            &file("footprints"),
            &batch(footprint_columns(&footprints)),
            1024,
        );
        write_table(&file("events"), &batch(event_columns(&events)), 1024);
    }
    assert_eq!(links(&scan(&store)), expected_links());
}

#[test]
fn a_run_that_is_spread_over_files_in_any_row_order_is_followed() {
    let store = TempDir::new().expect("a temporary directory can be made");
    let mut footprints = footprints();
    footprints.reverse();
    let mut events = events();
    events.rotate_left(5);
    for (part, rows) in footprints.chunks(4).enumerate() {
        let file = store
            .path()
            .join("footprints")
            .join(format!("part-{part}.parquet"));
        write_table(&file, &batch(footprint_columns(rows)), 3);
    }
    for (part, rows) in events.chunks(3).enumerate() {
        let file = store
            .path()
            .join("events")
            .join(format!("part-{part}.parquet"));
        write_table(&file, &batch(event_columns(rows)), 2);
    }
    assert_eq!(links(&scan(&store)), expected_links());
}

#[test]
fn a_file_that_is_too_large_to_read_in_one_piece_is_followed() {
    // One event writes many files with long names, and a second event reads one of them.
    const FILES: usize = 60_000;
    let name = |file: usize| format!("file://shared/{}/{file:0200}", file % 7);
    let mut resources: Vec<String> = (0..FILES).map(name).collect();
    resources.push(name(FILES / 2));
    let reads = |value: &'static str, last: &'static str| {
        text((0..=FILES).map(move |row| if row == FILES { last } else { value }))
    };
    let seqs = (0..=FILES).map(|row| if row == FILES { 2 } else { 1 });
    let columns: Vec<(&str, ArrayRef)> = vec![
        ("run_id", reads("r", "r")),
        (
            "event_id",
            Arc::new(StringArray::from_iter_values(
                seqs.clone().map(|seq| seq.to_string()),
            )),
        ),
        ("seq", Arc::new(Int64Array::from_iter_values(seqs))),
        ("actor_id", reads("a", "b")),
        (
            "resource",
            Arc::new(StringArray::from_iter_values(resources)),
        ),
        ("resource_kind", reads("file", "file")),
        ("effect", reads("write", "read")),
        ("outcome", reads("applied", "applied")),
        ("origin", reads("observed", "observed")),
        ("detail", reads("{}", "{}")),
    ];
    let store = TempDir::new().expect("a temporary directory can be made");
    let file = store.path().join("footprints/all.parquet");
    write_table_with(&file, &batch(columns), 20_000, Compression::UNCOMPRESSED);
    let size = fs::metadata(&file).expect("the file was written").len();
    assert!(size > 8 * 1024 * 1024, "the file has only {size} bytes");
    let events = [1, 2].map(|seq| Ev {
        run: "r",
        seq,
        span: None,
    });
    write_table(
        &store.path().join("events/all.parquet"),
        &batch(event_columns(&events)),
        1024,
    );

    let found = scan(&store);
    assert_eq!(
        links(&found),
        [link("r", "1", "2", &name(FILES / 2), "read", false, false)]
    );
}

#[test]
fn one_run_can_be_chosen() {
    let store = store_in_one_file(4);
    let options = ScanOptions {
        run_id: Some("second"),
        ..ScanOptions::default()
    };
    let found = scan_transfers(store.path(), &options).expect("the store is valid");
    assert_eq!(links(&found), expected_links()[3..5]);
    assert_eq!(found.unfollowed_pattern_writes, 0);

    let options = ScanOptions {
        run_id: Some("no such run"),
        ..ScanOptions::default()
    };
    let found = scan_transfers(store.path(), &options).expect("the store is valid");
    assert_eq!(found, FlowScan::default());
}

#[test]
fn the_caller_chooses_which_origins_count() {
    let store = store_in_one_file(1024);
    let options = ScanOptions {
        read_origins: &[Origin::Inferred],
        write_origins: &[Origin::Observed],
        run_id: None,
    };
    let found = scan_transfers(store.path(), &options).expect("the store is valid");
    assert_eq!(links(&found), expected_links()[5..7]);
    // The writes to a pattern and of a directory are of other origins.
    assert_eq!(
        (found.unfollowed_pattern_writes, found.directory_writes),
        (0, 0)
    );
}

#[test]
fn columns_of_other_arrow_types_are_cast() {
    let store = TempDir::new().expect("a temporary directory can be made");
    let footprints = footprints();
    let mut columns = footprint_columns(&footprints);
    let runs: DictionaryArray<Int32Type> = footprints.iter().map(|row| row.run).collect();
    replace(&mut columns, "run_id", Arc::new(runs));
    replace(
        &mut columns,
        "resource",
        Arc::new(LargeStringArray::from_iter_values(
            footprints.iter().map(|row| row.resource),
        )),
    );
    let seqs = footprints.iter().map(|row| row.seq as i32);
    replace(
        &mut columns,
        "seq",
        Arc::new(Int32Array::from_iter_values(seqs)),
    );
    write_table(
        &store.path().join("footprints/all.parquet"),
        &batch(columns),
        1024,
    );

    let events = events();
    let mut columns = event_columns(&events);
    let middles = events
        .iter()
        .map(|row| row.span.map(|(start, end)| (start + end) * 500));
    replace(
        &mut columns,
        "ts",
        Arc::new(TimestampMillisecondArray::from_iter(middles)),
    );
    let errors = events.iter().map(|row| {
        row.span
            .map_or(0.0, |(start, end)| (end - start) as f32 / 2.0)
    });
    replace(
        &mut columns,
        "ts_error_s",
        Arc::new(Float32Array::from_iter_values(errors)),
    );
    write_table(
        &store.path().join("events/all.parquet"),
        &batch(columns),
        1024,
    );

    assert_eq!(links(&scan(&store)), expected_links());
}

#[test]
fn a_store_without_tables_has_no_transfers() {
    let store = TempDir::new().expect("a temporary directory can be made");
    assert_eq!(scan(&store), FlowScan::default());
}

#[test]
fn files_that_are_not_named_parquet_are_left_out() {
    let store = store_in_one_file(1024);
    fs::write(
        store.path().join("footprints/.all.parquet.tmp"),
        "half a file",
    )
    .expect("the file can be written");
    fs::create_dir(store.path().join("events/old.parquet")).expect("the directory can be made");
    assert_eq!(links(&scan(&store)), expected_links());
}

#[test]
fn a_missing_store_directory_is_a_file_system_error() {
    let store = TempDir::new().expect("a temporary directory can be made");
    let missing = store.path().join("missing");
    let error = scan_transfers(&missing, &ScanOptions::default()).expect_err("no such directory");
    let kind = error.io_source().map(std::io::Error::kind);
    assert_eq!(kind, Some(std::io::ErrorKind::NotFound), "{error}");
    assert!(error.to_string().contains("missing"), "{error}");

    let file = store.path().join("file");
    fs::write(&file, "").expect("the file can be written");
    let error = scan_transfers(&file, &ScanOptions::default()).expect_err("not a directory");
    assert!(matches!(error, Error::Io { .. }), "{error}");
}

#[test]
fn a_table_with_a_missing_column_is_an_error_that_names_file_and_column() {
    let store = store_in_one_file(1024);
    let mut columns = footprint_columns(&footprints());
    columns.retain(|(name, _)| *name != "origin");
    write_table(
        &store.path().join("footprints/all.parquet"),
        &batch(columns),
        1024,
    );
    let message = scan_error(&store);
    assert!(message.contains("table 'footprints'"), "{message}");
    assert!(message.contains("all.parquet"), "{message}");
    assert!(message.contains("column 'origin'"), "{message}");
    assert!(message.contains("does not have this column"), "{message}");
}

#[test]
fn a_column_of_a_type_that_cannot_be_cast_is_an_error() {
    let store = store_in_one_file(1024);
    let rows = footprints();
    let mut columns = footprint_columns(&rows);
    replace(&mut columns, "seq", text(rows.iter().map(|_| "7")));
    write_table(
        &store.path().join("footprints/all.parquet"),
        &batch(columns),
        1024,
    );
    let message = scan_error(&store);
    assert!(message.contains("column 'seq'"), "{message}");
    assert!(
        message.contains("has type Utf8, expected an integer"),
        "{message}"
    );
}

#[test]
fn a_null_in_a_column_that_needs_a_value_is_an_error_that_names_the_row() {
    let store = store_in_one_file(1024);
    let rows = footprints();
    let mut columns = footprint_columns(&rows);
    let actors = rows
        .iter()
        .enumerate()
        .map(|(row, fp)| (row != 2).then_some(fp.actor));
    replace(
        &mut columns,
        "actor_id",
        Arc::new(StringArray::from_iter(actors)),
    );
    write_table(
        &store.path().join("footprints/all.parquet"),
        &batch(columns),
        1024,
    );
    let message = scan_error(&store);
    assert!(message.contains("column 'actor_id'"), "{message}");
    assert!(
        message.contains("row 2 of row group 0: the value is null"),
        "{message}"
    );
}

#[test]
fn a_file_that_is_not_parquet_is_an_error_that_names_the_file() {
    let store = store_in_one_file(1024);
    fs::write(
        store.path().join("events/broken.parquet"),
        "this is not a Parquet file",
    )
    .expect("the file can be written");
    let message = scan_error(&store);
    assert!(message.contains("table 'events'"), "{message}");
    assert!(message.contains("broken.parquet"), "{message}");
}

#[test]
fn a_selected_footprint_with_a_bad_resource_or_detail_is_an_error() {
    for (bad, column) in [
        (fp("first", 2, "b", "read", "shared/n/x"), "resource"),
        (
            Fp {
                detail: Some("{not json"),
                ..fp("first", 2, "b", "read", X)
            },
            "detail",
        ),
    ] {
        let store = store_in_one_file(1024);
        let mut rows = footprints();
        rows.push(bad);
        write_table(
            &store.path().join("footprints/all.parquet"),
            &batch(footprint_columns(&rows)),
            1024,
        );
        let message = scan_error(&store);
        assert!(message.contains(&format!("column '{column}'")), "{message}");
        let last_row = rows.len() - 1;
        assert!(
            message.contains(&format!("row {last_row} of row group 0")),
            "{message}"
        );
    }
}

#[test]
fn a_footprint_that_is_not_selected_is_not_checked() {
    let store = store_in_one_file(1024);
    let mut rows = footprints();
    rows.push(Fp {
        outcome: "denied",
        detail: Some("{not json"),
        ..fp("first", 2, "b", "read", "shared/n/x")
    });
    write_table(
        &store.path().join("footprints/all.parquet"),
        &batch(footprint_columns(&rows)),
        1024,
    );
    assert_eq!(links(&scan(&store)), expected_links());
}

#[test]
fn a_footprint_of_an_event_that_the_store_does_not_hold_is_an_error() {
    let store = store_in_one_file(1024);
    let mut rows = footprints();
    rows.push(fp("second", 9, "b", "read", X));
    write_table(
        &store.path().join("footprints/all.parquet"),
        &batch(footprint_columns(&rows)),
        1024,
    );
    let message = scan_error(&store);
    assert!(message.contains("run 'second'"), "{message}");
    assert!(message.contains("names event '9'"), "{message}");
}

#[test]
fn no_origins_and_an_unknown_origin_are_argument_errors() {
    let store = store_in_one_file(1024);
    let options = ScanOptions {
        read_origins: &[],
        ..ScanOptions::default()
    };
    let error = scan_transfers(store.path(), &options).expect_err("no read origins");
    assert!(matches!(error, Error::Argument(_)), "{error}");
    assert!(error.to_string().contains("at least one origin"), "{error}");

    let error = "guessed".parse::<Origin>().expect_err("not an origin");
    assert!(
        error.to_string().contains("unknown origin 'guessed'"),
        "{error}"
    );
    assert_eq!("declared".parse::<Origin>().ok(), Some(Origin::Declared));
}
