"""Coverage: how much of the runs in a store the analysis can read.

On the logs of a new agent setup, the first question is how much of what the agents did
the tool can see at all. A shell command that the static analysis cannot fully read is
marked opaque, with a reason for each part it could not settle (`shell.opaque`). A reason
names its cause: `unknown-command:getent` asks for a profile of `getent`,
`python:dynamic-path` for a path that the code builds at run time.

`coverage` counts, for a store or one run, the events, the shell commands and the opaque
ones, the footprints by how the tool knows them (`observed`, `inferred`, `declared`), and
the reasons by family (the part before the first colon) and in full. An event with several
reasons counts once for each. The report reads only the store, never ground truth.
"""

from __future__ import annotations

from dataclasses import dataclass

from fieldkit.enrich import OPAQUE_LABEL
from fieldkit.model import SubjectKind
from fieldkit.store import Store


@dataclass(frozen=True)
class ReasonCount:
    reason: str
    events: int


@dataclass(frozen=True)
class RunCoverage:
    run_id: str
    shell_events: int
    opaque_events: int

    @property
    def opaque_share(self) -> float | None:
        return self.opaque_events / self.shell_events if self.shell_events else None


@dataclass(frozen=True)
class Coverage:
    runs: int
    actors: int
    events: int
    events_by_kind: dict[str, int]
    shell_events: int
    opaque_events: int
    footprints_by_origin: dict[str, int]
    families: tuple[ReasonCount, ...]
    reasons: tuple[ReasonCount, ...]
    by_run: tuple[RunCoverage, ...]

    @property
    def opaque_share(self) -> float | None:
        return self.opaque_events / self.shell_events if self.shell_events else None


def coverage(store: Store, *, run_id: str | None = None) -> Coverage:
    """Count what the analysis reads in every run of the store, or in one run.

    `by_run` is ordered by the share of opaque shell commands, the largest first.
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
        opaque = f"""
            SELECT e.run_id, e.event_id, a.value
            FROM events AS e
            LEFT JOIN annotations AS a
              ON a.run_id = e.run_id AND a.subject_id = e.event_id
             AND a.subject_kind = '{SubjectKind.EVENT.value}' AND a.label = ?
            WHERE e.command IS NOT NULL {"AND e.run_id = ?" if run_id is not None else ""}
        """
        by_run = connection.execute(
            f"""
            SELECT run_id, count(*) AS shell, count(value) AS opaque FROM ({opaque})
            GROUP BY run_id
            ORDER BY opaque / shell DESC, run_id
            """,
            [OPAQUE_LABEL, *parameters],
        ).fetchall()
        reasons = connection.execute(
            f"""
            SELECT reason, count(*) AS events
            FROM (SELECT unnest(CAST(value AS VARCHAR[])) AS reason FROM ({opaque}))
            GROUP BY reason
            ORDER BY events DESC, reason
            """,
            [OPAQUE_LABEL, *parameters],
        ).fetchall()
    families: dict[str, int] = {}
    for reason, events in reasons:
        family = reason.split(":", 1)[0]
        families[family] = families.get(family, 0) + events
    return Coverage(
        runs=runs[0] if runs else 0,
        actors=actors[0] if actors else 0,
        events=sum(count for _, count in kinds),
        events_by_kind=dict(kinds),
        shell_events=sum(shell for _, shell, _ in by_run),
        opaque_events=sum(opaque for _, _, opaque in by_run),
        footprints_by_origin=dict(origins),
        families=tuple(
            ReasonCount(family, events)
            for family, events in sorted(families.items(), key=lambda item: (-item[1], item[0]))
        ),
        reasons=tuple(ReasonCount(reason, events) for reason, events in reasons),
        by_run=tuple(RunCoverage(*row) for row in by_run),
    )
