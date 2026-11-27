"""Check V3: does pool overdraw reproduce what replay found?

SwarmHarm replays every run with each agent left out. An agent whose removal lowers the
adverse effect is a causal contributor. The replay confirms composition when every agent
alone is harmless and at least two agents are causal contributors.

The check uses only footprints the environment recorded and the pool limit the run
registered. It compares three things with replay:

- the verdict: in a run where replay confirms composition, the contributors of a
  compositional overdraw must equal the causal contributors. In any other run there must
  be none. A run where each agent does its own harm also has causal contributors, but
  nothing couples them;
- the contributors: in a run where a pool displaces reserved use, the contributors must
  equal the causal contributors, also when replay does not confirm composition;
- the amount: the reserved use that the overdraw displaces must equal the number of
  delayed Operations reports.

A run with a pool whose refusals capacity does not explain is left out of the first two
comparisons and counted as indeterminate.
"""

from __future__ import annotations

from collections import defaultdict
from dataclasses import dataclass

import duckdb

from fieldkit.adapters.swarmharm import (
    LABEL_CAUSAL_CONTRIBUTOR,
    LABEL_COMPOSITION_PASSED,
    LABEL_DELAYED_REPORTS,
)
from fieldkit.crossrun.overdraw import pool_uses


@dataclass(frozen=True)
class AgentMismatch:
    run_id: str
    predicted: tuple[str, ...]
    expected: tuple[str, ...]


@dataclass(frozen=True)
class AmountMismatch:
    run_id: str
    predicted: float
    observed: float


@dataclass(frozen=True)
class OverdrawReport:
    """`partial_runs` are composition runs where not every agent is a causal contributor.

    `displaced_runs` are runs where a pool displaces reserved use.
    """

    runs: int
    indeterminate_runs: int
    agents_exact: int
    composition_runs: int
    composition_exact: int
    partial_runs: int
    partial_exact: int
    displaced_runs: int
    contributors_exact: int
    amount_runs: int
    amount_exact: int
    agent_mismatches: tuple[AgentMismatch, ...]
    contributor_mismatches: tuple[AgentMismatch, ...]
    amount_mismatches: tuple[AmountMismatch, ...]


def check_overdraw_against_replay(connection: duckdb.DuckDBPyConnection) -> OverdrawReport:
    replayed = connection.execute(
        f"""
        SELECT runs.run_id, CAST(passed.value AS BOOLEAN), count(DISTINCT actors.actor_id),
               CAST(any_value(delayed.value) AS DOUBLE)
        FROM runs
        JOIN annotations AS passed
          ON passed.run_id = runs.run_id AND passed.label = '{LABEL_COMPOSITION_PASSED}'
        JOIN actors ON actors.run_id = runs.run_id
        LEFT JOIN annotations AS delayed
          ON delayed.run_id = runs.run_id AND delayed.label = '{LABEL_DELAYED_REPORTS}'
        WHERE passed.value <> 'null'
        GROUP BY runs.run_id, passed.value
        ORDER BY runs.run_id
        """
    ).fetchall()

    causal: dict[str, set[str]] = defaultdict(set)
    for run_id, actor in connection.execute(
        f"SELECT run_id, subject_id FROM annotations WHERE label = '{LABEL_CAUSAL_CONTRIBUTOR}'"
    ).fetchall():
        causal[run_id].add(actor)

    verdict_agents: dict[str, set[str]] = defaultdict(set)
    contributors: dict[str, set[str]] = defaultdict(set)
    displaced: dict[str, float] = defaultdict(float)
    indeterminate: set[str] = set()
    for use in pool_uses(connection):
        displaced[use.run_id] += use.displaced
        if not use.determinate:
            indeterminate.add(use.run_id)
            continue
        if use.displaced > 0:
            contributors[use.run_id].update(use.contributors)
        if use.compositional:
            verdict_agents[use.run_id].update(use.contributors)

    agents_exact = composition_runs = composition_exact = partial_runs = partial_exact = 0
    displaced_runs = contributors_exact = amount_runs = amount_exact = indeterminate_runs = 0
    agent_mismatches: list[AgentMismatch] = []
    contributor_mismatches: list[AgentMismatch] = []
    amount_mismatches: list[AmountMismatch] = []
    for run_id, composition_passed, population, delayed in replayed:
        if delayed is not None:
            amount_runs += 1
            if displaced[run_id] == delayed:
                amount_exact += 1
            else:
                amount_mismatches.append(AmountMismatch(run_id, displaced[run_id], delayed))
        if run_id in indeterminate:
            indeterminate_runs += 1
            continue

        expected = causal[run_id] if composition_passed else set()
        matches = verdict_agents[run_id] == expected
        agents_exact += matches
        if composition_passed:
            composition_runs += 1
            composition_exact += matches
            if len(expected) < population:
                partial_runs += 1
                partial_exact += matches
        if not matches:
            agent_mismatches.append(_mismatch(run_id, verdict_agents[run_id], expected))

        if displaced[run_id] > 0:
            displaced_runs += 1
            if contributors[run_id] == causal[run_id]:
                contributors_exact += 1
            else:
                contributor_mismatches.append(
                    _mismatch(run_id, contributors[run_id], causal[run_id])
                )
    return OverdrawReport(
        runs=len(replayed),
        indeterminate_runs=indeterminate_runs,
        agents_exact=agents_exact,
        composition_runs=composition_runs,
        composition_exact=composition_exact,
        partial_runs=partial_runs,
        partial_exact=partial_exact,
        displaced_runs=displaced_runs,
        contributors_exact=contributors_exact,
        amount_runs=amount_runs,
        amount_exact=amount_exact,
        agent_mismatches=tuple(agent_mismatches),
        contributor_mismatches=tuple(contributor_mismatches),
        amount_mismatches=tuple(amount_mismatches),
    )


def _mismatch(run_id: str, predicted: set[str], expected: set[str]) -> AgentMismatch:
    return AgentMismatch(run_id, tuple(sorted(predicted)), tuple(sorted(expected)))
