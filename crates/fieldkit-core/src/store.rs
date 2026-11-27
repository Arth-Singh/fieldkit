//! Access to the tables of an event store.
//!
//! A store is a directory with one sub-directory per table. A table is the union of the
//! Parquet files in its directory. The Python package writes one file per run and table.
//! Other writers put several runs into one file, or spread one run over several files.
//!
//! Writers do not agree on the Arrow type of a column: one writes `Utf8`, another
//! `LargeUtf8` or a dictionary. [`Batch`] casts each column to the type the store defines
//! and reports a column that it cannot cast.

use std::fs::{self, File};
use std::io::{self, Read};
use std::path::{Path, PathBuf};
use std::sync::Arc;

use arrow_array::cast::AsArray;
use arrow_array::types::{Float64Type, Int64Type, TimestampMicrosecondType};
use arrow_array::{
    Array, ArrayRef, Float64Array, Int64Array, RecordBatch, StringArray, TimestampMicrosecondArray,
};
use arrow_cast::cast::{CastOptions, cast_with_options};
use arrow_schema::{DataType, TimeUnit};
use bytes::Bytes;
use parquet::arrow::ProjectionMask;
use parquet::arrow::arrow_reader::{
    ArrowReaderMetadata, ArrowReaderOptions, ParquetRecordBatchReader,
    ParquetRecordBatchReaderBuilder,
};
use parquet::errors::ParquetError;
use parquet::file::reader::ChunkReader;

use crate::error::Error;

const PARQUET_SUFFIX: &str = ".parquet";
/// A file up to this size is read in one piece. The Parquet reader makes several system
/// calls for every page of a file on disk, which is slow for a store of many small files.
/// A larger file is read page by page, so that a reader never holds more than this of a
/// file.
const WHOLE_FILE_BYTES: u64 = 8 * 1024 * 1024;
/// Rows decoded at a time. The memory of a reader grows with this number, not with the
/// size of the file.
const BATCH_ROWS: usize = 16_384;

/// One Parquet file of a table.
#[derive(Debug)]
pub(crate) struct TableFile {
    pub table: &'static str,
    pub path: PathBuf,
}

/// Fail when the store root is not a directory that can be read.
pub(crate) fn check_root(root: &Path) -> Result<(), Error> {
    let metadata = fs::metadata(root).map_err(|source| io_error(root, source))?;
    if metadata.is_dir() {
        Ok(())
    } else {
        Err(io_error(
            root,
            io::Error::new(
                io::ErrorKind::NotADirectory,
                "the store root is not a directory",
            ),
        ))
    }
}

/// The Parquet files of one table, in the order of their names.
///
/// A store without the directory of a table has no rows in that table.
pub(crate) fn table_files(root: &Path, table: &'static str) -> Result<Vec<TableFile>, Error> {
    let directory = root.join(table);
    let entries = match fs::read_dir(&directory) {
        Ok(entries) => entries,
        Err(source) if source.kind() == io::ErrorKind::NotFound => return Ok(Vec::new()),
        Err(source) => return Err(io_error(&directory, source)),
    };
    let mut paths = Vec::new();
    for entry in entries {
        let path = entry.map_err(|source| io_error(&directory, source))?.path();
        let is_parquet = path
            .file_name()
            .and_then(|name| name.to_str())
            .is_some_and(|name| name.ends_with(PARQUET_SUFFIX));
        if is_parquet
            && fs::metadata(&path)
                .map_err(|source| io_error(&path, source))?
                .is_file()
        {
            paths.push(path);
        }
    }
    paths.sort();
    Ok(paths
        .into_iter()
        .map(|path| TableFile { table, path })
        .collect())
}

fn io_error(path: &Path, source: io::Error) -> Error {
    Error::Io {
        path: path.to_path_buf(),
        source,
    }
}

