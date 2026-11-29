from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import NamedTuple

import pyarrow.parquet as pq
import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from fieldkit import _core
from fieldkit.cli import app
from fieldkit.crossrun.flow import FlowScan, Transfer, scan_transfers
from fieldkit.model import (
    Actor,
    ActorKind,
    Effect,
    Event,
    EventKind,
    Footprint,
    Origin,
    Outcome,
    ResourceKind,
    Run,
    RunBundle,
    Scope,
)
from fieldkit.store import Store

ACTORS = ("a", "b", "c")
POOL = "file://shared"


class Fp(NamedTuple):
    """One file footprint of a step. `path` is absolute; `namespace` picks the file tree.

    `is_glob` and `makes_directory` become the flags of the same name in the detail.
    """

    effect: Effect
    path: str
    origin: Origin = Origin.OBSERVED
    is_glob: bool = False
    outcome: Outcome = Outcome.APPLIED
    namespace: str = "shared"
    makes_directory: bool = False

    def detail(self) -> dict[str, bool]:
        flags = {"is_glob": self.is_glob, "makes_directory": self.makes_directory}
        return {key: True for key, value in flags.items() if value}


Step = tuple[str, Sequence[Fp]]
Spans = Sequence[tuple[float, float]]
START = datetime(2026, 11, 27, 12, 0, tzinfo=UTC)


def make_run(run_id: str, steps: Sequence[Step], spans: Spans | None = None) -> RunBundle:
    """Build a run with one event per step; event n has id and sequence number n.

    `spans` gives each event the seconds at which it starts and ends.
    """
    events = []
    footprints = []
    for seq, (actor, effects) in enumerate(steps, start=1):
        start, end = spans[seq - 1] if spans else (0.0, 0.0)
        events.append(
            Event(
                run_id=run_id,
                event_id=str(seq),
                seq=seq,
                ts=START + timedelta(seconds=(start + end) / 2) if spans else None,
                ts_error_s=(end - start) / 2,
                actor_id=actor,
                kind=EventKind.TOOL_CALL,
                operation="op",
                source_uri=f"memory://{run_id}#{seq}",
            )
        )
        footprints.extend(
            Footprint(
                run_id=run_id,
                event_id=str(seq),
                seq=seq,
                actor_id=actor,
                resource=f"file://{fp.namespace}{fp.path}",
                resource_kind=ResourceKind.FILE,
                scope=Scope.SHARED,
                effect=fp.effect,
                outcome=fp.outcome,
                origin=fp.origin,
                extractor="test",
                detail=fp.detail(),
            )
            for fp in effects
        )
    return RunBundle(
        run=Run(run_id=run_id, adapter="test", source_uri=f"memory://{run_id}"),
        actors=tuple(
            Actor(run_id=run_id, actor_id=actor, kind=ActorKind.AGENT) for actor in ACTORS
        ),
        events=tuple(events),
        footprints=tuple(footprints),
    )


def write(path: str, **kwargs: object) -> Fp:
    return Fp(Effect.WRITE, path, **kwargs)  # type: ignore[arg-type]


def read(path: str, **kwargs: object) -> Fp:
    return Fp(Effect.READ, path, **kwargs)  # type: ignore[arg-type]


def delete(path: str) -> Fp:
    return Fp(Effect.DELETE, path)


def make_directory(path: str, **kwargs: object) -> Fp:
    """A write that only makes a directory, as `mkdir -p` or `os.makedirs`."""
    return Fp(Effect.WRITE, path, makes_directory=True, **kwargs)  # type: ignore[arg-type]


def scan(tmp_path: Path, *steps: Step, spans: Spans | None = None, **kwargs: object) -> FlowScan:
    store = Store(tmp_path)
    store.write_run(make_run("r", steps, spans))
    return scan_transfers(store, **kwargs)  # type: ignore[arg-type]


def links(found: FlowScan) -> list[tuple[str, str, str, str, str]]:
    """Each transfer as (writer, write event, reader, read event, file)."""
    return [
        (t.writer, t.write_event, t.reader, t.read_event, t.resource.removeprefix(POOL))
        for t in found.transfers
    ]


def test_a_read_of_a_file_another_actor_wrote_is_a_transfer(tmp_path: Path) -> None:
    found = scan(tmp_path, ("a", [write("/n/x.csv")]), ("b", [read("/n/x.csv")]))
    assert found.transfers == (
        Transfer(
            run_id="r",
            resource="file://shared/n/x.csv",
            writer="a",
            write_event="1",
            write_seq=1,
            reader="b",
            read_event="2",
            read_seq=2,
            read_effect="read",
            read_origin="observed",
            through_pattern=False,
            own_write_in_event=False,
            concurrent=False,
        ),
    )


