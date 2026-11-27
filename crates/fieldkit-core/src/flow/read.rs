//! Reading the tables `events` and `footprints` for the transfer scan.
//!
//! The unit of work is one row group of one file. A first pass finds which runs each row
//! group holds: from the statistics in the footer when they name one run, else from the
//! column `run_id`. The second pass decodes the row groups in parallel and hands every row
//! to its run. A run is followed, and its rows are dropped, as soon as the last row group
//! that holds one of its rows is read. So the scan holds the runs that are in progress.
//! With one file per run that is one run for each thread. With a file in which every row
//! group holds rows of every run, it is every run of the file.

use std::collections::{BTreeSet, HashMap};
use std::path::Path;
use std::sync::{Arc, Mutex, MutexGuard, PoisonError};

use arrow_array::Array;
use rayon::prelude::*;

use super::run::{Action, Footprint, RunRows, RunTransfers};
use super::{Origin, ReadEffect, ScanOptions};
use crate::error::Error;
use crate::store::{self, Batch, TableFile};

const EVENTS: &str = "events";
const FOOTPRINTS: &str = "footprints";

const RUN_ID: &str = "run_id";
const EVENT_ID: &str = "event_id";
const TS: &str = "ts";
const TS_ERROR_S: &str = "ts_error_s";
const SEQ: &str = "seq";
const ACTOR_ID: &str = "actor_id";
const RESOURCE: &str = "resource";
const RESOURCE_KIND: &str = "resource_kind";
const EFFECT: &str = "effect";
const OUTCOME: &str = "outcome";
const ORIGIN: &str = "origin";
const DETAIL: &str = "detail";

const EVENT_COLUMNS: [&str; 4] = [RUN_ID, EVENT_ID, TS, TS_ERROR_S];
const FOOTPRINT_COLUMNS: [&str; 10] = [
    RUN_ID,
    EVENT_ID,
    SEQ,
    ACTOR_ID,
    RESOURCE,
    RESOURCE_KIND,
    EFFECT,
    OUTCOME,
    ORIGIN,
    DETAIL,
];

const FILE_KIND: &str = "file";
const APPLIED: &str = "applied";
const FILE_SCHEME: &str = "file://";
/// The detail key under which an extractor says that the path of a footprint is a pattern.
const PATTERN_KEY: &str = "is_glob";
const MICROSECONDS_PER_SECOND: f64 = 1_000_000.0;

#[derive(Clone, Copy, PartialEq, Eq, PartialOrd, Ord)]
enum Table {
    Footprints,
    Events,
}

impl Table {
    fn columns(self) -> &'static [&'static str] {
        match self {
            Table::Footprints => &FOOTPRINT_COLUMNS,
            Table::Events => &EVENT_COLUMNS,
        }
    }
}

/// One row group of a table file, and the runs it holds rows of, in order.
struct RowGroupOfRuns<'a> {
    table: Table,
    file: &'a TableFile,
    row_group: usize,
    runs: Vec<Arc<str>>,
}

/// The rows of one run that were read so far, and how many row groups are still to read.
struct RunInProgress {
    rows: RunRows,
    unread_row_groups: usize,
}

type Runs = HashMap<Arc<str>, Mutex<RunInProgress>>;

/// Read the two tables and follow every run that the options select. The runs come back in
/// no particular order.
pub(super) fn scan_runs(
    store_root: &Path,
    options: &ScanOptions<'_>,
) -> Result<Vec<(Arc<str>, RunTransfers)>, Error> {
    store::check_root(store_root)?;
    let footprint_files = store::table_files(store_root, FOOTPRINTS)?;
    let event_files = store::table_files(store_root, EVENTS)?;
    let files = footprint_files
        .par_iter()
        .map(|file| (Table::Footprints, file))
        .chain(event_files.par_iter().map(|file| (Table::Events, file)));
    let mut row_groups: Vec<RowGroupOfRuns<'_>> = files
        .map(|(table, file)| row_groups_of(table, file))
        .collect::<Result<Vec<_>, Error>>()?
        .into_iter()
        .flatten()
        .filter(|row_group| match options.run_id {
            Some(wanted) => row_group.runs.iter().any(|run| **run == *wanted),
            None => !row_group.runs.is_empty(),
        })
        .collect();

    let mut runs: Runs = HashMap::new();
    for row_group in &row_groups {
        for run in &row_group.runs {
            if options.run_id.is_none_or(|wanted| **run == *wanted) {
                let progress = runs.entry(Arc::clone(run)).or_insert_with(|| {
                    Mutex::new(RunInProgress {
                        rows: RunRows::default(),
                        unread_row_groups: 0,
                    })
                });
                lock(progress).unread_row_groups += 1;
            }
        }
    }

    // Row groups of the same runs are read one after the other, so that a run is complete
    // soon after its first row is read.
    row_groups.sort_by(|a, b| {
        (a.runs.first(), a.table, &a.file.path, a.row_group).cmp(&(
            b.runs.first(),
            b.table,
            &b.file.path,
            b.row_group,
        ))
    });
    let finished = row_groups
        .par_iter()
        .map(|row_group| read_and_follow(row_group, &runs, options))
        .collect::<Result<Vec<_>, Error>>()?;
    Ok(finished.into_iter().flatten().collect())
}