impl TableFile {
    /// Open the file, read its footer and check that the file has the columns.
    pub fn open(&self, columns: &[&'static str]) -> Result<OpenFile<'_>, Error> {
        let mut file = self.open_on_disk()?;
        let length = file
            .metadata()
            .map_err(|source| io_error(&self.path, source))?
            .len();
        let options = ArrowReaderOptions::new();
        let (bytes, metadata) = if length <= WHOLE_FILE_BYTES {
            let mut bytes = Vec::new();
            file.read_to_end(&mut bytes)
                .map_err(|source| io_error(&self.path, source))?;
            let bytes = Bytes::from(bytes);
            let metadata = ArrowReaderMetadata::load(&bytes, options);
            (Some(bytes), metadata)
        } else {
            (None, ArrowReaderMetadata::load(&file, options))
        };
        let metadata = metadata.map_err(|problem| self.decode_error(problem))?;
        for column in columns {
            if metadata.schema().field_with_name(column).is_err() {
                return Err(self.column_error(column, "the file does not have this column"));
            }
        }
        Ok(OpenFile {
            file: self,
            bytes,
            metadata,
        })
    }

    fn open_on_disk(&self) -> Result<File, Error> {
        File::open(&self.path).map_err(|source| io_error(&self.path, source))
    }

    fn decode_error(&self, problem: impl ToString) -> Error {
        Error::Decode {
            table: self.table,
            file: self.path.clone(),
            problem: problem.to_string(),
        }
    }

    pub fn column_error(&self, column: &'static str, problem: impl Into<String>) -> Error {
        Error::Column {
            table: self.table,
            file: self.path.clone(),
            column,
            problem: problem.into(),
        }
    }
}

/// A table file with its footer: the schema and the statistics of the row groups.
pub(crate) struct OpenFile<'a> {
    file: &'a TableFile,
    /// The bytes of a file of at most [`WHOLE_FILE_BYTES`]. A larger file stays on disk.
    bytes: Option<Bytes>,
    metadata: ArrowReaderMetadata,
}

impl<'a> OpenFile<'a> {
    pub fn row_groups(&self) -> usize {
        self.metadata.metadata().num_row_groups()
    }

    /// The value that every row of a row group has in a text column, when the statistics
    /// of the file show that there is only one.
    ///
    /// The statistics hold a lower and an upper bound of the values. When the two bounds
    /// are equal, every value is equal to them.
    pub fn only_value(&self, row_group: usize, column: &str) -> Option<&str> {
        let row_group = self.metadata.metadata().row_group(row_group);
        let chunk = row_group
            .columns()
            .iter()
            .find(|chunk| chunk.column_path().parts() == [column])?;
        let statistics = chunk.statistics()?;
        let low = statistics.min_bytes_opt()?;
        if statistics.max_bytes_opt()? != low || statistics.null_count_opt() != Some(0) {
            return None;
        }
        std::str::from_utf8(low).ok()
    }

    /// Decode some columns of one row group, batch by batch.
    pub fn row_group(
        &self,
        row_group: usize,
        columns: &[&'static str],
    ) -> Result<RowGroup<'a>, Error> {
        let metadata = self.metadata.clone();
        let reader = match &self.bytes {
            Some(bytes) => batch_reader(bytes.clone(), metadata, row_group, columns),
            // The Parquet reader moves the position of the file it is given, so every
            // reader of a file on disk opens the file again.
            None => batch_reader(self.file.open_on_disk()?, metadata, row_group, columns),
        }
        .map_err(|problem| self.file.decode_error(problem))?;
        Ok(RowGroup {
            file: self.file,
            row_group,
            next_row: 0,
            reader,
        })
    }
}

fn batch_reader<T: ChunkReader + 'static>(
    input: T,
    metadata: ArrowReaderMetadata,
    row_group: usize,
    columns: &[&'static str],
) -> Result<ParquetRecordBatchReader, ParquetError> {
    let builder = ParquetRecordBatchReaderBuilder::new_with_metadata(input, metadata);
    let projection = ProjectionMask::columns(builder.parquet_schema(), columns.iter().copied());
    builder
        .with_projection(projection)
        .with_row_groups(vec![row_group])
        .with_batch_size(BATCH_ROWS)
        .build()
}

/// A reader of one row group.
pub(crate) struct RowGroup<'a> {
    file: &'a TableFile,
    row_group: usize,
    next_row: usize,
    reader: ParquetRecordBatchReader,
}

impl<'a> Iterator for RowGroup<'a> {
    type Item = Result<Batch<'a>, Error>;

    fn next(&mut self) -> Option<Self::Item> {
        let rows = match self.reader.next()? {
            Ok(rows) => rows,
            Err(problem) => return Some(Err(self.file.decode_error(problem))),
        };
        let first_row = self.next_row;
        self.next_row += rows.num_rows();
        Some(Ok(Batch {
            file: self.file,
            row_group: self.row_group,
            first_row,
            rows,
        }))
    }
}

/// Some rows of a table file, with typed access to their columns.
pub(crate) struct Batch<'a> {
    file: &'a TableFile,
    row_group: usize,
    first_row: usize,
    rows: RecordBatch,
}

