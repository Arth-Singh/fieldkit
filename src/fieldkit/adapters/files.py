"""Readers for the files of a run, with errors that say which file and what is wrong.

The adapters read logs that can be cut off, half written, of a newer version of their
format, or written by an agent under test. `Adapter.load` returns a valid bundle or raises a
`ValueError` that names the file, and the line, row or field where it can, and says what is
wrong (see `fieldkit.adapters.Adapter`). These readers keep that rule for the kinds of file
that the adapters share, and `check` keeps it for the shape of a JSON value.

Rules:

- A file that is absent raises `FileNotFoundError` with its path, as `open` does. Any other
  failure to read a file raises `ValueError`.
- Text is UTF-8, and a line ends at `\\n`. The error at bytes that are not UTF-8 names their
  line.
- JSON is what `json.loads` reads. The error at text that is not JSON names its line and
  column; a JSON line names its column. `parse_json` reads a JSON document held in memory,
  such as a member of an archive, by the same rules.
- A zip archive is read with `zip_members`, one member at a time. A name that the archive
  holds twice is its last member. A member compressed with zstd (zip method 93, as Inspect
  0.3.292 writes them), which `zipfile` cannot read before Python 3.14, is read with the
  zstd codec of pyarrow, and its CRC is checked. The error for an archive that cannot be
  read names the file, and for a member that cannot be read, or whose content does not
  match its CRC, the file and the member.
- A gzip file can hold several members one after the other, as the SwarmForm logs do. The
  error for a damaged or cut-off stream names the line at which the stream stops.
  `gzip_data` reads at most a given number of bytes, so a chunk that unpacks to more than
  its receipt says stops there.
- A Parquet file must have each column that the adapter reads, once, with a type of the
  kind that the adapter declares (see `ColumnKind`). A column that holds only nulls has the
  type null and passes. The error for a file that pyarrow cannot read, or whose text column
  holds bytes that are not UTF-8, names the file.
- `unix_time` and `seconds_after` turn seconds into a time. Seconds that give no date, out of
  the range of `datetime` or not finite, are an error at the place that the caller names.

Shapes. `check` validates a JSON value against a declared shape: a `Shape` model of the
fields that an adapter reads, or a type made of such models. A shape ignores the fields that
it does not declare, so a newer version of a format that adds fields still reads. It is
strict: a value of another JSON type is an error and is not converted, as a converted value
can mean something else (the text "false" would be true). A field that the adapter needs is
required, and one that it can do without has a default. The error names the field by its
path from the top of the value, such as `files["000001.log"].chunks[0].blob`, says what it
must be and what it is, and counts the other problems of the value.

- `Number` is an integer or a finite number, kept as it is: an integer stays an integer.
- `Integer` is an integer in the range of a signed 64-bit integer, the integers that the
  store keeps.
- `Moment` is a time as ISO 8601 text with a time zone, in the years 1 to 9999 in UTC, as the
  store keeps times in UTC. Null and the empty text are no time.
"""

from __future__ import annotations

import gzip
import json
import lzma
import math
import struct
import zipfile
import zlib
from collections.abc import Callable, Iterator, Mapping
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Annotated, Any, BinaryIO, Literal, TypeVar

import pyarrow as pa
import pyarrow.parquet as pq
from pydantic import BaseModel, ConfigDict, Field, PlainValidator, TypeAdapter, ValidationError
from pydantic_core import ErrorDetails

T = TypeVar("T")

# The errors with which gzip reports a stream that is not gzip, damaged or cut off.
_GZIP_ERRORS = (OSError, EOFError, zlib.error)
# The errors with which zipfile reports an archive or a member that is not zip, damaged or
# cut off, or that it cannot read: a name that is not UTF-8 (ValueError), an encrypted
# member (RuntimeError) or a compression method that it does not know.
_ZIP_ERRORS = (
    zipfile.BadZipFile,
    OSError,
    EOFError,
    ValueError,
    RuntimeError,
    NotImplementedError,
    struct.error,
    zlib.error,
    lzma.LZMAError,
)
ZIP_ZSTANDARD = 93
_LOCAL_HEADER = struct.Struct("<I22xHH")
_LOCAL_HEADER_SIGNATURE = 0x04034B50


class Shape(BaseModel):
    """The fields of a JSON object that an adapter reads. See the module docstring."""

    model_config = ConfigDict(extra="ignore", strict=True, frozen=True)


