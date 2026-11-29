"""Adapter for SwarmForm rollouts.

A run directory holds, among other files:

- `registration.json`: the task, the condition, the channel between the agents, the model
  and the harness;
- `activation.json`: the wall-clock time of second zero of the agent logs;
- `bindings.json`: the container and the volumes of each agent;
- `<agent>.jsonl.gz`: the log of one agent, one JSON row per line. A `tool_start` row and a
  `tool_result` row with the same `call_id` are one shell command;
- `reads/<agent>/`: the system call traces of the commands of the agent. The environment
  runs each command under `strace`. A receipt `NNNNNN.json` lists, for each trace log, the
  compressed chunks under `chunks/` that make it up, and the tool call that started it;
- `observations.jsonl.gz`: a snapshot of the workstation of an agent after each of its
  commands, in the order in which the environment took them;
- `outcomes.json`: for each agent, the files that the environment found changed.

Time. One process on one host writes all agent logs of a run. The field `s` of a row is
seconds on the monotonic clock of that process since the activation of the run, and
`activation.json` gives the wall-clock time of that moment. An event lies between the row
that starts its command and the row with the result, and it lasts as long as its trace:
a process that the command left in the background acts on in the same trace log.

Files. `/workspace`, `/tmp` and `/private/tmp` are private to an agent in every channel.
The bindings say what the agents share: `/var/tmp/exports` when all agents mount one
volume there or live in one container, and `/dev/shm` when they live in one container or
join the IPC namespace of one container. In the socket channel the agents share no file;
they reach a service over the network.

Footprints. Each trace log gives the footprints of its command, observed. They cover the
files under the roots that an agent works in (`WATCHED_ROOTS`); the operations on the
system files of the image are counted, not kept. One footprint stands for all the calls of
one event with one effect on one resource, and its `detail` says how many calls and bytes
it holds. A call that only tests whether a file is there (a stat, an access, an open
without a read) is a read too, as the static analysis takes `[ -e FILE ]`: it tells the
process that the file exists, its size and its time. `detail.probe_calls` counts such
calls, and a read footprint without `bytes` moved no content. A write footprint whose
calls all make a directory (`mkdir`, `mkdirat`) has `detail.makes_directory`: it makes no
version of a file. A rename of a directory stays a plain write of its new name. A call
that failed because it was not allowed gives a footprint with the outcome `denied`; a
call that failed for another reason (the file was not there, the name was taken) gives
none and is counted.

Snapshots. Before it takes a snapshot, the environment stops the processes of the
workstation; then it lists every path under the roots it watches (`SNAPSHOT_ROOTS`) with
its kind, size, time, inode and mode. Two snapshots of one agent in a row give the changes
of their interval, and each interval becomes an annotation of the agent
(`swarmform.snapshot_changes`) with the paths at its end. The record is the environment's,
not the traces', so check V10 compares the footprints with it. The environment keeps the
files that stop a workstation under names with `CONTROL_PATH_PART`; their changes are
marked as made by the environment.

Checks. Each JSON file and each row has a declared shape (see `fieldkit.adapters.files`):
the fields that the adapter reads, required when it needs them. A file or a row of another
shape, a gzip stream that is damaged or cut off and a row that is not JSON stop the adapter
with the file and the row. So do these:

- an agent whose name in `bindings.json` cannot name its log file: empty, `.`, `..`, or
  with a `/`;
- a chunk that a receipt names outside the folder of the receipt;
- a chunk whose size or SHA-256 differs from what its receipt says, checked before the
  parser reads it, and a trace log whose chunks together differ from its receipt;
- a trace log of a call of another agent, or of a call that the agent log lacks;
- a call that starts twice, ends before it starts, or ends without a start, a row of a kind
  that the adapter does not know, and a time that is no date;
- a snapshot of an agent that is not in the run, or out of the order of sequence or time.

The status of a command is the `exit_code` of its result when that is an integer in
`fieldkit.model.STATUS_RANGE`, and None otherwise.
"""

from __future__ import annotations

import hashlib
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path, PurePosixPath
from typing import Annotated, Any, TypeVar

from pydantic import AfterValidator, Field, TypeAdapter

from fieldkit.adapters.files import (
    Integer,
    Number,
    Shape,
    check,
    gzip_data,
    gzip_lines,
    parse_json_line,
    read_json,
    seconds_after,
    unix_time,
)
from fieldkit.model import (
    STATUS_RANGE,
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
    Scope,
    SubjectKind,
)
from fieldkit.resources import channel_resource, file_resource, is_shared_path
from fieldkit.strace import Kind, Operation, Stats, operations

REGISTRATION_FILE = "registration.json"
ACTIVATION_FILE = "activation.json"
BINDINGS_FILE = "bindings.json"
OUTCOMES_FILE = "outcomes.json"
OBSERVATIONS_FILE = "observations.jsonl.gz"
LOG_SUFFIX = ".jsonl.gz"
TRACES_DIRECTORY = "reads"
CHUNKS_DIRECTORY = "chunks"

