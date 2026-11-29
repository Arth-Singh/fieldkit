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
- opaque: no such prediction, but the event has an opaque reason that can stand for a
  change (`hidden_changes` of the view `shell_opacity`), so the gap is a known one;
- missed: neither. A missed change means the analysis or a profile claimed to know the
  changes of the event and was wrong. An event whose opaque reasons all stand only for
  reads claims to know its changes, so a change in it that no prediction explains is
  missed: it shows a reason that was wrongly classified as one that stands only for reads.

The explained share is the main number. An opaque change is a known gap, not a success:
a high opaque share makes the missed count look good for free.

The predicted changes that no observed change confirms are also counted by rule, so that a
rule that predicts changes which do not happen shows up.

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
from collections import Counter
from dataclasses import dataclass

import duckdb

from fieldkit.enrich import EXTRACTOR as SHELL_EXTRACTOR
from fieldkit.enrich import PROFILE_EXTRACTOR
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
    `unconfirmed_by_rule` counts them by the rule of the prediction (the profile for a
    declared one), the largest count first.

    `opaque_shell_events` are the shell events with an opaque reason, and
    `change_opaque_shell_events` those of them with a reason that can stand for a change.
    """

    shell_events: int
    opaque_shell_events: int
    change_opaque_shell_events: int
    changes: int
    explained_static: int
    explained_declared: int
    opaque: int
    missed: tuple[MissedChange, ...]
    ambiguous_changes: int
    unconfirmed_predictions: int
    unconfirmed_by_rule: tuple[tuple[str, int], ...] = ()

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
    counts = connection.execute(
        """
        SELECT count(*), count(opacity.event_id),
               count(*) FILTER (WHERE len(opacity.hidden_changes) > 0)
        FROM events
        LEFT JOIN shell_opacity AS opacity
          ON opacity.run_id = events.run_id AND opacity.event_id = events.event_id
        WHERE events.command IS NOT NULL
        """
    ).fetchone()
    if counts is None:
        raise RuntimeError("aggregate query returned no row")
    shell_events, opaque_events, change_opaque_events = map(int, counts)

    observed = connection.execute(
        f"""
        SELECT f.run_id, f.event_id, f.resource, f.effect, e.command,
               coalesce(CAST(f.detail->>'service_calls_since_snapshot' AS INTEGER), 0) AS calls,
               coalesce(len(opacity.hidden_changes) > 0, false) AS hides_changes
        FROM footprints AS f
        JOIN events AS e ON e.run_id = f.run_id AND e.event_id = f.event_id
        LEFT JOIN shell_opacity AS opacity
          ON opacity.run_id = f.run_id AND opacity.event_id = f.event_id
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
    # The rule of each prediction, or the profile of a declared one.
    rules: list[str] = []
    for row, (run_id, event_id, effect, resource, detail, origin) in enumerate(predicted_rows):
        info = json.loads(detail)
        is_declared = origin == Origin.DECLARED.value
        rules.append(f"profile:{info.get('profile')}" if is_declared else str(info.get("rule")))
        predicted.setdefault((run_id, event_id, effect), []).append(
            _Prediction(
                row,
                file_path(resource),
                bool(info.get("is_glob")),
                is_declared,
                info.get("rule"),
            )
        )

    explained_static = 0
    explained_declared = 0
    opaque = 0
    ambiguous = 0
    missed: list[MissedChange] = []
    confirmed: set[int] = set()
    for run_id, event_id, resource, effect, command, calls, hides_changes in observed:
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
        elif hides_changes:
            opaque += 1
        else:
            missed.append(MissedChange(run_id, event_id, resource, effect, command))

    unconfirmed = Counter(rule for row, rule in enumerate(rules) if row not in confirmed)
    return ExtractionReport(
        shell_events=shell_events,
        opaque_shell_events=opaque_events,
        change_opaque_shell_events=change_opaque_events,
        changes=explained_static + explained_declared + opaque + len(missed),
        explained_static=explained_static,
        explained_declared=explained_declared,
        opaque=opaque,
        missed=tuple(missed),
        ambiguous_changes=ambiguous,
        unconfirmed_predictions=len(predicted_rows) - len(confirmed),
        unconfirmed_by_rule=tuple(
            sorted(unconfirmed.items(), key=lambda item: (-item[1], item[0]))
        ),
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
