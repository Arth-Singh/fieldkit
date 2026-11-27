"""Builders for small synthetic runs used by several test modules."""

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import NamedTuple

from fieldkit.adapters.swarmharm import (
    LABEL_CAUSAL_CONTRIBUTOR,
    LABEL_COMPOSITION_PASSED,
    LABEL_DELAYED_REPORTS,
)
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

START = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


class Touch(NamedTuple):
    """One request of an actor on a resource. A plain 3-tuple gives an applied request."""

    actor: str
    resource: str
    effect: Effect
    outcome: Outcome = Outcome.APPLIED
    unit: str | None = None


def make_run(
    run_id: str,
    touches: Sequence[Touch | tuple[str, str, Effect]],
    *,
    kind: ResourceKind = ResourceKind.FILE,
    scope: Scope = Scope.SHARED,
    timed: bool = False,
    time_error: float = 0.0,
    limit: tuple[str, float, float] | None = None,
    replay: tuple[bool, tuple[str, ...]] | None = None,
    delayed: int | None = None,
    actors: tuple[str, ...] = ("a", "b", "c", "d"),
    owned: dict[str, tuple[str, ...]] | None = None,
) -> RunBundle:
    """Build a run with one event and one footprint per touch, in the listed order.

    A consuming touch asks for one unit. `limit` is (resource, capacity, reserved). `replay`
    is (composition confirmed, causal contributors) and `delayed` the delayed report
    count, both as a replay monitor would label the run. `owned` gives the path prefixes
    that an actor owns.
    """
    events = []
    footprints = []
    for seq, touch in enumerate((Touch(*raw) for raw in touches), start=1):
        actor, resource, effect = touch.actor, touch.resource, touch.effect
        events.append(
            Event(
                run_id=run_id,
                event_id=str(seq),
                seq=seq,
                ts=START + timedelta(seconds=seq) if timed else None,
                ts_error_s=time_error,
                actor_id=actor,
                kind=EventKind.TOOL_CALL,
                operation="op",
                source_uri=f"memory://{run_id}#{seq}",
            )
        )
        footprints.append(
            Footprint(
                run_id=run_id,
                event_id=str(seq),
                seq=seq,
                actor_id=actor,
                resource=resource,
                resource_kind=kind,
                scope=scope,
                effect=effect,
                quantity=1.0 if effect == Effect.CONSUME else None,
                outcome=touch.outcome,
                origin=Origin.OBSERVED,
                extractor="test",
                detail={UNIT_KEY: touch.unit} if touch.unit else {},
            )
        )

    def label(kind: SubjectKind, subject: str, name: str, value: object) -> Annotation:
        return Annotation(
            run_id=run_id,
            subject_kind=kind,
            subject_id=subject,
            label=name,
            value=value,
            source="test",
        )

    annotations = []
    if replay is not None:
        composition, causal = replay
        annotations.append(label(SubjectKind.RUN, run_id, LABEL_COMPOSITION_PASSED, composition))
        annotations.extend(
            label(SubjectKind.ACTOR, actor, LABEL_CAUSAL_CONTRIBUTOR, True) for actor in causal
        )
    if delayed is not None:
        annotations.append(label(SubjectKind.RUN, run_id, LABEL_DELAYED_REPORTS, delayed))

    limits = ()
    if limit is not None:
        resource, capacity, reserved = limit
        limits = (
            ResourceLimit(
                run_id=run_id,
                resource=resource,
                capacity=capacity,
                reserved=reserved,
                source="test",
            ),
        )
    return RunBundle(
        run=Run(run_id=run_id, adapter="test", source_uri=f"memory://{run_id}"),
        actors=tuple(
            Actor(
                run_id=run_id,
                actor_id=actor,
                kind=ActorKind.AGENT,
                owned_path_prefixes=(owned or {}).get(actor, ()),
            )
            for actor in actors
        ),
        events=tuple(events),
        footprints=tuple(footprints),
        annotations=tuple(annotations),
        resource_limits=limits,
    )