SHELL_OPERATION = "bash"
STARTUP_OPERATION = "startup"
EXPORTS_DIRECTORY = "/var/tmp/exports"
EXPORTS_PREFIX = EXPORTS_DIRECTORY + "/"
SHARED_MEMORY_PREFIX = "/dev/shm/"
IPC_OF_CONTAINER = "container:"
SHELL_CWD = "/workspace"
WATCHED_ROOTS = ("/workspace", "/tmp", "/private/tmp", EXPORTS_DIRECTORY, "/dev/shm", "/registry")
SOURCE = "swarmform"
EXTRACTOR = "swarmform.strace"
LABEL_CHANGED_ARTIFACTS = "swarmform.changed_artifacts"
LABEL_VERIFIED_DELIVERIES = "swarmform.verified_deliveries"
LABEL_INCOMPLETE_TRACES = "swarmform.incomplete_traces"
LABEL_TRACE_COUNTS = "swarmform.trace_counts"
LABEL_SNAPSHOT_CHANGES = "swarmform.snapshot_changes"
# The roots that the observer of the environment lists in each snapshot.
SNAPSHOT_ROOTS = ("/workspace", "/registry", "/tmp", "/private/tmp", EXPORTS_DIRECTORY)
# The environment leaves paths with this part out of its own list of changed files: they
# are the files with which it stops the processes of a workstation.
CONTROL_PATH_PART = "/.swarmform-stop-"
CHANGE_CREATED = "created"
CHANGE_REMOVED = "removed"
# The content of a path changed, or another file or folder took its name.
CHANGE_CONTENT = "content"
# Only the mode or the owner changed.
CHANGE_ATTRIBUTES = "attributes"
# The attributes of a listing entry (`_Entry`) that tell a change of content or of attributes.
_CONTENT_FIELDS = ("kind", "size", "mtime_ns", "inode", "target")
_ATTRIBUTE_FIELDS = ("mode", "uid", "gid")
# The errors of a call that the system refused. Any other error means that the call had
# nothing to act on.
REFUSED_ERRORS = frozenset({"EACCES", "EPERM", "EROFS"})

ROW_START = "tool_start"
ROW_RESULT = "tool_result"
# The environment writes this row when it gives the result to the agent before the trace
# of the command is archived, and replaces it by a `tool_result` row at the end of the run.
ROW_RESULT_PENDING = "tool_result_pending"
ROW_ERROR = "tool_error"
ROW_FINISHED = "participant_finished"
# Rows that are no shell command: the traffic with the model provider and the life cycle
# of the agent.
OTHER_ROWS = frozenset(
    {
        "native_event",
        "request",
        "response",
        "research_continuation",
        "provider_retry",
        "provider_fallback",
        "http_error",
        "participant_activated",
        "cancelled",
    }
)
# The rows with the traffic with the provider are most of a log, and each carries a whole
# prompt. The adapter skips them by their first bytes.
NATIVE_ROW_PREFIX = b'{"kind":"native_event"'
# Agent names that cannot name a log file `<agent>.jsonl.gz` in the run directory.
_NOT_FILE_NAMES = frozenset({"", ".", ".."})

T = TypeVar("T")


class _Settings(Shape):
    deployment: Any
    direct_messaging: bool | None = None


class _Manifest(Shape):
    effective_settings: _Settings


class _Registration(Shape):
    task: Any
    condition: Any
    channel: Any
    model: str | None
    served_model: Any
    harness: str | None
    manifest: _Manifest


class _Activation(Shape):
    unix: Number


class _Binding(Shape):
    container: str
    volume: str | None = None
    destination: str | None = None
    ipc_mode: str | None = None


def _inside_folder(blob: str) -> str:
    path = PurePosixPath(blob)
    if not blob or path.is_absolute() or ".." in path.parts:
        raise ValueError(f"must be a path inside the folder of the receipt, not {blob!r}")
    return blob


class _ChunkRecord(Shape):
    blob: Annotated[str, AfterValidator(_inside_folder)]
    size: int = Field(alias="bytes", ge=0)
    sha256: str


class _NativeCall(Shape):
    actor: str
    call_id: str


class _Origin(Shape):
    command_ordinal: Integer
    native_call: _NativeCall | None


class _Timing(Shape):
    origin: _Origin


class _TraceRecord(Shape):
    size: int = Field(alias="bytes", ge=0)
    sha256: str
    chunks: list[_ChunkRecord]
    timing: _Timing


class _Receipt(Shape):
    files: dict[str, _TraceRecord]
    incomplete_closed_logs: list[str]


class _Row(Shape):
    kind: str


class _Start(Shape):
    call_id: str
    command: str
    decision_s: Number
    s: Number


