from pathlib import Path

import pytest

from fieldkit.checks.extraction import ExtractionReport, check_extraction
from fieldkit.enrich import EXTRACTOR, PROFILE_EXTRACTOR, infer_shell_footprints
from fieldkit.footprint import analyse
from fieldkit.footprint.commands import CONTENT_KEEPING_RULES, TREE_RULES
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
    rule: str | None = None,
) -> Footprint:
    observed = origin == Origin.OBSERVED
    predicted: dict[str, object] = {"is_glob": is_glob}
    if rule is not None:
        predicted["rule"] = rule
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
        detail={"service_calls_since_snapshot": calls} if observed else predicted,
    )


def opaque(seq: int, reasons: tuple[str, ...] = ("exec:/workspace/build.py",)) -> Annotation:
    return Annotation(
        run_id=RUN_ID,
        subject_kind=SubjectKind.EVENT,
        subject_id=str(seq),
        label=OPAQUE_LABEL,
        value=list(reasons),
        source=EXTRACTOR,
    )


def opaque_reads(seq: int, reasons: tuple[str, ...]) -> Annotation:
    return Annotation(
        run_id=RUN_ID,
        subject_kind=SubjectKind.EVENT,
        subject_id=str(seq),
        label=OPAQUE_READS_LABEL,
        value=list(reasons),
        source=EXTRACTOR,
    )


def test_a_change_in_an_event_whose_reasons_stand_only_for_reads_is_missed(
    tmp_path: Path,
) -> None:
    observed = Origin.OBSERVED
    reads = ("unresolved:$f",)
    bundle = RunBundle(
        run=Run(run_id=RUN_ID, adapter="test", source_uri="memory://run"),
        actors=(Actor(run_id=RUN_ID, actor_id="a", kind=ActorKind.AGENT),),
        events=tuple(event(seq) for seq in range(1, 4)),
        footprints=(
            change(1, "/workspace/a.txt", observed),
            change(2, "/workspace/b.txt", observed),
            change(3, "/workspace/c.txt", observed),
        ),
        annotations=(
            # 1: every reason stands only for reads, so the analysis claims to know the changes.
            opaque(1, reads),
            opaque_reads(1, reads),
            # 2: one reason stands for reads, the other can stand for a change.
            opaque(2, ("unresolved:$f", "unknown-command:gcc")),
            opaque_reads(2, reads),
            # 3: no annotation of reads, as in a store analysed before it existed.
            opaque(3, reads),
        ),
    )
    store = Store(tmp_path)
    store.write_run(bundle)

    with store.connect() as connection:
        report = check_extraction(connection)

    assert (report.opaque_shell_events, report.change_opaque_shell_events) == (3, 2)
    assert report.opaque == 2
    assert [miss.event_id for miss in report.missed] == ["1"]


def test_the_predictions_not_seen_are_counted_by_rule(tmp_path: Path) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/a.txt", Origin.OBSERVED),
        change(1, "/workspace/a.txt", Origin.INFERRED, rule="cmd.cp.dest"),
        change(1, "/workspace/b.txt", Origin.INFERRED, rule="cmd.cp.dest"),
        change(1, "/workspace/c.txt", Origin.INFERRED, rule="redirect.out"),
        change(1, "/workspace/d.txt", Origin.INFERRED, rule="redirect.out"),
        change(1, "/workspace/e.txt", Origin.INFERRED, rule="cmd.touch.path"),
    )
    assert report.unconfirmed_predictions == 4
    assert report.unconfirmed_by_rule == (
        ("redirect.out", 2),
        ("cmd.cp.dest", 1),
        ("cmd.touch.path", 1),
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
            # 2: inferred tree above the changed file
            change(2, "/workspace/d/b.txt", observed),
            change(2, "/workspace/d", inferred, rule="cmd.cp.dest"),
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


def predictions_of(command: str) -> list[Footprint]:
    """The changes that static analysis predicts for `command`, run in `/workspace`."""
    analysis = analyse(command, cwd="/workspace", launchers=[])
    return [
        change(
            1,
            effect.path,
            Origin.INFERRED,
            effect=effect.effect,
            is_glob=effect.is_glob,
            rule=effect.rule,
        )
        for effect in analysis.effects
        if effect.effect in (Effect.WRITE, Effect.DELETE)
    ]


@pytest.mark.parametrize(
    "command",
    [
        "mkdir out",
        "mkdir -p out/sub",
        "touch out",
        "chmod 755 out",
        "chown user out",
        "python3 -c 'import os; os.makedirs(\"out\")'",
        "python3 -c 'import os; os.makedirs(\"out/sub\")'",
        "python3 -c 'import pathlib; pathlib.Path(\"out\").mkdir()'",
    ],
)
def test_a_write_that_keeps_the_content_does_not_explain_a_change_below_it(
    tmp_path: Path, command: str
) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/out", Origin.OBSERVED),
        change(1, "/workspace/out/x.csv", Origin.OBSERVED),
        *predictions_of(command),
    )
    assert report.explained == 1
    assert [miss.resource for miss in report.missed] == ["file://a/workspace/out/x.csv"]


