from pathlib import Path

import pytest
from test_flow import (
    POOL,
    START,
    Fp,
    Spans,
    Step,
    delete,
    make_directory,
    make_run,
    read,
    write,
)
from test_flow_reference import Step as TimedStep
from test_flow_reference import bundle_of
from typer.testing import CliRunner

from fieldkit.cli import app
from fieldkit.crossrun.trace import (
    Reach,
    Source,
    Trace,
    sources_of,
    sources_of_each,
    trace_backward,
    trace_forward,
)
from fieldkit.model import Effect, Origin
from fieldkit.store import Store

F = "/n/f"
G = "/n/g"
H = "/n/h"
# The spans of a timed run are seconds after this moment.
T0 = START.timestamp()


def trace(
    tmp_path: Path,
    *steps: Step,
    seeds: list[str],
    spans: Spans | None = None,
    **kwargs: object,
) -> Trace:
    store = Store(tmp_path)
    store.write_run(make_run("r", steps, spans))
    return trace_forward(store, run_id="r", seeds=seeds, **kwargs)  # type: ignore[arg-type]


def events(found: Trace) -> dict[str, tuple[str, str | None]]:
    """Each reached actor with its first possible event and its first certain event."""
    return {
        actor.actor: (actor.possible.event, actor.certain.event if actor.certain else None)
        for actor in found.actors
    }


def moments(found: Trace) -> dict[str, tuple[float, float | None]]:
    """Each reached actor with the moments from which it may hold and holds the seed."""
    zero = T0 if found.timed else 0.0
    return {
        actor.actor: (
            actor.possible.moment - zero,
            actor.certain.moment - zero if actor.certain else None,
        )
        for actor in found.actors
    }


def chain(reach: Reach | None) -> tuple[str, list[tuple[str, str, str]]]:
    """The seed of a witness and its steps as (write event, file, read event)."""
    assert reach is not None
    steps = [
        (step.write_event, step.resource.removeprefix(POOL), step.read_event)
        for step in reach.steps
    ]
    return reach.seed, steps


def versions(found: Trace) -> list[tuple[str, str, bool]]:
    """Each carrying version as (write event, file, certain)."""
    return [
        (version.write_event, version.resource.removeprefix(POOL), version.certain)
        for version in found.versions
    ]


def test_the_actor_of_a_seed_holds_it_from_the_start_and_certainly_from_the_end(
    tmp_path: Path,
) -> None:
    found = trace(tmp_path, ("a", [write(F)]), seeds=["1"], spans=[(2, 6)])
    assert found.timed
    assert moments(found) == {"a": (2.0, 6.0)}
    (actor,) = found.actors
    assert actor.possible == Reach(T0 + 2, "1", 1, "1", ())
    assert actor.certain == Reach(T0 + 6, "1", 1, "1", ())
    # Every file the seed event writes carries the seed, at both levels.
    assert versions(found) == [("1", F, True)]


def test_a_seed_that_writes_nothing_is_carried_by_the_later_writes_of_its_actor(
    tmp_path: Path,
) -> None:
    found = trace(
        tmp_path,
        ("a", []),
        ("a", [write(F)]),
        ("b", [read(F)]),
        seeds=["1"],
        spans=[(0, 1), (2, 3), (4, 5)],
    )
    assert events(found) == {"a": ("1", "1"), "b": ("3", "3")}
    assert chain(found.actors[1].certain) == ("1", [("2", F, "3")])
    assert versions(found) == [("2", F, True)]


def test_a_write_that_ended_before_the_seed_began_does_not_carry(tmp_path: Path) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("a", []),
        ("b", [read(F)]),
        seeds=["2"],
        spans=[(0, 1), (2, 3), (4, 5)],
    )
    assert events(found) == {"a": ("2", "2")}
    assert versions(found) == []


def test_a_write_that_overlaps_the_seed_carries_possibly_and_not_certainly(
    tmp_path: Path,
) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("a", []),
        ("b", [read(F)]),
        seeds=["2"],
        spans=[(0, 4), (2, 3), (6, 7)],
    )
    # The write may have happened after the seed, so b may hold it from its read on.
    assert moments(found) == {"a": (2.0, 3.0), "b": (6.0, None)}
    assert versions(found) == [("1", F, False)]


def test_a_write_that_ended_at_the_instant_the_seed_began_carries_possibly(
    tmp_path: Path,
) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("a", []),
        ("b", [read(F)]),
        seeds=["2"],
        spans=[(0, 4), (4, 5), (6, 7)],
    )
    # The write and the seed meet at second 4: the log does not settle their order.
    assert moments(found) == {"a": (4.0, 5.0), "b": (6.0, None)}
    assert versions(found) == [("1", F, False)]