/// List the row groups of a file with the runs they hold.
fn row_groups_of(table: Table, file: &TableFile) -> Result<Vec<RowGroupOfRuns<'_>>, Error> {
    let open_file = file.open(table.columns())?;
    (0..open_file.row_groups())
        .into_par_iter()
        .map(|row_group| {
            let runs = match open_file.only_value(row_group, RUN_ID) {
                Some(run) => vec![Arc::from(run)],
                None => {
                    let mut runs: BTreeSet<Arc<str>> = BTreeSet::new();
                    for batch in open_file.row_group(row_group, &[RUN_ID])? {
                        let run_ids = batch?.text(RUN_ID)?;
                        let mut previous = None;
                        for run in run_ids.iter().flatten() {
                            if previous != Some(run) && !runs.contains(run) {
                                runs.insert(Arc::from(run));
                            }
                            previous = Some(run);
                        }
                    }
                    runs.into_iter().collect()
                }
            };
            Ok(RowGroupOfRuns {
                table,
                file,
                row_group,
                runs,
            })
        })
        .collect()
}

/// Read one row group into its runs, then follow the runs that are complete.
fn read_and_follow(
    row_group: &RowGroupOfRuns<'_>,
    runs: &Runs,
    options: &ScanOptions<'_>,
) -> Result<Vec<(Arc<str>, RunTransfers)>, Error> {
    match row_group.table {
        Table::Footprints => read_footprints(row_group, runs, options)?,
        Table::Events => read_events(row_group, runs, options)?,
    }
    let mut complete = Vec::new();
    for run in &row_group.runs {
        if let Some((run_id, progress)) = runs.get_key_value(run) {
            let mut progress = lock(progress);
            progress.unread_row_groups -= 1;
            if progress.unread_row_groups == 0 {
                complete.push((Arc::clone(run_id), std::mem::take(&mut progress.rows)));
            }
        }
    }
    complete
        .into_par_iter()
        .map(|(run_id, rows)| match rows.transfers(&run_id) {
            Ok(found) => Ok((run_id, found)),
            Err(problem) => Err(Error::Run {
                run_id: run_id.to_string(),
                problem,
            }),
        })
        .collect()
}

fn read_footprints(
    row_group: &RowGroupOfRuns<'_>,
    runs: &Runs,
    options: &ScanOptions<'_>,
) -> Result<(), Error> {
    let file = row_group.file.open(&FOOTPRINT_COLUMNS)?;
    let mut cursor = RunCursor::new(row_group, runs, options.run_id);
    for batch in file.row_group(row_group.row_group, &FOOTPRINT_COLUMNS)? {
        let batch = batch?;
        let run_ids = batch.text(RUN_ID)?;
        let event_ids = batch.text(EVENT_ID)?;
        let seqs = batch.integers(SEQ)?;
        let actor_ids = batch.text(ACTOR_ID)?;
        let resources = batch.text(RESOURCE)?;
        let kinds = batch.text(RESOURCE_KIND)?;
        let effects = batch.text(EFFECT)?;
        let outcomes = batch.text(OUTCOME)?;
        let origins = batch.text(ORIGIN)?;
        let details = batch.optional_text(DETAIL)?;
        for row in 0..batch.len() {
            if kinds.value(row) != FILE_KIND || outcomes.value(row) != APPLIED {
                continue;
            }
            let Some(effect) = FileEffect::from_name(effects.value(row)) else {
                continue;
            };
            let Some(origin) = Origin::from_name(origins.value(row)) else {
                continue;
            };
            if !effect.origins(options).contains(&origin) {
                continue;
            }
            let run_id = run_ids.value(row);
            let Some(rows) = cursor.rows(run_id, &batch, row)? else {
                continue;
            };
            let is_pattern = !details.is_null(row)
                && is_pattern(details.value(row))
                    .map_err(|problem| batch.value_error(DETAIL, row, problem))?;
            let event_id = event_ids.value(row);
            let action = match effect {
                FileEffect::Read(effect) => Action::Read {
                    effect,
                    origin,
                    is_pattern,
                },
                FileEffect::Write => Action::Write,
                FileEffect::Delete => Action::Delete,
            };
            let added = if is_pattern && !matches!(action, Action::Read { .. }) {
                rows.add_pattern_write(event_id)
            } else {
                let resource = resources.value(row);
                let path_start = path_start(resource).ok_or_else(|| {
                    batch.value_error(
                        RESOURCE,
                        row,
                        format!(
                            "'{resource}' is not a file resource: expected 'file://', a namespace and a path"
                        ),
                    )
                })?;
                rows.add_footprint(Footprint {
                    seq: seqs.value(row),
                    event_id,
                    actor_id: actor_ids.value(row),
                    resource,
                    path_start,
                    action,
                })
            };
            added.map_err(|problem| Error::Run {
                run_id: run_id.to_string(),
                problem,
            })?;
        }
    }
    Ok(())
}