impl Batch<'_> {
    pub fn len(&self) -> usize {
        self.rows.num_rows()
    }

    /// A text column without nulls.
    pub fn text(&self, column: &'static str) -> Result<StringArray, Error> {
        let values = self.optional_text(column)?;
        self.require_values(column, &values)?;
        Ok(values)
    }

    pub fn optional_text(&self, column: &'static str) -> Result<StringArray, Error> {
        let values = self.cast(column, is_text, "text", &DataType::Utf8)?;
        match values.as_string_opt::<i32>() {
            Some(values) => Ok(values.clone()),
            None => Err(self.type_error(column, values.data_type(), "text")),
        }
    }

    /// An integer column without nulls.
    pub fn integers(&self, column: &'static str) -> Result<Int64Array, Error> {
        let values = self.cast(column, DataType::is_integer, "an integer", &DataType::Int64)?;
        match values.as_primitive_opt::<Int64Type>() {
            Some(values) => {
                self.require_values(column, values)?;
                Ok(values.clone())
            }
            None => Err(self.type_error(column, values.data_type(), "an integer")),
        }
    }

    /// A column of floating point numbers without nulls.
    pub fn floats(&self, column: &'static str) -> Result<Float64Array, Error> {
        let values = self.cast(column, DataType::is_numeric, "a number", &DataType::Float64)?;
        match values.as_primitive_opt::<Float64Type>() {
            Some(values) => {
                self.require_values(column, values)?;
                Ok(values.clone())
            }
            None => Err(self.type_error(column, values.data_type(), "a number")),
        }
    }

    /// A column of points in time, as microseconds since the epoch. Nulls are allowed.
    pub fn optional_microseconds(
        &self,
        column: &'static str,
    ) -> Result<TimestampMicrosecondArray, Error> {
        let source = self.column(column)?;
        let DataType::Timestamp(_, zone) = source.data_type() else {
            return Err(self.type_error(column, source.data_type(), "a timestamp"));
        };
        let target = DataType::Timestamp(TimeUnit::Microsecond, zone.clone());
        let values = self.cast(column, |_| true, "a timestamp", &target)?;
        match values.as_primitive_opt::<TimestampMicrosecondType>() {
            Some(values) => Ok(values.clone()),
            None => Err(self.type_error(column, values.data_type(), "a timestamp")),
        }
    }

    /// An error about the value of one row. `row` counts inside this batch.
    pub fn value_error(&self, column: &'static str, row: usize, problem: impl AsRef<str>) -> Error {
        self.file.column_error(
            column,
            format!(
                "row {} of row group {}: {}",
                self.first_row + row,
                self.row_group,
                problem.as_ref()
            ),
        )
    }

    fn column(&self, column: &'static str) -> Result<&ArrayRef, Error> {
        self.rows.column_by_name(column).ok_or_else(|| {
            self.file
                .column_error(column, "the file does not have this column")
        })
    }

    fn cast(
        &self,
        column: &'static str,
        accepts: impl Fn(&DataType) -> bool,
        expected: &str,
        target: &DataType,
    ) -> Result<ArrayRef, Error> {
        let source = self.column(column)?;
        if source.data_type() == target {
            return Ok(Arc::clone(source));
        }
        if !accepts(source.data_type()) {
            return Err(self.type_error(column, source.data_type(), expected));
        }
        // An unsafe cast fails on a value that does not fit. A safe cast would turn the
        // value into a null.
        let options = CastOptions {
            safe: false,
            ..CastOptions::default()
        };
        cast_with_options(source, target, &options).map_err(|problem| {
            self.file.column_error(
                column,
                format!(
                    "cannot read type {} as {expected}: {problem}",
                    source.data_type()
                ),
            )
        })
    }

    fn require_values(&self, column: &'static str, values: &dyn Array) -> Result<(), Error> {
        match values
            .nulls()
            .and_then(|nulls| nulls.iter().position(|valid| !valid))
        {
            Some(row) => Err(self.value_error(column, row, "the value is null")),
            None => Ok(()),
        }
    }

    fn type_error(&self, column: &'static str, found: &DataType, expected: &str) -> Error {
        self.file.column_error(
            column,
            format!("the column has type {found}, expected {expected}"),
        )
    }
}

fn is_text(data_type: &DataType) -> bool {
    match data_type {
        DataType::Utf8 | DataType::LargeUtf8 | DataType::Utf8View => true,
        DataType::Dictionary(_, values) => is_text(values),
        _ => false,
    }
}
