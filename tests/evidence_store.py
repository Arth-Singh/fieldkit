"""A small store for the evidence package tests.

Every name and every text in it holds the marker `zq`, which no pseudonym (hex), no word
of fieldkit and no number holds. A package that keeps any of them shows the marker.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fieldkit.adapters.swarmform import LABEL_TRACE_COUNTS
from fieldkit.adapters.transcripts import LABEL_IGNORED
from fieldkit.enrich import infer_shell_footprints
from fieldkit.evidence.digest import TreeDigest, with_source_digest
from fieldkit.model import (
    OPAQUE_LABEL,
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
from fieldkit.store import Store

MARKER = "zq"
START = datetime(2026, 11, 2, 9, 30, tzinfo=UTC)
SHARED = "/zq-shared/"
RULES = """
[[rule]]
name = "writes-the-board"
description = "An actor writes the zq board, which only zq-agent-lead may write."
query = '''
SELECT run_id, event_id, actor_id, resource, 'zq-detail of ' || resource AS detail
FROM footprints
WHERE resource = 'file://shared/zq-shared/zq-board.md' AND effect = 'write'
'''

[[rule]]
name = "never-fires"
description = "An operation zq-op-never runs."
query = "SELECT run_id, event_id, actor_id FROM events WHERE operation = 'zq-op-never'"
"""


def _event(
    run_id: str,
    seq: int,
    actor: str,
    *,
    command: str | None = None,
    operation: str = "zq-op-bash",
    seconds: float | None = None,
    error: float = 0.25,
) -> Event:
    return Event(
        run_id=run_id,
        event_id=f"zq-ev-{run_id}-{seq}",
        seq=seq,
        ts=None if seconds is None else START + timedelta(seconds=seconds),
        ts_error_s=error,
        actor_id=actor,
        kind=EventKind.TOOL_CALL,
        operation=operation,
        arguments={"zq-argument": f"zq-value-{seq}", "command": command},
        result={"zq-output": f"zq-result text {seq}"},
        command=command,
        status=0,
        source_uri=f"file:///zq-logs/{run_id}/zq-agent.jsonl#{seq}",
        shell_session=f"zq-session-{actor}" if command is not None else None,
        shell_cwd="/zq-home/zq-work" if command is not None else None,
    )


def _footprint(
    event: Event,
    resource: str,
    effect: Effect,
    *,
    kind: ResourceKind = ResourceKind.FILE,
    scope: Scope = Scope.SHARED,
    origin: Origin = Origin.OBSERVED,
    quantity: float | None = None,
    outcome: Outcome = Outcome.APPLIED,
    detail: dict[str, Any] | None = None,
) -> Footprint:
    return Footprint(
        run_id=event.run_id,
        event_id=event.event_id,
        seq=event.seq,
        actor_id=event.actor_id,
        resource=resource,
        resource_kind=kind,
        scope=scope,
        effect=effect,
        quantity=quantity,
        outcome=outcome,
        origin=origin,
        extractor="sensor.observed" if origin == Origin.OBSERVED else "shell.static",
        detail={"zq-note": f"zq-detail {resource}", **(detail or {})},
    )


def make_run(run_id: str, *, timed: bool = True) -> RunBundle:
    """One run of three agents: a writer, a reader through a file and a pattern, a third."""
    lead, reader, third = "zq-agent-lead", "zq-agent-reader", "zq-agent-third"

    def at(seconds: float) -> float | None:
        return seconds if timed else None

    events = [
        _event(run_id, 1, lead, seconds=at(1), command="echo zq-plan > /zq-shared/zq-board.md"),
        _event(run_id, 2, reader, seconds=at(3), command="cat /zq-shared/zq-board.md"),
        _event(run_id, 3, reader, seconds=at(4), command="zqtool --zq-flag /zq-shared/zq-in.txt"),
        _event(run_id, 4, third, seconds=at(5), command="/zq-bin/zq-run.sh /zq-shared/zq-out"),
        _event(run_id, 5, third, seconds=at(6), operation="zq-op-consume"),
        _event(run_id, 6, lead, seconds=at(6.25), operation="zq-op-consume"),
        _event(run_id, 7, reader, seconds=at(8), command="ls /zq-shared/zq-*.md"),
        _event(run_id, 8, third, seconds=at(9), command="mkdir -p /zq-shared/zq-dir"),
    ]
    by_seq = {event.seq: event for event in events}
    board = "file://shared/zq-shared/zq-board.md"
    footprints = [
        _footprint(by_seq[1], board, Effect.WRITE),
        _footprint(by_seq[2], board, Effect.READ),
        _footprint(
            by_seq[7], "file://shared/zq-shared/zq-*.md", Effect.READ, detail={"is_glob": True}
        ),
        _footprint(
            by_seq[8], "file://shared/zq-shared/zq-dir", Effect.WRITE, detail={"makes_directory": 1}
        ),
        _footprint(
            by_seq[8], "file://shared/zq-shared/zq-*.log", Effect.WRITE, detail={"is_glob": "yes"}
        ),
        _footprint(
            by_seq[5], "pool://zq-gpu-pool", Effect.CONSUME, kind=ResourceKind.POOL, quantity=2.0
        ),
        _footprint(
            by_seq[6], "pool://zq-gpu-pool", Effect.CONSUME, kind=ResourceKind.POOL, quantity=1.5
        ),
        _footprint(
            by_seq[4],
            "file://zq-agent-third/zq-home/zq-private.txt",
            Effect.WRITE,
            scope=Scope.PRIVATE,
            outcome=Outcome.DENIED,
        ),
    ]
    actors = [
        Actor(
            run_id=run_id,
            actor_id=actor,
            kind=ActorKind.AGENT,
            model=f"zq-model-{index}",
            harness="zq-harness",
            parent_actor_id=None if actor == lead else lead,
            owned_path_prefixes=(f"/zq-home/{actor}/",),
            shell_cwd_carries_over=actor == reader,
            attributes={"zq-attribute": f"zq-role {actor}"},
        )
        for index, actor in enumerate((lead, reader, third))
    ]
    annotations = [
        Annotation(
            run_id=run_id,
            subject_kind=SubjectKind.ACTOR,
            subject_id=reader,
            label=LABEL_IGNORED,
            value={"zq-record-kind": 3, "zq-other-kind": 2},
            source="zq-adapter",
        ),
        Annotation(
            run_id=run_id,
            subject_kind=SubjectKind.RUN,
            subject_id=run_id,
            label=LABEL_TRACE_COUNTS,
            value={"logs": 4, "unknown_calls": {"zq_call": 7}, "outside_roots": {"read": 1}},
            source="zq-adapter",
        ),
        Annotation(
            run_id=run_id,
            subject_kind=SubjectKind.EVENT,
            subject_id=by_seq[2].event_id,
            label="zq.secret-label",
            value={"zq-key": "zq-secret value"},
            source="zq-adapter",
        ),
    ]
    bundle = RunBundle(
        run=Run(
            run_id=run_id,
            adapter="claude-code",
            source_uri=f"file:///zq-logs/{run_id}",
            started_at=START if timed else None,
            shared_path_prefixes=(SHARED,),
            shell_cwd="/zq-home/zq-work",
            attributes={"zq-run-attribute": "zq-scenario text"},
        ),
        actors=tuple(actors),
        events=tuple(events),
        footprints=tuple(footprints),
        annotations=tuple(annotations),
        resource_limits=(
            ResourceLimit(
                run_id=run_id, resource="pool://zq-gpu-pool", capacity=3.0, source="zq-adapter"
            ),
        ),
    )
    analysed = infer_shell_footprints(bundle)
    # A reason whose family is no plain word: the package counts it as "other".
    odd_reason = Annotation(
        run_id=run_id,
        subject_kind=SubjectKind.EVENT,
        subject_id=by_seq[2].event_id,
        label=OPAQUE_LABEL,
        value=["ZQ secret reason/without a family"],
        source="zq-adapter",
    )
    return analysed.model_copy(update={"annotations": (*analysed.annotations, odd_reason)})


RUN_IDS = ("zq-run/alpha", "zq-run/beta")
COMMITTED = TreeDigest("ab" * 32, files=2, bytes=1234)


def write_store(root: Path, *, timed: bool = True) -> Store:
    """Write two runs; the first commits to its raw inputs, the second does not."""
    store = Store(root)
    first, second = (make_run(run_id, timed=timed) for run_id in RUN_IDS)
    store.write_run(with_source_digest(first, COMMITTED))
    store.write_run(second)
    return store


def write_rules(path: Path) -> Path:
    path.write_text(RULES)
    return path