fn read_events(
    row_group: &RowGroupOfRuns<'_>,
    runs: &Runs,
    options: &ScanOptions<'_>,
) -> Result<(), Error> {
    let file = row_group.file.open(&EVENT_COLUMNS)?;
    let mut cursor = RunCursor::new(row_group, runs, options.run_id);
    for batch in file.row_group(row_group.row_group, &EVENT_COLUMNS)? {
        let batch = batch?;
        let run_ids = batch.text(RUN_ID)?;
        let event_ids = batch.text(EVENT_ID)?;
        let times = batch.optional_microseconds(TS)?;
        let time_errors = batch.floats(TS_ERROR_S)?;
        let has_zone = times.timezone().is_some();
        for row in 0..batch.len() {
            let Some(rows) = cursor.rows(run_ids.value(row), &batch, row)? else {
                continue;
            };
            let time_error = time_errors.value(row);
            if time_error.is_nan() {
                return Err(batch.value_error(TS_ERROR_S, row, "the value is not a number"));
            }
            let span = (!times.is_null(row)).then(|| {
                let seconds = epoch_seconds(times.value(row), has_zone);
                (seconds - time_error, seconds + time_error)
            });
            rows.add_event(event_ids.value(row), span);
        }
    }
    Ok(())
}

/// The seconds since the epoch of a time in microseconds, as the function `epoch` of DuckDB
/// gives them.
///
/// The Python reference of the scan computes its spans with `epoch(ts)`, and two spans
/// that touch there must touch here. DuckDB takes a time with a time zone, which is what
/// the store holds, apart into whole milliseconds and the rest. It divides a time without
/// a time zone in one step. The two results can differ in the last bit.
fn epoch_seconds(microseconds: i64, has_zone: bool) -> f64 {
    if has_zone {
        microseconds.div_euclid(1000) as f64 / 1000.0
            + microseconds.rem_euclid(1000) as f64 / MICROSECONDS_PER_SECOND
    } else {
        microseconds as f64 / MICROSECONDS_PER_SECOND
    }
}

/// The effects on a file that the scan follows.
#[derive(Clone, Copy)]
enum FileEffect {
    Read(ReadEffect),
    Write,
    Delete,
}

impl FileEffect {
    fn from_name(name: &str) -> Option<Self> {
        match name {
            "read" => Some(FileEffect::Read(ReadEffect::Read)),
            "execute" => Some(FileEffect::Read(ReadEffect::Execute)),
            "write" => Some(FileEffect::Write),
            "delete" => Some(FileEffect::Delete),
            _ => None,
        }
    }

    /// The origins from which the scan follows a footprint with this effect.
    fn origins<'a>(self, options: &ScanOptions<'a>) -> &'a [Origin] {
        match self {
            FileEffect::Read(_) => options.read_origins,
            FileEffect::Write | FileEffect::Delete => options.write_origins,
        }
    }
}

/// Access to the rows of the run that the current row of a row group belongs to.
///
/// Rows of one run mostly follow each other, so the cursor keeps the run of the last row
/// locked.
struct RunCursor<'a> {
    row_group: &'a RowGroupOfRuns<'a>,
    runs: &'a Runs,
    wanted: Option<&'a str>,
    current: Option<(&'a str, MutexGuard<'a, RunInProgress>)>,
}

impl<'a> RunCursor<'a> {
    fn new(row_group: &'a RowGroupOfRuns<'a>, runs: &'a Runs, wanted: Option<&'a str>) -> Self {
        Self {
            row_group,
            runs,
            wanted,
            current: None,
        }
    }

    /// The rows of a run, or `None` when the scan does not follow the run.
    fn rows(
        &mut self,
        run_id: &str,
        batch: &Batch<'_>,
        row: usize,
    ) -> Result<Option<&mut RunRows>, Error> {
        if self.wanted.is_some_and(|wanted| wanted != run_id) {
            return Ok(None);
        }
        if !matches!(&self.current, Some((current, _)) if *current == run_id) {
            // Release the previous run before the next one is locked.
            self.current = None;
            let listed = self
                .row_group
                .runs
                .binary_search_by(|listed| (**listed).cmp(run_id))
                .is_ok();
            let entry = self.runs.get_key_value(run_id).filter(|_| listed);
            let Some((run_id, progress)) = entry else {
                return Err(batch.value_error(
                    RUN_ID,
                    row,
                    format!(
                        "the row belongs to run '{run_id}', which the first pass over the file \
                         did not find in this row group: the file changed during the scan, or \
                         its statistics are wrong"
                    ),
                ));
            };
            self.current = Some((run_id, lock(progress)));
        }
        Ok(self
            .current
            .as_mut()
            .map(|(_, progress)| &mut progress.rows))
    }
}

