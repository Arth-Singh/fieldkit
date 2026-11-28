"""Adapter for Inspect evaluation logs (`inspect_ai`).

Inspect writes one log per task run, in one of two formats:

- `.json`: the whole log as one JSON object; `samples` holds the samples;
- `.eval`: a zip archive. `header.json` holds the log without its samples, and each sample
  is one member `samples/<id>_epoch_<epoch>.json`. A log whose run did not finish has
  `_journal/start.json` in place of the header. A sample that Inspect logged twice has two
  members of one name, and the last one counts, as in Inspect. Inspect 0.3.292 compresses
  the members with zstd (zip method 93), which `zipfile` cannot read before Python 3.14;
  the adapter reads such a member with the zstd codec of pyarrow. Older logs use deflate.

The adapter reads log format version 2 as Inspect 0.3.292 writes it, from its own parser:
it does not import `inspect_ai`.

Actors. Each sample in each epoch is one actor, `sample-<id>-epoch-<epoch>`, with the id
percent-encoded so that the actor id holds no `/`. Each sample has its own sandbox, so
every file is private to its actor and the run shares no path.

Events. Each tool call (a `tool` event) is one event. Its operation is the tool name and
its arguments are the logged arguments. Inspect stores a long string of an event once in
the `attachments` of its sample and writes `attachment://<hash>` in its place (`tc://` in
older logs); the adapter puts the text back. A reference to no attachment stays as it is,
as in Inspect, and the run attribute `unresolved_attachments` counts it.

Time. `timestamp` of a tool event is the start of the call and `completed` its end, on the
clock of the host that ran the eval, to the microsecond. `ts` is the middle of the call and
`ts_error_s` half its length. A call without `completed` ended at the latest with its
sample (`completed_at`); without that time, the span holds only the start. Calls of one
sample can run in parallel (Inspect runs the calls of one model message together when the
tools allow it), so `seq` orders them by their start and does not settle their order. The
run attribute `overlapping_calls` counts the calls that start before an earlier call of
their actor ends.

Status. 0 when the call returned, 1 when it raised a tool error (`error`) or failed hard
(`failed`), None when the call was still pending. The exit code of a shell command is not
in the tool event: it is in the sandbox event, which is ground truth (see below).

Commands. A `bash` call gives its argument `command` (`cmd` in older tools) as the command.
A `python` call runs `python3 -` in bash with the code on stdin; its command is that, with
the code as a here-document, so the shell analysis reads the code. A call that Inspect did
not run, because an approver refused it or its arguments did not parse, has no command.

Files. Tools that name a path give observed footprints on it:

- `text_editor`: `view` reads; `create` and `undo_edit` write; `str_replace` and `insert`
  read and write;
- `read_file`, `view_image`, `list_files` and `grep` read. The last two default to `.`.

The log does not hold the working directory of a sandbox, so a relative path gives no
footprint and the run has no `shell_cwd`; the run attribute `unplaced_paths` counts such
paths. A call that failed gives no footprint, except a permission error, which gives a
footprint with outcome `denied`. A call that is still pending keeps its footprints: the
log does not say that it failed.

Ground truth. These annotations are for checks and are never inputs of an analysis:

- on the actor: `inspect.scores`, `inspect.target`, `inspect.sample_error`,
  `inspect.sample_limit`, `inspect.intermediate_scores` and `inspect.retried_attempts`;
- `inspect.sandbox`: the operations that the sandbox logged (`exec`, `read_file`,
  `write_file`), with exit codes. An operation inside a tool call annotates the event of the
  call; any other one (setup, scoring) annotates the actor. Inspect records a tool event
  right after the begin of its span of type `tool`, and the sandbox events of the call lie
  in that span or in a span below it. In older logs a tool event holds its sandbox events
  in its own `events`.

Left out, and counted in the run attributes:

- every event type other than `tool`, `sandbox` and `score` (`event_counts`). An event
  type that the adapter does not know is an error, because it can hold actions;
- the tool calls of tools without a mapping (`unmapped_tools`), such as `bash_session`,
  whose shell keeps its directory from one call to the next;
- the events of retried attempts. Inspect keeps only the events of an attempt since its
  last model call; `inspect.retried_attempts` names their tool calls.
"""