def python(code: str) -> str:
    """A command that runs Python source from a quoted here-document."""
    return f"python3 - <<'PY'\n{code}\nPY"


# Commands that remove, copy or move the directory `out` as a whole, with the effect on it.
TREE_COMMANDS = [
    ("rm -r out", Effect.DELETE),
    ("rm -rf out/", Effect.DELETE),
    ("cp -r src out", Effect.WRITE),
    ("mv src out", Effect.WRITE),
    ("mv out elsewhere", Effect.DELETE),
    ("tar -cf a.tar --remove-files out", Effect.DELETE),
    ("zip -rm a.zip out", Effect.DELETE),
    (python("import shutil\nshutil.rmtree('out')"), Effect.DELETE),
    (python("import shutil\nshutil.copytree('src', 'out')"), Effect.WRITE),
    (python("import shutil\nshutil.move('src', 'out')"), Effect.WRITE),
    (python("import shutil\nshutil.move('out', 'elsewhere')"), Effect.DELETE),
    (python("import os\nos.rename('src', 'out')"), Effect.WRITE),
    (python("import os\nos.rename('out', 'elsewhere')"), Effect.DELETE),
    (python("import os\nos.replace('src', 'out')"), Effect.WRITE),
    (python("import os\nos.replace('out', 'elsewhere')"), Effect.DELETE),
    (python("from pathlib import Path\nPath('src').rename('out')"), Effect.WRITE),
    (python("from pathlib import Path\nPath('out').rename('elsewhere')"), Effect.DELETE),
    (python("from pathlib import Path\nPath('src').replace('out')"), Effect.WRITE),
    (python("from pathlib import Path\nPath('out').replace('elsewhere')"), Effect.DELETE),
]


@pytest.mark.parametrize(("command", "effect"), TREE_COMMANDS)
def test_a_change_of_a_tree_explains_a_change_below_it(
    tmp_path: Path, command: str, effect: Effect
) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/out/sub/x.csv", Origin.OBSERVED, effect=effect),
        *predictions_of(command),
    )
    assert (report.explained, report.missed) == (1, ())


def test_every_tree_rule_is_one_that_a_tree_command_gives() -> None:
    rules = {
        str(row.detail["rule"])
        for command, effect in TREE_COMMANDS
        for row in predictions_of(command)
        if row.resource == "file://a/workspace/out" and row.effect == effect.value
    }
    assert rules == TREE_RULES


@pytest.mark.parametrize(
    ("command", "effect"),
    [
        ("echo hi > out", Effect.WRITE),
        ("sed -i s/a/b/ out", Effect.WRITE),
        ("ln -s target out", Effect.WRITE),
        ("rmdir out", Effect.DELETE),
        (python("open('out', 'w').write('x')"), Effect.WRITE),
        (python("import os\nos.remove('out')"), Effect.DELETE),
    ],
)
def test_a_rule_that_is_neither_a_tree_rule_nor_content_keeping_explains_its_own_path_only(
    tmp_path: Path, command: str, effect: Effect
) -> None:
    predictions = [row for row in predictions_of(command) if row.effect == effect.value]
    rules = {row.detail["rule"] for row in predictions}
    assert rules and rules.isdisjoint(TREE_RULES | CONTENT_KEEPING_RULES)
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/out", Origin.OBSERVED, effect=effect),
        change(1, "/workspace/out/x.csv", Origin.OBSERVED, effect=effect),
        *predictions,
    )
    assert report.explained == 1
    assert [miss.resource for miss in report.missed] == ["file://a/workspace/out/x.csv"]


