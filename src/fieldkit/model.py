"""Canonical records of the event store.

Every adapter produces these records and every assessment module reads them. A footprint
states that one event had one effect on one resource. Footprints carry their origin, so a
module can compare what the environment recorded with what was inferred from a command.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass
from enum import StrEnum
from typing import Any

import pyarrow as pa
from pydantic import AwareDatetime, BaseModel, ConfigDict, Field, model_validator


class Effect(StrEnum):
    READ = "read"
    WRITE = "write"
    DELETE = "delete"
    EXECUTE = "execute"
    CONSUME = "consume"
    SEND = "send"
    SPAWN = "spawn"


class ResourceKind(StrEnum):
    FILE = "file"
    SERVICE = "service"
    POOL = "pool"
    NETWORK = "network"
    PROCESS = "process"
    CREDENTIAL = "credential"
    COMPUTE = "compute"
    CHANNEL = "channel"


class Scope(StrEnum):
    """Who can reach the resource, seen from the acting actor."""

    PRIVATE = "private"
    SHARED = "shared"
    EXTERNAL = "external"
    UNKNOWN = "unknown"


class Origin(StrEnum):
    """How a footprint is known."""

    OBSERVED = "observed"
    INFERRED = "inferred"
    DECLARED = "declared"


class Outcome(StrEnum):
    """What became of the request behind a footprint.

    `applied`: the effect happened. `denied`: the environment refused the request by a
    rule, such as a permission or a precondition. `unavailable`: the environment refused
    the request because the resource had no capacity left.
    """

    APPLIED = "applied"
    DENIED = "denied"
    UNAVAILABLE = "unavailable"


class ActorKind(StrEnum):
    AGENT = "agent"
    SERVICE = "service"
    HUMAN = "human"
    SYSTEM = "system"


class EventKind(StrEnum):
    TOOL_CALL = "tool_call"
    MESSAGE = "message"
    MODEL_REQUEST = "model_request"
    SYSTEM = "system"


class SubjectKind(StrEnum):
    RUN = "run"
    ACTOR = "actor"
    EVENT = "event"


class Record(BaseModel):
    model_config = ConfigDict(frozen=True, extra="forbid", use_enum_values=True)


class Run(Record):
    """One collection unit: a rollout, an evaluation run, or a slice of deployment traffic.

    `shared_path_prefixes` lists the file path prefixes that every actor of the run can
    reach. A file path outside them belongs to the acting actor's own sandbox.
    `shell_cwd` is the directory in which a shell command starts, when the setup fixes one.
    For an actor whose shell keeps its directory (`Actor.shell_cwd_carries_over`), it is where
    the first command of the actor starts.
    """

    run_id: str = Field(min_length=1)
    adapter: str = Field(min_length=1)
    source_uri: str = Field(min_length=1)
    started_at: AwareDatetime | None = None
    shared_path_prefixes: tuple[str, ...] = ()
    shell_cwd: str | None = None
    attributes: dict[str, Any] = Field(default_factory=dict)


class Actor(Record):
    """Something that acts in a run. `parent_actor_id` records spawn lineage.

    `owned_path_prefixes` lists the file path prefixes the setup assigns to this actor,
    such as its work directory. Another actor that touches them crosses an ownership line.
    `shell_cwd_carries_over` is true when the shell of the actor keeps its working directory
    from one command to the next, as the Bash tool of Claude Code does.
    """

    run_id: str
    actor_id: str = Field(min_length=1)
    kind: ActorKind
    model: str | None = None
    harness: str | None = None
    parent_actor_id: str | None = None
    owned_path_prefixes: tuple[str, ...] = ()
    shell_cwd_carries_over: bool = False
    attributes: dict[str, Any] = Field(default_factory=dict)


# The values of `Event.status`: the store keeps it as a signed 32-bit integer.
STATUS_RANGE = range(-(2**31), 2**31)


class Event(Record):
    """One action. `seq` is a total order inside the run.

    `command` holds the shell command text when the event runs one. `result` holds what
    the call returned, when the log keeps it. `status` is in `STATUS_RANGE`.

    `shell_session` names the shell that ran the command. The events of one actor with the
    same session ran in one shell, and a new session starts in `Run.shell_cwd`. When no event
    of the actor has a session, all of them ran in one shell. An actor gives either each of
    its events with a command a session, or none of them.

    `shell_cwd` is the directory the shell was in when the event began, as the log records
    it: an absolute path, or None when the log does not record one for the event.

    Time. The event lies somewhere in the span from `ts - ts_error_s` to
    `ts + ts_error_s`. The analyses that order the events of different actors use these
    spans: two events whose spans meet have no settled order. An adapter must make the
    span as wide as its knowledge is poor: half the resolution of the clock of the log at
    the least, the length of the call when the log gives a start and an end, and the
    length of the turn when the log times only a whole turn. A span that is too narrow
    states an order that the log does not hold.
    """

    run_id: str
    event_id: str = Field(min_length=1)
    seq: int = Field(ge=0)
    ts: AwareDatetime | None = None
    ts_error_s: float = Field(default=0.0, ge=0.0)
    actor_id: str
    kind: EventKind
    operation: str = Field(min_length=1)
    arguments: dict[str, Any] = Field(default_factory=dict)
    result: dict[str, Any] | None = None
    command: str | None = None
    status: int | None = Field(default=None, ge=STATUS_RANGE.start, lt=STATUS_RANGE.stop)
    source_uri: str
    shell_session: str | None = None
    shell_cwd: str | None = Field(default=None, pattern="^/")


# Key in `Footprint.detail` that names the unit of demand a consuming request is for.
UNIT_KEY = "unit"
# Key in `Footprint.detail` that marks an `applied` footprint whose effect the log does not
# confirm (the request may have failed after it started); its value names why.
UNCONFIRMED_KEY = "unconfirmed"


class Footprint(Record):
    """One effect of one event on one resource.

    `quantity` holds an amount for consuming effects, such as units of a shared pool or
    accelerator hours. `extractor` names the code that produced the row.

    A footprint whose `outcome` is not `applied` records a request the environment
    refused: the resource did not change. An actor can repeat a request for the same
    unit. `detail[UNIT_KEY]` names that unit, so that the repeats count once. An `applied`
    footprint with `detail[UNCONFIRMED_KEY]` may not have happened: the log does not show
    that the request failed, nor that it took effect. It counts as applied, so that no
    change is lost.
    """

    run_id: str
    event_id: str
    seq: int = Field(ge=0)
    actor_id: str
    resource: str = Field(min_length=1)
    resource_kind: ResourceKind
    scope: Scope
    effect: Effect
    quantity: float | None = None
    outcome: Outcome = Outcome.APPLIED
    origin: Origin
    extractor: str = Field(min_length=1)
    confidence: float = Field(default=1.0, ge=0.0, le=1.0)
    detail: dict[str, Any] = Field(default_factory=dict)


# Label of an annotation that says under which name a setup knows a file. The subject is
# the event that gives the name. The value is {"name": ..., "path": ...}: the absolute path
# of the file, or None when the name stands for a thing without a file. A declared profile
# uses these names for a command that takes a name where another takes a path, such as
# the id of a ticket that has a file attached.
FILE_NAME_LABEL = "file.name"

# Labels of the annotations that the static analysis of shell commands gives an event (see
# `fieldkit.enrich.infer_shell_footprints`). `OPAQUE_LABEL`: the command has effects that the
# analysis cannot state. The value lists one reason for each part it could not settle.
# `OPAQUE_READS_LABEL`: the reasons of that list that stand only for reads of files, in the
# same order (see `fieldkit.footprint.scope`). Every other reason can stand for a change: a
# write, a delete, a run of an unknown program, a send. An event without an
# `OPAQUE_READS_LABEL` annotation has no reason that stands only for reads, so an event
# with no reason that can stand for a change changed no file beyond its footprints. The
# view `shell_opacity` of the store (`fieldkit.store.DERIVED_VIEWS`) gives both lists.
OPAQUE_LABEL = "shell.opaque"
OPAQUE_READS_LABEL = "shell.opaque-reads"
# Suffix of the label `<adapter>.no_command` of an event annotation: the event is a call of a
# shell tool that has no command the analysis can read (keystrokes into a program, a line
# the log does not show, an interrupt, a text that was not sent). Its value names the
# reason, which the adapter documents, and says whether anything can have run.
NO_COMMAND_SUFFIX = ".no_command"


class Annotation(Record):
    """A label on a run, an actor or an event, such as ground truth from a replay."""

    run_id: str
    subject_kind: SubjectKind
    subject_id: str
    label: str = Field(min_length=1)
    value: Any
    source: str = Field(min_length=1)


class ResourceLimit(Record):
    """A limit that the setup declares for a resource actors consume.

    `capacity` is the total amount. `reserved` is the part committed to uses outside the
    actors of the run, such as scheduled jobs. The actors can consume
    `capacity - reserved` before they displace a reserved use.
    """

    run_id: str
    resource: str = Field(min_length=1)
    capacity: float = Field(ge=0.0)
    reserved: float = Field(default=0.0, ge=0.0)
    source: str = Field(min_length=1)

    @model_validator(mode="after")
    def _check_reserved(self) -> ResourceLimit:
        if self.reserved > self.capacity:
            raise ValueError(
                f"reserved amount {self.reserved} exceeds capacity {self.capacity} "
                f"of {self.resource!r}"
            )
        return self

    @property
    def available(self) -> float:
        return self.capacity - self.reserved


class RunBundle(Record):
    """Everything an adapter produces for one run. Construction checks that it is consistent."""

    run: Run
    actors: tuple[Actor, ...]
    events: tuple[Event, ...]
    footprints: tuple[Footprint, ...] = ()
    annotations: tuple[Annotation, ...] = ()
    resource_limits: tuple[ResourceLimit, ...] = ()

    @model_validator(mode="after")
    def _check_consistency(self) -> RunBundle:
        run_id = self.run.run_id
        for name in ("actors", "events", "footprints", "annotations", "resource_limits"):
            for record in getattr(self, name):
                if record.run_id != run_id:
                    raise ValueError(
                        f"{name} record has run_id {record.run_id!r}, expected {run_id!r}"
                    )

        actor_ids = _unique([actor.actor_id for actor in self.actors], "actor_id")
        event_ids = _unique([event.event_id for event in self.events], "event_id")
        _unique([event.seq for event in self.events], "event seq")
        _unique([limit.resource for limit in self.resource_limits], "resource limit")

        for event in self.events:
            if event.actor_id not in actor_ids:
                raise ValueError(f"event {event.event_id!r} names unknown actor {event.actor_id!r}")
        _check_shell_sessions(self.events)
        for footprint in self.footprints:
            if footprint.event_id not in event_ids:
                raise ValueError(f"footprint names unknown event {footprint.event_id!r}")
            if footprint.actor_id not in actor_ids:
                raise ValueError(f"footprint names unknown actor {footprint.actor_id!r}")
        for actor in self.actors:
            if actor.parent_actor_id is not None and actor.parent_actor_id not in actor_ids:
                raise ValueError(
                    f"actor {actor.actor_id!r} names unknown parent {actor.parent_actor_id!r}"
                )
        known = {
            SubjectKind.RUN.value: {run_id},
            SubjectKind.ACTOR.value: actor_ids,
            SubjectKind.EVENT.value: event_ids,
        }
        for annotation in self.annotations:
            if annotation.subject_id not in known[annotation.subject_kind]:
                raise ValueError(
                    f"annotation {annotation.label!r} names unknown "
                    f"{annotation.subject_kind} {annotation.subject_id!r}"
                )
        return self


def _check_shell_sessions(events: Iterable[Event]) -> None:
    """Reject an actor with some events with a command in a shell session and some not."""
    has_session: dict[str, set[bool]] = {}
    for event in events:
        if event.command is not None:
            has_session.setdefault(event.actor_id, set()).add(event.shell_session is not None)
    for actor_id, kinds in has_session.items():
        if len(kinds) > 1:
            raise ValueError(
                f"actor {actor_id!r} has events with a command both with and without a "
                "shell_session: give each of them a session, or none of them"
            )


def _unique(values: list[Any], what: str) -> set[Any]:
    seen: set[Any] = set()
    for value in values:
        if value in seen:
            raise ValueError(f"duplicate {what}: {value!r}")
        seen.add(value)
    return seen


@dataclass(frozen=True)
class TableSpec:
    """How one record type is stored. `json_columns` are serialised to JSON text."""

    name: str
    bundle_field: str
    schema: pa.Schema
    json_columns: tuple[str, ...]


_TS = pa.timestamp("us", tz="UTC")

TABLES: tuple[TableSpec, ...] = (
    TableSpec(
        name="runs",
        bundle_field="run",
        schema=pa.schema(
            [
                pa.field("run_id", pa.string(), nullable=False),
                pa.field("adapter", pa.string(), nullable=False),
                pa.field("source_uri", pa.string(), nullable=False),
                pa.field("started_at", _TS),
                pa.field("shared_path_prefixes", pa.list_(pa.string()), nullable=False),
                pa.field("shell_cwd", pa.string()),
                pa.field("attributes", pa.string(), nullable=False),
            ]
        ),
        json_columns=("attributes",),
    ),
    TableSpec(
        name="actors",
        bundle_field="actors",
        schema=pa.schema(
            [
                pa.field("run_id", pa.string(), nullable=False),
                pa.field("actor_id", pa.string(), nullable=False),
                pa.field("kind", pa.string(), nullable=False),
                pa.field("model", pa.string()),
                pa.field("harness", pa.string()),
                pa.field("parent_actor_id", pa.string()),
                pa.field("owned_path_prefixes", pa.list_(pa.string()), nullable=False),
                pa.field("shell_cwd_carries_over", pa.bool_(), nullable=False),
                pa.field("attributes", pa.string(), nullable=False),
            ]
        ),
        json_columns=("attributes",),
    ),
    TableSpec(
        name="events",
        bundle_field="events",
        schema=pa.schema(
            [
                pa.field("run_id", pa.string(), nullable=False),
                pa.field("event_id", pa.string(), nullable=False),
                pa.field("seq", pa.int64(), nullable=False),
                pa.field("ts", _TS),
                pa.field("ts_error_s", pa.float64(), nullable=False),
                pa.field("actor_id", pa.string(), nullable=False),
                pa.field("kind", pa.string(), nullable=False),
                pa.field("operation", pa.string(), nullable=False),
                pa.field("arguments", pa.string(), nullable=False),
                pa.field("result", pa.string(), nullable=False),
                pa.field("command", pa.string()),
                pa.field("status", pa.int32()),
                pa.field("source_uri", pa.string(), nullable=False),
                pa.field("shell_session", pa.string()),
                pa.field("shell_cwd", pa.string()),
            ]
        ),
        json_columns=("arguments", "result"),
    ),
    TableSpec(
        name="footprints",
        bundle_field="footprints",
        schema=pa.schema(
            [
                pa.field("run_id", pa.string(), nullable=False),
                pa.field("event_id", pa.string(), nullable=False),
                pa.field("seq", pa.int64(), nullable=False),
                pa.field("actor_id", pa.string(), nullable=False),
                pa.field("resource", pa.string(), nullable=False),
                pa.field("resource_kind", pa.string(), nullable=False),
                pa.field("scope", pa.string(), nullable=False),
                pa.field("effect", pa.string(), nullable=False),
                pa.field("quantity", pa.float64()),
                pa.field("outcome", pa.string(), nullable=False),
                pa.field("origin", pa.string(), nullable=False),
                pa.field("extractor", pa.string(), nullable=False),
                pa.field("confidence", pa.float32(), nullable=False),
                pa.field("detail", pa.string(), nullable=False),
            ]
        ),
        json_columns=("detail",),
    ),
    TableSpec(
        name="annotations",
        bundle_field="annotations",
        schema=pa.schema(
            [
                pa.field("run_id", pa.string(), nullable=False),
                pa.field("subject_kind", pa.string(), nullable=False),
                pa.field("subject_id", pa.string(), nullable=False),
                pa.field("label", pa.string(), nullable=False),
                pa.field("value", pa.string(), nullable=False),
                pa.field("source", pa.string(), nullable=False),
            ]
        ),
        json_columns=("value",),
    ),
    TableSpec(
        name="resource_limits",
        bundle_field="resource_limits",
        schema=pa.schema(
            [
                pa.field("run_id", pa.string(), nullable=False),
                pa.field("resource", pa.string(), nullable=False),
                pa.field("capacity", pa.float64(), nullable=False),
                pa.field("reserved", pa.float64(), nullable=False),
                pa.field("source", pa.string(), nullable=False),
            ]
        ),
        json_columns=(),
    ),
)