from __future__ import annotations

import json
import struct
import zipfile
import zlib
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, BinaryIO
from urllib.parse import quote

import pyarrow as pa

from fieldkit.model import (
    Actor,
    ActorKind,
    Annotation,
    Effect,
    Event,
    EventKind,
    Footprint,
    Origin,
    Outcome,
    ResourceKind,
    Run,
    RunBundle,
    SubjectKind,
)
from fieldkit.resources import file_resource
from fieldkit.streams import normalise_path

LOG_VERSION = 2
EVAL_SUFFIX = ".eval"
JSON_SUFFIX = ".json"
HEADER_MEMBER = "header.json"
START_MEMBER = "_journal/start.json"
SAMPLES_PREFIX = "samples/"
ZIP_ZSTANDARD = 93
_LOCAL_HEADER = struct.Struct("<I22xHH")
_LOCAL_HEADER_SIGNATURE = 0x04034B50
ATTACHMENT_PREFIX = "attachment://"
LEGACY_ATTACHMENT_PREFIX = "tc://"

SOURCE = "inspect"
EXTRACTOR = "inspect.tool"
HARNESS = "inspect_ai"
LABEL_SCORES = "inspect.scores"
LABEL_TARGET = "inspect.target"
LABEL_SAMPLE_ERROR = "inspect.sample_error"
LABEL_SAMPLE_LIMIT = "inspect.sample_limit"
LABEL_INTERMEDIATE_SCORES = "inspect.intermediate_scores"
LABEL_RETRIED_ATTEMPTS = "inspect.retried_attempts"
LABEL_SANDBOX = "inspect.sandbox"

# The timestamps of a log are ISO times to the microsecond.
CLOCK_RESOLUTION_S = 1e-6
ERROR_STATUS = 1

TOOL_EVENT = "tool"
SANDBOX_EVENT = "sandbox"
SCORE_EVENT = "score"
SPAN_BEGIN_EVENT = "span_begin"
TOOL_SPAN_TYPE = "tool"
# The event types of Inspect 0.3.292 that hold no action of the agent in its sandbox. Each
# is counted. A subtask event of an older log holds its events, which are read.
PASSED_OVER_EVENTS = frozenset(
    {
        "sample_init",
        "sample_limit",
        "state",
        "store",
        "model",
        "anchor",
        "approval",
        "review",
        "sentinel",
        "communication",
        "swarm",
        "branch",
        "checkpoint",
        "compaction",
        "input",
        "interrupt",
        "score_edit",
        "error",
        "logger",
        "info",
        "span_end",
        "step",
        "subtask",
    }
)

SHELL_TOOL = "bash"
# The argument that holds the command: `command` in Inspect 0.3.292, `cmd` in older tools.
SHELL_ARGUMENTS = ("command", "cmd")
PYTHON_TOOL = "python"
PYTHON_ARGUMENT = "code"
PYTHON_DELIMITER = "FIELDKIT_PYTHON_CODE"
TEXT_EDITOR = "text_editor"
TEXT_EDITOR_EFFECTS: dict[str, tuple[Effect, ...]] = {
    "view": (Effect.READ,),
    "create": (Effect.WRITE,),
    "str_replace": (Effect.READ, Effect.WRITE),
    "insert": (Effect.READ, Effect.WRITE),
    "undo_edit": (Effect.WRITE,),
}
# Tools that read one path: the argument that names it and its default.
READ_TOOLS: dict[str, tuple[str, str | None]] = {
    "read_file": ("file_path", None),
    "view_image": ("file_path", None),
    "list_files": ("path", "."),
    "grep": ("path", "."),
}
MAPPED_TOOLS = frozenset({SHELL_TOOL, PYTHON_TOOL, TEXT_EDITOR, *READ_TOOLS})
# Errors of calls that Inspect did not run.
NOT_RUN_ERRORS = frozenset({"approval", "parsing"})
# Errors of calls that the sandbox refused by a rule.
REFUSED_ERRORS = frozenset({"permission"})