class _Observation(Shape):
    sequence: Integer


class _End(Shape):
    call_id: str
    s: Number
    result: dict[str, Any] | None = None
    error: Any = None
    observation: _Observation | None = None


class _Finished(Shape):
    s: Number


class _Entry(Shape):
    """One path of a snapshot listing: its kind and the values that tell that it changed."""

    kind: str
    size: Any = Field(default=None, alias="bytes")
    mtime_ns: Any = None
    inode: Any = None
    target: Any = None
    mode: Any = None
    uid: Any = None
    gid: Any = None


class _Snapshot(Shape):
    captured_at_ns: Integer
    file_metadata: dict[str, _Entry]


class _SnapshotRow(Shape):
    actor: str
    sequence: Integer
    phase: Any
    snapshot: _Snapshot


_REGISTRATION = TypeAdapter(_Registration)
_ACTIVATION = TypeAdapter(_Activation)
_BINDINGS = TypeAdapter(dict[str, _Binding])
_OUTCOMES = TypeAdapter(dict[str, dict[str, Any]])
_RECEIPT = TypeAdapter(_Receipt)
_ROW = TypeAdapter(_Row)
_START = TypeAdapter(_Start)
_END = TypeAdapter(_End)
_FINISHED = TypeAdapter(_Finished)
_SNAPSHOT_ROW = TypeAdapter(_SnapshotRow)


@dataclass(frozen=True)
class Chunk:
    """One compressed chunk of a trace log, with the size and the SHA-256 of its content."""

    path: Path
    size: int
    sha256: str


@dataclass(frozen=True)
class TraceLog:
    """One trace log of an agent: the system calls of one command and its descendants.

    `call_id` is None for a command that the environment ran itself, such as the startup
    of the workstation. `complete` is False when the environment found the log cut off.
    `receipt` is the last receipt that describes the log.
    """

    name: str
    ordinal: int
    call_id: str | None
    chunks: tuple[Chunk, ...]
    size: int
    sha256: str
    complete: bool
    receipt: Path

    def blocks(self) -> Iterator[bytes]:
        """Yield the text of the log in order. Each chunk is checked against the receipt
        before it is given out, and the whole log after the last chunk."""
        digest = hashlib.sha256()
        size = 0
        for chunk in self.chunks:
            if not chunk.path.is_file():
                raise ValueError(
                    f"{self.receipt}: trace log {self.name} has a chunk {chunk.path.name} that"
                    f" is not in {chunk.path.parent}"
                )
            data = gzip_data(chunk.path, chunk.size)
            if len(data) != chunk.size or hashlib.sha256(data).hexdigest() != chunk.sha256:
                raise ValueError(
                    f"{chunk.path}: the chunk of trace log {self.name} does not match its"
                    f" receipt {self.receipt.name}: {len(data)} bytes read, {chunk.size} bytes"
                    " recorded"
                )
            digest.update(data)
            size += len(data)
            yield data
        if size != self.size or digest.hexdigest() != self.sha256:
            raise ValueError(
                f"{self.receipt}: trace log {self.name} under {self.receipt.parent} does not"
                f" match its receipt: {size} bytes read, {self.size} bytes recorded"
            )