def test_a_write_that_began_as_the_seed_ended_carries_possibly_and_not_certainly(
    tmp_path: Path,
) -> None:
    found = trace(
        tmp_path,
        ("a", []),
        ("a", [write(F)]),
        ("b", [read(F)]),
        seeds=["1"],
        spans=[(0, 2), (2, 3), (4, 5)],
    )
    assert moments(found) == {"a": (0.0, 2.0), "b": (4.0, None)}
    assert versions(found) == [("2", F, False)]


@pytest.mark.parametrize(
    ("seed_span", "reader"),
    [((5, 7), (5.0, None)), ((6, 7), (6.0, None)), ((7, 8), None)],
    ids=[
        "the seed begins before the read ends",
        "the seed begins at the instant the read ends",
        "the seed begins after the read ended",
    ],
)
def test_a_read_passes_the_seed_on_unless_it_ended_before_the_write_carried_it(
    tmp_path: Path, seed_span: tuple[int, int], reader: tuple[float, None] | None
) -> None:
    # The write of a lasts from second 0 to 10, so it may come after the seed. It carries
    # the seed from the start of the seed on. The read of b ends at second 6.
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("b", [read(F)]),
        ("a", []),
        seeds=["3"],
        spans=[(0, 10), (2, 6), seed_span],
    )
    assert moments(found).get("b") == reader
    assert versions(found) == [("1", F, False)]


def test_a_reader_holds_the_seed_from_its_read_and_passes_it_on(tmp_path: Path) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("b", [read(F)]),
        ("b", [write(G)]),
        ("c", [read(G)]),
        seeds=["1"],
        spans=[(0, 1), (2, 3), (4, 5), (6, 7)],
    )
    # Possibly from the start of the read, certainly from its end.
    assert moments(found) == {"a": (0.0, 1.0), "b": (2.0, 3.0), "c": (6.0, 7.0)}
    assert [actor.actor for actor in found.actors] == ["a", "b", "c"]
    reached = found.actors[2]
    assert chain(reached.possible) == ("1", [("1", F, "2"), ("3", G, "4")])
    assert chain(reached.certain) == ("1", [("1", F, "2"), ("3", G, "4")])
    assert reached.possible.steps[1].writer == "b"
    assert reached.possible.steps[1].reader == "c"
    assert versions(found) == [("1", F, True), ("3", G, True)]


def test_a_reader_may_hold_the_seed_from_the_start_of_a_write_that_began_during_the_read(
    tmp_path: Path,
) -> None:
    found = trace(
        tmp_path,
        ("a", []),
        ("a", [write(F)]),
        ("b", [read(F)]),
        seeds=["1"],
        spans=[(0, 1), (4, 8), (2, 6)],
    )
    # The read began at second 2, but the version it may have seen exists from second 4.
    assert moments(found) == {"a": (0.0, 1.0), "b": (4.0, None)}


def test_the_times_decide_and_not_the_order_of_the_log(tmp_path: Path) -> None:
    # By the times, b reads f, then writes g, then c reads g. The log lists the read of c
    # first, and a second, late read of b before its early one.
    found = trace(
        tmp_path,
        ("a", [write(F), write(H)]),
        ("c", [read(G)]),
        ("b", [read(H)]),
        ("b", [read(F)]),
        ("b", [write(G)]),
        seeds=["1"],
        spans=[(0, 1), (6, 7), (8, 9), (2, 3), (4, 5)],
    )
    assert moments(found) == {"a": (0.0, 1.0), "b": (2.0, 3.0), "c": (6.0, 7.0)}
    assert events(found) == {"a": ("1", "1"), "b": ("4", "4"), "c": ("2", "2")}
    reached = found.actors[2]
    assert chain(reached.possible) == ("1", [("1", F, "4"), ("5", G, "2")])
    assert chain(reached.certain) == ("1", [("1", F, "4"), ("5", G, "2")])


def test_events_at_one_instant_pass_the_seed_on_possibly_and_not_certainly(
    tmp_path: Path,
) -> None:
    # No event has a length, and all are at second 5. The log does not settle their order,
    # so the seed may have gone the whole way. Only its own actor holds it for certain.
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("b", [read(F)]),
        ("b", [write(G)]),
        ("c", [read(G)]),
        seeds=["1"],
        spans=[(5, 5)] * 4,
    )
    assert moments(found) == {"a": (5.0, 5.0), "b": (5.0, None), "c": (5.0, None)}
    assert chain(found.actors[2].possible) == ("1", [("1", F, "2"), ("3", G, "4")])
    assert versions(found) == [("1", F, True), ("3", G, False)]