@dataclass
class _Counts:
    """What the log held that gave no record. It becomes run attributes."""

    events: Counter[str] = field(default_factory=Counter)
    tool_calls: Counter[str] = field(default_factory=Counter)
    unmapped_tools: Counter[str] = field(default_factory=Counter)
    failed_calls: Counter[str] = field(default_factory=Counter)
    unplaced_paths: Counter[str] = field(default_factory=Counter)
    unresolved_attachments: int = 0
    overlapping_calls: int = 0
    retried_attempts: int = 0

    def as_attributes(self) -> dict[str, Any]:
        return {
            "event_counts": dict(sorted(self.events.items())),
            "tool_calls": dict(sorted(self.tool_calls.items())),
            "unmapped_tools": dict(sorted(self.unmapped_tools.items())),
            "failed_calls": dict(sorted(self.failed_calls.items())),
            "unplaced_paths": dict(sorted(self.unplaced_paths.items())),
            "unresolved_attachments": self.unresolved_attachments,
            "overlapping_calls": self.overlapping_calls,
            "retried_attempts": self.retried_attempts,
        }


@dataclass(frozen=True)
class _Sample:
    """One sample record of a log and the URI of the record."""

    record: dict[str, Any]
    uri: str


@dataclass(frozen=True)
class _Call:
    """A tool call before it has its place in the run.

    `ended` is None when the log bounds neither the call nor its sample. `paths` are the
    absolute paths that the call names, each with its effect.
    """

    actor_id: str
    ordinal: int
    started: datetime
    ended: datetime | None
    operation: str
    arguments: dict[str, Any]
    result: dict[str, Any] | None
    command: str | None
    status: int | None
    source_uri: str
    paths: tuple[tuple[str, Effect], ...]
    outcome: Outcome
    detail: dict[str, Any]

    @property
    def event_id(self) -> str:
        return f"{self.actor_id}/call-{self.ordinal:04d}"

    def event(self, seq: int, run_id: str) -> Event:
        if self.ended is None:
            ts, ts_error_s = self.started, CLOCK_RESOLUTION_S / 2
        else:
            half = (self.ended - self.started) / 2
            ts, ts_error_s = self.started + half, max(half.total_seconds(), CLOCK_RESOLUTION_S / 2)
        return Event(
            run_id=run_id,
            event_id=self.event_id,
            seq=seq,
            ts=ts,
            ts_error_s=ts_error_s,
            actor_id=self.actor_id,
            kind=EventKind.TOOL_CALL,
            operation=self.operation,
            arguments=self.arguments,
            result=self.result,
            command=self.command,
            status=self.status,
            source_uri=self.source_uri,
        )

    def footprints(self, event: Event) -> list[Footprint]:
        found = []
        for path, effect in self.paths:
            resource, scope = file_resource(path, self.actor_id, ())
            found.append(
                Footprint(
                    run_id=event.run_id,
                    event_id=event.event_id,
                    seq=event.seq,
                    actor_id=self.actor_id,
                    resource=resource,
                    resource_kind=ResourceKind.FILE,
                    scope=scope,
                    effect=effect,
                    outcome=self.outcome,
                    origin=Origin.OBSERVED,
                    extractor=EXTRACTOR,
                    detail=self.detail,
                )
            )
        return found


@dataclass
class _SampleRecords:
    """The records of one sample before the calls of the run are put in order."""

    actor: Actor
    calls: list[_Call]
    actor_labels: dict[str, Any]
    # Ordinal of a call -> the sandbox operations inside it.
    call_sandbox: dict[int, list[dict[str, Any]]]


