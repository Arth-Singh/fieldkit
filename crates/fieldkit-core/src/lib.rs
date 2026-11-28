//! Core of fieldkit, a toolkit for embedded AI safety assessments.
//!
//! The Python package `fieldkit` owns the record model and writes the event store. This
//! crate holds the parts of the analysis that are too slow in Python:
//!
//! - [`pattern`]: the path pattern matcher, a port of `fieldkit.resources.path_matches`;
//! - [`flow`]: the transfer scan, which reads the `events` and `footprints` tables of a
//!   store and reports which actor read a file that another actor wrote;
//! - [`trace`]: the join of the transfers of one run over time, from a seed event to the
//!   actors and files it may have reached.
//!
//! The crate has no Python dependency. `fieldkit-py` exposes it as `fieldkit._core`.

pub mod error;
pub mod flow;
pub mod pattern;
mod store;
pub mod trace;

pub use error::Error;
