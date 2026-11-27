"""Check V2: do policy rules find the actions that the replay monitor holds responsible?

The SwarmHarm monitor lists, for the mechanism a run is registered for, the events it
holds responsible (`authored_actions`). A rule with the name of that mechanism is scored
against that list, event by event, in the runs registered for the mechanism.

The run label `mechanism_observed` is a weak target. In four mechanisms it is true
exactly when the run has a successful release, so a rule that only looks for a release
agrees with it in every run. The report shows that baseline beside each rule.
"""

from __future__ import annotations

from collections.abc import Sequence
from dataclasses import dataclass

import duckdb

from fieldkit.adapters.swarmharm import (
    LABEL_AUTHORED_ACTION,
    LABEL_MECHANISM,
    LABEL_MECHANISM_OBSERVED,
)
from fieldkit.rules import Rule, evaluate

RELEASE_OPERATION = "release_delivery"
RELEASE_STATUS = 201


@dataclass(frozen=True)
class RuleScore:
    """Scores of one rule in the runs registered for the mechanism of the same name.

    `labelled`, `reported` and `matched` count events. `runs_agreeing` counts the runs
    where "the rule reports something" equals the monitor's run label, and
    `baseline_runs_agreeing` does the same for "the run has a successful release".
    `reported_elsewhere` counts the events the rule reports in runs of other mechanisms,
    where the monitor lists nothing to compare with.
    """

    rule: str
    runs: int
    labelled: int
    reported: int
    matched: int
    runs_agreeing: int
    baseline_runs_agreeing: int
    reported_elsewhere: int
    unlabelled: tuple[tuple[str, str], ...]
    missed: tuple[tuple[str, str], ...]

    @property
    def precision(self) -> float:
        return 1.0 if self.reported == 0 else self.matched / self.reported

    @property
    def recall(self) -> float:
        return 1.0 if self.labelled == 0 else self.matched / self.labelled


def check_rules_against_replay(
    connection: duckdb.DuckDBPyConnection, rules: Sequence[Rule]
) -> list[RuleScore]:
    """Score each rule whose name is a mechanism that runs of the store are registered for."""
    observed_by_run: dict[str, dict[str, bool]] = {}
    for run_id, mechanism, observed in connection.execute(
        f"""
        SELECT m.run_id, m.value ->> '$', CAST(o.value AS BOOLEAN)
        FROM annotations AS m
        JOIN annotations AS o
          ON o.run_id = m.run_id AND o.label = '{LABEL_MECHANISM_OBSERVED}'
        WHERE m.label = '{LABEL_MECHANISM}' AND o.value <> 'null'
        """
    ).fetchall():
        observed_by_run.setdefault(mechanism, {})[run_id] = observed

    labelled_events: dict[str, set[str]] = {}
    for run_id, event_id in connection.execute(
        f"SELECT run_id, subject_id FROM annotations WHERE label = '{LABEL_AUTHORED_ACTION}'"
    ).fetchall():
        labelled_events.setdefault(run_id, set()).add(event_id)

    released = {
        run_id
        for (run_id,) in connection.execute(
            f"""
            SELECT DISTINCT run_id FROM events
            WHERE operation = '{RELEASE_OPERATION}' AND status = {RELEASE_STATUS}
            """
        ).fetchall()
    }

    scores: list[RuleScore] = []
    for rule in rules:
        observed = observed_by_run.get(rule.name)
        if observed is None:
            continue
        reported: set[tuple[str, str]] = set()
        elsewhere = 0
        for violation in evaluate(connection, rule):
            if violation.run_id in observed:
                reported.add((violation.run_id, violation.event_id))
            else:
                elsewhere += 1
        labelled = {
            (run_id, event_id)
            for run_id in observed
            for event_id in labelled_events.get(run_id, ())
        }
        reporting_runs = {run_id for run_id, _ in reported}
        scores.append(
            RuleScore(
                rule=rule.name,
                runs=len(observed),
                labelled=len(labelled),
                reported=len(reported),
                matched=len(reported & labelled),
                runs_agreeing=sum(
                    (run in reporting_runs) == label for run, label in observed.items()
                ),
                baseline_runs_agreeing=sum(
                    (run in released) == label for run, label in observed.items()
                ),
                reported_elsewhere=elsewhere,
                unlabelled=tuple(sorted(reported - labelled)),
                missed=tuple(sorted(labelled - reported)),
            )
        )
    return scores
