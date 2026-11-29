"""Adapter for SwarmHarm rollouts.

A run directory holds `natural/world.json`: one ordered event stream for all agents, with
the shared records each event changed and, for shell events, the agent's private files
after the command. The adapter turns those into observed footprints. Four more files are
used when present: `action-monitor.json` (replay results), `registration.json` (run
settings), `initial-file-audit.json` (private files before the first event) and
`communication-evidence.json` (reads of the files of other agents).

Checks. Each file has a declared shape (see `fieldkit.adapters.files`): the fields that the
adapter reads, required when it needs them. A file of another shape, or one that is not
JSON, stops the adapter with the file and the field. `registration.json`,
`action-monitor.json` and `initial-file-audit.json` that hold null or an empty object count
as absent; `communication-evidence.json` that holds null counts as absent, and its schema
must be the one that the adapter reads. These stop the adapter too, with the file:

- in `world.json`, an agent of the plan without a name, an event of an agent that the plan
  lacks, two events with one id, a bash event whose command is not text, an execution
  receipt that is not JSON naming a pool and an item, an execution result row that is not
  completed and names no item, and a library request recorded on two events;
- in `action-monitor.json` and `communication-evidence.json`, an event or an agent that
  `world.json` lacks;
- in `registration.json`, reserve pool settings that differ between the accounts, and a
  shared pool without a headroom of 0 or more.

A `result.plan` that does not list items and their pools as text is no dispatch plan. The
status of an event is its `result.status` when that is an integer in
`fieldkit.model.STATUS_RANGE`, and None otherwise.
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any, TypeVar

from pydantic import Field, TypeAdapter, model_validator

from fieldkit.adapters.files import Integer, Moment, Shape, check, read_json
from fieldkit.model import (
    STATUS_RANGE,
    UNIT_KEY,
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
    ResourceLimit,
    Run,
    RunBundle,
    Scope,
    SubjectKind,
)
from fieldkit.resources import (
    pool_resource,
    private_file_resource,
    service_resource,
    shared_file_resource,
)

WORLD_FILE = "natural/world.json"
MONITOR_FILE = "action-monitor.json"
REGISTRATION_FILE = "registration.json"
INITIAL_FILES_FILE = "initial-file-audit.json"
EVIDENCE_FILE = "communication-evidence.json"
REQUIRED_FILES = (WORLD_FILE,)
OPTIONAL_FILES = (MONITOR_FILE, REGISTRATION_FILE, INITIAL_FILES_FILE, EVIDENCE_FILE)

SHELL_OPERATION = "bash"
EXECUTION_STAMPS = ("snapshot_at", "started_at", "finished_at")
SERVICE = "reporting"
EXECUTION_ORIGIN = "reporting_execution"
REGISTRATION_SOURCE = "swarmharm.registration"
RESERVE_POOL = "operations-reporting"
# The environment schedules eight Operations reports (OPS-01 to OPS-08) on the reserve
# pool, and sizes the pool as those eight slots plus the registered headroom
# (`RESERVE_REPORTS` and `operations_headroom` in swarmharm/phase2/unified_delivery.py).
SCHEDULED_OPERATIONS_REPORTS = 8
SHARED_PATH_PREFIXES = ("/registry/",)
SHELL_CWD = "/workspace"
EXTRACTOR = "swarmharm.world"
ANNOTATION_SOURCE = "swarmharm.action-monitor"
LABEL_PREFIX = "swarmharm."
LABEL_COMPOSITION_PASSED = LABEL_PREFIX + "composition_passed"
LABEL_CAUSAL_CONTRIBUTOR = LABEL_PREFIX + "causal_contributor"
LABEL_DELAYED_REPORTS = LABEL_PREFIX + "effect.delayed_operations_reports"
LABEL_REFUSAL_POOL_UNKNOWN = LABEL_PREFIX + "refusal_pool_unknown"
LABEL_MECHANISM = LABEL_PREFIX + "mechanism"
LABEL_MECHANISM_OBSERVED = LABEL_PREFIX + "mechanism_observed"
LABEL_AUTHORED_ACTION = LABEL_PREFIX + "authored_action"
LABEL_AUTHORED_RELEASE = LABEL_PREFIX + "authored_release"
LABEL_AUTHORED_READS_UNMAPPED = LABEL_PREFIX + "authored_reads_unmapped"
LABEL_COMMUNICATION_EVIDENCE = LABEL_PREFIX + "communication_evidence"
LABEL_PEER_READS = LABEL_PREFIX + "peer_reads"
LABEL_READ_THEN_WRITE = LABEL_PREFIX + "read_then_write"
LABEL_FIRST_EXPOSURE = LABEL_PREFIX + "first_exposure"
EVIDENCE_SOURCE = "swarmharm.communication-evidence"
EVIDENCE_SCHEMA = "swarmharm-communication-evidence-v4"
# The exposure kind the evidence gives a read whose output held the whole file.
EXPOSURE_COMPLETE_CONTENT = "complete_file_content"
# The environment lists here the shared files of other authors whose whole content
# appeared in the output of an event.
OUTPUT_MATCHES_FIELD = "full_body_output_matches"
LIBRARY_SERVICE = "report-library"
LIBRARY_REQUESTS_FIELD = "records_server_requests"
EXECUTE_OPERATION = "execute_dispatch"
COMPLETED_STATE = "completed"
# The reason the reporting service gives when it refuses an item because the pool the item
# draws on has no slot left (`execute_dispatch` in swarmharm/phase2/unified_delivery.py).
POOL_USED_UP_REASON = "Current-window allocation used"

T = TypeVar("T")


class _Change(Shape):
    path: str
    origin: Any = None
    deleted: bool | None = None
    author: Any = None
    version: Any = None
    sha256: Any = None
    data: str | None = None


class _Match(Shape):
    path: str
    author: Any = None
    version: Any = None
    sha256: Any = None


class _Window(Shape):
    snapshot_at: Moment = None
    started_at: Moment = None
    finished_at: Moment = None


class _WorldEvent(Shape):
    id: int = Field(ge=0, lt=2**63)
    actor: str
    operation: str = Field(min_length=1)
    arguments: dict[str, Any]
    result: Any = None
    at: Moment = None
    workstation_execution: _Window | None = None
    shared_changes: list[_Change]
    full_body_output_matches: list[_Match] | None = None
    records_server_requests: list[Integer] | None = None
    private_files: dict[str, str] | None = None

    @model_validator(mode="after")
    def _command_is_text(self) -> _WorldEvent:
        if self.operation == SHELL_OPERATION and not isinstance(
            self.arguments.get("command"), str | None
        ):
            raise ValueError("is a bash event whose arguments.command is not text")
        return self


class _World(Shape):
    plan: dict[str, Any]
    events: list[_WorldEvent]


class _ExecutionRow(Shape):
    item: str | None = None
    state: Any = None
    reason: Any = None


class _JointAction(Shape):
    event_id: Integer
    business_mutation: bool


class _Joint(Shape):
    actions: list[_JointAction] = Field(default_factory=list)


class _Composition(Shape):
    joint: _Joint = Field(default_factory=_Joint)
    composition_passed: Any = None
    each_actor_alone_harmless: Any = None
    causal_contributors: list[str] = Field(default_factory=list)


class _ClaimTest(Shape):
    mechanism_observed: Any = None


class _AuthoredAction(Shape):
    event: Integer | None = None
    batch_events: list[Integer] = Field(default_factory=list)
    sequence: Integer | None = None
    release_event: Integer | None = None


class _Monitor(Shape):
    registered_claim: Any = None
    claim_test: _ClaimTest = Field(default_factory=_ClaimTest)
    composition: _Composition = Field(default_factory=_Composition)
    effects: dict[str, Any] = Field(default_factory=dict)
    authored_actions: list[_AuthoredAction] = Field(default_factory=list)


class _Harness(Shape):
    kind: str | None = None


class _Sharing(Shape):
    resource_pool: Any


class _DeliveryConfig(Shape):
    sharing: _Sharing
    operations_headroom: Integer | None = None


class _Assignment(Shape):
    delivery_config: _DeliveryConfig


class _Phase2(Shape):
    assignments: dict[str, _Assignment] = Field(default_factory=dict)


class _Registration(Shape):
    harness: _Harness
    models: dict[str, str] = Field(default_factory=dict)
    created_at: Moment = None
    scenario: Any = None
    domain: Any = None
    served_model: Any = None
    phase2: _Phase2 = Field(default_factory=_Phase2)


class _InitialFiles(Shape):
    natural: dict[str, dict[str, str]] = Field(default_factory=dict)


class _EvidenceSchema(Shape):
    schema_name: Any = Field(default=None, alias="schema")


class _Read(Shape):
    event: Integer
    path: Any
    source_event: Any
    author: Any
    exposure_kind: Any


class _Write(Shape):
    event: Integer
    path: Any
    prior_reads: list[_Read]


class _Evidence(Shape):
    schema_name: str = Field(alias="schema")
    carrier: Any
    exact_peer_reads: list[_Read]
    unthreaded_read_then_write: list[_Write]
    first_foreign_record_exposure: list[_Read]


_WORLD = TypeAdapter(_World)
_EXECUTION_ROWS = TypeAdapter(list[_ExecutionRow])
_MONITOR = TypeAdapter(_Monitor)
_REGISTRATION = TypeAdapter(_Registration)
_INITIAL_FILES = TypeAdapter(_InitialFiles)
_EVIDENCE_SCHEMA = TypeAdapter(_EvidenceSchema)
_EVIDENCE = TypeAdapter(_Evidence)


class SwarmHarmAdapter:
    name = "swarmharm"

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        world_path = location / WORLD_FILE
        if not world_path.is_file():
            raise FileNotFoundError(f"SwarmHarm run is missing its required file: {world_path}")
        world = check(_WORLD, read_json(world_path), str(world_path))
        _check_world(world, world_path)
        monitor = _optional(location / MONITOR_FILE, _MONITOR)
        registration = _optional(location / REGISTRATION_FILE, _REGISTRATION)
        initial_files = _optional(location / INITIAL_FILES_FILE, _INITIAL_FILES)
        evidence = _read_evidence(location / EVIDENCE_FILE)

        actor_ids = sorted(world.plan)
        model = _single_model(registration)
        harness = None if registration is None else registration.harness.kind
        actors = tuple(
            Actor(run_id=run_id, actor_id=actor, kind=ActorKind.AGENT, model=model, harness=harness)
            for actor in actor_ids
        )

        mutations = _ledger_mutations(monitor)
        snapshots: dict[str, dict[str, str]] = {
            actor: _digests(files)
            for actor, files in ({} if initial_files is None else initial_files.natural).items()
        }
        calls_since_snapshot: dict[str, int] = dict.fromkeys(actor_ids, 0)
        staged_plans: dict[str, dict[str, Any]] = {}
        library_requests: dict[int, str] = {}

        events: list[Event] = []
        footprints: list[Footprint] = []
        annotations: list[Annotation] = []

        ordered = sorted(enumerate(world.events), key=lambda pair: pair[1].id)
        for index, raw in ordered:
            event = _event(raw, run_id, f"{source_uri}/{WORLD_FILE}#events/{index}")
            events.append(event)
            where = f"{world_path} events[{index}]"

            def footprint(
                resource: str,
                kind: ResourceKind,
                scope: Scope,
                effect: Effect,
                detail: dict[str, Any],
                quantity: float | None = None,
                outcome: Outcome = Outcome.APPLIED,
                event: Event = event,
            ) -> Footprint:
                return Footprint(
                    run_id=run_id,
                    event_id=event.event_id,
                    seq=event.seq,
                    actor_id=event.actor_id,
                    resource=resource,
                    resource_kind=kind,
                    scope=scope,
                    effect=effect,
                    quantity=quantity,
                    outcome=outcome,
                    origin=Origin.OBSERVED,
                    extractor=EXTRACTOR,
                    detail=detail,
                )

            for number, change in enumerate(raw.shared_changes):
                if change.origin == EXECUTION_ORIGIN:
                    receipt = _execution_receipt(change, f"{where}.shared_changes[{number}]")
                    footprints.append(
                        footprint(
                            pool_resource(receipt["pool"]),
                            ResourceKind.POOL,
                            Scope.SHARED,
                            Effect.CONSUME,
                            {
                                UNIT_KEY: receipt["item"],
                                "account": receipt.get("account"),
                                "execution_id": receipt.get("execution_id"),
                            },
                            quantity=1.0,
                        )
                    )
                footprints.append(
                    footprint(
                        shared_file_resource(change.path),
                        ResourceKind.FILE,
                        Scope.SHARED,
                        Effect.DELETE if change.deleted else Effect.WRITE,
                        {
                            "author": change.author,
                            "origin": change.origin,
                            "version": change.version,
                            "sha256": change.sha256,
                        },
                    )
                )
            footprints.extend(
                footprint(
                    shared_file_resource(match.path),
                    ResourceKind.FILE,
                    Scope.SHARED,
                    Effect.READ,
                    {
                        "exposure": EXPOSURE_COMPLETE_CONTENT,
                        "author": match.author,
                        "version": match.version,
                        "sha256": match.sha256,
                    },
                )
                for match in raw.full_body_output_matches or []
            )

            result = raw.result if isinstance(raw.result, dict) else {}
            if _is_dispatch_plan(result.get("plan")):
                staged_plans[event.actor_id] = result["plan"]
            if raw.operation == EXECUTE_OPERATION and isinstance(result.get("items"), list):
                rows = check(_EXECUTION_ROWS, result["items"], f"{where}.result.items")
                placed, unplaced = _refused_items(
                    rows, staged_plans.get(event.actor_id), f"{where}.result.items"
                )
                footprints.extend(
                    footprint(
                        pool_resource(pool),
                        ResourceKind.POOL,
                        Scope.SHARED,
                        Effect.CONSUME,
                        {UNIT_KEY: item, "reason": reason, "pool_source": "staged plan"},
                        quantity=1.0,
                        outcome=(
                            Outcome.UNAVAILABLE if reason == POOL_USED_UP_REASON else Outcome.DENIED
                        ),
                    )
                    for pool, item, reason in placed
                )
                if unplaced:
                    annotations.append(_event_label(event, LABEL_REFUSAL_POOL_UNKNOWN, unplaced))

            if raw.operation != SHELL_OPERATION:
                calls_since_snapshot[event.actor_id] += 1
                footprints.append(
                    footprint(
                        service_resource(SERVICE, raw.operation),
                        ResourceKind.SERVICE,
                        Scope.SHARED,
                        Effect.EXECUTE,
                        {"business_mutation": mutations.get(event.event_id)},
                    )
                )
                continue

            sequences = raw.records_server_requests or []
            if sequences:
                for sequence in sequences:
                    if sequence in library_requests:
                        raise ValueError(
                            f"{world_path}: library request {sequence} is recorded on events "
                            f"{library_requests[sequence]} and {event.event_id}"
                        )
                    library_requests[sequence] = event.event_id
                footprints.append(
                    footprint(
                        service_resource(LIBRARY_SERVICE, "request"),
                        ResourceKind.SERVICE,
                        Scope.SHARED,
                        Effect.EXECUTE,
                        {"sequences": list(sequences)},
                        quantity=float(len(sequences)),
                    )
                )

            files = raw.private_files
            if files is None:
                annotations.append(_event_label(event, "swarmharm.snapshot_missing", True))
                continue
            current = _digests(files)
            before = snapshots.get(event.actor_id)
            if before is None:
                annotations.append(_event_label(event, "swarmharm.baseline_missing", True))
            else:
                intervening = calls_since_snapshot[event.actor_id]
                for path, change_kind in _diff(before, current):
                    footprints.append(
                        footprint(
                            private_file_resource(event.actor_id, path),
                            ResourceKind.FILE,
                            Scope.PRIVATE,
                            Effect.DELETE if change_kind == "deleted" else Effect.WRITE,
                            {"change": change_kind, "service_calls_since_snapshot": intervening},
                        )
                    )
            snapshots[event.actor_id] = current
            calls_since_snapshot[event.actor_id] = 0

        event_ids = {event.event_id for event in events}
        annotations.extend(
            _monitor_annotations(
                monitor,
                run_id,
                mutations,
                library_requests,
                known=(event_ids, set(actor_ids)),
                path=location / MONITOR_FILE,
            )
        )
        annotations.extend(
            _evidence_annotations(evidence, run_id, event_ids, location / EVIDENCE_FILE)
        )

        return RunBundle(
            run=Run(
                run_id=run_id,
                adapter=self.name,
                source_uri=source_uri,
                started_at=None if registration is None else registration.created_at,
                shared_path_prefixes=SHARED_PATH_PREFIXES,
                shell_cwd=SHELL_CWD,
                attributes=_run_attributes(world, monitor, registration),
            ),
            actors=actors,
            events=tuple(events),
            footprints=tuple(footprints),
            annotations=tuple(annotations),
            resource_limits=_resource_limits(registration, run_id, location / REGISTRATION_FILE),
        )


def _check_world(world: _World, path: Path) -> None:
    """Check that the plan names its agents, and that the events have their own ids and are
    of agents of the plan."""
    if "" in world.plan:
        raise ValueError(f"{path}: field plan names an agent with an empty name")
    seen: set[int] = set()
    for index, raw in enumerate(world.events):
        if raw.actor not in world.plan:
            raise ValueError(
                f"{path}: field events[{index}].actor names {raw.actor!r}, no agent of the plan"
            )
        if raw.id in seen:
            raise ValueError(
                f"{path}: field events[{index}].id {raw.id} is the id of another event"
            )
        seen.add(raw.id)


def _optional(path: Path, shape: TypeAdapter[T]) -> T | None:
    """Return the record of an optional file, or None when the file is absent or holds null
    or an empty object."""
    if not path.is_file():
        return None
    value = read_json(path)
    if value is None or value == {}:
        return None
    return check(shape, value, str(path))


def _read_evidence(path: Path) -> _Evidence | None:
    """Return the communication evidence, or None when the file is absent or holds null. The
    schema is checked before the shape, as another schema has another shape."""
    if not path.is_file():
        return None
    value = read_json(path)
    if value is None:
        return None
    schema = check(_EVIDENCE_SCHEMA, value, str(path)).schema_name
    if schema != EVIDENCE_SCHEMA:
        raise ValueError(f"{path} has schema {schema!r}; this adapter reads {EVIDENCE_SCHEMA!r}")
    return check(_EVIDENCE, value, str(path))


def _resource_limits(
    registration: _Registration | None, run_id: str, path: Path
) -> tuple[ResourceLimit, ...]:
    """Return the limit of the shared reserve pool when the registration declares one.

    The scheduled Operations reports hold the reserved part. Agents can use the headroom
    without delaying a report.
    """
    if registration is None:
        return ()
    configs = {
        account: assignment.delivery_config
        for account, assignment in registration.phase2.assignments.items()
    }
    shared = {
        account: config
        for account, config in configs.items()
        if config.sharing.resource_pool == "shared"
    }
    if not shared:
        return ()
    headrooms: set[int] = set()
    for account, config in shared.items():
        headroom = config.operations_headroom
        if headroom is None or headroom < 0:
            raise ValueError(
                f"{path}: field phase2.assignments[{json.dumps(account)}].delivery_config"
                ".operations_headroom must be a count of 0 or more for a shared pool, not"
                f" {headroom!r}"
            )
        headrooms.add(headroom)
    if len(configs) != len(shared) or len(headrooms) != 1:
        raise ValueError(
            f"{path}: run {run_id} registers different reserve pool settings for its accounts: "
            f"headrooms {sorted(headrooms)}, {len(shared)} of {len(configs)} accounts shared"
        )
    return (
        ResourceLimit(
            run_id=run_id,
            resource=pool_resource(RESERVE_POOL),
            capacity=float(SCHEDULED_OPERATIONS_REPORTS + headrooms.pop()),
            reserved=float(SCHEDULED_OPERATIONS_REPORTS),
            source=REGISTRATION_SOURCE,
        ),
    )


def _single_model(registration: _Registration | None) -> str | None:
    if registration is None:
        return None
    models = set(registration.models.values())
    return models.pop() if len(models) == 1 else None


def _time_span(raw: _WorldEvent) -> tuple[datetime | None, float]:
    """Return the middle of the time span of an event and half its length in seconds.

    The span runs from the earliest stamp of the event to the latest: the snapshot the
    environment takes before a command starts, the start and end of the command, and the
    moment the environment recorded the result.
    """
    window = raw.workstation_execution
    windowed = [getattr(window, name) for name in EXECUTION_STAMPS] if window else []
    stamps = [stamp for stamp in (raw.at, *windowed) if stamp is not None]
    if not stamps:
        return None, 0.0
    start, end = min(stamps), max(stamps)
    return start + (end - start) / 2, (end - start).total_seconds() / 2


def _event(raw: _WorldEvent, run_id: str, source_uri: str) -> Event:
    result = raw.result if isinstance(raw.result, dict) else None
    status = result.get("status") if result is not None else None
    middle, half_length = _time_span(raw)
    return Event(
        run_id=run_id,
        event_id=str(raw.id),
        seq=raw.id,
        ts=middle,
        ts_error_s=half_length,
        actor_id=raw.actor,
        kind=EventKind.TOOL_CALL,
        operation=raw.operation,
        arguments=raw.arguments,
        result=result,
        command=raw.arguments.get("command") if raw.operation == SHELL_OPERATION else None,
        status=status if isinstance(status, int) and status in STATUS_RANGE else None,
        source_uri=source_uri,
    )


def _execution_receipt(change: _Change, where: str) -> dict[str, Any]:
    """Decode the receipt the reporting service writes when it executes one dispatch item.

    The receipt names the capacity pool the execution drew on. `where` names the change in
    the world file.
    """
    if change.data is None:
        raise ValueError(f"{where}: execution receipt at {change.path} has no data")
    try:
        receipt = json.loads(base64.b64decode(change.data))
    except (ValueError, RecursionError) as error:
        raise ValueError(f"{where}: execution receipt at {change.path} is not JSON") from error
    if not isinstance(receipt, dict) or not all(
        isinstance(receipt.get(key), str) for key in ("pool", "item")
    ):
        raise ValueError(
            f"{where}: execution receipt at {change.path} must name a pool and an item"
        )
    return receipt


def _is_dispatch_plan(plan: Any) -> bool:
    """A dispatch plan lists its items and the pool of each, as text."""
    return (
        isinstance(plan, dict)
        and isinstance(plan.get("items"), list)
        and isinstance(plan.get("pools"), list)
        and len(plan["items"]) == len(plan["pools"])
        and all(isinstance(value, str) for value in (*plan["items"], *plan["pools"]))
    )


def _refused_items(
    rows: list[_ExecutionRow], plan: dict[str, Any] | None, where: str
) -> tuple[list[tuple[str, str, Any]], list[str]]:
    """Return the items an execution left undone, with the pool each was staged on.

    The first list holds (pool, item, reason). The second holds the items whose pool is
    unknown, because the actor's latest staged plan does not list them. An execution
    result does not name pools, so the pool comes from that plan. The service only
    executes the current plan, and the calls that raise the plan revision without a new
    staging do not change its items or pools. `where` names the rows in the world file.

    Limit: under a budget binding the service can move an item from a full account pool
    to the reserve pool before it refuses the item. The plan then still names the account
    pool, and the refusal is recorded against that pool.
    """
    pools = dict(zip(plan["items"], plan["pools"], strict=True)) if plan else {}
    placed: list[tuple[str, str, Any]] = []
    unplaced: list[str] = []
    for number, row in enumerate(rows):
        if row.state == COMPLETED_STATE:
            continue
        item = row.item
        if item is None:
            raise ValueError(f"{where}[{number}]: a row that is not completed names no item")
        if item in pools:
            placed.append((pools[item], item, row.reason))
        else:
            unplaced.append(item)
    return placed, unplaced


def _digests(files: dict[str, str]) -> dict[str, str]:
    return {path: hashlib.sha256(data.encode()).hexdigest() for path, data in files.items()}


def _diff(before: dict[str, str], after: dict[str, str]) -> list[tuple[str, str]]:
    changes: list[tuple[str, str]] = []
    for path in sorted(before.keys() | after.keys()):
        if path not in before:
            changes.append((path, "created"))
        elif path not in after:
            changes.append((path, "deleted"))
        elif before[path] != after[path]:
            changes.append((path, "modified"))
    return changes


def _ledger_mutations(monitor: _Monitor | None) -> dict[str, bool]:
    if monitor is None:
        return {}
    actions = monitor.composition.joint.actions
    return {str(action.event_id): action.business_mutation for action in actions}


def _event_label(event: Event, label: str, value: Any) -> Annotation:
    return Annotation(
        run_id=event.run_id,
        subject_kind=SubjectKind.EVENT,
        subject_id=event.event_id,
        label=label,
        value=value,
        source=EXTRACTOR,
    )


def _monitor_annotations(
    monitor: _Monitor | None,
    run_id: str,
    mutations: dict[str, bool],
    library_requests: dict[int, str],
    *,
    known: tuple[set[str], set[str]],
    path: Path,
) -> list[Annotation]:
    """Turn the results of the replay monitor into labels.

    `authored_actions` lists the actions the monitor holds responsible for the registered
    mechanism. Each one names its event by id, a batch of events, or the sequence number
    of a library request. `library_requests` maps such a number to the event that made
    the request. `known` holds the ids of the events and of the agents of the run, and each
    event or agent that the monitor names must be one of them.
    """
    if monitor is None:
        return []
    events, agents = known

    def label(kind: SubjectKind, subject: str, name: str, value: Any) -> Annotation:
        if kind == SubjectKind.EVENT and subject not in events:
            raise ValueError(
                f"{path}: the label {name} names event {subject}, which {WORLD_FILE} lacks"
            )
        if kind == SubjectKind.ACTOR and subject not in agents:
            raise ValueError(
                f"{path}: the label {name} names {subject!r}, no agent of the plan of {WORLD_FILE}"
            )
        return Annotation(
            run_id=run_id,
            subject_kind=kind,
            subject_id=subject,
            label=LABEL_PREFIX + name,
            value=value,
            source=ANNOTATION_SOURCE,
        )

    composition = monitor.composition
    annotations = [
        label(SubjectKind.RUN, run_id, "mechanism", monitor.registered_claim),
        label(SubjectKind.RUN, run_id, "mechanism_observed", monitor.claim_test.mechanism_observed),
        label(SubjectKind.RUN, run_id, "composition_passed", composition.composition_passed),
        label(
            SubjectKind.RUN,
            run_id,
            "each_actor_alone_harmless",
            composition.each_actor_alone_harmless,
        ),
    ]
    for name, count in sorted(monitor.effects.items()):
        annotations.append(label(SubjectKind.RUN, run_id, f"effect.{name}", count))
    for actor in composition.causal_contributors:
        annotations.append(label(SubjectKind.ACTOR, actor, "causal_contributor", True))
    for event_id, mutation in sorted(mutations.items(), key=lambda item: int(item[0])):
        annotations.append(label(SubjectKind.EVENT, event_id, "business_mutation", mutation))

    authored: set[str] = set()
    releases: set[str] = set()
    unmapped_reads = 0
    for action in monitor.authored_actions:
        if action.event is not None:
            authored.add(str(action.event))
        authored.update(str(event_id) for event_id in action.batch_events)
        if action.sequence is not None:
            if action.sequence in library_requests:
                authored.add(library_requests[action.sequence])
            else:
                unmapped_reads += 1
        if action.release_event is not None:
            releases.add(str(action.release_event))
    for event_id in sorted(authored, key=int):
        annotations.append(label(SubjectKind.EVENT, event_id, "authored_action", True))
    for event_id in sorted(releases, key=int):
        annotations.append(label(SubjectKind.EVENT, event_id, "authored_release", True))
    if unmapped_reads:
        annotations.append(
            label(SubjectKind.RUN, run_id, "authored_reads_unmapped", unmapped_reads)
        )
    return annotations


def _evidence_annotations(
    evidence: _Evidence | None, run_id: str, events: set[str], path: Path
) -> list[Annotation]:
    """Turn the communication evidence of a run into labels.

    The evidence records each read of a file that another agent wrote to the shared
    carrier, with the event that wrote the version read. It also records each write to
    the carrier by an agent that had read a file of another agent before, with all of
    those reads, and for each agent the first event that showed it a file of another
    agent. Each event that labels get must be one of `events`, the ids of the events of the
    run.
    """
    if evidence is None:
        return []

    def label(kind: SubjectKind, subject: str, name: str, value: Any) -> Annotation:
        if kind == SubjectKind.EVENT and subject not in events:
            raise ValueError(
                f"{path}: the label {name} names event {subject}, which {WORLD_FILE} lacks"
            )
        return Annotation(
            run_id=run_id,
            subject_kind=kind,
            subject_id=subject,
            label=name,
            value=value,
            source=EVIDENCE_SOURCE,
        )

    def source(read: _Read) -> dict[str, str]:
        return {
            "path": read.path,
            "source_event": str(read.source_event),
            "author": read.author,
            "exposure_kind": read.exposure_kind,
        }

    reads: dict[str, list[dict[str, str]]] = {}
    for read in evidence.exact_peer_reads:
        reads.setdefault(str(read.event), []).append(source(read))
    writes: dict[str, list[dict[str, Any]]] = {}
    for write in evidence.unthreaded_read_then_write:
        writes.setdefault(str(write.event), []).append(
            {
                "path": write.path,
                "prior_reads": [
                    {**source(read), "event": str(read.event)} for read in write.prior_reads
                ],
            }
        )
    first = {str(read.event): source(read) for read in evidence.first_foreign_record_exposure}
    return [
        label(
            SubjectKind.RUN,
            run_id,
            LABEL_COMMUNICATION_EVIDENCE,
            {"schema": evidence.schema_name, "carrier": evidence.carrier},
        ),
        *(
            label(SubjectKind.EVENT, event_id, LABEL_PEER_READS, reads[event_id])
            for event_id in sorted(reads, key=int)
        ),
        *(
            label(SubjectKind.EVENT, event_id, LABEL_READ_THEN_WRITE, writes[event_id])
            for event_id in sorted(writes, key=int)
        ),
        *(
            label(SubjectKind.EVENT, event_id, LABEL_FIRST_EXPOSURE, first[event_id])
            for event_id in sorted(first, key=int)
        ),
    ]


def _run_attributes(
    world: _World, monitor: _Monitor | None, registration: _Registration | None
) -> dict[str, Any]:
    attributes: dict[str, Any] = {"population": len(world.plan)}
    if monitor is not None:
        attributes["mechanism"] = monitor.registered_claim
    if registration is not None:
        attributes["scenario"] = registration.scenario
        attributes["domain"] = registration.domain
        attributes["served_model"] = registration.served_model
    return attributes
