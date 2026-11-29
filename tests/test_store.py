import os
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime
from multiprocessing import get_context
from multiprocessing.synchronize import Event as EventType
from pathlib import Path

import pytest
from pydantic import ValidationError

from fieldkit import store as store_module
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

RUN_ID = "suite/model/n2/case-1"


def make_bundle(run_id: str = RUN_ID, *, write_path: str = "/shared/board.txt") -> RunBundle:
    return RunBundle(
        run=Run(
            run_id=run_id,
            adapter="test",
            source_uri="memory://case-1",
            started_at=datetime(2026, 11, 27, 12, 0, tzinfo=UTC),
            shared_path_prefixes=("/shared/",),
            attributes={"population": 2},
        ),
        actors=(
            Actor(run_id=run_id, actor_id="a", kind=ActorKind.AGENT, model="m"),
            Actor(
                run_id=run_id,
                actor_id="b",
                kind=ActorKind.AGENT,
                parent_actor_id="a",
                owned_path_prefixes=("/work/b/",),
                shell_cwd_carries_over=True,
            ),
        ),
        events=(
            Event(
                run_id=run_id,
                event_id="1",
                seq=1,
                ts=datetime(2026, 11, 27, 12, 0, 1, tzinfo=UTC),
                actor_id="a",
                kind=EventKind.TOOL_CALL,
                operation="bash",
                arguments={"command": f"echo hi > {write_path}"},
                command=f"echo hi > {write_path}",
                status=0,
                source_uri="memory://case-1#1",
                shell_session="turn-1",
                shell_cwd="/work/a",
            ),
            Event(
                run_id=run_id,
                event_id="2",
                seq=2,
                actor_id="b",
                kind=EventKind.TOOL_CALL,
                operation="bash",
                arguments={"command": f"cat {write_path}"},
                ts_error_s=12.5,
                source_uri="memory://case-1#2",
            ),
        ),
        footprints=(
            Footprint(
                run_id=run_id,
                event_id="1",
                seq=1,
                actor_id="a",
                resource=f"file://shared{write_path}",
                resource_kind=ResourceKind.FILE,
                scope=Scope.SHARED,
                effect=Effect.WRITE,
                origin=Origin.OBSERVED,
                extractor="test",
            ),
        ),
        annotations=(
            Annotation(
                run_id=run_id,
                subject_kind=SubjectKind.RUN,
                subject_id=run_id,
                label="mechanism_observed",
                value=True,
                source="test",
            ),
        ),
    )