def test_a_reader_reached_only_through_a_concurrent_transfer_is_never_certain(
    tmp_path: Path,
) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("c", [write(F)]),
        ("b", [read(F)]),
        ("b", [write(G)]),
        ("a", [read(G)]),
        seeds=["2"],
        spans=[(0, 1), (4, 6), (5, 9), (10, 11), (12, 13)],
    )
    # The write of c overlaps the read of b: b may have read the version of a.
    assert moments(found) == {"c": (4.0, 6.0), "b": (5.0, None), "a": (12.0, None)}
    assert versions(found) == [("2", F, True), ("4", G, False)]


OTHER_VERSIONS: dict[str, tuple[list[Step], Spans]] = {
    "another actor writes during the read": (
        [("a", [write(F)]), ("c", [write(F)]), ("b", [read(F)])],
        [(0, 1), (4, 6), (5, 9)],
    ),
    "the reader writes in an overlapping event": (
        [("a", [write(F)]), ("b", [write(F)]), ("b", [read(F)])],
        [(0, 1), (4, 6), (5, 9)],
    ),
    "another actor deletes during the read": (
        [("a", [write(F)]), ("c", [delete(F)]), ("b", [read(F)])],
        [(0, 1), (4, 6), (5, 9)],
    ),
    "another actor writes from the instant the read ends": (
        [("a", [write(F)]), ("c", [write(F)]), ("b", [read(F)])],
        [(0, 1), (9, 10), (5, 9)],
    ),
    "another actor deletes at the instant the read begins": (
        [("a", [write(F)]), ("c", [delete(F)]), ("b", [read(F)])],
        [(0, 1), (5, 5), (5, 9)],
    ),
    "a write overlaps the settled write": (
        [("a", [write(F)]), ("c", [write(F)]), ("b", [read(F)])],
        [(1, 3), (0, 2), (5, 9)],
    ),
    "the reading event also writes the file": (
        [("a", [write(F)]), ("b", [read(F), write(F)])],
        [(0, 1), (5, 9)],
    ),
    "the reading event also deletes the file": (
        [("a", [write(F)]), ("b", [read(F), delete(F)])],
        [(0, 1), (5, 9)],
    ),
}


@pytest.mark.parametrize("case", OTHER_VERSIONS)
def test_a_settled_source_is_not_certain_when_the_read_may_have_seen_another_version(
    tmp_path: Path, case: str
) -> None:
    steps, spans = OTHER_VERSIONS[case]
    found = trace(tmp_path, *steps, seeds=["1"], spans=spans)
    reader = next(actor for actor in found.actors if actor.actor == "b")
    assert chain(reader.possible)[0] == "1"
    assert reader.certain is None


def test_a_settled_source_is_certain_when_every_other_version_ended_before_it(
    tmp_path: Path,
) -> None:
    found = trace(
        tmp_path,
        ("c", [write(F)]),
        ("a", [write(F)]),
        ("b", [read(F)]),
        ("c", [write(F)]),
        seeds=["2"],
        spans=[(0, 1), (2, 3), (5, 9), (10, 11)],
    )
    assert moments(found) == {"a": (2.0, 3.0), "b": (5.0, 9.0)}


def test_a_file_that_a_clean_actor_overwrote_before_the_read_reaches_nobody(
    tmp_path: Path,
) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("c", [write(F)]),
        ("b", [read(F)]),
        seeds=["1"],
        spans=[(0, 1), (2, 3), (4, 5)],
    )
    assert events(found) == {"a": ("1", "1")}
    assert versions(found) == [("1", F, True)]


def test_a_deleted_file_reaches_nobody(tmp_path: Path) -> None:
    found = trace(tmp_path, ("a", [write(F)]), ("a", [delete(F)]), ("b", [read(F)]), seeds=["1"])
    assert events(found) == {"a": ("1", "1")}


@pytest.mark.parametrize(
    "spans",
    [None, [(0, 1), (2, 2), (3, 4)], [(0, 1), (2, 5), (6, 7)]],
    ids=["without times", "the event has no width", "the event has a width"],
)
def test_an_event_that_reads_the_seed_and_writes_carries_it_possibly(
    tmp_path: Path, spans: Spans | None
) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("b", [read(F), write(G)]),
        ("c", [read(G)]),
        seeds=["1"],
        spans=spans,
    )
    # The order inside event 2 is not recorded: its write may be from before its read.
    assert events(found) == {"a": ("1", "1"), "b": ("2", "2"), "c": ("3", None)}
    assert chain(found.actors[2].possible) == ("1", [("1", F, "2"), ("2", G, "3")])
    assert versions(found) == [("1", F, True), ("2", G, False)]