def test_a_read_of_the_actors_own_file_is_no_transfer(tmp_path: Path) -> None:
    assert links(scan(tmp_path, ("a", [write("/n/x")]), ("a", [read("/n/x")]))) == []


def test_a_read_before_the_write_is_no_transfer(tmp_path: Path) -> None:
    assert links(scan(tmp_path, ("b", [read("/n/x")]), ("a", [write("/n/x")]))) == []


def test_the_last_writer_is_the_source(tmp_path: Path) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/n/x")]),
        ("c", [write("/n/x")]),
        ("b", [read("/n/x")]),
        ("a", [read("/n/x")]),
    )
    assert links(found) == [("c", "2", "b", "3", "/n/x"), ("c", "2", "a", "4", "/n/x")]


def test_a_deleted_file_carries_nothing_until_it_is_written_again(tmp_path: Path) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/n/x")]),
        ("a", [delete("/n/x")]),
        ("b", [read("/n/x")]),
        ("c", [write("/n/x")]),
        ("b", [read("/n/x")]),
    )
    assert links(found) == [("c", "4", "b", "5", "/n/x")]


def test_a_pattern_read_takes_every_live_file_that_matches(tmp_path: Path) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/n/one.csv"), write("/n/gone.csv"), write("/n/deep/four.csv")]),
        ("c", [write("/n/two.csv"), write("/n/three.txt")]),
        ("a", [delete("/n/gone.csv")]),
        ("b", [read("/n/*.csv", origin=Origin.INFERRED, is_glob=True)]),
    )
    assert sorted(links(found)) == [
        ("a", "1", "b", "4", "/n/one.csv"),
        ("c", "2", "b", "4", "/n/two.csv"),
    ]
    assert {t.through_pattern for t in found.transfers} == {True}


def test_a_path_is_a_pattern_only_when_its_extractor_says_so(tmp_path: Path) -> None:
    found = scan(tmp_path, ("a", [write("/n/one.csv")]), ("b", [read("/n/*.csv")]))
    assert links(found) == []


def test_running_a_file_counts_as_reading_it(tmp_path: Path) -> None:
    found = scan(tmp_path, ("a", [write("/n/tool.sh")]), ("b", [Fp(Effect.EXECUTE, "/n/tool.sh")]))
    assert [(t.writer, t.reader, t.read_effect) for t in found.transfers] == [("a", "b", "execute")]


@pytest.mark.parametrize("execute_first", [False, True])
def test_an_event_that_reads_and_runs_a_file_is_reported_as_a_read(
    tmp_path: Path, execute_first: bool
) -> None:
    effects = [read("/n/tool.sh"), Fp(Effect.EXECUTE, "/n/tool.sh")]
    found = scan(
        tmp_path, ("a", [write("/n/tool.sh")]), ("b", effects[::-1] if execute_first else effects)
    )
    assert [(t.writer, t.reader, t.read_effect) for t in found.transfers] == [("a", "b", "read")]


def test_a_read_in_the_event_that_also_writes_the_file_is_marked(tmp_path: Path) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/n/x")]),
        ("b", [write("/n/x"), read("/n/x")]),
        ("c", [read("/n/x")]),
    )
    assert [(t.writer, t.reader, t.own_write_in_event) for t in found.transfers] == [
        ("a", "b", True),
        ("b", "c", False),
    ]


@pytest.mark.parametrize("delete_first", [False, True])
def test_a_file_that_one_event_deletes_and_writes_exists_afterwards(
    tmp_path: Path, delete_first: bool
) -> None:
    effects = [write("/n/x"), delete("/n/x")]
    found = scan(tmp_path, ("a", effects[::-1] if delete_first else effects), ("b", [read("/n/x")]))
    assert links(found) == [("a", "1", "b", "2", "/n/x")]
    assert [t.concurrent for t in found.transfers] == [False]


def test_a_refused_read_or_write_is_not_followed(tmp_path: Path) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/n/x")]),
        ("c", [write("/n/x", outcome=Outcome.DENIED)]),
        ("b", [read("/n/x", outcome=Outcome.DENIED)]),
        ("b", [read("/n/x")]),
    )
    assert links(found) == [("a", "1", "b", "4", "/n/x")]


def test_files_of_different_namespaces_do_not_mix(tmp_path: Path) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/work/x", namespace="a")]),
        ("b", [read("/work/x", namespace="b")]),
    )
    assert found.transfers == ()


