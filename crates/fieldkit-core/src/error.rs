//! The error type of the crate.

use std::fmt;
use std::io;
use std::path::PathBuf;

/// Why a call failed. Every message names the file, the table and the column it is about,
/// where there is one.
#[derive(Debug)]
pub enum Error {
    /// An argument of the call is not valid.
    Argument(String),
    /// The file system refused to open or to list a path.
    Io { path: PathBuf, source: io::Error },
    /// A file of a table is not a Parquet file that can be decoded.
    Decode {
        table: &'static str,
        file: PathBuf,
        problem: String,
    },
    /// A column of a table is missing, has a type that cannot be read as the type the store
    /// defines, or holds a value the store does not allow.
    Column {
        table: &'static str,
        file: PathBuf,
        column: &'static str,
        problem: String,
    },
    /// The rows of one run do not fit together.
    Run { run_id: String, problem: String },
}

impl Error {
    /// The underlying file system error, when the failure is one.
    pub fn io_source(&self) -> Option<&io::Error> {
        match self {
            Error::Io { source, .. } => Some(source),
            _ => None,
        }
    }
}

impl fmt::Display for Error {
    fn fmt(&self, formatter: &mut fmt::Formatter<'_>) -> fmt::Result {
        match self {
            Error::Argument(problem) => write!(formatter, "{problem}"),
            Error::Io { path, source } => write!(formatter, "{}: {source}", path.display()),
            Error::Decode {
                table,
                file,
                problem,
            } => write!(
                formatter,
                "table '{table}', file {}: {problem}",
                file.display()
            ),
            Error::Column {
                table,
                file,
                column,
                problem,
            } => write!(
                formatter,
                "table '{table}', file {}, column '{column}': {problem}",
                file.display()
            ),
            Error::Run { run_id, problem } => write!(formatter, "run '{run_id}': {problem}"),
        }
    }
}

impl std::error::Error for Error {
    fn source(&self) -> Option<&(dyn std::error::Error + 'static)> {
        self.io_source()
            .map(|source| source as &(dyn std::error::Error + 'static))
    }
}