def test_a_write_before_the_read_in_another_event_does_not_carry(tmp_path: Path) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("b", [write(G)]),
        ("b", [read(F)]),
        ("c", [read(G)]),
        seeds=["1"],
    )
    assert events(found) == {"a": ("1", "1"), "b": ("3", "3")}


def test_a_run_without_times_uses_the_sequence_numbers_as_moments(tmp_path: Path) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("b", [read(F)]),
        ("b", [write(G)]),
        ("c", [read(G)]),
        seeds=["1"],
    )
    assert not found.timed
    assert moments(found) == {"a": (1.0, 1.0), "b": (2.0, 2.0), "c": (4.0, 4.0)}
    assert versions(found) == [("1", F, True), ("3", G, True)]


def test_a_seed_without_a_time_puts_the_run_on_the_sequence_clock(tmp_path: Path) -> None:
    # On the clock of the times, the write of event 3 is before the read of event 2.
    steps = [
        TimedStep("a", [], None),
        TimedStep("b", [Fp(Effect.READ, F)], (5_000_000, 0.0)),
        TimedStep("a", [Fp(Effect.WRITE, F)], (1_000_000, 0.0)),
        TimedStep("c", [Fp(Effect.READ, F)], (9_000_000, 0.0)),
    ]
    store = Store(tmp_path)
    store.write_run(bundle_of("r", steps))
    found = trace_forward(store, run_id="r", seeds=["e1"])
    assert not found.timed
    assert moments(found) == {"a": (1.0, 1.0), "c": (4.0, 4.0)}
    # With the write as the seed, every event the scan uses has a time. The write is then
    # before the read of b.
    timed = trace_forward(store, run_id="r", seeds=["e3"])
    assert timed.timed
    assert moments(timed) == {"a": (1.0, 1.0), "b": (5.0, 5.0), "c": (9.0, 9.0)}


def test_two_seeds_give_each_actor_its_earliest_moment(tmp_path: Path) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F)]),
        ("b", [read(F)]),
        ("b", []),
        ("c", [write(G)]),
        seeds=["1", "3", "4"],
        spans=[(0, 1), (2, 3), (10, 11), (20, 21)],
    )
    assert found.seeds == ("1", "3", "4")
    # b reads the seed of a before its own seed event.
    assert moments(found) == {"a": (0.0, 1.0), "b": (2.0, 3.0), "c": (20.0, 21.0)}
    assert chain(found.actors[1].possible) == ("1", [("1", F, "2")])
    assert chain(found.actors[1].certain) == ("1", [("1", F, "2")])
    assert chain(found.actors[2].possible) == ("4", [])


def test_between_equal_chains_the_transfer_first_in_the_scan_result_is_taken(
    tmp_path: Path,
) -> None:
    found = trace(
        tmp_path,
        ("a", [write(G)]),
        ("c", [write(F)]),
        ("b", [read(G), read(F)]),
        seeds=["1", "2"],
        spans=[(0, 1), (0, 1), (5, 9)],
    )
    # Both seeds reach b at second 5. The scan lists the transfer of file f first.
    reader = found.actors[2]
    assert chain(reader.possible) == ("2", [("2", F, "3")])
    assert chain(reader.certain) == ("2", [("2", F, "3")])


def test_the_steps_at_the_moment_of_arrival_count_and_not_the_steps_in_all(
    tmp_path: Path,
) -> None:
    # Two chains reach the read of c at second 6. The chain from event 1 has two steps, and
    # its last write carried the seed since second 4. The chain from event 5 has one step,
    # and it takes that step at second 6 itself. The first one is the witness.
    steps = [
        TimedStep("a", [Fp(Effect.WRITE, F)], (500_000, 0.5)),
        TimedStep("b", [Fp(Effect.READ, F)], (2_500_000, 0.5)),
        TimedStep("b", [Fp(Effect.WRITE, G)], (4_500_000, 0.5)),
        TimedStep("c", [Fp(Effect.READ, G), Fp(Effect.READ, H)], (6_500_000, 0.5)),
        TimedStep("d", [Fp(Effect.WRITE, H)], (6_000_000, 0.0)),
    ]
    store = Store(tmp_path)
    store.write_run(bundle_of("r", steps))
    found = trace_forward(store, run_id="r", seeds=["e1", "e5"])
    by_actor = {actor.actor: actor for actor in found.actors}
    assert moments(found)["c"] == (6.0, 7.0)
    assert chain(by_actor["c"].possible) == ("e1", [("e1", F, "e2"), ("e3", G, "e4")])


