"""The Rust scan gives the transfers of the Python reference, field by field."""

import math
import tempfile
from collections.abc import Sequence
from datetime import timedelta
from pathlib import Path
from typing import NamedTuple

import reference_flow
from hypothesis import given, settings
from hypothesis import strategies as st
from test_flow import ACTORS, START, Fp

from fieldkit.crossrun.flow import FlowScan, scan_transfers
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

MICROSECONDS = 1_000_000


class Step(NamedTuple):
    """One event: its actor, its file footprints, and its time.

    `time` is the middle of the span in microseconds after `START` and the error in
    seconds, or None for an event without a time.
    """

    actor: str
    footprints: Sequence[Fp]
    time: tuple[int, float] | None


def bundle_of(run_id: str, steps: Sequence[Step], order: Sequence[int] | None = None) -> RunBundle:
    """Build a run with one event per step. `order` permutes the footprint rows."""
    events = []
    footprints = []
    for seq, step in enumerate(steps, start=1):
        middle, error = step.time or (0, 0.0)
        events.append(
            Event(
                run_id=run_id,
                event_id=f"e{seq}",
                seq=seq,
                ts=START + timedelta(microseconds=middle) if step.time else None,
                ts_error_s=error,
                actor_id=step.actor,
                kind=EventKind.TOOL_CALL,
                operation="op",
                source_uri=f"memory://{run_id}#{seq}",
            )
        )
        footprints.extend(
            Footprint(
                run_id=run_id,
                event_id=f"e{seq}",
                seq=seq,
                actor_id=step.actor,
                resource=f"file://{fp.namespace}{fp.path}",
                resource_kind=ResourceKind.FILE,
                scope=Scope.SHARED,
                effect=fp.effect,
                outcome=fp.outcome,
                origin=fp.origin,
                extractor="test",
                detail=fp.detail(),
            )
            for fp in step.footprints
        )
    if order is not None:
        footprints = [footprints[index] for index in order]
    return RunBundle(
        run=Run(run_id=run_id, adapter="test", source_uri=f"memory://{run_id}"),
        actors=tuple(
            Actor(run_id=run_id, actor_id=actor, kind=ActorKind.AGENT)
            for actor in sorted({*ACTORS, *(step.actor for step in steps)})
        ),
        events=tuple(events),
        footprints=tuple(footprints),
    )


def both_scans(store: Store, **options: object) -> tuple[FlowScan, FlowScan]:
    """The result of the Rust scan and of the Python reference."""
    with store.connect() as connection:
        expected = reference_flow.scan_transfers(connection, **options)  # type: ignore[arg-type]
    return scan_transfers(store, **options), expected  # type: ignore[arg-type]


PATHS = ("/n/p", "/n/q", "/n/d/p")
PATTERNS = ("/n/*", "/n/**", "/**/p", "/n/[pq]")
# Run ids whose order differs between byte order and the order of a dictionary.
RUN_IDS = ("r", "R", "r#1", "r-10", "r-2", "é", "s/1")
ALL_ORIGINS = tuple(Origin)

# A path is mostly a pattern when it looks like one, but not always: a file can have `*`
# in its name, and an extractor can call an exact path a pattern.
plain_path = st.tuples(st.sampled_from(PATHS), st.sampled_from([False] * 9 + [True]))
pattern_path = st.tuples(st.sampled_from(PATTERNS), st.sampled_from([True] * 4 + [False]))
# Some footprints say that they make a directory. The flag counts on a write only, so it
# comes on the other effects too.
makes_directory = st.sampled_from([False] * 4 + [True])
footprints = st.builds(
    lambda effect, path, origin, outcome, namespace, directory: Fp(
        effect, path[0], origin, path[1], outcome, namespace, directory
    ),
    st.sampled_from([Effect.READ] * 4 + [Effect.WRITE] * 4 + [Effect.DELETE, Effect.EXECUTE]),
    st.one_of(plain_path, plain_path, plain_path, pattern_path),
    st.sampled_from([Origin.OBSERVED] * 3 + [Origin.INFERRED] * 2 + [Origin.DECLARED]),
    st.sampled_from([Outcome.APPLIED] * 9 + [Outcome.DENIED]),
    st.sampled_from(["shared"] * 5 + ["a"]),
    makes_directory,
)
# Spans on a coarse grid touch and overlap often. Spans with any length do not.
grid_times = st.tuples(
    st.integers(0, 12).map(lambda halves: halves * MICROSECONDS // 2),
    st.integers(0, 3).map(lambda halves: halves / 2),
)
free_times = st.tuples(
    st.integers(0, 6 * MICROSECONDS), st.floats(0, 2, allow_nan=False, allow_subnormal=False)
)
times = st.one_of(grid_times, grid_times, free_times)


@st.composite
def runs(draw: st.DrawFn) -> list[Step]:
    """The steps of one run: with a time for every event, for some events, or for none."""
    clock = draw(st.sampled_from(["every", "every", "every", "some", "none"]))
    time = {"every": times, "some": st.none() | times, "none": st.none()}[clock]
    step = st.builds(
        Step, st.sampled_from(ACTORS), st.lists(footprints, min_size=1, max_size=4), time
    )
    return draw(st.lists(step, min_size=2, max_size=14))


@st.composite
def stores(draw: st.DrawFn) -> list[RunBundle]:
    """One to three runs, with their footprint rows in any order."""
    run_ids = draw(st.lists(st.sampled_from(RUN_IDS), min_size=1, max_size=3, unique=True))
    bundles = []
    for run_id in run_ids:
        steps = draw(runs())
        count = sum(len(step.footprints) for step in steps)
        order = draw(st.permutations(range(count)))
        bundles.append(bundle_of(run_id, steps, order))
    return bundles


# Most scans follow every origin, and most scans follow every run.
origin_sets = st.just(ALL_ORIGINS) | st.lists(
    st.sampled_from(ALL_ORIGINS), min_size=1, max_size=3, unique=True
).map(tuple)
chosen_runs = st.none() | st.none() | st.sampled_from(RUN_IDS)


@settings(max_examples=200, deadline=None)
@given(
    bundles=stores(),
    read_origins=origin_sets,
    write_origins=origin_sets,
    chosen=chosen_runs,
)
def test_random_runs_give_the_transfers_of_the_reference(
    bundles: list[RunBundle],
    read_origins: tuple[Origin, ...],
    write_origins: tuple[Origin, ...],
    chosen: str | None,
) -> None:
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory))
        for bundle in bundles:
            store.write_run(bundle)
        found, expected = both_scans(
            store, read_origins=read_origins, write_origins=write_origins, run_id=chosen
        )
    assert found == expected