def test_the_caller_chooses_which_origins_count(tmp_path: Path) -> None:
    steps: tuple[Step, ...] = (
        ("a", [write("/n/x"), write("/n/y", origin=Origin.INFERRED)]),
        ("b", [read("/n/x"), read("/n/x", origin=Origin.INFERRED), read("/n/y")]),
        ("c", [read("/n/x", origin=Origin.INFERRED)]),
    )
    everything = scan(tmp_path / "all", *steps)
    assert [(t.reader, t.resource[-1], t.read_origin) for t in everything.transfers] == [
        ("b", "x", "observed"),
        ("b", "y", "observed"),
        ("c", "x", "inferred"),
    ]
    inferred_reads = scan(
        tmp_path / "some",
        *steps,
        read_origins=(Origin.INFERRED,),
        write_origins=(Origin.OBSERVED,),
    )
    assert [(t.reader, t.resource[-1]) for t in inferred_reads.transfers] == [
        ("b", "x"),
        ("c", "x"),
    ]


def test_a_write_to_a_pattern_is_counted_and_not_followed(tmp_path: Path) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/n/*.csv", origin=Origin.DECLARED, is_glob=True)]),
        ("b", [read("/n/one.csv")]),
    )
    assert (found.transfers, found.unfollowed_pattern_writes) == ((), 1)


def test_a_write_that_makes_a_directory_is_counted_and_not_followed(tmp_path: Path) -> None:
    # `mkdir -p registry` of one actor, then `ls registry` and `ls *` of others.
    found = scan(
        tmp_path,
        ("a", [make_directory("/n/registry")]),
        ("b", [read("/n/registry")]),
        ("c", [read("/n/*", is_glob=True), Fp(Effect.EXECUTE, "/n/registry")]),
    )
    assert (found.transfers, found.directory_writes, found.unfollowed_pattern_writes) == ((), 1, 0)


def test_a_directory_made_where_a_file_was_written_leaves_the_version_of_the_file(
    tmp_path: Path,
) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/n/x")]),
        ("c", [make_directory("/n/x")]),
        ("b", [read("/n/x")]),
    )
    assert links(found) == [("a", "1", "b", "3", "/n/x")]
    assert found.directory_writes == 1


@pytest.mark.parametrize("delete_first", [False, True])
def test_a_delete_in_the_event_that_makes_a_directory_of_the_name_ends_the_version(
    tmp_path: Path, delete_first: bool
) -> None:
    # `rm -rf out && mkdir out`: the directory is no file, so nothing keeps the file of a.
    effects = [make_directory("/n/x"), delete("/n/x")]
    found = scan(
        tmp_path,
        ("a", [write("/n/x")]),
        ("c", effects[::-1] if delete_first else effects),
        ("b", [read("/n/x")]),
    )
    assert (found.transfers, found.directory_writes) == ((), 1)


def test_a_directory_write_in_an_event_without_time_puts_the_run_on_the_log_order(
    tmp_path: Path,
) -> None:
    # On the clock of the times, the write of event 2 overlaps the read; on the log order,
    # it is the settled source.
    timed = make_run(
        "r",
        [
            ("a", [write("/n/x")]),
            ("c", [write("/n/x")]),
            ("b", [read("/n/x")]),
            ("a", [make_directory("/n/d")]),
        ],
        [(0, 1), (4, 6), (5, 9), (10, 11)],
    )
    untimed = timed.events[3].model_copy(update={"ts": None})
    store = Store(tmp_path)
    store.write_run(
        RunBundle.model_validate({**dict(timed), "events": (*timed.events[:3], untimed)})
    )
    found = scan_transfers(store)
    assert (sources(found), found.directory_writes) == ([("2", "3", False)], 1)


def test_the_directory_flag_counts_on_a_write_only(tmp_path: Path) -> None:
    flagged_read = Fp(Effect.READ, "/n/x", makes_directory=True)
    flagged_delete = Fp(Effect.DELETE, "/n/y", makes_directory=True)
    found = scan(
        tmp_path,
        ("a", [write("/n/x"), write("/n/y")]),
        ("c", [flagged_delete]),
        ("b", [flagged_read, read("/n/y")]),
    )
    assert links(found) == [("a", "1", "b", "3", "/n/x")]
    assert found.directory_writes == 0


def test_a_write_to_a_pattern_that_makes_directories_counts_as_a_directory_write(
    tmp_path: Path,
) -> None:
    directories = make_directory("/n/*/cache", is_glob=True)
    found = scan(tmp_path, ("a", [directories, Fp(Effect.DELETE, "/n/*.tmp", is_glob=True)]))
    assert (found.directory_writes, found.unfollowed_pattern_writes) == (1, 1)