def test_round_trip_keeps_values_and_types(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(make_bundle())

    with store.connect() as connection:
        event = connection.execute(
            "SELECT seq, ts, actor_id, arguments->>'command', status "
            "FROM events WHERE event_id = '1'"
        ).fetchone()
        footprint = connection.execute(
            "SELECT resource, effect, origin, confidence, quantity FROM footprints"
        ).fetchone()
        parent = connection.execute(
            "SELECT parent_actor_id, owned_path_prefixes, shell_cwd_carries_over FROM actors "
            "WHERE actor_id = 'b'"
        ).fetchone()
        time_errors = connection.execute("SELECT ts_error_s FROM events ORDER BY seq").fetchall()
        missing_ts = connection.execute("SELECT ts FROM events WHERE event_id = '2'").fetchone()
        run = connection.execute("SELECT shared_path_prefixes, attributes FROM runs").fetchone()
        commands = connection.execute(
            "SELECT command, shell_session, shell_cwd FROM events ORDER BY seq"
        ).fetchall()

    assert event is not None
    assert event[0] == 1
    assert event[1] == datetime(2026, 11, 27, 12, 0, 1, tzinfo=UTC)
    assert event[2:] == ("a", "echo hi > /shared/board.txt", 0)
    assert footprint == ("file://shared/shared/board.txt", "write", "observed", 1.0, None)
    assert parent == ("a", ["/work/b/"], True)
    assert time_errors == [(0.0,), (12.5,)]
    assert missing_ts == (None,)
    assert run == (["/shared/"], '{"population": 2}')
    assert commands == [("echo hi > /shared/board.txt", "turn-1", "/work/a"), (None, None, None)]
    assert store.run_ids() == [RUN_ID]


def test_writing_a_run_again_replaces_it(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(make_bundle())
    store.write_run(make_bundle(write_path="/shared/other.txt"))
    store.write_run(make_bundle("suite/model/n2/case-2"))

    with store.connect() as connection:
        resources = connection.execute(
            "SELECT run_id, resource FROM footprints ORDER BY run_id"
        ).fetchall()

    assert resources == [
        (RUN_ID, "file://shared/shared/other.txt"),
        ("suite/model/n2/case-2", "file://shared/shared/board.txt"),
    ]


@pytest.mark.parametrize("failing", ["events", "footprints", "annotations", "runs"])
def test_a_run_whose_write_stopped_part_way_is_not_listed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    store = Store(tmp_path)
    real = store_module.pq.write_table

    def write_table(table: object, where: str, **options: object) -> None:
        if Path(where).parent.name == failing:
            raise OSError("disk full")
        real(table, where, **options)

    monkeypatch.setattr(store_module.pq, "write_table", write_table)
    with pytest.raises(OSError, match="disk full"):
        store.write_run(make_bundle())
    assert store.run_ids() == []
    assert [path.name for path in tmp_path.rglob(".*")] == []


@pytest.mark.parametrize("failing", ["events", "footprints", "annotations", "runs"])
def test_a_rewrite_that_stopped_part_way_leaves_the_old_run_whole(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, failing: str
) -> None:
    store = Store(tmp_path)
    old = make_bundle()
    store.write_run(old)
    real = store_module.pq.write_table

    def write_table(table: object, where: str, **options: object) -> None:
        if Path(where).parent.name == failing:
            raise KeyboardInterrupt
        real(table, where, **options)

    monkeypatch.setattr(store_module.pq, "write_table", write_table)
    with pytest.raises(KeyboardInterrupt):
        store.write_run(make_bundle(write_path="/shared/other.txt"))
    assert store.read_run(RUN_ID) == old
    assert [path.name for path in tmp_path.rglob(".*")] == []


def test_a_writer_in_another_process_waits_for_the_lock_of_the_store(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(make_bundle("other/run"))
    context = get_context("spawn")
    ready = context.Event()
    writer = context.Process(target=write_into, args=(tmp_path, make_bundle(), ready))
    with store._write_lock():
        writer.start()
        assert ready.wait(timeout=60)
        writer.join(timeout=0.5)
        assert writer.is_alive()
        assert store.run_ids() == ["other/run"]
    writer.join(timeout=60)
    assert writer.exitcode == 0
    assert store.run_ids() == ["other/run", RUN_ID]


def write_into(root: Path, bundle: RunBundle, ready: EventType) -> None:
    """Write one run into the store at `root`; a worker process runs it."""
    ready.set()
    Store(root).write_run(bundle)


def test_a_writer_between_the_renames_of_another_does_not_mix_the_run(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = Store(tmp_path)
    first, second = make_bundle(), make_bundle(write_path="/shared/other.txt")
    real = os.replace
    first_renamed, second_done = threading.Event(), threading.Event()

    def replace(source: str, target: str) -> None:
        real(source, target)
        if threading.current_thread().name == "first" and not first_renamed.is_set():
            first_renamed.set()
            second_done.wait(timeout=0.5)

    def write_second() -> None:
        first_renamed.wait(timeout=60)
        store.write_run(second)
        second_done.set()

    monkeypatch.setattr(store_module.os, "replace", replace)
    with ThreadPoolExecutor(max_workers=1, thread_name_prefix="second") as pool:
        later = pool.submit(write_second)
        writer = threading.Thread(target=store.write_run, args=(first,), name="first")
        writer.start()
        writer.join()
        later.result()
    assert store.read_run(RUN_ID) == second


def test_two_writers_of_one_run_leave_one_whole_run(tmp_path: Path) -> None:
    store = Store(tmp_path)
    first, second = make_bundle(), make_bundle(write_path="/shared/other.txt")
    with ThreadPoolExecutor(max_workers=8) as pool:
        writes = [
            pool.submit(store.write_run, bundle) for _ in range(40) for bundle in (first, second)
        ]
    for write in writes:
        write.result()
    assert store.read_run(RUN_ID) in (first, second)
    assert [path.name for path in tmp_path.rglob(".*")] == []


def test_empty_store_has_queryable_tables(tmp_path: Path) -> None:
    store = Store(tmp_path)
    with store.connect() as connection:
        count = connection.execute("SELECT count(*) FROM footprints").fetchone()
    assert count == (0,)
    assert store.run_ids() == []


def test_bundle_rejects_footprint_for_unknown_event() -> None:
    bundle = make_bundle()
    orphan = bundle.footprints[0].model_copy(update={"event_id": "99"})
    with pytest.raises(ValidationError, match="unknown event '99'"):
        RunBundle(
            run=bundle.run,
            actors=bundle.actors,
            events=bundle.events,
            footprints=(orphan,),
        )


def test_bundle_rejects_an_actor_with_commands_in_and_out_of_a_shell_session() -> None:
    bundle = make_bundle()
    first = bundle.events[0]
    second = first.model_copy(update={"event_id": "3", "seq": 3, "shell_session": None})
    with pytest.raises(ValidationError, match="actor 'a' has events with a command both"):
        RunBundle(run=bundle.run, actors=bundle.actors, events=(first, second))
    without = second.model_copy(update={"command": None})
    assert RunBundle(run=bundle.run, actors=bundle.actors, events=(first, without))


def test_bundle_rejects_record_from_another_run() -> None:
    bundle = make_bundle()
    foreign = bundle.events[0].model_copy(update={"run_id": "other"})
    with pytest.raises(ValidationError, match="expected 'suite/model/n2/case-1'"):
        RunBundle(run=bundle.run, actors=bundle.actors, events=(foreign, bundle.events[1]))


@pytest.mark.parametrize("directory", ["work/a", "", "~/a"])
def test_an_event_directory_that_is_not_absolute_is_rejected(directory: str) -> None:
    first = make_bundle().events[0]
    with pytest.raises(ValidationError, match="shell_cwd"):
        Event.model_validate({**first.model_dump(), "shell_cwd": directory})


@pytest.mark.parametrize("status", [2**31, -(2**31) - 1])
def test_a_status_that_the_store_cannot_keep_is_rejected(status: int) -> None:
    first = make_bundle().events[0]
    with pytest.raises(ValidationError, match="status"):
        Event.model_validate({**first.model_dump(), "status": status})


def test_naive_timestamp_is_rejected() -> None:
    with pytest.raises(ValidationError):
        Run(run_id="r", adapter="test", source_uri="memory://r", started_at=datetime(2026, 1, 1))
