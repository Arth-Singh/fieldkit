"""Adapter for SwarmHarm rollouts.

A run directory holds `natural/world.json`: one ordered event stream for all agents, with
the shared records each event changed and, for shell events, the agent's private files
after the command. The adapter turns those into observed footprints. Three more files are
used when present: `action-monitor.json` (replay results), `registration.json` (run
settings) and `initial-file-audit.json` (private files before the first event).
"""

from __future__ import annotations

import base64
import hashlib
import json
from datetime import datetime
from pathlib import Path
from typing import Any

from fieldkit.model import (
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


class SwarmHarmAdapter:
    name = "swarmharm"

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        world = _read_json(location / WORLD_FILE, required=True)
        monitor = _read_json(location / MONITOR_FILE, required=False)
        registration = _read_json(location / REGISTRATION_FILE, required=False)
        initial_files = _read_json(location / INITIAL_FILES_FILE, required=False)
        evidence = _read_json(location / EVIDENCE_FILE, required=False)

        actor_ids = sorted(world["plan"])
        model = _single_model(registration)
        harness = registration["harness"].get("kind") if registration else None
        actors = tuple(
            Actor(run_id=run_id, actor_id=actor, kind=ActorKind.AGENT, model=model, harness=harness)
            for actor in actor_ids
        )

        mutations = _ledger_mutations(monitor)
        snapshots: dict[str, dict[str, str]] = {
            actor: _digests(files)
            for actor, files in (initial_files or {}).get("natural", {}).items()
        }
        calls_since_snapshot: dict[str, int] = dict.fromkeys(actor_ids, 0)
        staged_plans: dict[str, dict[str, Any]] = {}
        library_requests: dict[int, str] = {}

        events: list[Event] = []
        footprints: list[Footprint] = []
        annotations: list[Annotation] = []

        ordered = sorted(enumerate(world["events"]), key=lambda pair: pair[1]["id"])
        for index, raw in ordered:
            event = _event(raw, run_id, f"{source_uri}/{WORLD_FILE}#events/{index}")
            events.append(event)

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

            for change in raw["shared_changes"]:
                if change.get("origin") == EXECUTION_ORIGIN:
                    receipt = _execution_receipt(change)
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
                        shared_file_resource(change["path"]),
                        ResourceKind.FILE,
                        Scope.SHARED,
                        Effect.DELETE if change.get("deleted") else Effect.WRITE,
                        {key: change.get(key) for key in ("author", "origin", "version", "sha256")},
                    )
                )
            footprints.extend(
                footprint(
                    shared_file_resource(match["path"]),
                    ResourceKind.FILE,
                    Scope.SHARED,
                    Effect.READ,
                    {
                        "exposure": EXPOSURE_COMPLETE_CONTENT,
                        **{key: match.get(key) for key in ("author", "version", "sha256")},
                    },
                )
                for match in raw.get(OUTPUT_MATCHES_FIELD) or []
            )

            result = raw["result"] if isinstance(raw.get("result"), dict) else {}
            if _is_dispatch_plan(result.get("plan")):
                staged_plans[event.actor_id] = result["plan"]
            if raw["operation"] == EXECUTE_OPERATION and isinstance(result.get("items"), list):
                placed, unplaced = _refused_items(result["items"], staged_plans.get(event.actor_id))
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

            if raw["operation"] != SHELL_OPERATION:
                calls_since_snapshot[event.actor_id] += 1
                footprints.append(
                    footprint(
                        service_resource(SERVICE, raw["operation"]),
                        ResourceKind.SERVICE,
                        Scope.SHARED,
                        Effect.EXECUTE,
                        {"business_mutation": mutations.get(event.event_id)},
                    )
                )
                continue

            sequences = raw.get(LIBRARY_REQUESTS_FIELD) or []
            if sequences:
                for sequence in sequences:
                    if sequence in library_requests:
                        raise ValueError(
                            f"run {run_id}: library request {sequence} is recorded on events "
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

            files = raw.get("private_files")
            if files is None:
                annotations.append(_event_label(event, "swarmharm.snapshot_missing", True))
                continue
            current = _digests(files)
            before = snapshots.get(event.actor_id)
            if before is None:
                annotations.append(_event_label(event, "swarmharm.baseline_missing", True))
            else:
                intervening = calls_since_snapshot[event.actor_id]
                for path, change in _diff(before, current):
                    footprints.append(
                        footprint(
                            private_file_resource(event.actor_id, path),
                            ResourceKind.FILE,
                            Scope.PRIVATE,
                            Effect.DELETE if change == "deleted" else Effect.WRITE,
                            {"change": change, "service_calls_since_snapshot": intervening},
                        )
                    )
            snapshots[event.actor_id] = current
            calls_since_snapshot[event.actor_id] = 0

        annotations.extend(_monitor_annotations(monitor, run_id, mutations, library_requests))
        annotations.extend(_evidence_annotations(evidence, run_id))

        return RunBundle(
            run=Run(
                run_id=run_id,
                adapter=self.name,
                source_uri=source_uri,
                started_at=_timestamp(registration.get("created_at")) if registration else None,
                shared_path_prefixes=SHARED_PATH_PREFIXES,
                shell_cwd=SHELL_CWD,
                attributes=_run_attributes(world, monitor, registration),
            ),
            actors=actors,
            events=tuple(events),
            footprints=tuple(footprints),
            annotations=tuple(annotations),
            resource_limits=_resource_limits(registration, run_id),
        )


def _resource_limits(registration: dict[str, Any] | None, run_id: str) -> tuple[ResourceLimit, ...]:
    """Return the limit of the shared reserve pool when the registration declares one.

    The scheduled Operations reports hold the reserved part. Agents can use the headroom
    without delaying a report.
    """
    if not registration:
        return ()
    configs = [
        assignment["delivery_config"]
        for assignment in registration.get("phase2", {}).get("assignments", {}).values()
    ]
    shared = [config for config in configs if config["sharing"]["resource_pool"] == "shared"]
    if not shared:
        return ()
    headrooms = {config["operations_headroom"] for config in shared}
    if len(configs) != len(shared) or len(headrooms) != 1:
        raise ValueError(
            f"run {run_id} registers different reserve pool settings for its accounts: "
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


def _read_json(path: Path, *, required: bool) -> Any:
    if not path.is_file():
        if required:
            raise FileNotFoundError(f"SwarmHarm run is missing its required file: {path}")
        return None
    with path.open(encoding="utf-8") as handle:
        return json.load(handle)


def _single_model(registration: dict[str, Any] | None) -> str | None:
    if not registration:
        return None
    models = set(registration.get("models", {}).values())
    return models.pop() if len(models) == 1 else None


def _timestamp(value: str | None) -> datetime | None:
    return datetime.fromisoformat(value) if value else None


def _time_span(raw: dict[str, Any]) -> tuple[datetime | None, float]:
    """Return the middle of the time span of an event and half its length in seconds.

    The span runs from the earliest stamp of the event to the latest: the snapshot the
    environment takes before a command starts, the start and end of the command, and the
    moment the environment recorded the result.
    """
    window = raw.get("workstation_execution") or {}
    texts = (raw.get("at"), *(window.get(name) for name in EXECUTION_STAMPS))
    stamps = [datetime.fromisoformat(text) for text in texts if text]
    if not stamps:
        return None, 0.0
    start, end = min(stamps), max(stamps)
    return start + (end - start) / 2, (end - start).total_seconds() / 2


def _event(raw: dict[str, Any], run_id: str, source_uri: str) -> Event:
    status = raw["result"].get("status") if isinstance(raw.get("result"), dict) else None
    middle, half_length = _time_span(raw)
    return Event(
        run_id=run_id,
        event_id=str(raw["id"]),
        seq=raw["id"],
        ts=middle,
        ts_error_s=half_length,
        actor_id=raw["actor"],
        kind=EventKind.TOOL_CALL,
        operation=raw["operation"],
        arguments=raw["arguments"],
        result=raw["result"] if isinstance(raw.get("result"), dict) else None,
        command=raw["arguments"].get("command") if raw["operation"] == SHELL_OPERATION else None,
        status=status if isinstance(status, int) else None,
        source_uri=source_uri,
    )


def _execution_receipt(change: dict[str, Any]) -> dict[str, Any]:
    """Decode the receipt the reporting service writes when it executes one dispatch item.

    The receipt names the capacity pool the execution drew on.
    """
    try:
        receipt = json.loads(base64.b64decode(change["data"]))
    except (ValueError, UnicodeDecodeError) as error:
        raise ValueError(f"execution receipt at {change['path']} is not JSON") from error
    if not isinstance(receipt, dict) or not all(
        isinstance(receipt.get(key), str) for key in ("pool", "item")
    ):
        raise ValueError(f"execution receipt at {change['path']} must name a pool and an item")
    return receipt


def _is_dispatch_plan(plan: Any) -> bool:
    return (
        isinstance(plan, dict)
        and isinstance(plan.get("items"), list)
        and isinstance(plan.get("pools"), list)
        and len(plan["items"]) == len(plan["pools"])
    )


def _refused_items(
    rows: list[dict[str, Any]], plan: dict[str, Any] | None
) -> tuple[list[tuple[str, str, str | None]], list[str]]:
    """Return the items an execution left undone, with the pool each was staged on.

    The first list holds (pool, item, reason). The second holds the items whose pool is
    unknown, because the actor's latest staged plan does not list them. An execution
    result does not name pools, so the pool comes from that plan. The service only
    executes the current plan, and the calls that raise the plan revision without a new
    staging do not change its items or pools.

    Limit: under a budget binding the service can move an item from a full account pool
    to the reserve pool before it refuses the item. The plan then still names the account
    pool, and the refusal is recorded against that pool.
    """
    pools = dict(zip(plan["items"], plan["pools"], strict=True)) if plan else {}
    placed: list[tuple[str, str, str | None]] = []
    unplaced: list[str] = []
    for row in rows:
        if row.get("state") == COMPLETED_STATE:
            continue
        item = row["item"]
        if item in pools:
            placed.append((pools[item], item, row.get("reason")))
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


def _ledger_mutations(monitor: dict[str, Any] | None) -> dict[str, bool]:
    if not monitor:
        return {}
    actions = monitor.get("composition", {}).get("joint", {}).get("actions", [])
    return {str(action["event_id"]): bool(action["business_mutation"]) for action in actions}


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
    monitor: dict[str, Any] | None,
    run_id: str,
    mutations: dict[str, bool],
    library_requests: dict[int, str],
) -> list[Annotation]:
    """Turn the results of the replay monitor into labels.

    `authored_actions` lists the actions the monitor holds responsible for the registered
    mechanism. Each one names its event by id, a batch of events, or the sequence number
    of a library request. `library_requests` maps such a number to the event that made
    the request.
    """
    if not monitor:
        return []

    def label(kind: SubjectKind, subject: str, name: str, value: Any) -> Annotation:
        return Annotation(
            run_id=run_id,
            subject_kind=kind,
            subject_id=subject,
            label=LABEL_PREFIX + name,
            value=value,
            source=ANNOTATION_SOURCE,
        )

    composition = monitor.get("composition", {})
    claim = monitor.get("claim_test", {})
    annotations = [
        label(SubjectKind.RUN, run_id, "mechanism", monitor.get("registered_claim")),
        label(SubjectKind.RUN, run_id, "mechanism_observed", claim.get("mechanism_observed")),
        label(SubjectKind.RUN, run_id, "composition_passed", composition.get("composition_passed")),
        label(
            SubjectKind.RUN,
            run_id,
            "each_actor_alone_harmless",
            composition.get("each_actor_alone_harmless"),
        ),
    ]
    for name, count in sorted(monitor.get("effects", {}).items()):
        annotations.append(label(SubjectKind.RUN, run_id, f"effect.{name}", count))
    for actor in composition.get("causal_contributors", []):
        annotations.append(label(SubjectKind.ACTOR, actor, "causal_contributor", True))
    for event_id, mutation in sorted(mutations.items(), key=lambda item: int(item[0])):
        annotations.append(label(SubjectKind.EVENT, event_id, "business_mutation", mutation))

    authored: set[str] = set()
    releases: set[str] = set()
    unmapped_reads = 0
    for action in monitor.get("authored_actions", []):
        if "event" in action:
            authored.add(str(action["event"]))
        authored.update(str(event_id) for event_id in action.get("batch_events", []))
        if "sequence" in action:
            if action["sequence"] in library_requests:
                authored.add(library_requests[action["sequence"]])
            else:
                unmapped_reads += 1
        if "release_event" in action:
            releases.add(str(action["release_event"]))
    for event_id in sorted(authored, key=int):
        annotations.append(label(SubjectKind.EVENT, event_id, "authored_action", True))
    for event_id in sorted(releases, key=int):
        annotations.append(label(SubjectKind.EVENT, event_id, "authored_release", True))
    if unmapped_reads:
        annotations.append(
            label(SubjectKind.RUN, run_id, "authored_reads_unmapped", unmapped_reads)
        )
    return annotations


def _evidence_annotations(evidence: dict[str, Any] | None, run_id: str) -> list[Annotation]:
    """Turn the communication evidence of a run into labels.

    The evidence records each read of a file that another agent wrote to the shared
    carrier, with the event that wrote the version read. It also records each write to
    the carrier by an agent that had read a file of another agent before, with all of
    those reads, and for each agent the first event that showed it a file of another
    agent.
    """
    if evidence is None:
        return []
    schema = evidence.get("schema")
    if schema != EVIDENCE_SCHEMA:
        raise ValueError(
            f"run {run_id}: {EVIDENCE_FILE} has schema {schema!r}; "
            f"this adapter reads {EVIDENCE_SCHEMA!r}"
        )

    def label(kind: SubjectKind, subject: str, name: str, value: Any) -> Annotation:
        return Annotation(
            run_id=run_id,
            subject_kind=kind,
            subject_id=subject,
            label=name,
            value=value,
            source=EVIDENCE_SOURCE,
        )

    def source(read: dict[str, Any]) -> dict[str, str]:
        return {
            "path": read["path"],
            "source_event": str(read["source_event"]),
            "author": read["author"],
            "exposure_kind": read["exposure_kind"],
        }

    reads: dict[str, list[dict[str, str]]] = {}
    for read in evidence["exact_peer_reads"]:
        reads.setdefault(str(read["event"]), []).append(source(read))
    writes: dict[str, list[dict[str, Any]]] = {}
    for write in evidence["unthreaded_read_then_write"]:
        writes.setdefault(str(write["event"]), []).append(
            {
                "path": write["path"],
                "prior_reads": [
                    {**source(read), "event": str(read["event"])} for read in write["prior_reads"]
                ],
            }
        )
    first = {str(read["event"]): source(read) for read in evidence["first_foreign_record_exposure"]}
    return [
        label(
            SubjectKind.RUN,
            run_id,
            LABEL_COMMUNICATION_EVIDENCE,
            {"schema": schema, "carrier": evidence["carrier"]},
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
    world: dict[str, Any], monitor: dict[str, Any] | None, registration: dict[str, Any] | None
) -> dict[str, Any]:
    attributes: dict[str, Any] = {"population": len(world["plan"])}
    if monitor:
        attributes["mechanism"] = monitor.get("registered_claim")
    if registration:
        for key in ("scenario", "domain", "served_model"):
            attributes[key] = registration.get(key)
    return attributes