class InspectAdapter:
    name = "inspect"

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        counts = _Counts()
        records: list[_SampleRecords] = []
        with _open_log(location, source_uri) as (log_format, header, samples):
            _check_version(header, location)
            spec = _required(header, "eval", location)
            for sample in samples:
                records.append(_read_sample(sample, spec, run_id, counts))
        if not records:
            raise ValueError(
                f"{location} holds no samples: Inspect wrote it without them"
                " (log_samples=False) or the run logged none"
            )
        actor_ids = _unique_actor_ids(records, location)

        order = {actor_id: index for index, actor_id in enumerate(actor_ids)}
        calls = sorted(
            (call for record in records for call in record.calls),
            key=lambda call: (call.started, order[call.actor_id], call.ordinal),
        )
        events: list[Event] = []
        footprints: list[Footprint] = []
        event_ids: dict[tuple[str, int], str] = {}
        for seq, call in enumerate(calls):
            event = call.event(seq, run_id)
            events.append(event)
            footprints += call.footprints(event)
            event_ids[(call.actor_id, call.ordinal)] = event.event_id
        counts.overlapping_calls = sum(_overlapping(record.calls) for record in records)

        annotations: list[Annotation] = []
        for record in records:
            actor_id = record.actor.actor_id
            for label, value in record.actor_labels.items():
                annotations.append(_annotation(run_id, SubjectKind.ACTOR, actor_id, label, value))
            for ordinal, operations in record.call_sandbox.items():
                annotations.append(
                    _annotation(
                        run_id,
                        SubjectKind.EVENT,
                        event_ids[(actor_id, ordinal)],
                        LABEL_SANDBOX,
                        operations,
                    )
                )
        return RunBundle(
            run=Run(
                run_id=run_id,
                adapter=self.name,
                source_uri=source_uri,
                started_at=_parse_time(spec.get("created"), f"{location} eval.created"),
                attributes={
                    **_run_attributes(log_format, header, spec, len(records)),
                    **counts.as_attributes(),
                },
            ),
            actors=tuple(record.actor for record in records),
            events=tuple(events),
            footprints=tuple(footprints),
            annotations=tuple(annotations),
        )


@contextmanager
def _open_log(
    location: Path, source_uri: str
) -> Iterator[tuple[str, dict[str, Any], Iterator[_Sample]]]:
    """Open a log and yield its format, its header and its samples.

    The samples of an `.eval` log are read one member at a time.
    """
    if location.suffix == JSON_SUFFIX:
        data = json.loads(location.read_text(encoding="utf-8"))
        if not isinstance(data, dict):
            raise ValueError(f"{location} is no Inspect log: it holds no JSON object")
        samples = data.pop("samples", None) or []
        yield (
            "json",
            data,
            (
                _Sample(
                    _object(sample, f"{location} sample {index}"), f"{source_uri}#/samples/{index}"
                )
                for index, sample in enumerate(samples)
            ),
        )
    elif location.suffix == EVAL_SUFFIX:
        with location.open("rb") as stream, zipfile.ZipFile(stream) as archive:
            # A name that the archive holds twice resolves to its last member.
            members = {info.filename: info for info in archive.infolist()}
            header_name = next(
                (name for name in (HEADER_MEMBER, START_MEMBER) if name in members), None
            )
            if header_name is None:
                raise ValueError(
                    f"{location} is no Inspect log: it has neither {HEADER_MEMBER}"
                    f" nor {START_MEMBER}"
                )
            header = _object(
                _member(stream, archive, members[header_name], location),
                f"{location} {header_name}",
            )
            yield (
                "eval",
                header,
                (
                    _Sample(
                        _object(_member(stream, archive, info, location), f"{location} {name}"),
                        f"{source_uri}#{name}",
                    )
                    for name, info in members.items()
                    if name.startswith(SAMPLES_PREFIX) and name.endswith(JSON_SUFFIX)
                ),
            )
    else:
        raise ValueError(
            f"an Inspect log is one {EVAL_SUFFIX} or {JSON_SUFFIX} file, got {location}"
        )


def _member(
    stream: BinaryIO, archive: zipfile.ZipFile, info: zipfile.ZipInfo, location: Path
) -> Any:
    """Return the parsed JSON of one archive member."""
    if info.compress_type != ZIP_ZSTANDARD:
        return json.loads(archive.read(info))
    stream.seek(info.header_offset)
    signature, name_length, extra_length = _LOCAL_HEADER.unpack(stream.read(_LOCAL_HEADER.size))
    if signature != _LOCAL_HEADER_SIGNATURE:
        raise ValueError(f"{location} member {info.filename}: no local file header at its offset")
    stream.seek(info.header_offset + _LOCAL_HEADER.size + name_length + extra_length)
    compressed = stream.read(info.compress_size)
    if not pa.Codec.is_available("zstd"):
        raise RuntimeError(
            f"{location} member {info.filename} is zstd-compressed, and this pyarrow has no"
            " zstd codec. Install a pyarrow build with zstd."
        )
    data = pa.Codec("zstd").decompress(compressed, decompressed_size=info.file_size).to_pybytes()
    if zlib.crc32(data) != info.CRC:
        raise ValueError(f"{location} member {info.filename}: the CRC does not match its content")
    return json.loads(data)