def test_the_command_prints_the_writes_it_does_not_follow(tmp_path: Path) -> None:
    store = Store(tmp_path)
    steps: list[Step] = [
        ("a", [write("/n/x"), make_directory("/n/d"), write("/n/*.csv", is_glob=True)]),
        ("b", [read("/n/x")]),
    ]
    store.write_run(make_run("r", steps))
    result = CliRunner().invoke(app, ["transfers", "--store", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "r\t1 transfers\t1 files\t1 pairs of writer and reader",
        "1 transfer in 1 of 1 run",
        "writes to a pattern, not followed: 1",
        "writes that make a directory, not followed: 1",
    ]


def test_the_command_says_when_it_finds_no_transfer(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(make_run("first", [("a", [write("/n/x")])]))
    store.write_run(make_run("second", [("b", [read("/n/x")])]))
    result = CliRunner().invoke(app, ["transfers", "--store", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == ["0 transfers in 0 of 2 runs"]


def test_runs_are_followed_apart_and_one_run_can_be_chosen(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(make_run("first", [("a", [write("/n/x")])]))
    store.write_run(
        make_run("second", [("b", [read("/n/x")]), ("c", [write("/n/y")]), ("b", [read("/n/y")])])
    )
    every = scan_transfers(store)
    first = scan_transfers(store, run_id="first")
    assert [(t.run_id, t.writer, t.reader) for t in every.transfers] == [("second", "c", "b")]
    assert first.transfers == ()


def sources(found: FlowScan) -> list[tuple[str, str, bool]]:
    """Each transfer as (write event, read event, order unsettled)."""
    return [(t.write_event, t.read_event, t.concurrent) for t in found.transfers]


def test_a_read_sees_the_last_write_that_ended_before_it_began(tmp_path: Path) -> None:
    # Event 3 began at second 5, before the write of event 2 ended at second 6.
    found = scan(
        tmp_path,
        ("a", [write("/n/x")]),
        ("c", [write("/n/x")]),
        ("b", [read("/n/x")]),
        spans=[(0, 1), (4, 6), (5, 9)],
    )
    assert sources(found) == [("1", "3", False), ("2", "3", True)]


def test_a_write_that_overlaps_a_read_logged_before_it_is_a_possible_source(
    tmp_path: Path,
) -> None:
    found = scan(tmp_path, ("b", [read("/n/x")]), ("a", [write("/n/x")]), spans=[(2, 8), (3, 9)])
    assert sources(found) == [("2", "1", True)]


def test_a_write_that_began_after_the_read_ended_is_no_source(tmp_path: Path) -> None:
    found = scan(tmp_path, ("b", [read("/n/x")]), ("a", [write("/n/x")]), spans=[(2, 3), (4, 9)])
    assert sources(found) == []


def test_a_write_that_begins_at_the_instant_the_read_ends_is_a_possible_source(
    tmp_path: Path,
) -> None:
    found = scan(tmp_path, ("b", [read("/n/x")]), ("a", [write("/n/x")]), spans=[(2, 3), (3, 9)])
    assert sources(found) == [("2", "1", True)]


def test_a_write_that_ends_at_the_instant_the_read_begins_is_a_possible_source(
    tmp_path: Path,
) -> None:
    # The write did not end before the read began, so it is not the settled source.
    found = scan(tmp_path, ("a", [write("/n/x")]), ("b", [read("/n/x")]), spans=[(0, 3), (3, 9)])
    assert sources(found) == [("1", "2", True)]


def test_two_events_at_one_instant_are_possible_sources_of_each_other(tmp_path: Path) -> None:
    # Neither event has a length, and both are at second 5: the log does not settle their
    # order. Each one reads the file that the other one writes.
    found = scan(
        tmp_path,
        ("a", [write("/n/x"), read("/n/y")]),
        ("b", [write("/n/y"), read("/n/x")]),
        spans=[(5, 5), (5, 5)],
    )
    assert sources(found) == [("2", "1", True), ("1", "2", True)]


def test_events_at_one_instant_do_not_make_an_actor_its_own_source(tmp_path: Path) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/n/x")]),
        ("a", [read("/n/x")]),
        ("b", [read("/n/x")]),
        spans=[(5, 5), (5, 5), (5, 5)],
    )
    assert sources(found) == [("1", "3", True)]


def test_two_writes_whose_order_is_unsettled_are_both_sources(tmp_path: Path) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/n/x")]),
        ("c", [write("/n/x")]),
        ("b", [read("/n/x")]),
        spans=[(0, 5), (1, 4), (6, 7)],
    )
    assert sources(found) == [("1", "3", False), ("2", "3", True)]


def test_a_delete_that_ended_before_the_read_hides_the_writes_before_it(tmp_path: Path) -> None:
    found = scan(
        tmp_path,
        ("a", [write("/n/x")]),
        ("a", [delete("/n/x")]),
        ("c", [write("/n/x")]),
        ("b", [read("/n/x")]),
        spans=[(0, 1), (2, 3), (4, 8), (5, 6)],
    )
    assert sources(found) == [("3", "4", True)]


def test_a_run_with_an_event_without_time_uses_the_log_order(tmp_path: Path) -> None:
    timed = make_run(
        "r",
        [("a", [write("/n/x")]), ("c", [write("/n/x")]), ("b", [read("/n/x")])],
        [(0, 1), (4, 6), (5, 9)],
    )
    untimed = timed.events[0].model_copy(update={"ts": None})
    store = Store(tmp_path)
    store.write_run(
        RunBundle.model_validate({**dict(timed), "events": (untimed, *timed.events[1:])})
    )
    assert sources(scan_transfers(store)) == [("2", "3", False)]


def test_no_origins_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="at least one origin"):
        scan(tmp_path, ("a", [write("/n/x")]), read_origins=())


def test_a_store_directory_that_does_not_exist_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="no-store"):
        scan_transfers(Store(tmp_path / "no-store"))


def test_a_store_without_tables_has_no_transfers(tmp_path: Path) -> None:
    assert scan_transfers(Store(tmp_path)) == FlowScan((), 0, 0)


def test_a_table_file_without_a_column_is_an_error_that_names_file_and_column(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path)
    store.write_run(make_run("r", [("a", [write("/n/x")]), ("b", [read("/n/x")])]))
    (file,) = (tmp_path / "footprints").glob("*.parquet")
    pq.write_table(pq.read_table(file).drop_columns(["origin"]), file)
    expected = f"table 'footprints', file .*{file.name}, column 'origin': .*does not have"
    with pytest.raises(ValueError, match=expected):
        scan_transfers(store)


def test_a_column_with_a_type_the_core_cannot_cast_is_an_error(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(make_run("r", [("a", [write("/n/x")]), ("b", [read("/n/x")])]))
    (file,) = (tmp_path / "events").glob("*.parquet")
    table = pq.read_table(file)
    position = table.schema.get_field_index("ts_error_s")
    pq.write_table(table.set_column(position, "ts_error_s", [["soon"] * len(table)]), file)
    with pytest.raises(ValueError, match="column 'ts_error_s': the column has type Utf8"):
        scan_transfers(store)


def test_an_origin_that_the_core_does_not_know_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="unknown origin 'guessed'"):
        _core.scan_transfers(tmp_path, ["guessed"], ["observed"])


FILES = ("/n/p", "/n/q")
footprint_strategy = st.tuples(
    st.sampled_from([Effect.READ, Effect.WRITE, Effect.DELETE]), st.sampled_from(FILES)
)
step_strategy = st.tuples(
    st.sampled_from(ACTORS), st.lists(footprint_strategy, min_size=1, max_size=3, unique=True)
)


def expected_links(
    steps: Sequence[tuple[str, list[tuple[Effect, str]]]],
) -> set[tuple[str, int, str, int, str]]:
    """Look back from every read to the last earlier event that changed the file."""
    found = set()
    for index, (reader, effects) in enumerate(steps):
        for effect, path in effects:
            if effect != Effect.READ:
                continue
            for earlier in range(index - 1, -1, -1):
                writer, changes = steps[earlier]
                kinds = {
                    kind for kind, changed in changes if changed == path and kind != Effect.READ
                }
                if not kinds:
                    continue
                if Effect.WRITE in kinds and writer != reader:
                    found.add((writer, earlier + 1, reader, index + 1, path))
                break
    return found


@settings(max_examples=150, deadline=None)
@given(steps=st.lists(step_strategy, min_size=1, max_size=12))
def test_transfers_equal_a_backward_search_from_every_read(
    tmp_path_factory: pytest.TempPathFactory, steps: list[tuple[str, list[tuple[Effect, str]]]]
) -> None:
    found = scan(
        tmp_path_factory.mktemp("flow"),
        *[(actor, [Fp(effect, path) for effect, path in effects]) for actor, effects in steps],
    )
    assert {
        (t.writer, t.write_seq, t.reader, t.read_seq, t.resource.removeprefix(POOL))
        for t in found.transfers
    } == expected_links(steps)