def test_actors_that_explain_each_other_get_a_chain_that_starts_at_the_seed(
    tmp_path: Path,
) -> None:
    # The events of a and b all span seconds 0 to 10. a reads what b wrote and b reads what
    # a wrote, so each may hold the seed from second 5 through the other. Only the read of
    # /n/z leads to the seed. /n/b comes before it in the scan result.
    found = trace(
        tmp_path,
        ("c", [write("/n/z")]),
        ("a", [write("/n/a")]),
        ("b", [write("/n/b")]),
        ("a", [read("/n/b"), read("/n/z")]),
        ("b", [read("/n/a")]),
        seeds=["1"],
        spans=[(5, 6), (0, 10), (0, 10), (0, 10), (0, 10)],
    )
    assert moments(found) == {"a": (5.0, None), "b": (5.0, None), "c": (5.0, 6.0)}
    by_actor = {actor.actor: actor for actor in found.actors}
    assert chain(by_actor["a"].possible) == ("1", [("1", "/n/z", "4")])
    assert chain(by_actor["b"].possible) == ("1", [("1", "/n/z", "4"), ("2", "/n/a", "5")])


def test_a_read_of_a_pattern_passes_the_seed_on_and_a_write_to_a_pattern_does_not(
    tmp_path: Path,
) -> None:
    found = trace(
        tmp_path,
        ("a", [write(F), write("/n/*", is_glob=True)]),
        ("b", [read("/n/*", is_glob=True)]),
        seeds=["1"],
    )
    assert chain(found.actors[1].certain) == ("1", [("1", F, "2")])
    assert versions(found) == [("1", F, True)]


def test_a_directory_that_the_seed_makes_carries_nothing(tmp_path: Path) -> None:
    # `mkdir -p d && echo x > f`, then `ls d` of b and `cat f` of c.
    store = Store(tmp_path)
    steps: list[Step] = [
        ("a", [make_directory(G), write(F)]),
        ("b", [read(G)]),
        ("c", [read(F)]),
        ("b", [make_directory(H)]),
        ("a", [read(H)]),
    ]
    store.write_run(make_run("r", steps))
    found = trace_forward(store, run_id="r", seeds=["1"])
    assert events(found) == {"a": ("1", "1"), "c": ("3", "3")}
    assert versions(found) == [("1", F, True)]
    # Backward from the read of the directory h of b, nothing fed the event.
    assert trace_backward(store, run_id="r", event_id="5").actors == ()
    assert sources_of(store, run_id="r", event_id="5") == ()


def test_the_trace_follows_only_the_chosen_origins(tmp_path: Path) -> None:
    steps: list[Step] = [("a", [write(F)]), ("b", [read(F, origin=Origin.INFERRED)])]
    every = trace(tmp_path / "every", *steps, seeds=["1"])
    observed = trace(tmp_path / "observed", *steps, seeds=["1"], read_origins=(Origin.OBSERVED,))
    assert events(every) == {"a": ("1", "1"), "b": ("2", "2")}
    assert events(observed) == {"a": ("1", "1")}


def sources(found: tuple[Source, ...]) -> list[tuple[str, str, str, bool]]:
    """Each source as (write event, file, read event, certain)."""
    return [
        (
            source.transfer.write_event,
            source.transfer.resource.removeprefix(POOL),
            source.transfer.read_event,
            source.certain,
        )
        for source in found
    ]


def test_the_sources_of_an_event_are_what_its_actor_read_before(tmp_path: Path) -> None:
    store = Store(tmp_path)
    steps: list[Step] = [
        ("a", [write(F)]),
        ("c", [write(G), write(H)]),
        ("b", [read(F)]),
        ("b", [read(G)]),
        ("b", [write("/n/out")]),
        ("b", [read(H)]),
        ("c", [read(F)]),
    ]
    spans = [(0, 1), (0, 1), (2, 3), (4, 8), (6, 7), (9, 10), (2, 3)]
    store.write_run(make_run("r", steps, spans))
    # The read of g overlaps event 5. The read of h began after event 5 ended. The read of
    # event 7 is a read of another actor.
    found = sources_of(store, run_id="r", event_id="5")
    assert sources(found) == [("1", F, "3", True), ("2", G, "4", False)]
    assert found[0].transfer.reader == "b"


