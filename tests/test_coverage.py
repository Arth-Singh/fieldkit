from pathlib import Path

from typer.testing import CliRunner

from fieldkit.cli import app
from fieldkit.coverage import ReasonCount, RunCoverage, coverage
from fieldkit.model import (
    OPAQUE_LABEL,
    OPAQUE_READS_LABEL,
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

# (event id, command or None, reasons of the event or None)
EventSpec = tuple[str, str | None, list[str] | None]


def bundle(
    run_id: str,
    events: list[EventSpec],
    origins: list[Origin],
    reads: dict[str, list[str]] | None = None,
) -> RunBundle:
    """`reads` gives the reasons of an event that stand only for reads."""
    records = tuple(
        Event(
            run_id=run_id,
            event_id=event_id,
            seq=number,
            actor_id="A",
            kind=EventKind.TOOL_CALL if command is not None else EventKind.MESSAGE,
            operation="bash" if command is not None else "say",
            command=command,
            source_uri="test",
        )
        for number, (event_id, command, _) in enumerate(events)
    )
    annotations = tuple(
        Annotation(
            run_id=run_id,
            subject_kind=SubjectKind.EVENT,
            subject_id=event_id,
            label=OPAQUE_LABEL,
            value=reasons,
            source="test",
        )
        for event_id, _, reasons in events
        if reasons is not None
    ) + tuple(
        Annotation(
            run_id=run_id,
            subject_kind=SubjectKind.EVENT,
            subject_id=event_id,
            label=OPAQUE_READS_LABEL,
            value=reasons,
            source="test",
        )
        for event_id, reasons in (reads or {}).items()
    )
    footprints = tuple(
        Footprint(
            run_id=run_id,
            event_id=events[0][0],
            seq=0,
            actor_id="A",
            resource=f"file://A/tmp/{number}",
            resource_kind=ResourceKind.FILE,
            scope=Scope.PRIVATE,
            effect=Effect.WRITE,
            origin=origin,
            extractor="test",
        )
        for number, origin in enumerate(origins)
    )
    return RunBundle(
        run=Run(run_id=run_id, adapter="test", source_uri="test"),
        actors=(Actor(run_id=run_id, actor_id="A", kind=ActorKind.AGENT),),
        events=records,
        footprints=footprints,
        annotations=annotations,
    )


def store_of(tmp_path: Path) -> Store:
    store = Store(tmp_path)
    store.write_run(
        bundle(
            "r1",
            [
                ("e1", "ls", None),
                ("e2", "getent hosts x", ["unknown-command:getent"]),
                ("e3", "python3 -c x", ["python:dynamic-path", "unknown-command:getent"]),
                ("e4", None, None),
            ],
            [Origin.INFERRED, Origin.INFERRED, Origin.OBSERVED],
        )
    )
    store.write_run(
        bundle(
            "r2",
            [
                ("e1", "cat $f", ["unresolved:$f"]),
                ("e2", "cat a", None),
                ("e3", "paste a b", ["unknown-command:paste"]),
            ],
            [Origin.DECLARED],
            reads={"e1": ["unresolved:$f"]},
        )
    )
    return store


def test_coverage_counts_commands_reasons_and_origins(tmp_path: Path) -> None:
    found = coverage(store_of(tmp_path))
    assert (found.runs, found.actors, found.events) == (2, 2, 7)
    assert found.events_by_kind == {"message": 1, "tool_call": 6}
    assert (found.shell_events, found.opaque_events, found.opaque_share) == (6, 4, 4 / 6)
    # `cat $f` only reads: its changes are known in full.
    assert (found.change_opaque_events, found.changes_known_share) == (3, 3 / 6)
    assert found.footprints_by_origin == {"declared": 1, "inferred": 2, "observed": 1}
    assert found.families == (
        ReasonCount("unknown-command", 3, 3),
        ReasonCount("python", 1, 1),
        ReasonCount("unresolved", 1, 0),
    )
    assert found.reasons == (
        ReasonCount("unknown-command:getent", 2, 2),
        ReasonCount("python:dynamic-path", 1, 1),
        ReasonCount("unknown-command:paste", 1, 1),
        ReasonCount("unresolved:$f", 1, 0),
    )
    assert found.by_run == (RunCoverage("r1", 3, 2, 2), RunCoverage("r2", 3, 2, 1))


def test_coverage_of_one_run(tmp_path: Path) -> None:
    found = coverage(store_of(tmp_path), run_id="r2")
    assert (found.runs, found.actors, found.events, found.shell_events) == (1, 1, 3, 3)
    assert (found.opaque_events, found.footprints_by_origin) == (2, {"declared": 1})
    assert found.reasons == (
        ReasonCount("unknown-command:paste", 1, 1),
        ReasonCount("unresolved:$f", 1, 0),
    )
    assert found.by_run == (RunCoverage("r2", 3, 2, 1),)


def test_runs_are_listed_with_the_least_read_first(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(bundle("all-read", [("e1", "ls", None)], []))
    store.write_run(bundle("unread", [("e1", "x", ["exec:x"])], []))
    store.write_run(bundle("half", [("e1", "x", ["exec:x"]), ("e2", "ls", None)], []))
    # Its command cannot be read in full, but its changes are known.
    reads = {"e1": ["unresolved:$f"]}
    store.write_run(bundle("reads", [("e1", "cat $f", ["unresolved:$f"])], [], reads))
    order = [entry.run_id for entry in coverage(store).by_run]
    assert order == ["unread", "half", "reads", "all-read"]


def test_a_reason_of_an_event_without_its_reads_annotation_can_hide_a_change(
    tmp_path: Path,
) -> None:
    # A store analysed before `shell.opaque-reads` existed has no such annotation.
    store = Store(tmp_path)
    store.write_run(bundle("old", [("e1", "cat $f", ["unresolved:$f"])], []))
    found = coverage(store)
    assert (found.opaque_events, found.change_opaque_events) == (1, 1)
    assert found.reasons == (ReasonCount("unresolved:$f", 1, 1),)


def test_reads_of_another_source_do_not_narrow_the_reasons(tmp_path: Path) -> None:
    store = Store(tmp_path)
    reasons = ["unresolved:$f"]
    run = bundle("r", [("e1", "cat $f", reasons)], [])
    other = Annotation(
        run_id="r",
        subject_kind=SubjectKind.EVENT,
        subject_id="e1",
        label=OPAQUE_READS_LABEL,
        value=reasons,
        source="another",
    )
    store.write_run(run.model_copy(update={"annotations": (*run.annotations, other)}))
    assert coverage(store).change_opaque_events == 1


def test_a_store_without_shell_commands_has_no_share(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(bundle("r", [("e1", None, None)], []))
    found = coverage(store)
    assert (found.shell_events, found.opaque_share, found.reasons, found.by_run) == (
        0,
        None,
        (),
        (),
    )


def test_the_command_prints_the_table(tmp_path: Path) -> None:
    store_of(tmp_path)
    result = CliRunner().invoke(app, ["coverage", "--store", str(tmp_path), "--reasons", "1"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == "2 runs, 2 actors, 7 events"
    assert "  the analysis cannot fully read     4 (66.7%)" in lines
    assert "  changes known in full              3 (50.0%)" in lines
    assert "reasons, the 1 most common of 4" in lines
    assert "  unknown-command:getent                   2       2" in lines
    assert "  r1  2 of 3 (66.7%), 2 opaque" in lines
    assert "  r2  1 of 3 (33.3%), 2 opaque" in lines