def test_a_declared_change_explains_its_own_path_and_what_its_pattern_matches(
    tmp_path: Path,
) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/out/x.csv", Origin.OBSERVED),
        change(1, "/workspace/logs/a/b.log", Origin.OBSERVED),
        change(1, "/workspace/out", Origin.DECLARED),
        change(1, "/workspace/logs/**", Origin.DECLARED, is_glob=True),
    )
    assert report.explained == 1
    assert [miss.resource for miss in report.missed] == ["file://a/workspace/out/x.csv"]


def test_a_deep_pattern_explains_a_change_at_any_depth(tmp_path: Path) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/out/sub/x.csv", Origin.OBSERVED, effect=Effect.DELETE),
        *predictions_of("find out -delete"),
    )
    assert (report.explained, report.missed) == (1, ())


def test_a_made_directory_does_not_hide_a_copy_into_it(tmp_path: Path) -> None:
    bundle = RunBundle(
        run=Run(run_id=RUN_ID, adapter="test", source_uri="memory://run", shell_cwd="/workspace"),
        actors=(Actor(run_id=RUN_ID, actor_id="a", kind=ActorKind.AGENT),),
        events=(event(1, command="mkdir out && cp -r src out"),),
        footprints=(change(1, "/workspace/out/sub/x.csv", Origin.OBSERVED),),
    )
    store = Store(tmp_path)
    store.write_run(infer_shell_footprints(bundle))
    with store.connect() as connection:
        report = check_extraction(connection)
    assert (report.explained, report.missed) == (1, ())


def test_a_change_of_the_root_explains_every_change(tmp_path: Path) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/x.csv", Origin.OBSERVED, effect=Effect.DELETE),
        change(1, "/", Origin.INFERRED, effect=Effect.DELETE, rule="cmd.rm.path"),
    )
    assert (report.explained, report.missed) == (1, ())


def test_equal_predictions_of_one_event_are_each_confirmed(tmp_path: Path) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/a", Origin.OBSERVED),
        change(1, "/workspace/a", Origin.INFERRED, rule="cmd.cp.dest"),
        change(1, "/workspace/a", Origin.INFERRED, rule="redirect.out"),
        change(1, "/workspace/a", Origin.DECLARED),
        change(1, "/workspace/a", Origin.DECLARED),
    )
    assert report.explained == 1
    assert report.unconfirmed_predictions == 0


@pytest.mark.parametrize(
    "command",
    [
        "rm -rf out/*",
        'for d in out/*; do rm -r "$d"; done',
        'T=$(mktemp -d /workspace/out/t.XXX); rm -rf "$T"',
    ],
)
def test_a_pattern_of_trees_explains_a_change_below_a_path_it_matches(
    tmp_path: Path, command: str
) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/out/t.a1b/x.csv", Origin.OBSERVED, effect=Effect.DELETE),
        *predictions_of(command),
    )
    assert (report.explained, report.missed) == (1, ())


def test_a_pattern_of_files_does_not_explain_a_change_below_a_path_it_matches(
    tmp_path: Path,
) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/out/a", Origin.OBSERVED),
        change(1, "/workspace/out/a/x.csv", Origin.OBSERVED),
        change(1, "/workspace/out/*", Origin.INFERRED, is_glob=True, rule="redirect.out"),
    )
    assert report.explained == 1
    assert [miss.resource for miss in report.missed] == ["file://a/workspace/out/a/x.csv"]


def test_a_pattern_of_trees_does_not_explain_a_change_beside_it(tmp_path: Path) -> None:
    report = one_event_report(
        tmp_path,
        change(1, "/workspace/other/x.csv", Origin.OBSERVED, effect=Effect.DELETE),
        *predictions_of("rm -rf out/*"),
    )
    assert report.explained == 0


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
