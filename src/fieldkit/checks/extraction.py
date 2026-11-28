"""Check V1: do predicted footprints explain the file changes the environment recorded?

A prediction is an inferred footprint from static analysis of a shell command, or a
declared footprint from the profile of a program the command runs. Each observed change
of a private file by a shell event falls into one class:

- explained: a prediction of the same event names the path or a pattern that matches it,
  with the same effect. A prediction under a tree rule (`TREE_RULES`: `rm`, `cp`, `mv`,
  `shutil.rmtree`, `shutil.copytree`, a rename, ...) also explains a change below its path,
  since it removes, copies or moves a directory as a whole. Every other prediction, a
  declared one too, explains a change of its own path only: a written file or a made
  directory has nothing below it;
- opaque: no such prediction, but the event is flagged as opaque, so the gap is a known
  one;
- missed: neither. A missed change means the analysis or a profile claimed to know the
  event and was wrong.

The explained share is the main number. An opaque change is a known gap, not a success:
a high opaque share makes the missed count look good for free.

Known gaps, each of which can only give a missed change, never a false explained one:

- A pattern of trees, as in `rm -rf out/*`, explains the paths it matches but not a change
  below one of them, such as `out/sub/x`.
- `cp -r SRC DIR/` is predicted as a write of `DIR/SRC`, the case where `DIR` exists. Where
  a copy to a missing `DIR` lands is not settled here.
- `chmod -R` and `chown -R` change attributes below their path. An adapter that records such
  a change as a write gets it as missed.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

import duckdb

from fieldkit.enrich import EXTRACTOR as SHELL_EXTRACTOR
from fieldkit.enrich import OPAQUE_LABEL, PROFILE_EXTRACTOR
from fieldkit.footprint.commands import TREE_RULES
from fieldkit.model import Effect, Origin, Outcome, ResourceKind, Scope
from fieldkit.resources import file_path, path_matches

CHANGE_EFFECTS = (Effect.WRITE.value, Effect.DELETE.value)


@dataclass(frozen=True)
class MissedChange:
    run_id: str
    event_id: str
    resource: str
    effect: str
    command: str


@dataclass(frozen=True)
class ExtractionReport:
    """`unconfirmed_predictions` are predicted changes with no observed change.

    A predicted change is confirmed when it covers an observed change of its event that
    is not left out as ambiguous. One observed change can confirm several predictions.
    """

    shell_events: int
    opaque_shell_events: int
    changes: int
    explained_static: int
    explained_declared: int
    opaque: int
    missed: tuple[MissedChange, ...]
    ambiguous_changes: int
    unconfirmed_predictions: int

    @property
    def explained(self) -> int:
        return self.explained_static + self.explained_declared

    @property
    def explained_share(self) -> float:
        return 1.0 if self.changes == 0 else self.explained / self.changes

    @property
    def opaque_share(self) -> float:
        return 0.0 if self.changes == 0 else self.opaque / self.changes


def check_extraction(connection: duckdb.DuckDBPyConnection) -> ExtractionReport:
    """Score predicted against observed private-file changes of shell events in the store.

    Observed changes that followed a service call since the previous file snapshot are
    counted as ambiguous and left out, because the service may have made them. A change
    that both sources explain counts as explained by static analysis.
    """
    shell_events, opaque_events = _one_row(
        connection,
        f"""
        SELECT count(*), count(*) FILTER (WHERE opaque.subject_id IS NOT NULL)
        FROM events
        LEFT JOIN annotations AS opaque
          ON opaque.run_id = events.run_id AND opaque.subject_id = events.event_id
         AND opaque.subject_kind = 'event' AND opaque.label = '{OPAQUE_LABEL}'
        WHERE events.command IS NOT NULL
        """,
    )

    observed = connection.execute(
        f"""
        SELECT f.run_id, f.event_id, f.resource, f.effect, e.command,
               coalesce(CAST(f.detail->>'service_calls_since_snapshot' AS INTEGER), 0) AS calls,
               opaque.subject_id IS NOT NULL AS is_opaque
        FROM footprints AS f
        JOIN events AS e ON e.run_id = f.run_id AND e.event_id = f.event_id
        LEFT JOIN annotations AS opaque
          ON opaque.run_id = f.run_id AND opaque.subject_id = f.event_id
         AND opaque.subject_kind = 'event' AND opaque.label = '{OPAQUE_LABEL}'
        WHERE f.origin = '{Origin.OBSERVED.value}'
          AND f.outcome = '{Outcome.APPLIED.value}'
          AND f.resource_kind = '{ResourceKind.FILE.value}'
          AND f.scope = '{Scope.PRIVATE.value}'
          AND f.effect IN {CHANGE_EFFECTS}
          AND e.command IS NOT NULL
        ORDER BY f.run_id, f.seq, f.resource
        """
    ).fetchall()

    predicted: dict[tuple[str, str, str], list[_Prediction]] = {}
    predicted_rows = connection.execute(
        f"""
        SELECT run_id, event_id, effect, resource, detail, origin
        FROM footprints
        WHERE ((origin = '{Origin.INFERRED.value}' AND extractor = '{SHELL_EXTRACTOR}')
            OR (origin = '{Origin.DECLARED.value}' AND extractor = '{PROFILE_EXTRACTOR}'))
          AND outcome = '{Outcome.APPLIED.value}'
          AND resource_kind = '{ResourceKind.FILE.value}' AND scope = '{Scope.PRIVATE.value}'
          AND effect IN {CHANGE_EFFECTS}
        """
    ).fetchall()
    for row, (run_id, event_id, effect, resource, detail, origin) in enumerate(predicted_rows):
        info = json.loads(detail)
        predicted.setdefault((run_id, event_id, effect), []).append(
            _Prediction(
                row,
                file_path(resource),
                bool(info.get("is_glob")),
                origin == Origin.DECLARED.value,
                info.get("rule"),
            )
        )

    explained_static = 0
    explained_declared = 0
    opaque = 0
    ambiguous = 0
    missed: list[MissedChange] = []
    confirmed: set[int] = set()
    for run_id, event_id, resource, effect, command, calls, is_opaque in observed:
        if calls > 0:
            ambiguous += 1
            continue
        path = file_path(resource)
        covering = [
            prediction
            for prediction in predicted.get((run_id, event_id, effect), [])
            if prediction.covers(path)
        ]
        if covering:
            is_declared_only = all(prediction.declared for prediction in covering)
            explained_declared += is_declared_only
            explained_static += not is_declared_only
            confirmed.update(prediction.row for prediction in covering)
        elif is_opaque:
            opaque += 1
        else:
            missed.append(MissedChange(run_id, event_id, resource, effect, command))

    return ExtractionReport(
        shell_events=shell_events,
        opaque_shell_events=opaque_events,
        changes=explained_static + explained_declared + opaque + len(missed),
        explained_static=explained_static,
        explained_declared=explained_declared,
        opaque=opaque,
        missed=tuple(missed),
        ambiguous_changes=ambiguous,
        unconfirmed_predictions=len(predicted_rows) - len(confirmed),
    )


@dataclass(frozen=True)
class _Prediction:
    """One predicted footprint: `row` tells it apart from an equal one of the same event.

    `rule` is the rule of an inferred footprint, else None.
    """

    row: int
    path: str
    is_glob: bool
    declared: bool
    rule: str | None

    def covers(self, path: str) -> bool:
        if self.path == path:
            return True
        reaches_below = self.rule in TREE_RULES
        if reaches_below and path.startswith(self.path.rstrip("/") + "/"):
            return True
        return self.is_glob and path_matches(self.path, path)


def _one_row(connection: duckdb.DuckDBPyConnection, query: str) -> tuple[int, int]:
    row = connection.execute(query).fetchone()
    if row is None:
        raise RuntimeError("aggregate query returned no row")
    return int(row[0]), int(row[1])