def json_type(value: object) -> str:
    """Name the JSON type of a value that `json.loads` returned."""
    if value is None:
        return "null"
    if isinstance(value, bool):
        return "a boolean"
    if isinstance(value, int | float):
        return "a number"
    if isinstance(value, str):
        return "a string"
    if isinstance(value, list):
        return "an array"
    if isinstance(value, dict):
        return "an object"
    return type(value).__name__


def _number(value: object) -> int | float:
    if isinstance(value, bool) or not isinstance(value, int | float):
        raise ValueError(f"must be a number, not {json_type(value)}")
    if isinstance(value, float) and not math.isfinite(value):
        raise ValueError(f"must be a finite number, not {value}")
    return value


def _moment(value: object) -> datetime | None:
    if value is None or value == "":
        return None
    if not isinstance(value, str):
        raise ValueError(f"must be a time as ISO 8601 text, not {json_type(value)}")
    try:
        moment = datetime.fromisoformat(value)
    except ValueError:
        raise ValueError(f"must be a time as ISO 8601 text, not {value!r}") from None
    if moment.tzinfo is None:
        raise ValueError(f"must be a time with a time zone, not {value!r}")
    try:
        moment.astimezone(UTC)
    except OverflowError:
        raise ValueError(f"must be a time in the years 1 to 9999 in UTC, not {value!r}") from None
    return moment


Number = Annotated[int | float, PlainValidator(_number)]
Integer = Annotated[int, Field(ge=-(2**63), lt=2**63)]
Moment = Annotated[datetime | None, PlainValidator(_moment)]

# What `check` says a field must be, by the type of the pydantic error.
_EXPECTED = {
    "string_type": "a string",
    "int_type": "an integer",
    "float_type": "a number",
    "bool_type": "a boolean",
    "dict_type": "an object",
    "model_type": "an object",
    "model_attributes_type": "an object",
    "list_type": "an array",
    "none_required": "null",
}


def check(shape: TypeAdapter[T], value: object, where: str) -> T:
    """Return `value` validated against `shape`. `where` names the file and the line or row."""
    try:
        return shape.validate_python(value, strict=True)
    except ValidationError as error:
        raise ValueError(f"{where}: {describe(error)}") from None


def describe(error: ValidationError) -> str:
    """Say where the first problem of a validation error is and what it is."""
    problems = error.errors(include_url=False)
    first = problems[0]
    text = f"{field_path(first['loc'])} {_problem(first)}"
    if len(problems) > 1:
        text += f" ({len(problems) - 1} more problems in the value)"
    return text


def field_path(loc: tuple[int | str, ...]) -> str:
    """Name a place in a JSON value, such as `files["000001.log"].chunks[0].blob`."""
    text = ""
    for part in loc:
        if isinstance(part, int):
            text += f"[{part}]"
        elif part.isidentifier():
            text += f".{part}" if text else part
        else:
            text += f"[{json.dumps(part)}]"
    return f"field {text}" if text else "the value"


def _problem(problem: ErrorDetails) -> str:
    kind = problem["type"]
    if kind == "missing":
        return "is missing"
    if kind == "value_error":
        return str(problem.get("ctx", {}).get("error", problem["msg"]))
    expected = _EXPECTED.get(kind)
    if expected is not None:
        return f"must be {expected}, not {json_type(problem['input'])}"
    message = problem["msg"]
    for opening in ("Input should", "String should", "Value should", "List should"):
        if message.startswith(opening):
            message = "must" + message.removeprefix(opening)
            break
    return f"{message}, not {_shown(problem['input'])}"


def _shown(value: object) -> str:
    if isinstance(value, dict | list):
        return json_type(value)
    text = json.dumps(value)
    return text if len(text) <= 60 else text[:57] + "..."


def read_bytes(path: Path) -> bytes:
    """Return the bytes of a file."""
    try:
        return path.read_bytes()
    except FileNotFoundError:
        raise
    except OSError as error:
        raise ValueError(f"{path}: the file cannot be read: {error}") from error


def read_text(path: Path) -> str:
    """Return the UTF-8 text of a file."""
    data = read_bytes(path)
    try:
        return data.decode("utf-8")
    except UnicodeDecodeError as error:
        line = data.count(b"\n", 0, error.start) + 1
        raise ValueError(
            f"{path}: the file cannot be read at line {line}: the text is not UTF-8 "
            f"({error.reason})"
        ) from None


def read_json(path: Path) -> Any:
    """Return the JSON value of a file."""
    return _loads(read_text(path), str(path))


