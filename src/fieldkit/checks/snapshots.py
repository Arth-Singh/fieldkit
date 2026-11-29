"""Check V10: do the observed footprints agree with the snapshots of the workstations?

A SwarmForm environment takes a snapshot of the workstation of an agent after each of its
commands, with its processes stopped: every path under the watched roots, with its kind,
size, time, inode and mode. The adapter turns two snapshots of an agent in a row into an
interval with the changes between them (`swarmform.snapshot_changes`). The snapshots come
from the environment, not from the traces, so they are a record that the traces did not
make. The check compares the two in both directions, interval by interval.

Changes. Each change between two snapshots must have an applied observed footprint of the
same effect whose time overlaps the interval: a delete for a removed path, a write for a
new path or a new content. The footprint must be of the agent for a private path and can
be of any agent for a shared one. `elsewhere` marks a change whose only such footprints
lie outside the interval: the traces then put the change at the wrong time. A rename of a
folder moves every path below it with one call, so the delete of a rename (`rename`,
`renameat`, `renameat2`) on a folder also explains the removed paths below it, and its write
the new paths below the new name.

Footprints. Each applied observed write or delete of an agent under the watched roots
whose calls all lie inside one interval of that agent must be seen in it: the path
changed, or it is in neither snapshot, so the command made and removed it in between. A
path in the snapshot at the end with no change is a contradiction.

What the numbers do not show:

- A change of the mode or the owner alone has no footprint: the traces keep such calls
  as counts. `attributes_only` counts these changes.
- The environment makes files of its own on the workstation, to stop it at the end;
  `by_environment` counts their changes, and they need no footprint.
- The changes of the first command of an agent have no snapshot before them, and a
  footprint whose calls cross a snapshot has no one interval: `across_intervals`.
- A snapshot lists the shared folder while the other agents go on, so a shared path can
  change during the listing.
"""

from __future__ import annotations

import bisect
import json
import posixpath
from dataclasses import dataclass, field

from fieldkit.adapters.swarmform import (
    CHANGE_ATTRIBUTES,
    CHANGE_REMOVED,
    LABEL_SNAPSHOT_CHANGES,
)
from fieldkit.model import Effect, Origin, Outcome, ResourceKind
from fieldkit.resources import file_path, is_shared_path
from fieldkit.store import Store

RENAME_CALLS = frozenset({"rename", "renameat", "renameat2"})


@dataclass(frozen=True)
class SnapshotMiss:
    """A change between two snapshots that no footprint explains."""

    run_id: str
    actor_id: str
    event_id: str | None
    path: str
    change: str
    kind: str
    since_us: int
    until_us: int
    elsewhere: bool


@dataclass(frozen=True)
class Contradiction:
    """A footprint inside one interval whose path the snapshots show unchanged."""

    run_id: str
    actor_id: str
    event_id: str
    path: str
    effect: str
    interval_event_id: str | None


@dataclass(frozen=True)
class SnapshotReport:
    runs: int
    intervals: int
    changes: int
    by_environment: int
    attributes_only: int
    found: int
    not_found: tuple[SnapshotMiss, ...]
    footprints: int
    outside_roots: int
    across_intervals: int
    seen: int
    transient: int
    contradicted: tuple[Contradiction, ...]

    @property
    def compared_changes(self) -> int:
        return self.changes - self.by_environment - self.attributes_only

    @property
    def recall(self) -> float | None:
        return self.found / self.compared_changes if self.compared_changes else None


@dataclass(frozen=True)
class _Interval:
    actor_id: str
    event_id: str | None
    since_us: int
    until_us: int
    roots: tuple[str, ...]
    changes: tuple[dict[str, object], ...]
    present: frozenset[str]
    changed: frozenset[str] = field(init=False)

    def __post_init__(self) -> None:
        object.__setattr__(self, "changed", frozenset(str(c["path"]) for c in self.changes))


@dataclass(frozen=True)
class _Footprint:
    actor_id: str
    event_id: str
    path: str
    effect: str
    first_us: int
    last_us: int
    renames: bool


