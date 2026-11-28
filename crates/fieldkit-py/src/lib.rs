//! Python bindings of the fieldkit core: the extension module `fieldkit._core`.
//!
//! The module is thin. It converts the arguments, calls `fieldkit-core` without the
//! interpreter lock, and turns the result into plain Python tuples. The typed interface
//! for callers is in the Python package: `fieldkit.crossrun.flow`,
//! `fieldkit.crossrun.trace` and `fieldkit.resources`.

use std::collections::HashMap;
use std::io;
use std::path::PathBuf;
use std::sync::Arc;

use fieldkit_core::flow::{self, FlowScan, Origin, ScanOptions, Transfer};
use fieldkit_core::trace::{
    self, CarryingVersion, Feed, Reach, RunEvents, Seeds, Step, TraceOptions,
};
use pyo3::exceptions::{
    PyFileNotFoundError, PyNotADirectoryError, PyOSError, PyPermissionError, PyValueError,
};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyList, PyString, PyTuple};
use pyo3::{IntoPyObjectExt, intern};

/// The Rust core of fieldkit. Use it through `fieldkit.crossrun.flow` and
/// `fieldkit.crossrun.trace`.
#[pymodule(name = "_core")]
mod core_module {
    use super::*;

    /// Match a path against a pattern, segment by segment, as
    /// `fieldkit.resources.path_matches` does.
    #[pyfunction]
    fn path_matches(pattern: &str, path: &str) -> bool {
        fieldkit_core::pattern::path_matches(pattern, path)
    }