def parse_json(data: bytes, where: str) -> Any:
    """Return the JSON value of a document held in memory. `where` names the file and the
    document, such as the member of an archive."""
    try:
        text = data.decode("utf-8")
    except UnicodeDecodeError as error:
        line = data.count(b"\n", 0, error.start) + 1
        raise ValueError(
            f"{where}: the text is not UTF-8 at line {line} ({error.reason})"
        ) from None
    return _loads(text, where)


def _loads(text: str, where: str) -> Any:
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(
            f"{where}: not JSON at line {error.lineno}, column {error.colno}: {error.msg}"
        ) from None
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{where}: not JSON that can be read: {error}") from None


def parse_json_line(line: bytes, where: str) -> Any:
    """Return the JSON value of one line of a file. `where` names the file and the line."""
    try:
        text = line.decode("utf-8")
    except UnicodeDecodeError as error:
        raise ValueError(f"{where}: the text is not UTF-8 ({error.reason})") from None
    try:
        return json.loads(text)
    except json.JSONDecodeError as error:
        raise ValueError(f"{where}: not JSON at column {error.colno}: {error.msg}") from None
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{where}: not JSON that can be read: {error}") from None


class ZipMembers:
    """The members of an open zip archive, by name. See `zip_members`."""

    def __init__(self, path: Path, stream: BinaryIO, archive: zipfile.ZipFile) -> None:
        self.path = path
        self._stream = stream
        self._archive = archive
        # A name that the archive holds twice resolves to its last member.
        self._members = {info.filename: info for info in archive.infolist()}

    @property
    def names(self) -> list[str]:
        """The names of the members, in the order of their first entry in the archive."""
        return list(self._members)

    def read(self, name: str) -> bytes:
        """Return the content of the member `name`."""
        info = self._members[name]
        where = f"{self.path} member {name}"
        if info.compress_type == ZIP_ZSTANDARD:
            return self._zstd_content(info, where)
        try:
            return self._archive.read(info)
        except _ZIP_ERRORS as error:
            raise ValueError(f"{where}: the member cannot be read: {error}") from error

    def _zstd_content(self, info: zipfile.ZipInfo, where: str) -> bytes:
        if not pa.Codec.is_available("zstd"):
            raise RuntimeError(
                f"{where} is zstd-compressed, and this pyarrow has no zstd codec. Install a"
                " pyarrow build with zstd."
            )
        try:
            self._stream.seek(info.header_offset)
            header = self._stream.read(_LOCAL_HEADER.size)
        except (OSError, ValueError) as error:
            raise ValueError(f"{where}: the member cannot be read: {error}") from error
        if len(header) < _LOCAL_HEADER.size:
            raise ValueError(f"{where}: no local file header at its offset")
        signature, name_length, extra_length = _LOCAL_HEADER.unpack(header)
        if signature != _LOCAL_HEADER_SIGNATURE:
            raise ValueError(f"{where}: no local file header at its offset")
        try:
            self._stream.seek(info.header_offset + _LOCAL_HEADER.size + name_length + extra_length)
            compressed = self._stream.read(info.compress_size)
            content = pa.Codec("zstd").decompress(compressed, decompressed_size=info.file_size)
        except (OSError, ValueError, pa.ArrowException) as error:
            raise ValueError(f"{where}: the zstd data is damaged or cut off ({error})") from error
        data: bytes = content.to_pybytes()
        if zlib.crc32(data) != info.CRC:
            raise ValueError(f"{where}: the CRC does not match its content")
        return data


@contextmanager
def zip_members(path: Path) -> Iterator[ZipMembers]:
    """Open a zip archive and yield its members."""
    try:
        stream = path.open("rb")
    except FileNotFoundError:
        raise
    except OSError as error:
        raise ValueError(f"{path}: the file cannot be read: {error}") from error
    with stream:
        try:
            archive = zipfile.ZipFile(stream)
        except _ZIP_ERRORS as error:
            raise ValueError(f"{path}: not a zip archive that can be read: {error}") from error
        with archive:
            yield ZipMembers(path, stream, archive)


def gzip_lines(path: Path) -> Iterator[tuple[int, bytes]]:
    """Yield the number, from 1, and the bytes of each line of a gzip file."""
    number = 0
    try:
        with gzip.open(path, "rb") as stream:
            for number, line in enumerate(stream, 1):
                yield number, line
    except FileNotFoundError:
        raise
    except _GZIP_ERRORS as error:
        raise ValueError(
            f"{path}: the file cannot be read at line {number + 1}: the gzip data is damaged "
            f"or cut off ({error})"
        ) from error


