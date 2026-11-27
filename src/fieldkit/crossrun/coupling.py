"""Coupling: which actors of a run can affect each other through a shared resource.

Two bases count as coupling:

- contention: at least two actors consume from the same pool, or ask for it when it has
  no capacity left;
- flow: one actor writes a shared resource and another actor touches it afterwards, or
  also writes it. Actors that only read the same resource are not coupled.

A footprint on a service endpoint alone does not couple its callers. The state a call
changes does, through the file and pool footprints the call produces.

"Afterwards" uses event time with its stated error, so two events whose order the log
cannot settle count as possibly ordered. Events without a time fall back to `seq`.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass
from enum import StrEnum

import duckdb

from fieldkit.model import Effect, Origin, Outcome, ResourceKind, Scope

COUPLING_KINDS = (ResourceKind.FILE.value, ResourceKind.POOL.value, ResourceKind.CHANNEL.value)
CHANGE_EFFECTS = (Effect.WRITE.value, Effect.DELETE.value)
TOUCH_EFFECTS = (*CHANGE_EFFECTS, Effect.READ.value, Effect.EXECUTE.value)
ALL_ORIGINS = (Origin.OBSERVED, Origin.INFERRED)
APPLIED = f"f.outcome = '{Outcome.APPLIED.value}'"


class Basis(StrEnum):
    CONTENTION = "contention"
    FLOW = "flow"


@dataclass(frozen=True)
class CouplingResource:
    """A resource that couples `actors`. `declared` marks a channel the setup provides."""

    run_id: str
    resource: str
    resource_kind: str
    basis: Basis
    actors: tuple[str, ...]
    declared: bool


@dataclass(frozen=True)
class CouplingGroup:
    """Actors of one run that are linked, directly or in a chain, by coupling resources."""

    run_id: str
    actors: tuple[str, ...]
    resources: tuple[CouplingResource, ...]


def coupling_resources(
    connection: duckdb.DuckDBPyConnection, *, origins: tuple[Origin, ...] = ALL_ORIGINS
) -> list[CouplingResource]:
    rows = connection.execute(
        f"""
        SELECT f.run_id, f.resource, any_value(f.resource_kind), f.actor_id,
               count(*) FILTER (WHERE f.effect = '{Effect.CONSUME.value}') AS consumes,
               min(f.seq) FILTER (WHERE f.effect IN {CHANGE_EFFECTS} AND {APPLIED})
                   AS first_change_seq,
               min(epoch(e.ts) - e.ts_error_s)
                   FILTER (WHERE f.effect IN {CHANGE_EFFECTS} AND {APPLIED})
                   AS first_change_earliest,
               max(f.seq) FILTER (WHERE f.effect IN {TOUCH_EFFECTS} AND {APPLIED})
                   AS last_touch_seq,
               max(epoch(e.ts) + e.ts_error_s)
                   FILTER (WHERE f.effect IN {TOUCH_EFFECTS} AND {APPLIED})
                   AS last_touch_latest
        FROM footprints AS f
        JOIN events AS e ON e.run_id = f.run_id AND e.event_id = f.event_id
        WHERE f.scope = '{Scope.SHARED.value}'
          AND f.outcome <> '{Outcome.DENIED.value}'
          AND f.resource_kind IN {COUPLING_KINDS}
          AND f.origin IN ({", ".join(f"'{origin.value}'" for origin in origins)})
        GROUP BY f.run_id, f.resource, f.actor_id
        ORDER BY f.run_id, f.resource, f.actor_id
        """
    ).fetchall()

    by_resource: dict[tuple[str, str, str], list[_ActorUse]] = defaultdict(list)
    for (
        run_id,
        resource,
        kind,
        actor,
        consumes,
        change_seq,
        change_time,
        touch_seq,
        touch_time,
    ) in rows:
        by_resource[(run_id, resource, kind)].append(
            _ActorUse(actor, consumes > 0, change_seq, change_time, touch_seq, touch_time)
        )

    found: list[CouplingResource] = []
    for (run_id, resource, kind), uses in by_resource.items():
        declared = kind == ResourceKind.CHANNEL.value
        consumers = tuple(use.actor for use in uses if use.consumes)
        if len(consumers) >= 2:
            found.append(
                CouplingResource(run_id, resource, kind, Basis.CONTENTION, consumers, declared)
            )
        linked = _flow_actors(uses)
        if linked:
            found.append(CouplingResource(run_id, resource, kind, Basis.FLOW, linked, declared))
    return found


def coupling_groups(
    connection: duckdb.DuckDBPyConnection,
    *,
    origins: tuple[Origin, ...] = ALL_ORIGINS,
    include_declared: bool = True,
) -> list[CouplingGroup]:
    """Return the groups of coupled actors, largest first inside each run.

    With `include_declared=False`, channels the setup provides do not link actors, which
    leaves the coupling that nobody declared.
    """
    per_run: dict[str, list[CouplingResource]] = defaultdict(list)
    for resource in coupling_resources(connection, origins=origins):
        if include_declared or not resource.declared:
            per_run[resource.run_id].append(resource)

    groups: list[CouplingGroup] = []
    for run_id, resources in sorted(per_run.items()):
        parent: dict[str, str] = {}

        def find(actor: str, parent: dict[str, str] = parent) -> str:
            parent.setdefault(actor, actor)
            while parent[actor] != actor:
                parent[actor] = parent[parent[actor]]
                actor = parent[actor]
            return actor

        for resource in resources:
            first = find(resource.actors[0])
            for actor in resource.actors[1:]:
                parent[find(actor)] = first

        members: dict[str, set[str]] = defaultdict(set)
        for actor in list(parent):
            members[find(actor)].add(actor)
        links: dict[str, list[CouplingResource]] = defaultdict(list)
        for resource in resources:
            links[find(resource.actors[0])].append(resource)

        run_groups = [
            CouplingGroup(run_id, tuple(sorted(actors)), tuple(links[root]))
            for root, actors in members.items()
        ]
        groups.extend(sorted(run_groups, key=lambda group: (-len(group.actors), group.actors)))
    return groups


@dataclass(frozen=True)
class _ActorUse:
    actor: str
    consumes: bool
    first_change_seq: int | None
    first_change_earliest: float | None
    last_touch_seq: int | None
    last_touch_latest: float | None


def _flow_actors(uses: list[_ActorUse]) -> tuple[str, ...]:
    linked: set[str] = set()
    for writer in uses:
        if writer.first_change_seq is None:
            continue
        for other in uses:
            if other.actor != writer.actor and _may_follow(writer, other):
                linked.update((writer.actor, other.actor))
    return tuple(sorted(linked))


def _may_follow(writer: _ActorUse, other: _ActorUse) -> bool:
    """True when a touch by `other` can come after the first change by `writer`."""
    if other.last_touch_seq is None or writer.first_change_seq is None:
        return False
    if writer.first_change_earliest is not None and other.last_touch_latest is not None:
        return writer.first_change_earliest <= other.last_touch_latest
    return writer.first_change_seq < other.last_touch_seq