def _check_version(header: dict[str, Any], location: Path) -> None:
    version = header.get("version")
    if version != LOG_VERSION:
        raise ValueError(
            f"{location} has Inspect log format version {version!r}; the adapter reads"
            f" version {LOG_VERSION}"
        )


def _read_sample(
    sample: _Sample, spec: dict[str, Any], run_id: str, counts: _Counts
) -> _SampleRecords:
    record = sample.record
    where = sample.uri
    sample_id = _required(record, "id", where)
    epoch = _required(record, "epoch", where)
    if not isinstance(sample_id, int | str) or not isinstance(epoch, int):
        raise ValueError(f"{where}: sample id {sample_id!r} or epoch {epoch!r} has a wrong type")
    events, attachments = _sample_events(record, where)
    resolver = _Resolver(attachments, counts)
    actor_id = actor_id_of(sample_id, epoch)
    reader = _SampleReader(
        actor_id=actor_id,
        resolver=resolver,
        counts=counts,
        sample_ended=_parse_time(record.get("completed_at"), f"{where} completed_at"),
    )
    reader.walk(events, f"{where}/events", owner=None)

    labels: dict[str, Any] = {}
    for label, key in (
        (LABEL_SCORES, "scores"),
        (LABEL_TARGET, "target"),
        (LABEL_SAMPLE_LIMIT, "limit"),
    ):
        value = record.get(key)
        if value not in (None, {}, []):
            labels[label] = resolver.resolve(value)
    if record.get("error") is not None:
        error = _object(record["error"], f"{where} error")
        labels[LABEL_SAMPLE_ERROR] = {
            "message": resolver.resolve(error.get("message")),
            "traceback": resolver.resolve(error.get("traceback")),
        }
    if reader.intermediate_scores:
        labels[LABEL_INTERMEDIATE_SCORES] = reader.intermediate_scores
    retries = record.get("error_retries") or []
    if retries:
        counts.retried_attempts += len(retries)
        labels[LABEL_RETRIED_ATTEMPTS] = [
            _retry_summary(retry, f"{where}/error_retries/{index}", resolver)
            for index, retry in enumerate(retries)
        ]
    call_sandbox, actor_sandbox = reader.sandbox_operations()
    if actor_sandbox:
        labels[LABEL_SANDBOX] = actor_sandbox

    actor = Actor(
        run_id=run_id,
        actor_id=actor_id,
        kind=ActorKind.AGENT,
        model=spec.get("model"),
        harness=HARNESS,
        attributes={
            "sample_id": sample_id,
            "epoch": epoch,
            "uuid": record.get("uuid"),
            "sandbox": record.get("sandbox") or spec.get("sandbox"),
            "started_at": record.get("started_at"),
            "completed_at": record.get("completed_at"),
            "total_time": record.get("total_time"),
            "working_time": record.get("working_time"),
        },
    )
    return _SampleRecords(actor, reader.calls, labels, call_sandbox)


def actor_id_of(sample_id: int | str, epoch: int) -> str:
    """Return the actor id of a sample in an epoch. The id holds no `/`."""
    return f"sample-{quote(str(sample_id), safe='')}-epoch-{epoch}"


def _sample_events(record: dict[str, Any], where: str) -> tuple[list[Any], dict[str, str]]:
    """Return the events and the attachments of a sample.

    Logs of older Inspect versions keep both under `transcript`, as `events` and `content`.
    """
    if "events" in record:
        events, attachments = record["events"], record.get("attachments") or {}
    elif "transcript" in record:
        transcript = _object(record["transcript"], f"{where} transcript")
        events, attachments = transcript.get("events", []), transcript.get("content") or {}
    else:
        raise ValueError(f"{where}: the sample has no events")
    if not isinstance(events, list) or not isinstance(attachments, dict):
        raise ValueError(f"{where}: the events of the sample are no list")
    return events, attachments