def test_a_read_that_meets_the_event_at_one_instant_is_a_possible_source(tmp_path: Path) -> None:
    store = Store(tmp_path)
    steps: list[Step] = [
        ("a", [write(F), write(G), write(H)]),
        ("b", [read(F)]),
        ("b", [write("/n/out")]),
        ("b", [read(G)]),
        ("b", [read(H)]),
    ]
    store.write_run(make_run("r", steps, [(0, 1), (2, 6), (6, 7), (7, 8), (8, 9)]))
    # The read of f ended at the instant event 3 began, and the read of g began at the
    # instant it ended: neither order is settled. The read of h is after the event.
    assert sources(sources_of(store, run_id="r", event_id="3")) == [
        ("1", F, "2", False),
        ("1", G, "4", False),
    ]


def test_a_write_that_began_after_the_event_ended_is_no_source(tmp_path: Path) -> None:
    # The read of b lasts from second 2 to 9, so it began before event 3. The scan reports
    # a transfer from each write that overlaps it. What a wrote from second 5 on, b did not
    # hold at second 4.
    steps: list[Step] = [("a", [write(F)]), ("b", [read(F)]), ("b", [])]

    def sources_with(write_span: tuple[float, float], directory: str) -> list[object]:
        store = Store(tmp_path / directory)
        store.write_run(make_run("r", steps, [write_span, (2, 9), (3, 4)]))
        return sources(sources_of(store, run_id="r", event_id="3"))

    assert sources_with((5, 8), "after") == []
    # A write that begins at the instant the event ends is not ruled out.
    assert sources_with((4, 8), "met") == [("1", F, "2", False)]
    # The sources are the last steps of the trace backward from the event.
    store = Store(tmp_path / "after")
    assert trace_backward(store, run_id="r", event_id="3").actors == ()


@pytest.mark.parametrize("spans", [None, [(0, 1), (5, 9)]], ids=["without times", "timed"])
def test_the_reads_of_the_event_itself_are_possible_sources(
    tmp_path: Path, spans: Spans | None
) -> None:
    store = Store(tmp_path)
    store.write_run(make_run("r", [("a", [write(F)]), ("b", [read(F), write(G)])], spans))
    assert sources(sources_of(store, run_id="r", event_id="2")) == [("1", F, "2", False)]
    assert sources_of(store, run_id="r", event_id="1") == ()


def test_the_sources_of_events_of_several_runs_come_from_one_call(tmp_path: Path) -> None:
    store = Store(tmp_path)
    steps: list[Step] = [
        ("a", [write(F)]),
        ("b", [read(F)]),
        ("b", [write(G)]),
        ("c", [read(G), write(H)]),
    ]
    store.write_run(make_run("r", steps))
    store.write_run(make_run("s", [("c", [write(F)]), ("a", [read(F)]), ("a", [])]))
    for run_id in ("no events asked", "not asked"):
        store.write_run(make_run(run_id, steps))
    events_by_run = {"s": ["3"], "r": ["4", "3", "1"], "no events asked": []}
    found = sources_of_each(store, events_by_run=events_by_run)
    # The runs and the events come back in the order of the call.
    assert {run: list(events) for run, events in found.items()} == events_by_run
    assert list(found) == list(events_by_run)
    assert {event: sources(found["r"][event]) for event in found["r"]} == {
        "4": [("3", G, "4", False)],
        "3": [("1", F, "2", True)],
        "1": [],
    }
    assert sources(found["s"]["3"]) == [("1", F, "2", True)]
    assert found["s"]["3"][0].transfer.run_id == "s"
    for run_id, event_ids in events_by_run.items():
        for event_id in event_ids:
            one = sources_of(store, run_id=run_id, event_id=event_id)
            assert found[run_id][event_id] == one
    assert sources_of_each(store, events_by_run={}) == {}


def one_run(tmp_path: Path) -> Store:
    store = Store(tmp_path)
    store.write_run(make_run("r", [("a", [write(F)]), ("b", [read(F)])]))
    return store


def test_a_run_that_the_store_does_not_hold_is_an_error(tmp_path: Path) -> None:
    store = one_run(tmp_path)
    with pytest.raises(ValueError, match="the store holds no row of run 'other'"):
        trace_forward(store, run_id="other", seeds=["1"])
    with pytest.raises(ValueError, match="the store holds no row of run 'other'"):
        sources_of(store, run_id="other", event_id="1")
    with pytest.raises(ValueError, match="the store holds no row of run 'other'"):
        sources_of_each(store, events_by_run={"r": ["1"], "other": []})