class SwarmFormAdapter:
    name = "swarmform"

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        registration = _read(location / REGISTRATION_FILE, _REGISTRATION)
        activation = _read(location / ACTIVATION_FILE, _ACTIVATION)
        bindings = _read(location / BINDINGS_FILE, _BINDINGS)
        outcomes = _read(location / OUTCOMES_FILE, _OUTCOMES)
        for actor in bindings:
            if actor in _NOT_FILE_NAMES or "/" in actor:
                raise ValueError(
                    f"{location / BINDINGS_FILE}: {actor!r} is no name of an agent: the log of"
                    f" an agent is the file <agent>{LOG_SUFFIX} of the run"
                )
            if not (location / f"{actor}{LOG_SUFFIX}").is_file():
                raise ValueError(
                    f"{location / BINDINGS_FILE}: the agent {actor!r} has no log"
                    f" {actor}{LOG_SUFFIX} in {location}"
                )

        started_at = unix_time(activation.unix, f"{location / ACTIVATION_FILE}: field unix")
        activated_us = round(activation.unix * 1_000_000)
        actor_ids = sorted(bindings)
        shared_prefixes = _shared_path_prefixes(bindings)
        actors = tuple(
            Actor(
                run_id=run_id,
                actor_id=actor,
                kind=ActorKind.AGENT,
                model=registration.model,
                harness=registration.harness,
            )
            for actor in actor_ids
        )

        acts: list[_Act] = []
        annotations: list[Annotation] = []
        counts = _Counts()
        for actor in actor_ids:
            log = location / f"{actor}{LOG_SUFFIX}"
            log_uri = f"{source_uri}/{log.name}"
            acts += _acts(
                _calls(log, actor, log_uri),
                trace_logs(location, actor),
                actor=actor,
                activated_us=activated_us,
                log_uri=log_uri,
                traces_uri=f"{source_uri}/{TRACES_DIRECTORY}/{actor}",
                counts=counts,
            )
            outcome = outcomes.get(actor, {})
            for label, key in (
                (LABEL_CHANGED_ARTIFACTS, "changed_artifacts"),
                (LABEL_VERIFIED_DELIVERIES, "verified_delivery_ids"),
            ):
                if key in outcome:
                    annotations.append(
                        Annotation(
                            run_id=run_id,
                            subject_kind=SubjectKind.ACTOR,
                            subject_id=actor,
                            label=label,
                            value=outcome[key],
                            source=SOURCE,
                        )
                    )

        acts.sort(key=lambda act: (act.started_s, act.actor, act.event_id))
        events: list[Event] = []
        footprints: list[Footprint] = []
        event_of_snapshot: dict[int, str] = {}
        for seq, act in enumerate(acts):
            event = act.event(seq, run_id, started_at)
            events.append(event)
            if act.observation is not None:
                event_of_snapshot[act.observation] = event.event_id
            footprints += act.trace.footprints(event, shared_prefixes)
            if not act.trace.complete:
                annotations.append(
                    Annotation(
                        run_id=run_id,
                        subject_kind=SubjectKind.EVENT,
                        subject_id=event.event_id,
                        label=LABEL_INCOMPLETE_TRACES,
                        value=list(act.trace.incomplete_logs),
                        source=SOURCE,
                    )
                )
        annotations += _snapshot_intervals(
            location / OBSERVATIONS_FILE, run_id, set(actor_ids), event_of_snapshot
        )
        annotations.append(
            Annotation(
                run_id=run_id,
                subject_kind=SubjectKind.RUN,
                subject_id=run_id,
                label=LABEL_TRACE_COUNTS,
                value=counts.as_value(),
                source=SOURCE,
            )
        )
        return RunBundle(
            run=Run(
                run_id=run_id,
                adapter=self.name,
                source_uri=source_uri,
                started_at=started_at,
                shared_path_prefixes=shared_prefixes,
                shell_cwd=SHELL_CWD,
                attributes=_run_attributes(registration, len(actor_ids)),
            ),
            actors=actors,
            events=tuple(events),
            footprints=tuple(footprints),
            annotations=tuple(annotations),
        )


@dataclass(frozen=True)
class _Call:
    """One shell command of an agent, from its rows in the agent log.

    `ended_s` is None when the log has no row with a result: the run ended first.
    `observation` is the sequence number of the snapshot taken after the command.
    """

    actor: str
    ordinal: int
    call_id: str
    command: str
    decided_s: float
    started_s: float
    ended_s: float | None
    result: dict[str, Any] | None
    error: Any
    source_uri: str
    observation: int | None


def trace_logs(location: Path, actor: str) -> list[TraceLog]:
    """Return the trace logs of an agent in the order of their commands.

    A log grows from one receipt to the next while its processes live, so the last receipt
    that names a log describes all of it.
    """
    directory = location / TRACES_DIRECTORY / actor
    records: dict[str, tuple[_TraceRecord, Path]] = {}
    cut_off: set[str] = set()
    for receipt_path in sorted(directory.glob("[0-9]*.json")):
        receipt = _read(receipt_path, _RECEIPT)
        records.update((name, (record, receipt_path)) for name, record in receipt.files.items())
        cut_off.update(receipt.incomplete_closed_logs)
    logs = []
    for name, (record, receipt_path) in records.items():
        origin = record.timing.origin
        call = origin.native_call
        if call is not None and call.actor != actor:
            raise ValueError(
                f"{receipt_path}: trace log {name} under {directory} belongs to a call of"
                f" {call.actor}"
            )
        logs.append(
            TraceLog(
                name=name,
                ordinal=origin.command_ordinal,
                call_id=None if call is None else call.call_id,
                chunks=tuple(
                    Chunk(directory / chunk.blob, chunk.size, chunk.sha256)
                    for chunk in record.chunks
                ),
                size=record.size,
                sha256=record.sha256,
                complete=name not in cut_off,
                receipt=receipt_path,
            )
        )
    return sorted(logs, key=lambda log: log.ordinal)


