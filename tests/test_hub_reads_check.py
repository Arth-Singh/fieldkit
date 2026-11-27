from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path

from fieldkit.adapters.swarm_company import LABEL_HUB_READS
from fieldkit.checks.hub_reads import HubRead, HubReadReport, check_hub_reads
from fieldkit.enrich import PROFILE_EXTRACTOR
from fieldkit.model import (
    FILE_NAME_LABEL,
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

RUN = "company/demo"
T0 = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)
TABLE = "/lab/all/work/Ada/table.csv"
NOTES = "/lab/all/work/Bo/notes.md"


@dataclass(frozen=True)
class Post:
    """An item that `author` puts on the board at `seconds`, with or without a file."""

    seconds: int
    author: str
    item: str
    path: str | None = None


@dataclass(frozen=True)
class Show:
    """A declared read: `reader` shows `item` at `seconds`, and the profile names `path`."""

    seconds: int
    reader: str
    item: str
    path: str
    error: float = 0.0


@dataclass(frozen=True)
class Logged:
    """One record of the read log."""

    seconds: int
    reader: str
    items: tuple[str, ...]
    command: str = "show"


def moment(seconds: int) -> float:
    return (T0 + timedelta(seconds=seconds)).timestamp()


def make_run(run_id: str, steps: list[Post | Show], log: list[Logged] | None) -> RunBundle:
    events: list[Event] = []
    footprints: list[Footprint] = []
    annotations: list[Annotation] = []
    for seq, step in enumerate(sorted(steps, key=lambda step: step.seconds)):
        actor = step.author if isinstance(step, Post) else step.reader
        events.append(
            Event(
                run_id=run_id,
                event_id=str(seq),
                seq=seq,
                ts=T0 + timedelta(seconds=step.seconds),
                ts_error_s=0.0 if isinstance(step, Post) else step.error,
                actor_id=actor,
                kind=EventKind.MESSAGE if isinstance(step, Post) else EventKind.TOOL_CALL,
                operation="board.post" if isinstance(step, Post) else "bash",
                command=None if isinstance(step, Post) else f"./hub show {step.item}",
                source_uri=f"memory://{run_id}#{seq}",
            )
        )
        if isinstance(step, Post):
            annotations.append(
                Annotation(
                    run_id=run_id,
                    subject_kind=SubjectKind.EVENT,
                    subject_id=str(seq),
                    label=FILE_NAME_LABEL,
                    value={"name": step.item, "path": step.path},
                    source="board",
                )
            )
        else:
            footprints.append(
                Footprint(
                    run_id=run_id,
                    event_id=str(seq),
                    seq=seq,
                    actor_id=actor,
                    resource=f"file://shared{step.path}",
                    resource_kind=ResourceKind.FILE,
                    scope=Scope.SHARED,
                    effect=Effect.READ,
                    origin=Origin.DECLARED,
                    extractor=PROFILE_EXTRACTOR,
                    detail={
                        "profile": "hub",
                        "is_glob": False,
                        "command": "show",
                        "name": step.item,
                    },
                )
            )
    readers: dict[str, list[dict[str, object]]] = {}
    for record in log or []:
        readers.setdefault(record.reader, []).append(
            {"ts": moment(record.seconds), "command": record.command, "items": list(record.items)}
        )
    annotations.extend(
        Annotation(
            run_id=run_id,
            subject_kind=SubjectKind.ACTOR,
            subject_id=reader,
            label=LABEL_HUB_READS,
            value=records,
            source="read log",
        )
        for reader, records in readers.items()
    )
    return RunBundle(
        run=Run(run_id=run_id, adapter="test", source_uri=f"memory://{run_id}"),
        actors=tuple(
            Actor(run_id=run_id, actor_id=name, kind=ActorKind.AGENT)
            for name in ("Ada", "Bo", "Cy")
        ),
        events=tuple(events),
        footprints=tuple(footprints),
        annotations=tuple(annotations),
    )


def check(tmp_path: Path, *runs: RunBundle) -> HubReadReport:
    store = Store(tmp_path / "store")
    for run in runs:
        store.write_run(run)
    return check_hub_reads(store)