def test_a_seed_that_is_no_event_of_the_run_is_an_error_that_names_it(tmp_path: Path) -> None:
    store = one_run(tmp_path)
    with pytest.raises(ValueError, match="run 'r': the table 'events' holds no event '9'"):
        trace_forward(store, run_id="r", seeds=["1", "9"])
    with pytest.raises(ValueError, match="run 'r': the table 'events' holds no event '9'"):
        sources_of(store, run_id="r", event_id="9")
    with pytest.raises(ValueError, match="run 'r': the table 'events' holds no event '9'"):
        sources_of_each(store, events_by_run={"r": ["2", "9"]})


def test_a_call_without_seeds_or_without_origins_is_an_error(tmp_path: Path) -> None:
    store = one_run(tmp_path)
    with pytest.raises(ValueError, match="seeds must name at least one event"):
        trace_forward(store, run_id="r", seeds=[])
    with pytest.raises(TypeError, match="not one string"):
        trace_forward(store, run_id="r", seeds="1")
    with pytest.raises(ValueError, match="at least one origin"):
        trace_forward(store, run_id="r", seeds=["1"], read_origins=())
    with pytest.raises(ValueError, match="at least one origin"):
        sources_of(store, run_id="r", event_id="1", write_origins=())
    with pytest.raises(ValueError, match="at least one origin"):
        sources_of_each(store, events_by_run={}, read_origins=())
    with pytest.raises(TypeError, match="the events of run 'r' are a sequence"):
        sources_of_each(store, events_by_run={"r": "1"})


def test_a_store_directory_that_does_not_exist_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="missing"):
        trace_forward(Store(tmp_path / "missing"), run_id="r", seeds=["1"])


def test_the_command_prints_the_reached_actors_and_the_chains(tmp_path: Path) -> None:
    store = Store(tmp_path)
    steps: list[Step] = [
        ("a", [write(F)]),
        ("b", [read(F), write(G)]),
        ("c", [read(G)]),
    ]
    store.write_run(make_run("r", steps))
    arguments = ["trace", "--store", str(tmp_path), "--run", "r", "--from", "1", "--show", "3"]
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "r\tfrom 1\tclock: sequence numbers",
        "3 actors may hold the seed, 2 hold it by the order of the log"
        "\t2 file versions carry it, 1 by the order of the log",
        "a\tmay hold it from event 1 (seed)\tholds it from event 1 (seed)",
        "b\tmay hold it from event 2 (1 step from event 1)"
        "\tholds it from event 2 (1 step from event 1)",
        "c\tmay hold it from event 3 (2 steps from event 1)\tholds it from -",
        "a: may hold it from event 1",
        "    the event is a seed",
        "a: holds it from event 1",
        "    the event is a seed",
        "b: may hold it from event 2",
        f"    a (event 1) -> b (event 2)\t{POOL}{F}",
        "b: holds it from event 2",
        f"    a (event 1) -> b (event 2)\t{POOL}{F}",
        "c: may hold it from event 3",
        f"    a (event 1) -> b (event 2)\t{POOL}{F}",
        f"    b (event 2) -> c (event 3)\t{POOL}{G}",
    ]