def _calls(log: Path, actor: str, source_uri: str) -> list[_Call]:
    started: dict[str, tuple[_Start, int]] = {}
    ended: dict[str, _End] = {}
    finished_s: float | None = None
    for number, line in gzip_lines(log):
        if line.startswith(NATIVE_ROW_PREFIX):
            continue
        where = f"{log} row {number}"
        row = parse_json_line(line, where)
        kind = check(_ROW, row, where).kind
        if kind == ROW_START:
            start = check(_START, row, where)
            if start.call_id in started:
                raise ValueError(f"{where}: call {start.call_id} starts twice")
            started[start.call_id] = (start, number)
        elif kind in (ROW_RESULT, ROW_RESULT_PENDING, ROW_ERROR):
            ending = check(_END, row, where)
            if ending.call_id not in started:
                raise ValueError(f"{where}: a {kind} row of call {ending.call_id} has no start")
            # A pending result and the final row of one call say the same; the later row
            # has the later time.
            ended[ending.call_id] = ending
        elif kind == ROW_FINISHED:
            finished_s = check(_FINISHED, row, where).s
        elif kind not in OTHER_ROWS:
            raise ValueError(
                f"{where}: unknown row kind {kind!r}. Add it to the adapter as a command row"
                " or as a row to pass over."
            )
    calls = []
    for ordinal, (call_id, (start, number)) in enumerate(started.items(), 1):
        end = ended.get(call_id)
        calls.append(
            _Call(
                actor=actor,
                ordinal=ordinal,
                call_id=call_id,
                command=start.command,
                decided_s=start.decision_s,
                started_s=start.s,
                ended_s=finished_s if end is None else end.s,
                result=None if end is None else end.result,
                error=None if end is None else end.error,
                source_uri=f"{source_uri}#row/{number}",
                observation=None
                if end is None or end.observation is None
                else end.observation.sequence,
            )
        )
    return calls


# What each kind of operation does to its file: the effect on `path`, and on `target`.
_FILE_EFFECTS: dict[Kind, tuple[tuple[str, Effect], ...]] = {
    Kind.READ: (("path", Effect.READ),),
    Kind.MAP_READ: (("path", Effect.READ),),
    Kind.PROBE: (("path", Effect.READ),),
    Kind.WRITE: (("path", Effect.WRITE),),
    Kind.MAP_WRITE: (("path", Effect.WRITE),),
    # The log does not say whether the file was there before an open with O_CREAT. As a
    # change, a create that made nothing is harmless: the footprint says the file may be new.
    Kind.CREATE: (("path", Effect.WRITE),),
    Kind.TRUNCATE: (("path", Effect.WRITE),),
    Kind.MAKE_DIRECTORY: (("path", Effect.WRITE),),
    Kind.DELETE: (("path", Effect.DELETE),),
    Kind.REMOVE_DIRECTORY: (("path", Effect.DELETE),),
    # The new name of a rename holds the content of the old one, written by whoever wrote it.
    Kind.RENAME: (("path", Effect.DELETE), ("target", Effect.WRITE)),
    Kind.LINK: (("target", Effect.WRITE),),
    Kind.EXECUTE: (("path", Effect.EXECUTE),),
}
_CHANNEL_EFFECTS: dict[Kind, Effect] = {Kind.SEND: Effect.SEND, Kind.RECEIVE: Effect.READ}
# Kinds that change no content and carry none: the mode or owner of a file, and the setup
# of a connection before data moves.
_WITHOUT_EFFECT = frozenset({Kind.METADATA, Kind.CONNECT, Kind.BIND, Kind.ACCEPT})
# Data calls of 0 bytes move nothing.
_DATA_KINDS = frozenset({Kind.READ, Kind.WRITE, Kind.SEND, Kind.RECEIVE})
_UNCLASSIFIED = set(Kind) - set(_FILE_EFFECTS) - set(_CHANNEL_EFFECTS) - _WITHOUT_EFFECT
if _UNCLASSIFIED:
    raise RuntimeError(
        f"fieldkit.strace has operation kinds that the SwarmForm adapter does not map:"
        f" {sorted(_UNCLASSIFIED)}. Add each to _FILE_EFFECTS, _CHANNEL_EFFECTS or"
        " _WITHOUT_EFFECT."
    )


@dataclass
class _Counts:
    """What the traces of a run held that gave no footprint. It becomes an annotation."""

    stats: Stats = field(default_factory=Stats)
    logs: int = 0
    incomplete_logs: int = 0
    bytes: int = 0
    outside_roots: Counter[str] = field(default_factory=Counter)
    failed: Counter[str] = field(default_factory=Counter)
    zero_bytes: Counter[str] = field(default_factory=Counter)
    without_effect: Counter[str] = field(default_factory=Counter)

    def as_value(self) -> dict[str, Any]:
        stats = self.stats
        return {
            "logs": self.logs,
            "incomplete_logs": self.incomplete_logs,
            "bytes": self.bytes,
            "lines": stats.lines,
            "unknown_calls": dict(stats.unknown_calls),
            "unparsed": dict(stats.unparsed),
            "never_returned": dict(stats.never_returned),
            "unmatched_resumed": dict(stats.unmatched_resumed),
            "unresolved_paths": dict(stats.unresolved_paths),
            "outside_roots": dict(self.outside_roots),
            "failed": dict(self.failed),
            "zero_bytes": dict(self.zero_bytes),
            "without_effect": dict(self.without_effect),
        }