    /// Follow the file footprints of the store at `store_root`.
    ///
    /// Returns the transfers, the number of writes to a pattern and the number of writes
    /// that only make a directory. A transfer is a tuple with the fields of
    /// `fieldkit.crossrun.flow.Transfer`, in their order.
    #[pyfunction]
    #[pyo3(signature = (store_root, read_origins, write_origins, run_id=None))]
    fn scan_transfers<'py>(
        py: Python<'py>,
        store_root: PathBuf,
        read_origins: Vec<String>,
        write_origins: Vec<String>,
        run_id: Option<String>,
    ) -> PyResult<(Bound<'py, PyList>, u64, u64)> {
        let read_origins = origins(&read_origins)?;
        let write_origins = origins(&write_origins)?;
        let scan = py
            .detach(|| {
                let options = ScanOptions {
                    read_origins: &read_origins,
                    write_origins: &write_origins,
                    run_id: run_id.as_deref(),
                };
                flow::scan_transfers(&store_root, &options)
            })
            .map_err(python_error)?;
        Ok((
            transfer_rows(py, &scan)?,
            scan.unfollowed_pattern_writes,
            scan.directory_writes,
        ))
    }

    /// Follow the seed events of one run forward through its file transfers.
    ///
    /// `seeds` are event ids. `seed_files` are files as the store names them in
    /// `resource`; every followed write of such a file is a seed event.
    ///
    /// Returns whether the moments are times, the ids of the seed events, the reached
    /// actors and the file versions that carry the seed. The tuples have the fields of
    /// `ReachedActor`, `Reach`, `Step` and `CarryingVersion` of `fieldkit.crossrun.trace`,
    /// in their order.
    #[pyfunction]
    fn trace_forward<'py>(
        py: Python<'py>,
        store_root: PathBuf,
        run_id: String,
        seeds: Vec<String>,
        seed_files: Vec<String>,
        read_origins: Vec<String>,
        write_origins: Vec<String>,
    ) -> PyResult<ForwardRows<'py>> {
        let read_origins = origins(&read_origins)?;
        let write_origins = origins(&write_origins)?;
        let found = py
            .detach(|| {
                let options = TraceOptions {
                    read_origins: &read_origins,
                    write_origins: &write_origins,
                };
                let events: Vec<&str> = seeds.iter().map(String::as_str).collect();
                let files: Vec<&str> = seed_files.iter().map(String::as_str).collect();
                let seeds = Seeds {
                    events: &events,
                    files: &files,
                };
                trace::trace_forward(&store_root, &options, &run_id, &seeds)
            })
            .map_err(python_error)?;

        let mut names = SharedNames::default();
        let seeds = PyList::empty(py);
        for seed in &found.seeds {
            seeds.append(names.get(py, seed))?;
        }
        let actors = PyList::empty(py);
        for actor in &found.actors {
            let certain = match &actor.certain {
                Some(reach) => reach_row(py, &mut names, reach)?.into_any(),
                None => py.None().into_bound(py),
            };
            let row = [
                names.get(py, &actor.actor),
                reach_row(py, &mut names, &actor.possible)?.into_any(),
                certain,
            ];
            actors.append(PyTuple::new(py, row)?)?;
        }
        let versions = version_rows(py, &mut names, &found.versions)?;
        Ok((found.timed, seeds, actors, versions))
    }

    /// Follow the file transfers backward from events of any number of runs. The store is
    /// read once.
    ///
    /// `events` holds a run id and event ids of that run for each run. Returns one list
    /// for each run, in that order, with one element for each event of the run: whether
    /// the moments are times, the source actors and the file versions on a chain into the
    /// event. The tuples have the fields of `SourceActor`, `Feed`, `Step` and
    /// `CarryingVersion` of `fieldkit.crossrun.trace`, in their order.
    #[pyfunction]
    fn trace_backward<'py>(
        py: Python<'py>,
        store_root: PathBuf,
        events: Vec<(String, Vec<String>)>,
        read_origins: Vec<String>,
        write_origins: Vec<String>,
    ) -> PyResult<Bound<'py, PyList>> {
        let read_origins = origins(&read_origins)?;
        let write_origins = origins(&write_origins)?;
        let found = py
            .detach(|| {
                let options = TraceOptions {
                    read_origins: &read_origins,
                    write_origins: &write_origins,
                };
                let event_ids: Vec<Vec<&str>> = events
                    .iter()
                    .map(|(_, event_ids)| event_ids.iter().map(String::as_str).collect())
                    .collect();
                let events: Vec<RunEvents<'_>> = events
                    .iter()
                    .zip(&event_ids)
                    .map(|((run_id, _), event_ids)| RunEvents { run_id, event_ids })
                    .collect();
                trace::trace_backward(&store_root, &options, &events)
            })
            .map_err(python_error)?;

        let mut names = SharedNames::default();
        let runs = PyList::empty(py);
        for traces_of_run in &found {
            let traces = PyList::empty(py);
            for found in traces_of_run {
                let actors = PyList::empty(py);
                for actor in &found.actors {
                    let certain = match &actor.certain {
                        Some(feed) => feed_row(py, &mut names, feed)?.into_any(),
                        None => py.None().into_bound(py),
                    };
                    let row = [
                        names.get(py, &actor.actor),
                        feed_row(py, &mut names, &actor.possible)?.into_any(),
                        certain,
                    ];
                    actors.append(PyTuple::new(py, row)?)?;
                }
                let row = [
                    flag(py, found.timed),
                    actors.into_any(),
                    version_rows(py, &mut names, &found.versions)?.into_any(),
                ];
                traces.append(PyTuple::new(py, row)?)?;
            }
            runs.append(traces)?;
        }
        Ok(runs)
    }

    /// The transfers one step back from events of any number of runs: what the actor of
    /// an event read before the event, or may have read before it. The store is read once.
    ///
    /// `events` holds a run id and event ids of that run for each run. Returns one list
    /// for each run, in that order, with one list for each event of the run. An element is
    /// a transfer, as `scan_transfers` gives it, and whether its read ended before the
    /// event began.
    #[pyfunction]
    fn sources_of<'py>(
        py: Python<'py>,
        store_root: PathBuf,
        events: Vec<(String, Vec<String>)>,
        read_origins: Vec<String>,
        write_origins: Vec<String>,
    ) -> PyResult<Bound<'py, PyList>> {
        let read_origins = origins(&read_origins)?;
        let write_origins = origins(&write_origins)?;
        let sources = py
            .detach(|| {
                let options = TraceOptions {
                    read_origins: &read_origins,
                    write_origins: &write_origins,
                };
                let event_ids: Vec<Vec<&str>> = events
                    .iter()
                    .map(|(_, event_ids)| event_ids.iter().map(String::as_str).collect())
                    .collect();
                let events: Vec<RunEvents<'_>> = events
                    .iter()
                    .zip(&event_ids)
                    .map(|((run_id, _), event_ids)| RunEvents { run_id, event_ids })
                    .collect();
                trace::sources_of(&store_root, &options, &events)
            })
            .map_err(python_error)?;

        let mut names = SharedNames::default();
        let runs = PyList::empty(py);
        for sources_of_run in &sources {
            let events = PyList::empty(py);
            for sources_of_event in sources_of_run {
                let rows = PyList::empty(py);
                for source in sources_of_event {
                    let row = [
                        transfer_row(py, &mut names, &source.transfer)?.into_any(),
                        flag(py, source.certain),
                    ];
                    rows.append(PyTuple::new(py, row)?)?;
                }
                events.append(rows)?;
            }
            runs.append(events)?;
        }
        Ok(runs)
    }
}

/// What `trace_forward` returns: whether the moments are times, the seed events, the
/// reached actors and the carrying versions.
type ForwardRows<'py> = (
    bool,
    Bound<'py, PyList>,
    Bound<'py, PyList>,
    Bound<'py, PyList>,
);

fn origins(names: &[String]) -> PyResult<Vec<Origin>> {
    names
        .iter()
        .map(|name| name.parse().map_err(python_error))
        .collect()
}

/// A failure of the file system becomes the matching `OSError`. Every other failure is
/// about a value: an argument, or the content of the store.
fn python_error(error: fieldkit_core::Error) -> PyErr {
    let message = error.to_string();
    match error.io_source().map(io::Error::kind) {
        Some(io::ErrorKind::NotFound) => PyFileNotFoundError::new_err(message),
        Some(io::ErrorKind::NotADirectory) => PyNotADirectoryError::new_err(message),
        Some(io::ErrorKind::PermissionDenied) => PyPermissionError::new_err(message),
        Some(_) => PyOSError::new_err(message),
        None => PyValueError::new_err(message),
    }
}