# A write and a read whose spans touch: the middle of the earlier event in microseconds,
# the microseconds from there to the middle of the later event, how far the error is from
# that gap in units in the last place, whether the earlier or the later event carries the
# error, and whether the write or the read is the earlier event.
touching_spans = st.tuples(
    st.integers(0, 10**7),
    st.integers(1, 10**7),
    st.integers(-2, 2),
    st.booleans(),
    st.booleans(),
)


@settings(max_examples=60, deadline=None)
@given(pairs=st.lists(touching_spans, min_size=1, max_size=30))
def test_spans_that_touch_within_rounding_are_ordered_as_in_the_reference(
    pairs: list[tuple[int, int, int, bool, bool]],
) -> None:
    # The earlier event of each pair ends, and the later one starts, within a few units in
    # the last place of the same instant. With the write first, the last bit of the
    # arithmetic on the time span decides whether the write is the settled source. With
    # the read first, it decides whether the write is a source at all. Each pair has its
    # own file.
    steps = []
    for number, (middle, gap, ulps, error_on_earlier, write_first) in enumerate(pairs):
        error = gap / MICROSECONDS
        for _ in range(abs(ulps)):
            error = math.nextafter(error, math.inf if ulps > 0 else 0.0)
        earlier = (middle, error if error_on_earlier else 0.0)
        later = (middle + gap, 0.0 if error_on_earlier else error)
        write_time, read_time = (earlier, later) if write_first else (later, earlier)
        steps.append(Step("a", [Fp(Effect.WRITE, f"/n/{number}")], write_time))
        steps.append(Step("b", [Fp(Effect.READ, f"/n/{number}")], read_time))
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory))
        store.write_run(bundle_of("r", steps))
        found, expected = both_scans(store)
    assert found == expected
    # A write that comes first is a source, settled or not. A write that comes second is
    # a source only when it does not begin after the read ended.
    writes_first = sum(write_first for *_, write_first in pairs)
    assert writes_first <= len(found.transfers) <= len(pairs)


def test_the_fields_of_a_transfer_have_the_types_of_the_record() -> None:
    steps = [
        Step("a", [Fp(Effect.WRITE, "/n/p")], None),
        Step("b", [Fp(Effect.READ, "/n/*", Origin.INFERRED, True)], None),
    ]
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory))
        store.write_run(bundle_of("r", steps))
        found, expected = both_scans(store)
    assert found == expected
    (transfer,) = found.transfers
    assert [type(value) for value in vars(transfer).values()] == [
        type(value) for value in vars(expected.transfers[0]).values()
    ]
    assert [type(value) for value in vars(transfer).values()] == (
        [str, str, str, str, int, str, str, int, str, str, bool, bool, bool]
    )


def busy_run(run_id: str, events: int) -> RunBundle:
    """A run in which three actors write, read and delete three files in turn."""
    steps = []
    for index in range(events):
        actor = ACTORS[index % 3]
        path = PATHS[(index * 7) % len(PATHS)]
        effect = (Effect.WRITE, Effect.READ, Effect.READ, Effect.DELETE, Effect.WRITE)[index % 5]
        origin = (Origin.OBSERVED, Origin.INFERRED)[index % 2]
        extra = [Fp(Effect.READ, "/n/*", Origin.DECLARED, True)] if index % 11 == 0 else []
        time = (index * 300_000, 0.4 + (index % 3) * 0.3)
        steps.append(Step(actor, [Fp(effect, path, origin), *extra], time))
    return bundle_of(run_id, steps)


def test_a_store_that_duckdb_wrote_as_one_file_per_table_gives_the_same_transfers(
    tmp_path: Path,
) -> None:
    per_run = Store(tmp_path / "per-run")
    for number in range(30):
        per_run.write_run(busy_run(f"run-{number}", events=200 + number))
    one_file = Store(tmp_path / "one-file")
    with per_run.connect() as connection:
        for table in ("events", "footprints"):
            (one_file.root / table).mkdir(parents=True)
            # Ordered by sequence number, the rows of the runs alternate, and every row
            # group holds rows of every run.
            connection.execute(
                f"COPY (SELECT * FROM {table} ORDER BY seq, run_id) "
                f"TO '{one_file.root / table / 'all.parquet'}' "
                "(FORMAT parquet, COMPRESSION zstd, ROW_GROUP_SIZE 2048)"
            )
        footprint_rows = connection.execute("SELECT count(*) FROM footprints").fetchone()
    assert footprint_rows is not None and footprint_rows[0] > 3 * 2048

    found, expected = both_scans(per_run)
    assert found == expected
    assert len(found.transfers) > 1000
    assert {transfer.concurrent for transfer in found.transfers} == {False, True}
    assert scan_transfers(one_file) == found
    assert scan_transfers(one_file, run_id="run-7") == scan_transfers(per_run, run_id="run-7")