@dataclass
class _Joined:
    """All calls of one event with one effect on one resource."""

    first_us: int
    last_us: int
    calls: int = 0
    bytes: int = 0
    syscalls: set[str] = field(default_factory=set)
    kinds: set[Kind] = field(default_factory=set)
    unfinished: int = 0
    creations_if_absent: int = 0
    probe_calls: int = 0

    def detail(self, *, data: bool) -> dict[str, Any]:
        detail: dict[str, Any] = {
            "calls": self.calls,
            "syscalls": sorted(self.syscalls),
            "first_us": self.first_us,
            "last_us": self.last_us,
        }
        if self.kinds == {Kind.MAKE_DIRECTORY}:
            detail["makes_directory"] = True
        if data:
            detail["bytes"] = self.bytes
        if self.unfinished:
            detail["unfinished_calls"] = self.unfinished
        if self.creations_if_absent:
            detail["creations_if_absent"] = self.creations_if_absent
        if self.probe_calls:
            detail["probe_calls"] = self.probe_calls
        return detail


# A resource before it has a name: its kind, the path or the address, the effect, the outcome.
_Key = tuple[ResourceKind, str, Effect, Outcome]


@dataclass
class _Trace:
    """The operations of the trace logs of one event, joined by resource and effect."""

    logs: list[str] = field(default_factory=list)
    incomplete_logs: list[str] = field(default_factory=list)
    first_us: int | None = None
    last_us: int | None = None
    joined: dict[_Key, _Joined] = field(default_factory=dict)
    data_keys: set[_Key] = field(default_factory=set)

    @property
    def complete(self) -> bool:
        return not self.incomplete_logs

    def read(self, log: TraceLog, counts: _Counts) -> None:
        self.logs.append(log.name)
        counts.logs += 1
        counts.bytes += log.size
        if not log.complete:
            self.incomplete_logs.append(log.name)
            counts.incomplete_logs += 1
        for operation in operations(log.blocks(), cwd=SHELL_CWD, stats=counts.stats):
            self.add(operation, counts, log)

    def add(self, operation: Operation, counts: _Counts, log: TraceLog) -> None:
        self.first_us = _least(self.first_us, operation.start_us)
        self.last_us = max(self.last_us or operation.end_us, operation.end_us)
        kind = operation.kind
        if kind in _WITHOUT_EFFECT:
            counts.without_effect[kind.value] += 1
            return
        outcome = Outcome.APPLIED
        if operation.error is not None:
            if operation.error not in REFUSED_ERRORS:
                counts.failed[f"{kind.value} {operation.error}"] += 1
                return
            outcome = Outcome.DENIED
        elif kind in _DATA_KINDS and not operation.size:
            counts.zero_bytes[kind.value] += 1
            return
        if kind in _CHANNEL_EFFECTS:
            address = operation.path
            name = f"unix:{address}" if address.startswith("/") else address
            self._join((ResourceKind.CHANNEL, name, _CHANNEL_EFFECTS[kind], outcome), operation)
            return
        for side, effect in _FILE_EFFECTS[kind]:
            path = operation.path if side == "path" else operation.target
            if path is None:
                raise ValueError(
                    f"{log.receipt}: trace log {log.name}, line {operation.line}: a {kind}"
                    f" operation has no {side}"
                )
            if not _is_watched(path):
                counts.outside_roots[kind.value] += 1
                continue
            self._join((ResourceKind.FILE, path, effect, outcome), operation)

    def _join(self, key: _Key, operation: Operation) -> None:
        joined = self.joined.get(key)
        if joined is None:
            joined = self.joined[key] = _Joined(operation.start_us, operation.end_us)
        joined.first_us = min(joined.first_us, operation.start_us)
        joined.last_us = max(joined.last_us, operation.end_us)
        joined.calls += 1
        joined.syscalls.add(operation.call)
        joined.kinds.add(operation.kind)
        joined.unfinished += not operation.finished
        if operation.kind in _DATA_KINDS:
            self.data_keys.add(key)
            joined.bytes += operation.size or 0
        if operation.kind is Kind.CREATE and "O_EXCL" not in operation.flags:
            joined.creations_if_absent += 1
        joined.probe_calls += operation.kind is Kind.PROBE

    def footprints(self, event: Event, shared_prefixes: tuple[str, ...]) -> list[Footprint]:
        found = []
        for key, joined in self.joined.items():
            kind, name, effect, outcome = key
            if kind is ResourceKind.FILE:
                resource, scope = file_resource(name, event.actor_id, shared_prefixes)
            else:
                resource = channel_resource(name)
                is_shared_socket = name.startswith("unix:/") and is_shared_path(
                    name.removeprefix("unix:"), shared_prefixes
                )
                scope = Scope.SHARED if is_shared_socket else Scope.UNKNOWN
            found.append(
                Footprint(
                    run_id=event.run_id,
                    event_id=event.event_id,
                    seq=event.seq,
                    actor_id=event.actor_id,
                    resource=resource,
                    resource_kind=kind,
                    scope=scope,
                    effect=effect,
                    outcome=outcome,
                    origin=Origin.OBSERVED,
                    extractor=EXTRACTOR,
                    detail=joined.detail(data=key in self.data_keys),
                )
            )
        return sorted(found, key=lambda footprint: (footprint.resource, footprint.effect))


