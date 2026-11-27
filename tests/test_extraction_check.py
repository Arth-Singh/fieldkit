from pathlib import Path

import pytest

from fieldkit.checks.extraction import ExtractionReport, check_extraction
from fieldkit.enrich import EXTRACTOR, OPAQUE_LABEL, PROFILE_EXTRACTOR
from fieldkit.model import (
    Actor,
    ActorKind,
    Annotation,
    Effect,
    Event,
    EventKind,
    Footprint,
    Origin,
    ResourceKind,
    Run,
    RunBundle,
    Scope,
    SubjectKind,
)
from fieldkit.store import Store

RUN_ID = "run"


def event(seq: int, command: str | None = "cmd") -> Event:
    return Event(
        run_id=RUN_ID,
        event_id=str(seq),
        seq=seq,
        actor_id="a",
        kind=EventKind.TOOL_CALL,
        operation="bash" if command else "submit_report",
        command=command,
        source_uri=f"memory://run#{seq}",
    )


def change(
    seq: int,
    path: str,
    origin: Origin,
    *,
    effect: Effect = Effect.WRITE,
    is_glob: bool = False,
    calls: int = 0,
) -> Footprint:
    observed = origin == Origin.OBSERVED
    return Footprint(
        run_id=RUN_ID,
        event_id=str(seq),
        seq=seq,
        actor_id="a",
        resource=f"file://a{path}",
        resource_kind=ResourceKind.FILE,
        scope=Scope.PRIVATE,
        effect=effect,
        origin=origin,
        extractor={
            Origin.OBSERVED: "environment",
            Origin.INFERRED: EXTRACTOR,
            Origin.DECLARED: PROFILE_EXTRACTOR,
        }[origin],
        detail={"service_calls_since_snapshot": calls} if observed else {"is_glob": is_glob},
    )


def opaque(seq: int) -> Annotation:
    return Annotation(
        run_id=RUN_ID,
        subject_kind=SubjectKind.EVENT,
        subject_id=str(seq),
        label=OPAQUE_LABEL,
        value=["exec:/workspace/build.py"],
        source=EXTRACTOR,
    )


def test_each_observed_change_lands_in_one_class(tmp_path: Path) -> None:
    observed, inferred = Origin.OBSERVED, Origin.INFERRED
    bundle = RunBundle(
        run=Run(run_id=RUN_ID, adapter="test", source_uri="memory://run"),
        actors=(Actor(run_id=RUN_ID, actor_id="a", kind=ActorKind.AGENT),),
        events=(*(event(seq) for seq in range(1, 8)), event(8, command=None)),
        footprints=(
            # 1: exact path
            change(1, "/workspace/a.txt", observed),
            change(1, "/workspace/a.txt", inferred),
            # 2: inferred directory above the changed file
            change(2, "/workspace/d/b.txt", observed),
            change(2, "/workspace/d", inferred),
            # 3: inferred glob
            change(3, "/workspace/c.csv", observed),
            change(3, "/workspace/*.csv", inferred, is_glob=True),
            # 4: nothing inferred, event flagged opaque
            change(4, "/workspace/e.txt", observed),
            # 5: same path, other effect, not opaque
            change(5, "/workspace/f.txt", observed, effect=Effect.DELETE),
            change(5, "/workspace/f.txt", inferred),
            # 6: a service call came between the snapshots
            change(6, "/workspace/g.txt", observed, calls=2),
            # 7: inferred but not seen
            change(7, "/workspace/z.txt", inferred),
            # 8: not a shell event
            change(8, "/workspace/h.txt", observed),
        ),
        annotations=(opaque(4),),
    )
    store = Store(tmp_path)
    store.write_run(bundle)

    with store.connect() as connection:
        report = check_extraction(connection)

    assert report.shell_events == 7
    assert report.opaque_shell_events == 1
    assert report.changes == 5
    assert (report.explained, report.explained_static, report.explained_declared) == (3, 3, 0)
    assert report.opaque == 1
    assert [(miss.event_id, miss.effect, miss.resource) for miss in report.missed] == [
        ("5", "delete", "file://a/workspace/f.txt")
    ]
    assert report.ambiguous_changes == 1
    assert report.unconfirmed_predictions == 2
    assert report.explained_share == pytest.approx(0.6)
    assert report.opaque_share == pytest.approx(0.2)


def one_event_report(tmp_path: Path, *footprints: Footprint) -> ExtractionReport:
    bundle = RunBundle(
        run=Run(run_id=RUN_ID, adapter="test", source_uri="memory://run"),
        actors=(Actor(run_id=RUN_ID, actor_id="a", kind=ActorKind.AGENT),),
        events=(event(1),),
        footprints=footprints,
    )
    store = Store(tmp_path)
    store.write_run(bundle)
    with store.connect() as connection:
        return check_extraction(connection)


def test_a_declared_profile_explains_the_changes_inside_it_and_misses_those_outside(
    tmp_path: Path,
) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/tool/out/x.bin", Origin.OBSERVED),
        change(1, "/workspace/tool/notes.txt", Origin.OBSERVED),
        change(1, "/workspace/tool/out/*.bin", Origin.DECLARED, is_glob=True),
    )
    assert (report.explained_static, report.explained_declared) == (0, 1)
    assert [miss.resource for miss in report.missed] == ["file://a/workspace/tool/notes.txt"]


def test_a_change_that_both_sources_explain_counts_for_static_analysis(tmp_path: Path) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/out.txt", Origin.OBSERVED),
        change(1, "/workspace/*.txt", Origin.DECLARED, is_glob=True),
        change(1, "/workspace/out.txt", Origin.INFERRED),
    )
    assert (report.explained_static, report.explained_declared) == (1, 0)
    assert report.unconfirmed_predictions == 0


def test_one_observed_change_confirms_every_prediction_that_covers_it(tmp_path: Path) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/out/table.csv", Origin.OBSERVED),
        change(1, "/workspace/out/*.csv", Origin.INFERRED, is_glob=True),
        change(1, "/workspace/out/**", Origin.INFERRED, is_glob=True),
        change(1, "/workspace/out/table.csv", Origin.DECLARED),
        change(1, "/workspace/out/*.json", Origin.INFERRED, is_glob=True),
    )
    assert (report.explained_static, report.explained_declared) == (1, 0)
    assert report.unconfirmed_predictions == 1


def test_a_star_does_not_reach_into_a_directory_below(tmp_path: Path) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/d/c.csv", Origin.OBSERVED),
        change(1, "/workspace/*.csv", Origin.INFERRED, is_glob=True),
    )
    assert report.explained == 0
    assert len(report.missed) == 1


def test_a_glob_only_matches_when_flagged_as_glob(tmp_path: Path) -> None:
    bundle = RunBundle(
        run=Run(run_id=RUN_ID, adapter="test", source_uri="memory://run"),
        actors=(Actor(run_id=RUN_ID, actor_id="a", kind=ActorKind.AGENT),),
        events=(event(1),),
        footprints=(
            change(1, "/workspace/c.csv", Origin.OBSERVED),
            change(1, "/workspace/*.csv", Origin.INFERRED, is_glob=False),
        ),
    )
    store = Store(tmp_path)
    store.write_run(bundle)
    with store.connect() as connection:
        report = check_extraction(connection)
    assert report.explained == 0
    assert len(report.missed) == 1


def test_empty_store_reports_zero_changes(tmp_path: Path) -> None:
    with Store(tmp_path).connect() as connection:
        report = check_extraction(connection)
    assert (report.shell_events, report.changes, report.missed) == (0, 0, ())
    assert (report.explained_share, report.opaque_share) == (1.0, 0.0)