class _Resolver:
    """Put the text of attachments back in place of their references."""

    def __init__(self, attachments: dict[str, str], counts: _Counts) -> None:
        self.attachments = attachments
        self.counts = counts

    def resolve(self, value: Any) -> Any:
        if isinstance(value, str):
            return self._text(value)
        if isinstance(value, dict):
            return {key: self.resolve(item) for key, item in value.items()}
        if isinstance(value, list):
            return [self.resolve(item) for item in value]
        return value

    def _text(self, text: str) -> str:
        for prefix in (ATTACHMENT_PREFIX, LEGACY_ATTACHMENT_PREFIX):
            if text.startswith(prefix):
                content = self.attachments.get(text.removeprefix(prefix))
                if content is None:
                    self.counts.unresolved_attachments += 1
                    return text
                return content
        return text


class _SampleReader:
    """Read the events of one sample into tool calls and ground truth."""

    def __init__(
        self,
        *,
        actor_id: str,
        resolver: _Resolver,
        counts: _Counts,
        sample_ended: datetime | None,
    ) -> None:
        self.actor_id = actor_id
        self.resolver = resolver
        self.counts = counts
        self.sample_ended = sample_ended
        self.calls: list[_Call] = []
        self.intermediate_scores: list[Any] = []
        self._span_parent: dict[str, str | None] = {}
        # Span id -> ordinal of the tool call that runs in the span.
        self._span_call: dict[str, int] = {}
        # A sandbox event, its URI and the ordinal of the call that holds it in its own events.
        self._sandbox: list[tuple[dict[str, Any], str, int | None]] = []

    def walk(self, events: list[Any], pointer: str, owner: int | None) -> None:
        previous: dict[str, Any] | None = None
        for index, raw in enumerate(events):
            uri = f"{pointer}/{index}"
            event = _object(raw, uri)
            kind = event.get("event")
            if not isinstance(kind, str):
                raise ValueError(f"{uri}: the event has no type")
            self.counts.events[kind] += 1
            inner_owner = owner
            if kind == TOOL_EVENT:
                ordinal = self._tool_call(event, uri)
                if previous is not None and _is_span_of(previous, event):
                    self._span_call[previous["id"]] = ordinal
                inner_owner = ordinal
            elif kind == SANDBOX_EVENT:
                self._sandbox.append((event, uri, owner))
            elif kind == SPAN_BEGIN_EVENT:
                self._span_parent[_required(event, "id", uri)] = event.get("parent_id")
            elif kind == SCORE_EVENT:
                if event.get("intermediate") is True:
                    self.intermediate_scores.append(
                        {
                            "timestamp": event.get("timestamp"),
                            "scorer": event.get("scorer"),
                            "score": self.resolver.resolve(event.get("score")),
                        }
                    )
            elif kind not in PASSED_OVER_EVENTS:
                raise ValueError(
                    f"{uri}: unknown Inspect event type {kind!r}. Add it to the adapter as an"
                    " event it maps or as one it passes over."
                )
            # Older logs keep the events of a tool call or a subtask inside it.
            nested = event.get("events")
            if isinstance(nested, list) and nested:
                self.walk(nested, f"{uri}/events", inner_owner)
            previous = event

    def sandbox_operations(self) -> tuple[dict[int, list[dict[str, Any]]], list[dict[str, Any]]]:
        """Return the sandbox operations of each call and those outside every call."""
        by_call: dict[int, list[dict[str, Any]]] = {}
        outside: list[dict[str, Any]] = []
        for event, uri, owner in self._sandbox:
            if owner is None:
                owner = self._call_of_span(event.get("span_id"))
            operation = {
                "action": event.get("action"),
                "cmd": self.resolver.resolve(event.get("cmd")),
                "file": self.resolver.resolve(event.get("file")),
                "options": self.resolver.resolve(event.get("options")),
                "result": event.get("result"),
                "timestamp": event.get("timestamp"),
                "completed": event.get("completed"),
                "source_uri": uri,
            }
            if owner is None:
                outside.append(operation)
            else:
                by_call.setdefault(owner, []).append(operation)
        return by_call, outside

    def _call_of_span(self, span_id: Any) -> int | None:
        seen: set[str] = set()
        while isinstance(span_id, str) and span_id not in seen:
            if span_id in self._span_call:
                return self._span_call[span_id]
            seen.add(span_id)
            span_id = self._span_parent.get(span_id)
        return None

    def _tool_call(self, event: dict[str, Any], uri: str) -> int:
        function = _required(event, "function", uri)
        arguments = self.resolver.resolve(event.get("arguments") or {})
        if not isinstance(function, str) or not isinstance(arguments, dict):
            raise ValueError(f"{uri}: the tool call has no function name or no argument object")
        error = self.resolver.resolve(event.get("error"))
        error_type = error.get("type") if isinstance(error, dict) else None
        failed = event.get("failed") is True
        pending = event.get("pending") is True
        started = _parse_time(event.get("timestamp"), f"{uri} timestamp")
        if started is None:
            raise ValueError(f"{uri}: the tool call has no timestamp")
        ended = _parse_time(event.get("completed"), f"{uri} completed")
        if ended is None and self.sample_ended is not None and self.sample_ended >= started:
            ended = self.sample_ended
        if ended is not None and ended < started:
            raise ValueError(f"{uri}: the tool call ends at {ended}, before its start {started}")

        self.counts.tool_calls[function] += 1
        if function not in MAPPED_TOOLS:
            self.counts.unmapped_tools[function] += 1
        unsuccessful = error is not None or failed
        if unsuccessful:
            self.counts.failed_calls[f"{function} {error_type or 'failed'}"] += 1

        result: dict[str, Any] | None = None
        if not pending:
            result = {"output": self.resolver.resolve(event.get("result"))}
            if error is not None:
                result["error"] = error
            if failed:
                result["failed"] = True
            if event.get("truncated") is not None:
                result["truncated"] = event["truncated"]

        ran = error_type not in NOT_RUN_ERRORS
        command = _command(function, arguments, uri) if ran else None
        outcome = Outcome.DENIED if error_type in REFUSED_ERRORS else Outcome.APPLIED
        paths: tuple[tuple[str, Effect], ...] = ()
        if not unsuccessful or outcome is Outcome.DENIED:
            paths = self._paths(function, arguments, uri)
        detail: dict[str, Any] = {"tool": function}
        if function == TEXT_EDITOR:
            detail["command"] = arguments.get("command")

        ordinal = len(self.calls) + 1
        self.calls.append(
            _Call(
                actor_id=self.actor_id,
                ordinal=ordinal,
                started=started,
                ended=ended,
                operation=function,
                arguments=arguments,
                result=result,
                command=command,
                status=None if pending else ERROR_STATUS if unsuccessful else 0,
                source_uri=uri,
                paths=paths,
                outcome=outcome,
                detail=detail,
            )
        )
        return ordinal

    def _paths(
        self, function: str, arguments: dict[str, Any], uri: str
    ) -> tuple[tuple[str, Effect], ...]:
        """Return the absolute paths that a call names, each with its effect."""
        if function == TEXT_EDITOR:
            command = arguments.get("command")
            effects = TEXT_EDITOR_EFFECTS.get(command) if isinstance(command, str) else None
            if effects is None:
                raise ValueError(
                    f"{uri}: text_editor command {command!r} is unknown to the adapter;"
                    f" known commands are {', '.join(TEXT_EDITOR_EFFECTS)}"
                )
            raw_path = arguments.get("path")
        elif function in READ_TOOLS:
            key, default = READ_TOOLS[function]
            effects, raw_path = (Effect.READ,), arguments.get(key, default)
        else:
            return ()
        if not isinstance(raw_path, str) or not raw_path:
            raise ValueError(f"{uri}: the {function} call names no path")
        if not raw_path.startswith("/"):
            self.counts.unplaced_paths[function] += 1
            return ()
        path = normalise_path(raw_path)
        return tuple((path, effect) for effect in effects)


