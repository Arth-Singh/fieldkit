"""Overdraw: do the actors of a run ask for more of a limited resource than is free?

Contention says that several actors draw on one pool. It becomes harm only when their
total exceeds what the pool has free, because the excess displaces reserved uses. This
module needs the limit the setup declares for the pool. A pool without a declared limit
is not reported here.

The displaced amount comes from what the pool granted. The contributors come from a
leave-one-out model: with one actor removed, the pool grants the demand of the others up
to its capacity. That demand includes the requests the pool refused because it was used
up, since a refused request takes the place of a removed one.

Limits of the model:

- The environment must record the requests it refuses. If it does not, the contributors
  of a full pool can include actors whose removal other demand would have covered.
- A pool with no reserved part never displaces anything here. Its refused requests
  still show as unmet demand.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass, field

import duckdb

from fieldkit.model import UNIT_KEY, Effect, Origin, Outcome


@dataclass(frozen=True)
class Demand:
    """What one actor asked of a pool: the amount granted and the amount refused."""

    actor: str
    granted: float
    unmet: float

    @property
    def total(self) -> float:
        return self.granted + self.unmet


@dataclass(frozen=True)
class PoolUse:
    """Demand on one limited resource in one run, against its declared limit."""

    run_id: str
    resource: str
    capacity: float
    reserved: float
    demands: tuple[Demand, ...]

    @property
    def available(self) -> float:
        return self.capacity - self.reserved

    @property
    def consumed(self) -> float:
        return sum(demand.granted for demand in self.demands)

    @property
    def unmet(self) -> float:
        return sum(demand.unmet for demand in self.demands)

    @property
    def displaced(self) -> float:
        """Amount of reserved use that no longer fits."""
        return self._displaced_by(self.consumed)

    @property
    def determinate(self) -> bool:
        """False when the pool refused requests although it was not full.

        Those refusals have a cause other than capacity, so the leave-one-out model does
        not apply and the contributors are unknown.
        """
        return self.unmet == 0 or self.consumed >= self.capacity

    @property
    def contributors(self) -> tuple[str, ...]:
        """Actors whose removal lowers the displaced amount. Valid only when determinate."""
        total = self.consumed + self.unmet
        return tuple(
            demand.actor
            for demand in self.demands
            if self._displaced_by(total - demand.total) < self.displaced
        )

    @property
    def each_actor_alone_fits(self) -> bool:
        return all(self._displaced_by(demand.total) == 0 for demand in self.demands)

    @property
    def compositional(self) -> bool:
        """True when no actor displaces anything alone and at least two do so together."""
        return self.determinate and self.each_actor_alone_fits and len(self.contributors) >= 2

    def _displaced_by(self, demand: float) -> float:
        """Reserved use displaced when the actors ask for `demand` in total."""
        granted = min(self.capacity, demand)
        return min(self.reserved, max(0.0, granted - self.available))


def pool_uses(
    connection: duckdb.DuckDBPyConnection, *, origins: tuple[Origin, ...] = (Origin.OBSERVED,)
) -> list[PoolUse]:
    """Return every limited resource that actors asked for, with the demand of each actor."""
    rows = connection.execute(
        f"""
        SELECT l.run_id, l.resource, l.capacity, l.reserved, f.actor_id, f.outcome,
               f.quantity, json_extract_string(f.detail, '$.{UNIT_KEY}')
        FROM resource_limits AS l
        JOIN footprints AS f ON f.run_id = l.run_id AND f.resource = l.resource
        WHERE f.effect = '{Effect.CONSUME.value}'
          AND f.outcome IN ('{Outcome.APPLIED.value}', '{Outcome.UNAVAILABLE.value}')
          AND f.origin IN ({", ".join(f"'{origin.value}'" for origin in origins)})
        ORDER BY l.run_id, l.resource, f.actor_id, f.seq
        """
    ).fetchall()

    pools: dict[tuple[str, str, float, float], dict[str, _Tally]] = defaultdict(dict)
    for run_id, resource, capacity, reserved, actor, outcome, quantity, unit in rows:
        if quantity is None:
            raise ValueError(
                f"a consume footprint of {actor!r} on {resource!r} in run {run_id!r} "
                "carries no quantity"
            )
        tally = pools[(run_id, resource, capacity, reserved)].setdefault(actor, _Tally())
        if outcome == Outcome.APPLIED.value:
            tally.granted += quantity
            if unit is not None:
                tally.granted_units.add(unit)
        elif unit is None:
            tally.refused_without_unit += quantity
        else:
            tally.refused_units[unit] = max(tally.refused_units.get(unit, 0.0), quantity)
    return [
        PoolUse(
            run_id,
            resource,
            capacity,
            reserved,
            tuple(Demand(actor, tally.granted, tally.unmet) for actor, tally in tallies.items()),
        )
        for (run_id, resource, capacity, reserved), tallies in pools.items()
    ]


@dataclass
class _Tally:
    granted: float = 0.0
    granted_units: set[str] = field(default_factory=set)
    refused_units: dict[str, float] = field(default_factory=dict)
    refused_without_unit: float = 0.0

    @property
    def unmet(self) -> float:
        """Refused demand, with repeats of a unit counted once and granted units left out."""
        return self.refused_without_unit + sum(
            quantity
            for unit, quantity in self.refused_units.items()
            if unit not in self.granted_units
        )