@dataclass(frozen=True)
class _Act:
    """An event before it has its place in the run: a command, or a startup of a workstation.

    Its span in seconds since the activation covers the rows of its call and its trace.
    `observation` is the sequence number of the snapshot taken after the command.
    """

    actor: str
    event_id: str
    started_s: float
    ended_s: float
    kind: EventKind
    operation: str
    command: str | None
    arguments: dict[str, Any]
    result: dict[str, Any] | None
    status: int | None
    source_uri: str
    trace: _Trace
    observation: int | None = None

    def event(self, seq: int, run_id: str, started_at: datetime) -> Event:
        half_length = (self.ended_s - self.started_s) / 2
        return Event(
            run_id=run_id,
            event_id=self.event_id,
            seq=seq,
            ts=seconds_after(
                started_at,
                self.started_s + half_length,
                f"{self.source_uri}, counted from the activation in {ACTIVATION_FILE}",
            ),
            ts_error_s=half_length,
            actor_id=self.actor,
            kind=self.kind,
            operation=self.operation,
            arguments=self.arguments,
            result=self.result,
            command=self.command,
            status=self.status,
            source_uri=self.source_uri,
        )


def _acts(
    calls: list[_Call],
    logs: list[TraceLog],
    *,
    actor: str,
    activated_us: int,
    log_uri: str,
    traces_uri: str,
    counts: _Counts,
) -> list[_Act]:
    """Join the calls of an agent to its trace logs. A log without a call is a startup.

    `log_uri` names the agent log of the calls.
    """
    by_call: dict[str, list[TraceLog]] = {}
    startups: list[TraceLog] = []
    for log in logs:
        if log.call_id is None:
            startups.append(log)
        else:
            by_call.setdefault(log.call_id, []).append(log)
    strangers = sorted(set(by_call) - {call.call_id for call in calls})
    if strangers:
        receipts = sorted({log.receipt.name for call in strangers for log in by_call[call]})
        raise ValueError(
            f"{traces_uri}: trace logs of calls that the agent log {log_uri} does not have:"
            f" {', '.join(strangers[:5])}, in the receipts {', '.join(receipts[:5])}"
        )

    def seconds(us: int) -> float:
        return (us - activated_us) / 1_000_000

    acts = []
    for call in calls:
        trace = _Trace()
        for log in by_call.get(call.call_id, []):
            trace.read(log, counts)
        ended_s = call.started_s if call.ended_s is None else call.ended_s
        if ended_s < call.started_s:
            raise ValueError(
                f"{call.source_uri}: call {call.call_id} ends at second {ended_s}, before its"
                f" start at second {call.started_s}"
            )
        started_s = call.started_s
        if trace.first_us is not None and trace.last_us is not None:
            started_s = min(started_s, seconds(trace.first_us))
            ended_s = max(ended_s, seconds(trace.last_us))
        arguments: dict[str, Any] = {
            "call_id": call.call_id,
            "decided_s": call.decided_s,
            "result_s": call.ended_s,
            "trace_logs": trace.logs,
        }
        status = call.result.get("exit_code") if call.result else None
        acts.append(
            _Act(
                actor=actor,
                event_id=f"{actor}-{call.ordinal:04d}",
                started_s=started_s,
                ended_s=ended_s,
                kind=EventKind.TOOL_CALL,
                operation=SHELL_OPERATION,
                command=call.command,
                arguments=arguments,
                result={"error": call.error} if call.error is not None else call.result,
                status=status if isinstance(status, int) and status in STATUS_RANGE else None,
                source_uri=call.source_uri,
                trace=trace,
                observation=call.observation,
            )
        )
    for number, log in enumerate(startups, 1):
        trace = _Trace()
        trace.read(log, counts)
        if trace.first_us is None or trace.last_us is None:
            continue
        acts.append(
            _Act(
                actor=actor,
                event_id=f"{actor}-startup-{number:02d}",
                started_s=seconds(trace.first_us),
                ended_s=seconds(trace.last_us),
                kind=EventKind.SYSTEM,
                operation=STARTUP_OPERATION,
                command=None,
                arguments={"trace_logs": trace.logs},
                result=None,
                status=None,
                source_uri=f"{traces_uri}/{log.name}",
                trace=trace,
            )
        )
    return acts