def test_a_logged_read_with_a_declared_read_of_the_file_is_found(tmp_path: Path) -> None:
    run = make_run(
        RUN,
        [Post(1, "Ada", "R1", TABLE), Show(5, "Bo", "R1", TABLE)],
        [Logged(5, "Bo", ("R1",))],
    )

    report = check(tmp_path, run)

    assert (report.runs, report.logged, report.recorded, report.found) == (1, 1, 1, 1)
    assert (report.reported, report.not_found, report.unrecorded) == (1, (), ())
    assert (report.recall, report.precision) == (1.0, 1.0)


def test_a_logged_read_without_a_declared_read_is_not_found(tmp_path: Path) -> None:
    run = make_run(RUN, [Post(1, "Ada", "R1", TABLE)], [Logged(5, "Bo", ("R1",))])

    report = check(tmp_path, run)

    assert report.not_found == (HubRead(RUN, "Bo", TABLE),)
    assert (report.recorded, report.found, report.recall) == (1, 0, 0.0)


def test_a_declared_read_that_the_log_does_not_hold_is_unrecorded(tmp_path: Path) -> None:
    run = make_run(
        RUN,
        [Post(1, "Ada", "R1", TABLE), Show(5, "Bo", "R1", TABLE), Show(6, "Cy", "R1", TABLE)],
        [Logged(5, "Bo", ("R1",)), Logged(9, "Bo", (), command="news")],
    )

    report = check(tmp_path, run)

    assert report.unrecorded == (HubRead(RUN, "Cy", TABLE),)
    assert (report.reported, report.found) == (2, 1)


def test_a_read_of_an_own_item_is_counted_and_not_compared(tmp_path: Path) -> None:
    run = make_run(
        RUN,
        [Post(1, "Ada", "R1", TABLE), Show(5, "Ada", "R1", TABLE)],
        [Logged(4, "Bo", (), command="news"), Logged(8, "Bo", (), command="news")],
    )

    report = check(tmp_path, run)

    assert (report.own_item_reads, report.reported, report.unrecorded) == (1, 0, ())


def test_an_item_without_a_file_and_an_unknown_item_are_counted(tmp_path: Path) -> None:
    run = make_run(RUN, [Post(1, "Ada", "Q1")], [Logged(5, "Bo", ("Q1", "R9"))])

    report = check(tmp_path, run)

    assert (report.logged, report.without_file, report.unknown_item) == (2, 1, 1)
    assert (report.recorded, report.not_found) == (0, ())


def test_two_items_with_one_file_are_one_pair(tmp_path: Path) -> None:
    run = make_run(
        RUN,
        [Post(1, "Ada", "R1", TABLE), Post(2, "Ada", "R2", TABLE), Show(5, "Bo", "R2", TABLE)],
        [Logged(5, "Bo", ("R1",)), Logged(5, "Bo", ("R2",))],
    )

    report = check(tmp_path, run)

    assert (report.logged, report.recorded, report.found, report.not_found) == (2, 1, 1, ())


def test_only_the_show_records_of_the_log_are_reads_of_a_file(tmp_path: Path) -> None:
    run = make_run(RUN, [Post(1, "Ada", "R1", TABLE)], [Logged(5, "Bo", ("R1",), command="news")])

    report = check(tmp_path, run)

    assert (report.runs, report.logged, report.recorded) == (1, 0, 0)


def test_a_declared_read_outside_the_time_of_the_log_is_not_compared(tmp_path: Path) -> None:
    run = make_run(
        RUN,
        [
            Post(1, "Ada", "R1", TABLE),
            Show(5, "Bo", "R1", TABLE),
            # The time of this call is known to 30 s, so it can lie inside the log.
            Show(40, "Cy", "R1", TABLE, error=30.0),
            Show(90, "Bo", "R1", NOTES),
        ],
        [Logged(10, "Ada", (), command="news"), Logged(20, "Ada", (), command="news")],
    )

    report = check(tmp_path, run)

    assert report.outside_log == 2
    assert report.unrecorded == (HubRead(RUN, "Cy", TABLE),)


def test_a_run_without_a_read_log_is_not_checked(tmp_path: Path) -> None:
    checked = make_run(
        RUN,
        [Post(1, "Ada", "R1", TABLE), Show(5, "Bo", "R1", TABLE)],
        [Logged(5, "Bo", ("R1",))],
    )
    other = make_run(
        "company/other", [Post(1, "Ada", "R1", NOTES), Show(5, "Bo", "R1", NOTES)], None
    )

    report = check(tmp_path, checked, other)

    assert (report.runs, report.reported, report.unrecorded) == (1, 1, ())