def plain_lines(path: Path) -> Iterator[tuple[int, bytes]]:
    """Yield the number, from 1, and the bytes of each line of a file."""
    number = 0
    try:
        with path.open("rb") as stream:
            for number, line in enumerate(stream, 1):
                yield number, line
    except FileNotFoundError:
        raise
    except OSError as error:
        raise ValueError(
            f"{path}: the file cannot be read at line {number + 1}: {error}"
        ) from error


def text_lines(path: Path) -> Iterator[tuple[int, str]]:
    """Yield the number and the UTF-8 text of each line of a file, a gzip file when its name
    ends in `.gz`."""
    lines = gzip_lines(path) if path.name.endswith(".gz") else plain_lines(path)
    for number, line in lines:
        try:
            text = line.decode("utf-8")
        except UnicodeDecodeError as error:
            raise ValueError(
                f"{path}: the file cannot be read at line {number}: the text is not UTF-8 "
                f"({error.reason})"
            ) from None
        yield number, text


def gzip_data(path: Path, limit: int) -> bytes:
    """Return the content of a gzip file, or its first `limit` + 1 bytes when it holds more."""
    try:
        with gzip.open(path, "rb") as stream:
            return stream.read(limit + 1)
    except FileNotFoundError:
        raise
    except _GZIP_ERRORS as error:
        raise ValueError(
            f"{path}: the file cannot be read: the gzip data is damaged or cut off ({error})"
        ) from error


def unix_time(seconds: float, where: str) -> datetime:
    """Return the moment `seconds` after the Unix epoch, in UTC."""
    try:
        return datetime.fromtimestamp(seconds, tz=UTC)
    except (OverflowError, OSError, ValueError):
        raise ValueError(f"{where}: {seconds!r} is not a time in seconds since 1970") from None


def seconds_after(moment: datetime, seconds: float, where: str) -> datetime:
    """Return the moment `seconds` after `moment`."""
    try:
        return moment + timedelta(seconds=seconds)
    except (OverflowError, ValueError):
        raise ValueError(
            f"{where}: {seconds!r} seconds after {moment.isoformat()} is not a time"
        ) from None


def _is_text(kind: pa.DataType) -> bool:
    return bool(
        pa.types.is_string(kind) or pa.types.is_large_string(kind) or pa.types.is_string_view(kind)
    )


def _is_number(kind: pa.DataType) -> bool:
    return bool(pa.types.is_integer(kind) or pa.types.is_floating(kind))


# The kinds of column type that an adapter can ask of a Parquet file. A `scalar` column holds
# text, numbers or booleans: values that the store can keep as JSON.
ColumnKind = Literal["string", "integer", "number", "boolean", "scalar"]
_KINDS: dict[str, Callable[[pa.DataType], bool]] = {
    "string": _is_text,
    "integer": pa.types.is_integer,
    "number": _is_number,
    "boolean": pa.types.is_boolean,
    "scalar": lambda kind: _is_text(kind) or _is_number(kind) or bool(pa.types.is_boolean(kind)),
}


def parquet_rows(
    path: Path, columns: Mapping[str, ColumnKind], batch_rows: int
) -> Iterator[dict[str, Any]]:
    """Yield the rows of the given columns of a Parquet file as dicts, one batch in memory at
    a time."""
    try:
        with pq.ParquetFile(path) as file:
            _check_columns(path, file.schema_arrow, columns)
            for batch in file.iter_batches(batch_size=batch_rows, columns=list(columns)):
                yield from batch.to_pylist()
    except FileNotFoundError:
        raise
    except (OSError, pa.ArrowException, UnicodeDecodeError) as error:
        raise ValueError(f"{path}: not a Parquet file that can be read: {error}") from error


def _check_columns(path: Path, schema: pa.Schema, columns: Mapping[str, ColumnKind]) -> None:
    missing = [column for column in columns if column not in schema.names]
    if missing:
        raise ValueError(f"{path} lacks the columns: {', '.join(missing)}")
    for column, kind in columns.items():
        if schema.names.count(column) > 1:
            raise ValueError(f"{path} has more than one column {column!r}")
        found = schema.field(column).type
        if pa.types.is_dictionary(found):
            found = found.value_type
        if not pa.types.is_null(found) and not _KINDS[kind](found):
            raise ValueError(f"{path}: column {column!r} has the type {found}, not {kind} values")