def test_the_command_names_one_actor_and_one_version_in_the_singular(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(make_run("r", [("a", [write(F)])]))
    forward = CliRunner().invoke(
        app, ["trace", "--store", str(tmp_path), "--run", "r", "--from", "1"]
    )
    backward = CliRunner().invoke(
        app, ["trace", "--store", str(tmp_path), "--run", "r", "--to", "1"]
    )
    assert forward.exit_code == 0, forward.output
    assert forward.output.splitlines()[1] == (
        "1 actor may hold the seed, 1 hold it by the order of the log"
        "\t1 file version carries it, 1 by the order of the log"
    )
    assert backward.exit_code == 0, backward.output
    assert backward.output.splitlines()[1] == (
        "0 actors may have fed the event, 0 fed its actor by the order of the log"
        "\t0 file versions lie on a chain into it, 0 by the order of the log"
    )


PRIVATE_X = "/w/x"
# a and c write f. b reads the version of a and writes g and its private file x; a has a
# private file with the same path. c reads g.
TWO_WRITERS: list[Step] = [
    ("a", [write(F), write(PRIVATE_X, namespace="a")]),
    ("b", [read(F)]),
    ("b", [write(G), write(PRIVATE_X, namespace="b")]),
    ("c", [write(F)]),
    ("c", [read(G)]),
]


def two_writers(tmp_path: Path) -> Store:
    store = Store(tmp_path)
    store.write_run(make_run("r", TWO_WRITERS))
    return store


def test_a_seed_file_stands_for_every_followed_write_of_the_file(tmp_path: Path) -> None:
    store = two_writers(tmp_path)
    found = trace_forward(store, run_id="r", seed_files=[f"{POOL}{F}"])
    assert found.seeds == ("1", "4")
    assert events(found) == {"a": ("1", "1"), "b": ("2", "2"), "c": ("4", "4")}
    by_events = trace_forward(store, run_id="r", seeds=["1", "4"])
    assert found == by_events
    # The seed is the event: its other files carry the seed as well.
    assert ("1", "file://a/w/x", True) in versions(found)


def test_a_private_file_is_named_with_its_actor(tmp_path: Path) -> None:
    store = two_writers(tmp_path)
    found = trace_forward(store, run_id="r", seed_files=["file://b/w/x"])
    assert found.seeds == ("3",)
    assert events(found) == {"b": ("3", "3"), "c": ("5", "5")}


def test_seed_files_join_the_seed_events_and_an_event_is_one_seed(tmp_path: Path) -> None:
    store = two_writers(tmp_path)
    found = trace_forward(
        store, run_id="r", seeds=["4", "1"], seed_files=["file://b/w/x", "file://a/w/x"]
    )
    # The named events come first, in the order of the call. Event 1 writes a seed file too.
    assert found.seeds == ("4", "1", "3")
    assert found.actors == trace_forward(store, run_id="r", seeds=["1", "3", "4"]).actors


def test_a_seed_file_counts_only_the_writes_of_the_chosen_origins(tmp_path: Path) -> None:
    store = Store(tmp_path)
    steps: list[Step] = [
        ("a", [write(F, origin=Origin.INFERRED)]),
        ("b", [write(F)]),
        ("c", [read(F)]),
    ]
    store.write_run(make_run("r", steps))
    every = trace_forward(store, run_id="r", seed_files=[f"{POOL}{F}"])
    observed = trace_forward(
        store, run_id="r", seed_files=[f"{POOL}{F}"], write_origins=(Origin.OBSERVED,)
    )
    assert (every.seeds, observed.seeds) == (("1", "2"), ("2",))


def test_a_seed_file_without_a_followed_write_is_an_error_that_names_it(tmp_path: Path) -> None:
    store = two_writers(tmp_path)
    with pytest.raises(
        ValueError, match="run 'r': the trace follows no write of the file 'file://shared/n/h'"
    ):
        trace_forward(store, run_id="r", seed_files=[f"{POOL}{F}", f"{POOL}{H}"])
    # A bare path names no file. The error says under which names the run writes it.
    with pytest.raises(ValueError, match="writes this path as 'file://a/w/x', 'file://b/w/x'"):
        trace_forward(store, run_id="r", seed_files=[PRIVATE_X])
    # A write to a pattern, a delete and a write that makes a directory are no followed
    # writes.
    steps: list[Step] = [("a", [write("/n/*", is_glob=True), delete(G), make_directory(H)])]
    Store(tmp_path / "other").write_run(make_run("r", steps))
    for name in (f"{POOL}/n/*", f"{POOL}{G}", f"{POOL}{H}"):
        with pytest.raises(ValueError, match="the trace follows no write of the file"):
            trace_forward(Store(tmp_path / "other"), run_id="r", seed_files=[name])
    with pytest.raises(TypeError, match="not one string"):
        trace_forward(store, run_id="r", seed_files=f"{POOL}{F}")
    with pytest.raises(ValueError, match="seeds must name at least one event or one file"):
        trace_forward(store, run_id="r")


def test_the_command_takes_files_as_seeds(tmp_path: Path) -> None:
    two_writers(tmp_path)
    arguments = ["trace", "--store", str(tmp_path), "--run", "r"]
    result = CliRunner().invoke(app, [*arguments, "--from-file", f"{POOL}{F}"])
    assert result.exit_code == 0, result.output
    lines = result.output.splitlines()
    assert lines[0] == f"r\tfrom 2 events: the writes of {POOL}{F}\tclock: sequence numbers"
    assert [line.split("\t")[0] for line in lines[2:]] == ["a", "b", "c"]

    files = ["--from-file", "file://b/w/x", "--from-file", "file://a/w/x"]
    result = CliRunner().invoke(app, [*arguments, "--from", "4", *files])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[0] == (
        "r\tfrom 3 events: 4, the writes of file://b/w/x, file://a/w/x\tclock: sequence numbers"
    )