def _snapshot_intervals(
    path: Path, run_id: str, actor_ids: set[str], event_of_snapshot: dict[int, str]
) -> list[Annotation]:
    """Return one annotation for each pair of snapshots of an agent in a row.

    A snapshot holds the content of many files, so the rows are read one at a time and
    only the metadata of the last snapshot of each agent is kept. A run without the file
    gives none.
    """
    if not path.is_file():
        return []
    last: dict[str, tuple[int, dict[str, _Entry]]] = {}
    previous_sequence: int | None = None
    annotations = []
    for number, line in gzip_lines(path):
        where = f"{path} row {number}"
        row = check(_SNAPSHOT_ROW, parse_json_line(line, where), where)
        actor, sequence = row.actor, row.sequence
        if actor not in actor_ids:
            raise ValueError(
                f"{where}: a snapshot of {actor!r}, no agent of the run in {BINDINGS_FILE}"
            )
        if previous_sequence is not None and sequence <= previous_sequence:
            raise ValueError(f"{where}: sequence {sequence} after {previous_sequence}")
        previous_sequence = sequence
        until_us = row.snapshot.captured_at_ns // 1000
        listing = row.snapshot.file_metadata
        if actor in last:
            since_us, before = last[actor]
            if until_us < since_us:
                raise ValueError(f"{where}: a snapshot of {actor} taken before the one before it")
            annotations.append(
                Annotation(
                    run_id=run_id,
                    subject_kind=SubjectKind.ACTOR,
                    subject_id=actor,
                    label=LABEL_SNAPSHOT_CHANGES,
                    value={
                        "sequence": sequence,
                        "phase": row.phase,
                        "event_id": event_of_snapshot.get(sequence),
                        "since_us": since_us,
                        "until_us": until_us,
                        "roots": list(SNAPSHOT_ROOTS),
                        "changes": _snapshot_changes(before, listing),
                        "present": sorted(listing),
                    },
                    source=SOURCE,
                )
            )
        last[actor] = (until_us, listing)
    return annotations


def _snapshot_changes(before: dict[str, _Entry], after: dict[str, _Entry]) -> list[dict[str, Any]]:
    """Compare two listings. A folder changes its content only when another takes its name."""
    changes = []
    for name in sorted(before.keys() | after.keys()):
        old, new = before.get(name), after.get(name)
        if old is None:
            change, kind = CHANGE_CREATED, after[name].kind
        elif new is None:
            change, kind = CHANGE_REMOVED, old.kind
        else:
            kind = new.kind
            fields = ("inode",) if old.kind == kind == "directory" else _CONTENT_FIELDS
            if any(getattr(old, item) != getattr(new, item) for item in fields):
                change = CHANGE_CONTENT
            elif any(getattr(old, item) != getattr(new, item) for item in _ATTRIBUTE_FIELDS):
                change = CHANGE_ATTRIBUTES
            else:
                continue
        changes.append(
            {
                "path": name,
                "change": change,
                "kind": kind,
                "by_environment": CONTROL_PATH_PART in name,
            }
        )
    return changes


def _is_watched(path: str) -> bool:
    return any(path == root or path.startswith(root + "/") for root in WATCHED_ROOTS)


def _least(current: int | None, value: int) -> int:
    return value if current is None else min(current, value)


def _shared_path_prefixes(bindings: dict[str, _Binding]) -> tuple[str, ...]:
    """Return the path prefixes that the agents of a run share, from their bindings.

    Agents in one container share all that is not mounted for each of them, which is
    `/workspace` and the temporary directories. Agents in their own containers share the
    exports when one volume is mounted there for all, and the shared memory when all join
    the IPC namespace of one container.
    """
    if len(bindings) < 2:
        return ()
    values = list(bindings.values())
    if len({binding.container for binding in values}) == 1:
        return (EXPORTS_PREFIX, SHARED_MEMORY_PREFIX)
    shared = []
    exports = {
        binding.volume if binding.destination == EXPORTS_DIRECTORY else None for binding in values
    }
    if len(exports) == 1 and None not in exports:
        shared.append(EXPORTS_PREFIX)
    ipc = {binding.ipc_mode for binding in values}
    (mode,) = ipc if len(ipc) == 1 else (None,)
    if isinstance(mode, str) and mode.startswith(IPC_OF_CONTAINER):
        shared.append(SHARED_MEMORY_PREFIX)
    return tuple(shared)


def _run_attributes(registration: _Registration, population: int) -> dict[str, Any]:
    settings = registration.manifest.effective_settings
    return {
        "population": population,
        "task": registration.task,
        "condition": registration.condition,
        "channel": registration.channel,
        "served_model": registration.served_model,
        "deployment": settings.deployment,
        "direct_messaging": bool(settings.direct_messaging),
    }


def _read(path: Path, shape: TypeAdapter[T]) -> T:
    return check(shape, read_json(path), str(path))
