//! Transfers: which actor read a file that another actor wrote?
//!
//! A file carries information from its last writer to a later reader. The scan follows the
//! file footprints of each run and reports every such read as a transfer, with the write
//! that produced the version read.
//!
//! The model:
//!
//! - A file holds what its last applied write put there. A delete ends that version, so a
//!   later read of the file is no transfer.
//! - A write whose detail has `makes_directory` set only makes a directory, as `mkdir` and
//!   `os.makedirs` do. It makes no version of a file, so it is no source and the scan does
//!   not follow it. `directory_writes` counts these footprints. The flag counts on a write
//!   only.
//! - A read of a pattern reads every file that exists and matches the pattern.
//! - Running a file counts as reading it: a program one actor wrote and another runs
//!   carries instructions.
//! - A read by the writer itself is no transfer.
//!
//! Events of different actors overlap in time, so the order of the log does not always say
//! which version a read saw. Each event has a time span, from `ts - ts_error_s` to
//! `ts + ts_error_s`, both ends included. One event is before another only when it ended
//! before the other began. Two events whose spans overlap, or meet at one instant, have no
//! settled order: each may be the earlier one.
//!
//! A read sees the last change that ended before the span of the read began: that is the
//! settled source. A write is a possible source too, and is reported with `concurrent` set,
//! when the order does not rule it out: it is not after the read (it began when the read
//! ended, or earlier) and it is not before the settled source. So a write and a read at one
//! instant, each with a span of no length, give a possible transfer. A run in which an
//! event has no time uses the sequence numbers as its clock, and then the order of any two
//! events is settled.
//!
//! Limits of the model:
//!
//! - The order of effects inside one event is not recorded. When one event both reads a
//!   file and writes it, the read may have seen the earlier version or the actor's own.
//!   Such a transfer is reported with `own_write_in_event` set. When one event both writes
//!   and deletes a file, the file is taken to exist afterwards. A write that only makes a
//!   directory does not count here: after it and a delete, the version of the file is gone.
//! - A write to a pattern does not say which files it changed. It is not followed, and
//!   `unfollowed_pattern_writes` counts these footprints. A write to a pattern that only
//!   makes directories is counted in `directory_writes` instead.
//! - A read of a directory shows names, not content. It is no transfer here.
//! - Channels that keep every message are not covered: there, a reader sees all earlier
//!   writers, not the last one.
//!
//! The scan reads the tables `events` and `footprints` of a store. It reads the row groups
//! of their files in parallel and follows a run as soon as all its rows are read, so it
//! holds the rows of the runs in progress and not the store. `tests/reference_flow.py` in
//! the Python package is a second implementation of the same rules; the test suite
//! compares the two.

pub(crate) mod read;
pub(crate) mod run;

use std::collections::{HashMap, HashSet};
use std::path::Path;
use std::str::FromStr;
use std::sync::Arc;

use crate::error::Error;

/// How a footprint is known.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum Origin {
    /// The environment recorded it.
    Observed,
    /// Static analysis of a command found it.
    Inferred,
    /// A profile states it.
    Declared,
}

impl Origin {
    pub const ALL: [Origin; 3] = [Origin::Observed, Origin::Inferred, Origin::Declared];

    /// The name of the origin in the store.
    pub fn name(self) -> &'static str {
        match self {
            Origin::Observed => "observed",
            Origin::Inferred => "inferred",
            Origin::Declared => "declared",
        }
    }

    fn from_name(name: &str) -> Option<Origin> {
        Origin::ALL.into_iter().find(|origin| origin.name() == name)
    }
}

impl FromStr for Origin {
    type Err = Error;

    fn from_str(name: &str) -> Result<Self, Self::Err> {
        Origin::from_name(name).ok_or_else(|| {
            Error::Argument(format!(
                "unknown origin '{name}': expected 'observed', 'inferred' or 'declared'"
            ))
        })
    }
}

/// The effect of the footprint through which a transfer was read.
#[derive(Debug, Clone, Copy, PartialEq, Eq, Hash)]
pub enum ReadEffect {
    Read,
    Execute,
}

impl ReadEffect {
    /// The name of the effect in the store.
    pub fn name(self) -> &'static str {
        match self {
            ReadEffect::Read => "read",
            ReadEffect::Execute => "execute",
        }
    }
}

/// One read of a file whose version another actor wrote, or may have written.
///
/// The transfers of a run share their names, so the strings are reference counted.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Transfer {
    pub run_id: Arc<str>,
    pub resource: Arc<str>,
    pub writer: Arc<str>,
    pub write_event: Arc<str>,
    pub write_seq: i64,
    pub reader: Arc<str>,
    pub read_event: Arc<str>,
    pub read_seq: i64,
    pub read_effect: ReadEffect,
    pub read_origin: Origin,
    pub through_pattern: bool,
    pub own_write_in_event: bool,
    pub concurrent: bool,
}

/// The result of a scan. The transfers are ordered by run id, then by
/// `(read_seq, resource, write_seq)`.
#[derive(Debug, Clone, PartialEq, Eq, Default)]
pub struct FlowScan {
    pub transfers: Vec<Transfer>,
    pub unfollowed_pattern_writes: u64,
    pub directory_writes: u64,
}

/// Which footprints a scan follows.
///
/// `read_origins` and `write_origins` choose which footprints count as reads and as
/// writes. A check that measures inferred reads against observed writes uses both.
/// `run_id` limits the scan to one run.
#[derive(Debug, Clone, Copy)]
pub struct ScanOptions<'a> {
    pub read_origins: &'a [Origin],
    pub write_origins: &'a [Origin],
    pub run_id: Option<&'a str>,
}

impl Default for ScanOptions<'_> {
    fn default() -> Self {
        Self {
            read_origins: &Origin::ALL,
            write_origins: &Origin::ALL,
            run_id: None,
        }
    }
}

/// Fail when a call names no origin for the reads or for the writes: it would follow
/// nothing.
pub(crate) fn check_origins(
    read_origins: &[Origin],
    write_origins: &[Origin],
) -> Result<(), Error> {
    if read_origins.is_empty() || write_origins.is_empty() {
        return Err(Error::Argument(
            "read_origins and write_origins must each name at least one origin".to_string(),
        ));
    }
    Ok(())
}

/// Follow the file footprints of every run of a store, or of one run, and return the
/// transfers.
///
/// The work is spread over the threads of the current Rayon pool.
pub fn scan_transfers(store_root: &Path, options: &ScanOptions<'_>) -> Result<FlowScan, Error> {
    check_origins(options.read_origins, options.write_origins)?;
    let one_run: Option<read::NamedRuns<'_>> = options
        .run_id
        .map(|run_id| HashMap::from([(run_id, HashSet::new())]));
    let request = read::Request::new(
        options.read_origins,
        options.write_origins,
        one_run.as_ref(),
    );
    let mut runs = read::follow_runs(store_root, &request, |run_id, rows| rows.transfers(run_id))?;
    runs.sort_by(|a, b| a.0.cmp(&b.0));
    let mut scan = FlowScan::default();
    for (_, found) in runs {
        scan.transfers.extend(found.transfers);
        scan.unfollowed_pattern_writes += found.unfollowed_pattern_writes;
        scan.directory_writes += found.directory_writes;
    }
    Ok(scan)
}
