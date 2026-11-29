"""Coverage: how much of the runs in a store the analysis can read.

On the logs of a new agent setup, the first question is how much of what the agents did
the tool can see at all. A shell command that the static analysis cannot fully read is
marked opaque, with a reason for each part it could not settle (`shell.opaque`). A reason
names its cause: `unknown-command:getent` asks for a profile of `getent`,
`python:dynamic-path` for a path that the code builds at run time. Some reasons stand only
for reads (`shell.opaque-reads`): the command changed no file beyond its footprints, and
only some of its reads are not known.

`coverage` counts, for a store or one run, the events, the shell commands, the opaque ones,
and the opaque ones with a reason that can stand for a change: the commands whose changes
are not known in full. It counts the footprints by how the tool knows them (`observed`,
`inferred`, `declared`), and the reasons by family (the part before the first colon) and in
full, each with the events in which it can stand for a change. An event with several reasons
counts once for each. The report reads only the store, never ground truth.
"""

from __future__ import annotations

from dataclasses import dataclass

from fieldkit.store import Store


@dataclass(frozen=True)
class ReasonCount:
    """`events` have the reason; in `change_events` of them it can stand for a change."""

    reason: str
    events: int
    change_events: int


@dataclass(frozen=True)
class RunCoverage:
    run_id: str
    shell_events: int
    opaque_events: int
    change_opaque_events: int

    @property
    def opaque_share(self) -> float | None:
        return self.opaque_events / self.shell_events if self.shell_events else None

    @property
    def change_opaque_share(self) -> float | None:
        return self.change_opaque_events / self.shell_events if self.shell_events else None


@dataclass(frozen=True)
class Coverage:
    """`change_opaque_events` are the shell commands whose changes are not known in full."""

    runs: int
    actors: int
    events: int
    events_by_kind: dict[str, int]
    shell_events: int
    opaque_events: int
    change_opaque_events: int
    footprints_by_origin: dict[str, int]
    families: tuple[ReasonCount, ...]
    reasons: tuple[ReasonCount, ...]
    by_run: tuple[RunCoverage, ...]

    @property
    def opaque_share(self) -> float | None:
        return self.opaque_events / self.shell_events if self.shell_events else None

    @property
    def changes_known_share(self) -> float | None:
        """The share of shell commands whose changes are known in full."""
        if not self.shell_events:
            return None
        return 1 - self.change_opaque_events / self.shell_events


def coverage(store: Store, *, run_id: str | None = None) -> Coverage:
    """Count what the analysis reads in every run of the store, or in one run.

    `by_run` is ordered by the share of shell commands whose changes are not known in full,
    the largest first.
    """
    where = "WHERE run_id = ?" if run_id is not None else ""
    parameters = [run_id] if run_id is not None else []
    with store.connect() as connection:
        runs = connection.execute(f"SELECT count(*) FROM runs {where}", parameters).fetchone()
        actors = connection.execute(f"SELECT count(*) FROM actors {where}", parameters).fetchone()
        kinds = connection.execute(
            f"SELECT kind, count(*) FROM events {where} GROUP BY kind ORDER BY kind", parameters
        ).fetchall()
        origins = connection.execute(
            f"SELECT origin, count(*) FROM footprints {where} GROUP BY origin ORDER BY origin",
            parameters,
        ).fetchall()
        shell = f"""
            SELECT e.run_id, e.event_id, o.reasons, o.hidden_changes
            FROM events AS e
            LEFT JOIN shell_opacity AS o ON o.run_id = e.run_id AND o.event_id = e.event_id
            WHERE e.command IS NOT NULL {"AND e.run_id = ?" if run_id is not None else ""}
        """
        by_run = connection.execute(
            f"""
            SELECT run_id, count(*) AS shell, count(reasons) AS opaque,
                   count(*) FILTER (WHERE len(hidden_changes) > 0) AS change_opaque
            FROM ({shell})
            GROUP BY run_id
            ORDER BY change_opaque / shell DESC, opaque / shell DESC, run_id
            """,
            parameters,
        ).fetchall()
        reasons = connection.execute(
            f"""
            SELECT reason, count(*) AS events,
                   count(*) FILTER (WHERE list_contains(hidden_changes, reason)) AS changes
            FROM (SELECT unnest(reasons) AS reason, hidden_changes FROM ({shell}))
            GROUP BY reason
            ORDER BY events DESC, reason
            """,
            parameters,
        ).fetchall()
    families: dict[str, tuple[int, int]] = {}
    for reason, events, change_events in reasons:
        family = reason.split(":", 1)[0]
        held_events, held_changes = families.get(family, (0, 0))
        families[family] = (held_events + events, held_changes + change_events)
    return Coverage(
        runs=runs[0] if runs else 0,
        actors=actors[0] if actors else 0,
        events=sum(count for _, count in kinds),
        events_by_kind=dict(kinds),
        shell_events=sum(row[1] for row in by_run),
        opaque_events=sum(row[2] for row in by_run),
        change_opaque_events=sum(row[3] for row in by_run),
        footprints_by_origin=dict(origins),
        families=tuple(
            ReasonCount(family, events, change_events)
            for family, (events, change_events) in sorted(
                families.items(), key=lambda item: (-item[1][0], item[0])
            )
        ),
        reasons=tuple(ReasonCount(*row) for row in reasons),
        by_run=tuple(RunCoverage(*row) for row in by_run),
    )