fn transfer_rows<'py>(py: Python<'py>, scan: &FlowScan) -> PyResult<Bound<'py, PyList>> {
    let mut names = SharedNames::default();
    let rows = PyList::empty(py);
    for transfer in &scan.transfers {
        rows.append(transfer_row(py, &mut names, transfer)?)?;
    }
    Ok(rows)
}

/// A transfer as a tuple with the fields of `fieldkit.crossrun.flow.Transfer`.
fn transfer_row<'py>(
    py: Python<'py>,
    names: &mut SharedNames<'py>,
    transfer: &Transfer,
) -> PyResult<Bound<'py, PyTuple>> {
    let row: [Bound<'py, PyAny>; 13] = [
        names.get(py, &transfer.run_id),
        names.get(py, &transfer.resource),
        names.get(py, &transfer.writer),
        names.get(py, &transfer.write_event),
        transfer.write_seq.into_bound_py_any(py)?,
        names.get(py, &transfer.reader),
        names.get(py, &transfer.read_event),
        transfer.read_seq.into_bound_py_any(py)?,
        match transfer.read_effect {
            flow::ReadEffect::Read => intern!(py, "read"),
            flow::ReadEffect::Execute => intern!(py, "execute"),
        }
        .clone()
        .into_any(),
        match transfer.read_origin {
            Origin::Observed => intern!(py, "observed"),
            Origin::Inferred => intern!(py, "inferred"),
            Origin::Declared => intern!(py, "declared"),
        }
        .clone()
        .into_any(),
        flag(py, transfer.through_pattern),
        flag(py, transfer.own_write_in_event),
        flag(py, transfer.concurrent),
    ];
    PyTuple::new(py, row)
}

/// A reach as a tuple with the fields of `fieldkit.crossrun.trace.Reach`. Each step is a
/// tuple with the fields of `Step`.
fn reach_row<'py>(
    py: Python<'py>,
    names: &mut SharedNames<'py>,
    reach: &Reach,
) -> PyResult<Bound<'py, PyTuple>> {
    let row = [
        reach.moment.into_bound_py_any(py)?,
        names.get(py, &reach.event),
        reach.seq.into_bound_py_any(py)?,
        names.get(py, &reach.seed),
        step_rows(py, names, &reach.steps)?.into_any(),
    ];
    PyTuple::new(py, row)
}

/// A feed as a tuple with the fields of `fieldkit.crossrun.trace.Feed`.
fn feed_row<'py>(
    py: Python<'py>,
    names: &mut SharedNames<'py>,
    feed: &Feed,
) -> PyResult<Bound<'py, PyTuple>> {
    let row = [
        feed.moment.into_bound_py_any(py)?,
        step_rows(py, names, &feed.steps)?.into_any(),
    ];
    PyTuple::new(py, row)
}

/// The steps of a witness chain as tuples with the fields of `Step`.
fn step_rows<'py>(
    py: Python<'py>,
    names: &mut SharedNames<'py>,
    steps: &[Step],
) -> PyResult<Bound<'py, PyList>> {
    let rows = PyList::empty(py);
    for step in steps {
        let row = [
            names.get(py, &step.writer),
            names.get(py, &step.write_event),
            names.get(py, &step.resource),
            names.get(py, &step.reader),
            names.get(py, &step.read_event),
        ];
        rows.append(PyTuple::new(py, row)?)?;
    }
    Ok(rows)
}

/// File versions as tuples with the fields of `CarryingVersion`.
fn version_rows<'py>(
    py: Python<'py>,
    names: &mut SharedNames<'py>,
    versions: &[CarryingVersion],
) -> PyResult<Bound<'py, PyList>> {
    let rows = PyList::empty(py);
    for version in versions {
        let row = [
            names.get(py, &version.resource),
            names.get(py, &version.write_event),
            version.write_seq.into_bound_py_any(py)?,
            names.get(py, &version.writer),
            flag(py, version.certain),
        ];
        rows.append(PyTuple::new(py, row)?)?;
    }
    Ok(rows)
}

fn flag(py: Python<'_>, value: bool) -> Bound<'_, PyAny> {
    PyBool::new(py, value).to_owned().into_any()
}

/// The Python strings of the names in a scan.
///
/// The transfers of a run share their names: one run id, a few actors, the files that are
/// read again and again. Each shared name becomes one Python string.
#[derive(Default)]
struct SharedNames<'py> {
    strings: HashMap<*const u8, Bound<'py, PyString>>,
}

impl<'py> SharedNames<'py> {
    fn get(&mut self, py: Python<'py>, name: &Arc<str>) -> Bound<'py, PyAny> {
        self.strings
            .entry(Arc::as_ptr(name).cast())
            .or_insert_with(|| PyString::new(py, name))
            .clone()
            .into_any()
    }
}