fn lock(progress: &Mutex<RunInProgress>) -> MutexGuard<'_, RunInProgress> {
    // A poisoned lock means that another thread panicked. Rayon passes that panic on to
    // the caller of the scan, so the state behind the lock is never used for a result.
    progress.lock().unwrap_or_else(PoisonError::into_inner)
}

/// The byte at which the path of a file resource starts: after `file://` and the namespace.
fn path_start(resource: &str) -> Option<usize> {
    let after_scheme = resource.strip_prefix(FILE_SCHEME)?;
    Some(FILE_SCHEME.len() + after_scheme.find('/')?)
}

/// Whether the detail of a footprint says that its path is a pattern.
///
/// A file the environment observed can have `*` or `[` in its name, so a path is a pattern
/// only when its extractor says so. The detail is a JSON object. The value under the key
/// counts as Python counts it: `false`, `null`, zero and an empty text, list or object say
/// no.
fn is_pattern(detail: &str) -> Result<bool, String> {
    if detail.is_empty() {
        return Ok(false);
    }
    let parsed: serde_json::Value = serde_json::from_str(detail)
        .map_err(|problem| format!("the value is not JSON ({problem}): {detail}"))?;
    let serde_json::Value::Object(fields) = parsed else {
        return Err(format!("the value is not a JSON object: {detail}"));
    };
    Ok(match fields.get(PATTERN_KEY) {
        None | Some(serde_json::Value::Null) => false,
        Some(serde_json::Value::Bool(flag)) => *flag,
        Some(serde_json::Value::Number(number)) => number.as_f64() != Some(0.0),
        Some(serde_json::Value::String(text)) => !text.is_empty(),
        Some(serde_json::Value::Array(items)) => !items.is_empty(),
        Some(serde_json::Value::Object(fields)) => !fields.is_empty(),
    })
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn the_path_of_a_file_resource_starts_at_the_first_slash_after_the_namespace() {
        assert_eq!(path_start("file://shared/n/x"), Some(13));
        assert_eq!(path_start("file://a/"), Some(8));
        assert_eq!(path_start("file:///x"), Some(7));
        assert_eq!(path_start("file://shared"), None);
        assert_eq!(path_start("pool://gpu/x"), None);
    }

    #[test]
    fn seconds_since_the_epoch_are_the_numbers_duckdb_gives() {
        // (microseconds, epoch of a TIMESTAMPTZ, epoch of a TIMESTAMP) from DuckDB 2.0.1.
        for (microseconds, with_zone, without_zone) in [
            (1795781711666162, 1795781711.6661618, 1795781711.666162),
            (1795780800030898, 1795780800.0308979, 1795780800.030898),
            (-399408242110796, -399408242.110796, -399408242.110796),
            (8274375, 8.274375, 8.274375),
            (999, 0.000999, 0.000999),
            (-1, -9.999999999999159e-07, -1e-06),
        ] {
            assert_eq!(epoch_seconds(microseconds, true), with_zone);
            assert_eq!(epoch_seconds(microseconds, false), without_zone);
        }
    }

    #[test]
    fn a_detail_names_a_pattern_when_its_flag_is_true_as_python_counts_it() {
        for (detail, expected) in [
            ("", false),
            ("{}", false),
            (r#"{"is_glob": true}"#, true),
            (r#"{"is_glob": false, "rule": "cmd.cat.file"}"#, false),
            (r#"{"is_glob": null}"#, false),
            (r#"{"is_glob": 0}"#, false),
            (r#"{"is_glob": 0.0}"#, false),
            (r#"{"is_glob": -0.0}"#, false),
            (r#"{"is_glob": 2}"#, true),
            (r#"{"is_glob": ""}"#, false),
            (r#"{"is_glob": "no"}"#, true),
            (r#"{"is_glob": []}"#, false),
            (r#"{"is_glob": [0]}"#, true),
            (r#"{"is_glob": {}}"#, false),
            (r#" {"is_glob": true, "is_glob": false} "#, false),
        ] {
            assert_eq!(is_pattern(detail), Ok(expected), "{detail}");
        }
    }

    #[test]
    fn a_detail_that_is_not_a_json_object_is_an_error() {
        for detail in ["{", "[]", "null", "1", "nonsense"] {
            assert!(is_pattern(detail).is_err(), "{detail}");
        }
    }
}