def check_snapshots(store: Store) -> SnapshotReport:
    with store.connect() as connection:
        rows = connection.execute(
            """
            SELECT a.run_id, a.subject_id, a.value, r.shared_path_prefixes
            FROM annotations AS a JOIN runs AS r USING (run_id)
            WHERE a.label = ?
            ORDER BY a.run_id, a.subject_id
            """,
            [LABEL_SNAPSHOT_CHANGES],
        ).fetchall()
        observed = connection.execute(
            """
            SELECT run_id, actor_id, event_id, resource, effect, detail FROM footprints
            WHERE origin = ? AND outcome = ? AND resource_kind = ? AND effect IN (?, ?)
              AND run_id IN (SELECT run_id FROM annotations WHERE label = ?)
            """,
            [
                Origin.OBSERVED.value,
                Outcome.APPLIED.value,
                ResourceKind.FILE.value,
                Effect.WRITE.value,
                Effect.DELETE.value,
                LABEL_SNAPSHOT_CHANGES,
            ],
        ).fetchall()

    intervals: dict[str, dict[str, list[_Interval]]] = {}
    prefixes_of: dict[str, tuple[str, ...]] = {}
    for run_id, actor_id, value, prefixes in rows:
        record = json.loads(value)
        prefixes_of[run_id] = tuple(prefixes)
        intervals.setdefault(run_id, {}).setdefault(actor_id, []).append(
            _Interval(
                actor_id=actor_id,
                event_id=record["event_id"],
                since_us=record["since_us"],
                until_us=record["until_us"],
                roots=tuple(record["roots"]),
                changes=tuple(record["changes"]),
                present=frozenset(record["present"]),
            )
        )
    for by_actor in intervals.values():
        for spans in by_actor.values():
            spans.sort(key=lambda span: span.since_us)

    footprints: dict[str, list[_Footprint]] = {}
    for run_id, actor_id, event_id, resource, effect, detail in observed:
        record = json.loads(detail)
        footprints.setdefault(run_id, []).append(
            _Footprint(
                actor_id,
                event_id,
                file_path(resource),
                effect,
                record["first_us"],
                record["last_us"],
                renames=not RENAME_CALLS.isdisjoint(record.get("syscalls", ())),
            )
        )

    tally = _Tally()
    for run_id, by_actor in sorted(intervals.items()):
        prints = footprints.get(run_id, [])
        tally.compare_changes(run_id, by_actor, prints, prefixes_of[run_id])
        tally.compare_footprints(run_id, by_actor, prints)
    return SnapshotReport(
        runs=len(intervals),
        intervals=sum(len(spans) for by_actor in intervals.values() for spans in by_actor.values()),
        changes=tally.changes,
        by_environment=tally.by_environment,
        attributes_only=tally.attributes_only,
        found=tally.found,
        not_found=tuple(tally.not_found),
        footprints=tally.footprints,
        outside_roots=tally.outside_roots,
        across_intervals=tally.across_intervals,
        seen=tally.seen,
        transient=tally.transient,
        contradicted=tuple(tally.contradicted),
    )


@dataclass
class _Tally:
    changes: int = 0
    by_environment: int = 0
    attributes_only: int = 0
    found: int = 0
    not_found: list[SnapshotMiss] = field(default_factory=list)
    footprints: int = 0
    outside_roots: int = 0
    across_intervals: int = 0
    seen: int = 0
    transient: int = 0
    contradicted: list[Contradiction] = field(default_factory=list)

    def compare_changes(
        self,
        run_id: str,
        by_actor: dict[str, list[_Interval]],
        prints: list[_Footprint],
        prefixes: tuple[str, ...],
    ) -> None:
        by_path: dict[tuple[str, str], list[_Footprint]] = {}
        for footprint in prints:
            by_path.setdefault((footprint.path, footprint.effect), []).append(footprint)
        for actor_id, spans in sorted(by_actor.items()):
            for span in spans:
                for change in span.changes:
                    self.changes += 1
                    if change["by_environment"]:
                        self.by_environment += 1
                        continue
                    if change["change"] == CHANGE_ATTRIBUTES:
                        self.attributes_only += 1
                        continue
                    path = str(change["path"])
                    effect = (
                        Effect.DELETE.value
                        if change["change"] == CHANGE_REMOVED
                        else Effect.WRITE.value
                    )
                    shared = is_shared_path(path, prefixes)
                    candidates = [
                        footprint
                        for place in _path_and_folders_above(path)
                        for footprint in by_path.get((place, effect), [])
                        if (place == path or footprint.renames)
                        and (shared or footprint.actor_id == actor_id)
                    ]
                    if any(
                        footprint.first_us <= span.until_us and footprint.last_us > span.since_us
                        for footprint in candidates
                    ):
                        self.found += 1
                        continue
                    self.not_found.append(
                        SnapshotMiss(
                            run_id=run_id,
                            actor_id=actor_id,
                            event_id=span.event_id,
                            path=path,
                            change=str(change["change"]),
                            kind=str(change["kind"]),
                            since_us=span.since_us,
                            until_us=span.until_us,
                            elsewhere=bool(candidates),
                        )
                    )

    def compare_footprints(
        self, run_id: str, by_actor: dict[str, list[_Interval]], prints: list[_Footprint]
    ) -> None:
        starts = {actor: [span.since_us for span in spans] for actor, spans in by_actor.items()}
        for footprint in prints:
            spans = by_actor.get(footprint.actor_id)
            if not spans:
                continue
            if not any(_under(footprint.path, root) for root in spans[0].roots):
                self.outside_roots += 1
                continue
            self.footprints += 1
            index = bisect.bisect_left(starts[footprint.actor_id], footprint.first_us) - 1
            span = spans[index] if index >= 0 else None
            if span is None or footprint.last_us > span.until_us:
                self.across_intervals += 1
            elif footprint.path in span.changed:
                self.seen += 1
            elif footprint.path not in span.present:
                self.transient += 1
            else:
                self.contradicted.append(
                    Contradiction(
                        run_id=run_id,
                        actor_id=footprint.actor_id,
                        event_id=footprint.event_id,
                        path=footprint.path,
                        effect=footprint.effect,
                        interval_event_id=span.event_id,
                    )
                )


def _under(path: str, root: str) -> bool:
    return path == root or path.startswith(root + "/")


def _path_and_folders_above(path: str) -> list[str]:
    places = [path]
    while (parent := posixpath.dirname(places[-1])) != places[-1]:
        places.append(parent)
    return places