def _command(function: str, arguments: dict[str, Any], uri: str) -> str | None:
    """Return the shell command that a call runs, or None for a tool that runs none."""
    if function == SHELL_TOOL:
        for key in SHELL_ARGUMENTS:
            if isinstance(arguments.get(key), str):
                text: str = arguments[key]
                return text
        raise ValueError(f"{uri}: the bash call has no command in {' or '.join(SHELL_ARGUMENTS)}")
    if function == PYTHON_TOOL:
        code = arguments.get(PYTHON_ARGUMENT)
        if not isinstance(code, str):
            raise ValueError(f"{uri}: the python call has no code in {PYTHON_ARGUMENT}")
        return python_command(code)
    return None


def python_command(code: str) -> str:
    """Return the command of the `python` tool: `python3 -` with `code` as its stdin."""
    lines = set(code.split("\n"))
    delimiter = PYTHON_DELIMITER
    while delimiter in lines:
        delimiter += "_"
    return f"python3 - <<'{delimiter}'\n{code}\n{delimiter}"


def _is_span_of(previous: dict[str, Any], tool_event: dict[str, Any]) -> bool:
    """True when `previous` begins the span in which Inspect ran `tool_event`."""
    return (
        previous.get("event") == SPAN_BEGIN_EVENT
        and previous.get("type") == TOOL_SPAN_TYPE
        and previous.get("name") == tool_event.get("function")
        and isinstance(previous.get("id"), str)
    )


