//! Python bindings of the fieldkit core: the extension module `fieldkit._core`.
//!
//! The module is thin. It converts the arguments, calls `fieldkit-core` without the
//! interpreter lock, and turns the result into plain Python tuples. The typed interface
//! for callers is in the Python package: `fieldkit.crossrun.flow` and `fieldkit.resources`.

use std::collections::HashMap;
use std::io;
use std::path::PathBuf;
use std::sync::Arc;

use fieldkit_core::flow::{self, FlowScan, Origin, ScanOptions};
use pyo3::exceptions::{
    PyFileNotFoundError, PyNotADirectoryError, PyOSError, PyPermissionError, PyValueError,
};
use pyo3::prelude::*;
use pyo3::types::{PyBool, PyList, PyString, PyTuple};
use pyo3::{IntoPyObjectExt, intern};

/// The Rust core of fieldkit. Use it through `fieldkit.crossrun.flow`.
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
    /// Returns the transfers and the number of writes to a pattern. A transfer is a tuple
    /// with the fields of `fieldkit.crossrun.flow.Transfer`, in their order.
    #[pyfunction]
    #[pyo3(signature = (store_root, read_origins, write_origins, run_id=None))]
    fn scan_transfers<'py>(
        py: Python<'py>,
        store_root: PathBuf,
        read_origins: Vec<String>,
        write_origins: Vec<String>,
        run_id: Option<String>,
    ) -> PyResult<(Bound<'py, PyList>, u64)> {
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
        Ok((transfer_rows(py, &scan)?, scan.unfollowed_pattern_writes))
    }
}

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