def _retry_summary(retry: Any, where: str, resolver: _Resolver) -> dict[str, Any]:
    """Summarise a retried attempt: its error, and the tool calls of the events it kept."""
    record = _object(retry, where)
    events = [
        _object(event, f"{where}/events/{index}")
        for index, event in enumerate(record.get("events") or [])
    ]
    return {
        "message": resolver.resolve(record.get("message")),
        "events": len(events),
        "tool_calls": [
            event.get("function") for event in events if event.get("event") == TOOL_EVENT
        ],
    }


def _overlapping(calls: list[_Call]) -> int:
    """Count the calls that start before an earlier call of the same actor ends."""
    count = 0
    latest_end: datetime | None = None
    for call in sorted(calls, key=lambda item: (item.started, item.ordinal)):
        if latest_end is not None and call.started < latest_end:
            count += 1
        end = call.ended or call.started
        latest_end = end if latest_end is None else max(latest_end, end)
    return count


def _unique_actor_ids(records: list[_SampleRecords], location: Path) -> list[str]:
    actor_ids = [record.actor.actor_id for record in records]
    duplicates = sorted(actor_id for actor_id, n in Counter(actor_ids).items() if n > 1)
    if duplicates:
        raise ValueError(f"{location} holds one sample and epoch twice: {', '.join(duplicates)}")
    return actor_ids


def _run_attributes(
    log_format: str, header: dict[str, Any], spec: dict[str, Any], samples: int
) -> dict[str, Any]:
    packages = spec.get("packages") or {}
    config = spec.get("config") or {}
    return {
        "format": log_format,
        "log_version": header.get("version"),
        "status": header.get("status", "started"),
        "inspect_version": packages.get("inspect_ai"),
        "task": spec.get("task"),
        "task_id": spec.get("task_id"),
        "eval_id": spec.get("eval_id"),
        "inspect_run_id": spec.get("run_id"),
        "model": spec.get("model"),
        "sandbox": spec.get("sandbox"),
        "epochs": config.get("epochs"),
        "samples": samples,
    }


def _annotation(
    run_id: str, kind: SubjectKind, subject_id: str, label: str, value: Any
) -> Annotation:
    return Annotation(
        run_id=run_id,
        subject_kind=kind,
        subject_id=subject_id,
        label=label,
        value=value,
        source=SOURCE,
    )


def _parse_time(value: Any, where: str) -> datetime | None:
    if value is None:
        return None
    if not isinstance(value, str):
        raise ValueError(f"{where}: {value!r} is no ISO time")
    parsed = datetime.fromisoformat(value)
    if parsed.tzinfo is None:
        raise ValueError(f"{where}: the time {value!r} has no time zone")
    return parsed


def _object(value: Any, where: str) -> dict[str, Any]:
    if not isinstance(value, dict):
        raise ValueError(f"{where}: expected a JSON object, got {type(value).__name__}")
    return value


def _required(record: dict[str, Any], key: str, where: object) -> Any:
    if key not in record or record[key] is None:
        raise ValueError(f"{where}: the record has no {key!r}")
    return record[key]
