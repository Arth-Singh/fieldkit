from pathlib import Path

import pytest
from test_flow import POOL, START, Fp, Spans, Step, delete, make_run, read, write
from test_flow_reference import Step as TimedStep
from test_flow_reference import bundle_of
from typer.testing import CliRunner

from fieldkit.cli import app
from fieldkit.crossrun.trace import (
    BackwardTrace,
    Feed,
    trace_backward,
    trace_backward_each,
    trace_forward,
)
from fieldkit.model import Effect, Origin
from fieldkit.store import Store

F = "/n/f"
G = "/n/g"
H = "/n/h"
# The spans of a timed run are seconds after this moment.
T0 = START.timestamp()


def at(start: float, end: float) -> tuple[int, float]:
    """The place and the reach of a timed step that lasts from `start` to `end`."""
    return (int((start + end) * 500_000), (end - start) / 2)


def trace_to(
    tmp_path: Path,
    *steps: Step,
    event: str,
    spans: Spans | None = None,
    **kwargs: object,
) -> BackwardTrace:
    store = Store(tmp_path)
    store.write_run(make_run("r", steps, spans))
    return trace_backward(store, run_id="r", event_id=event, **kwargs)  # type: ignore[arg-type]


def moments(found: BackwardTrace) -> dict[str, tuple[float, float | None]]:
    """Each source actor with the moments of its possible and its certain level."""
    zero = T0 if found.timed else 0.0
    return {
        source.actor: (
            source.possible.moment - zero,
            source.certain.moment - zero if source.certain else None,
        )
        for source in found.actors
    }


def chain(feed: Feed | None) -> list[tuple[str, str, str]]:
    """The steps of a witness as (write event, file, read event)."""
    assert feed is not None
    return [
        (step.write_event, step.resource.removeprefix(POOL), step.read_event) for step in feed.steps
    ]


def chains(found: BackwardTrace) -> dict[str, list[tuple[str, str, str]]]:
    """Each source actor with the chain of its possible level."""
    return {source.actor: chain(source.possible) for source in found.actors}


def versions(found: BackwardTrace) -> list[tuple[str, str, bool]]:
    """Each version on a chain into the event as (write event, file, certain)."""
    return [
        (version.write_event, version.resource.removeprefix(POOL), version.certain)
        for version in found.versions
    ]


RELAY: list[Step] = [
    ("a", [write(F)]),
    ("b", [read(F)]),
    ("b", [write(G)]),
    ("c", [read(G)]),
    ("c", []),
]
RELAY_SPANS = [(0, 1), (2, 3), (4, 5), (6, 7), (8, 9)]
# a writes f, b reads it, and b acts in a third event.
ONE_STEP: list[Step] = [("a", [write(F)]), ("b", [read(F)]), ("b", [])]


def test_the_trace_backward_names_the_actors_and_versions_behind_an_event(tmp_path: Path) -> None:
    found = trace_to(tmp_path, *RELAY, event="5", spans=RELAY_SPANS)
    assert (found.run_id, found.event_id, found.timed) == ("r", "5", True)
    # The nearest actor comes first. b must hold the content before its write ends, and
    # a before its own write ends. For the certain level each must hold it before the
    # write begins.
    assert [source.actor for source in found.actors] == ["b", "a"]
    assert moments(found) == {"b": (5.0, 4.0), "a": (1.0, 0.0)}
    assert chains(found) == {"b": [("3", G, "4")], "a": [("1", F, "2"), ("3", G, "4")]}
    assert chain(found.actors[1].certain) == [("1", F, "2"), ("3", G, "4")]
    assert versions(found) == [("1", F, True), ("3", G, True)]
    (first, last) = found.actors[1].possible.steps
    assert (first.writer, first.reader, last.writer, last.reader) == ("a", "b", "b", "c")


def test_the_reads_of_the_event_itself_feed_it_possibly_and_not_certainly(tmp_path: Path) -> None:
    found = trace_to(tmp_path, *RELAY, event="4", spans=RELAY_SPANS)
    assert moments(found) == {"b": (5.0, None), "a": (1.0, None)}
    assert versions(found) == [("1", F, False), ("3", G, False)]


def test_an_event_that_nothing_was_read_before_has_no_sources(tmp_path: Path) -> None:
    found = trace_to(tmp_path, *RELAY, event="1", spans=RELAY_SPANS)
    assert (found.actors, found.versions) == ((), ())
    # b had read the file of a, and nothing of c.
    assert moments(trace_to(tmp_path / "b", *RELAY, event="3", spans=RELAY_SPANS)) == {
        "a": (1.0, 0.0)
    }


def test_a_writer_must_hold_the_content_before_its_write_ends(tmp_path: Path) -> None:
    found = trace_to(tmp_path, *ONE_STEP, event="3", spans=[(0, 1), (2, 3), (4, 5)])
    assert moments(found) == {"a": (1.0, 0.0)}


def test_a_writer_must_hold_the_content_before_the_read_ends(tmp_path: Path) -> None:
    # The write lasts from second 0 to 10. What a got after the read ended at second 3,
    # the read did not see.
    found = trace_to(tmp_path, *ONE_STEP, event="3", spans=[(0, 10), (2, 3), (4, 5)])
    assert moments(found) == {"a": (3.0, None)}


def test_a_writer_must_hold_the_content_before_the_event_ends(tmp_path: Path) -> None:
    # The write and the read both last beyond the event, which ends at second 5.
    found = trace_to(tmp_path, *ONE_STEP, event="3", spans=[(0, 10), (2, 9), (4, 5)])
    assert moments(found) == {"a": (5.0, None)}


def test_a_write_event_is_a_possible_origin_up_to_the_moment_of_its_actor(tmp_path: Path) -> None:
    # The long write of a is read until second 3. The write events 4 and 5 of a are not
    # read at all. Event 4 is at second 3: what it holds, the long write may carry in time.
    # Event 5 is half a second later.
    store = Store(tmp_path)
    steps: list[Step] = [
        ("a", [write(F)]),
        ("b", [read(F)]),
        ("b", []),
        ("a", [write(G)]),
        ("a", [write(H)]),
    ]
    store.write_run(make_run("r", steps, [(0, 10), (2, 3), (4, 5), (3, 3), (3.5, 3.5)]))
    found = trace_backward(store, run_id="r", event_id="3")
    assert moments(found) == {"a": (3.0, None)}

    def reaches_the_event(seed: str) -> bool:
        forward = trace_forward(store, run_id="r", seeds=[seed])
        return any(
            actor.actor == "b" and actor.possible.moment <= T0 + 5 for actor in forward.actors
        )

    assert reaches_the_event("4")
    assert not reaches_the_event("5")


def test_a_write_whose_file_nobody_read_is_an_origin_by_the_moments_of_its_actor(
    tmp_path: Path,
) -> None:
    # The example of the docstring of `BackwardTrace`: a wrote notes at second 1 and report
    # from second 4 to 5, and b read report at second 7, before its event at second 9.
    store = Store(tmp_path)
    steps: list[Step] = [
        ("a", [write("/n/notes")]),
        ("a", [write("/n/report")]),
        ("b", [read("/n/report")]),
        ("b", []),
    ]
    store.write_run(make_run("r", steps, [(1, 1), (4, 5), (7, 7), (9, 9)]))
    found = trace_backward(store, run_id="r", event_id="4")
    assert moments(found) == {"a": (5.0, 4.0)}
    assert versions(found) == [("2", "/n/report", True)]
    # The trace forward from the write of notes agrees: b holds the seed for certain from
    # its read at second 7, before the event began.
    forward = trace_forward(store, run_id="r", seeds=["1"])
    reader = next(actor for actor in forward.actors if actor.actor == "b")
    assert reader.certain is not None
    assert reader.certain.moment == T0 + 7


def test_a_transfer_counts_up_to_the_instant_the_event_ends(tmp_path: Path) -> None:
    def sources_at(
        span: tuple[float, float], directory: str
    ) -> dict[str, tuple[float, float | None]]:
        spans = [(0, 1), (2, 3), span]
        return moments(trace_to(tmp_path / directory, *ONE_STEP, event="3", spans=spans))

    # The read begins at the instant the event ends: the log does not rule it out.
    assert sources_at((1.5, 2), "met") == {"a": (1.0, None)}
    # The read began after the event ended.
    assert sources_at((1.5, 1.75), "after") == {}
    # The read ends at the instant the event begins: possible, and not settled.
    assert sources_at((3, 4), "touching") == {"a": (1.0, None)}
    assert sources_at((3.5, 4), "before") == {"a": (1.0, 0.0)}


def test_a_write_that_began_after_the_event_ended_is_no_origin(tmp_path: Path) -> None:
    # The read of b began before the event and overlaps the write of a. The scan reports a
    # transfer. The write began at second 5, and the event ended at second 4.
    found = trace_to(tmp_path, *ONE_STEP, event="3", spans=[(5, 8), (2, 9), (3, 4)])
    assert (found.actors, found.versions) == ((), ())
    # A write that begins at the instant the event ends is not ruled out.
    met = trace_to(tmp_path / "met", *ONE_STEP, event="3", spans=[(4, 8), (2, 9), (3, 4)])
    assert moments(met) == {"a": (4.0, None)}


def test_a_read_after_the_last_write_that_reaches_the_event_does_not_count(tmp_path: Path) -> None:
    # b wrote g at seconds 2 to 3 and read f only at second 6. What b got from a, it got
    # too late for the version of g that c read.
    steps: list[Step] = [
        ("a", [write(F)]),
        ("b", [read(F)]),
        ("b", [write(G)]),
        ("c", [read(G)]),
        ("c", []),
    ]
    found = trace_to(tmp_path, *steps, event="5", spans=[(0, 1), (6, 7), (2, 3), (4, 5), (8, 9)])
    assert moments(found) == {"b": (3.0, 2.0)}
    assert versions(found) == [("3", G, True)]


def test_a_chain_is_certain_only_when_each_write_began_after_the_read_before_it_ended(
    tmp_path: Path,
) -> None:
    def sources_with(write_of_b: tuple[float, float], directory: str) -> BackwardTrace:
        spans = [(0, 1), (2, 3), write_of_b, (6, 7), (8, 9)]
        return trace_to(tmp_path / directory, *RELAY, event="5", spans=spans)

    # b began to write at the instant its read ended: the order is not settled.
    touching = sources_with((3, 4), "touching")
    assert moments(touching) == {"b": (4.0, 3.0), "a": (1.0, None)}
    assert versions(touching) == [("1", F, False), ("3", G, True)]
    assert moments(sources_with((3.5, 4), "after")) == {"b": (4.0, 3.5), "a": (1.0, 0.0)}


def test_an_event_that_reads_and_writes_passes_on_possibly_and_not_certainly(
    tmp_path: Path,
) -> None:
    found = trace_to(
        tmp_path,
        ("a", [write(F)]),
        ("b", [read(F), write(G)]),
        ("c", [read(G)]),
        ("c", []),
        event="4",
    )
    assert not found.timed
    assert moments(found) == {"b": (2.0, 2.0), "a": (1.0, None)}
    assert chains(found)["a"] == [("1", F, "2"), ("2", G, "3")]
    assert versions(found) == [("1", F, False), ("2", G, True)]


def test_an_event_that_reads_a_file_and_deletes_it_was_fed_possibly_and_not_certainly(
    tmp_path: Path,
) -> None:
    # `mv f g` in two events: event 2 reads f and deletes it.
    found = trace_to(
        tmp_path,
        ("a", [write(F)]),
        ("b", [read(F), delete(F)]),
        ("b", [write(G)]),
        ("c", [read(G)]),
        ("c", []),
        event="5",
    )
    assert moments(found) == {"b": (3.0, 3.0), "a": (1.0, None)}


def test_a_write_of_another_actor_during_the_read_leaves_both_writers_possible(
    tmp_path: Path,
) -> None:
    found = trace_to(
        tmp_path,
        ("a", [write(F)]),
        ("c", [write(F)]),
        ("b", [read(F)]),
        ("b", []),
        event="4",
        spans=[(0, 1), (4, 6), (5, 9), (10, 11)],
    )
    assert moments(found) == {"c": (6.0, None), "a": (1.0, None)}
    assert versions(found) == [("1", F, False), ("2", F, False)]


def test_a_version_that_was_overwritten_or_deleted_before_the_read_is_not_behind_the_event(
    tmp_path: Path,
) -> None:
    overwritten = trace_to(
        tmp_path / "overwritten",
        ("a", [write(F)]),
        ("c", [write(F)]),
        ("b", [read(F)]),
        ("b", []),
        event="4",
    )
    assert moments(overwritten) == {"c": (2.0, 2.0)}
    deleted = trace_to(
        tmp_path / "deleted",
        ("a", [write(F)]),
        ("c", [delete(F)]),
        ("b", [read(F)]),
        ("b", []),
        event="4",
    )
    assert deleted.actors == ()


def test_what_the_actor_of_the_event_wrote_is_no_origin_and_no_version(tmp_path: Path) -> None:
    # c wrote f, b read it and wrote g, and c read g. What came back to c is its own.
    found = trace_to(
        tmp_path,
        ("c", [write(F)]),
        ("b", [read(F)]),
        ("b", [write(G)]),
        ("c", [read(G)]),
        ("c", []),
        event="5",
    )
    assert moments(found) == {"b": (3.0, 3.0)}
    assert versions(found) == [("3", G, True)]


def test_the_witness_leaves_the_actor_through_the_transfer_with_the_latest_moment(
    tmp_path: Path,
) -> None:
    found = trace_to(
        tmp_path,
        ("a", [write(F)]),
        ("a", [write(G)]),
        ("b", [read(F), read(G)]),
        ("b", []),
        event="4",
        spans=[(0, 1), (4, 5), (6, 7), (8, 9)],
    )
    assert moments(found) == {"a": (5.0, 4.0)}
    assert chains(found) == {"a": [("2", G, "3")]}
    assert chain(found.actors[0].certain) == [("2", G, "3")]
    assert versions(found) == [("1", F, True), ("2", G, True)]


def test_the_two_levels_can_take_different_chains(tmp_path: Path) -> None:
    # The write of f lasts until second 8, so a may put into it what it got until then.
    # The write of g began later than the write of f, so more of what a did is settled
    # before it.
    found = trace_to(
        tmp_path,
        ("a", [write(F)]),
        ("a", [write(G)]),
        ("b", [read(F), read(G)]),
        ("b", []),
        event="4",
        spans=[(0, 8), (2, 3), (9, 10), (11, 12)],
    )
    assert moments(found) == {"a": (8.0, 2.0)}
    assert chains(found) == {"a": [("1", F, "3")]}
    assert chain(found.actors[0].certain) == [("2", G, "3")]


def test_between_equal_chains_the_transfer_first_in_the_scan_result_is_taken(
    tmp_path: Path,
) -> None:
    found = trace_to(
        tmp_path,
        ("a", [write(G)]),
        ("a", [write(F)]),
        ("b", [read(G), read(F)]),
        ("b", []),
        event="4",
        spans=[(0, 1), (0, 1), (5, 9), (10, 11)],
    )
    # Both transfers give a the same moments. The scan lists the transfer of file f first.
    assert moments(found) == {"a": (1.0, 0.0)}
    assert chains(found) == {"a": [("2", F, "3")]}
    assert chain(found.actors[0].certain) == [("2", F, "3")]


def test_the_steps_at_the_moment_count_and_not_the_place_in_the_scan_result(
    tmp_path: Path,
) -> None:
    # Two chains let a hold the content until second 3. One goes through b: the write of
    # g, the read of b and the write of h all last from second 0 to 10. Its transfer out
    # of a comes first in the scan result. The other is the one transfer of f into c.
    found = trace_to(
        tmp_path,
        ("a", [write(G)]),
        ("b", [read(G)]),
        ("b", [write(H)]),
        ("a", [write(F)]),
        ("c", [read(H), read(F)]),
        ("c", []),
        event="6",
        spans=[(0, 10), (0, 10), (0, 10), (0, 10), (2, 3), (8, 9)],
    )
    assert moments(found) == {"a": (3.0, None), "b": (3.0, None)}
    assert chains(found) == {"a": [("4", F, "5")], "b": [("3", H, "5")]}
    assert versions(found) == [("1", G, False), ("3", H, False), ("4", F, False)]


def test_the_steps_at_the_moment_count_and_not_the_steps_in_all(tmp_path: Path) -> None:
    # Two chains let a hold the content until second 5. The chain through b and c has three
    # steps, and each of them sets an earlier limit: second 10, 7, 5. The chain through d
    # has two steps: d must hold the content by second 5, and a must hold it by the same
    # second, so a is one step behind at that moment. The first chain is the witness.
    x1, x2, x3, y1, y2 = "/n/x1", "/n/x2", "/n/x3", "/n/y1", "/n/y2"

    steps = [
        TimedStep("a", [Fp(Effect.WRITE, x1), Fp(Effect.WRITE, y1)], at(4, 5)),
        TimedStep("b", [Fp(Effect.READ, x1)], at(5.5, 6)),
        TimedStep("b", [Fp(Effect.WRITE, x2)], at(6, 7)),
        TimedStep("c", [Fp(Effect.READ, x2)], at(8, 9)),
        TimedStep("c", [Fp(Effect.WRITE, x3)], at(9, 10)),
        TimedStep("d", [Fp(Effect.READ, y1)], at(4, 6)),
        TimedStep("d", [Fp(Effect.WRITE, y2)], at(4, 5)),
        TimedStep("e", [Fp(Effect.READ, x3), Fp(Effect.READ, y2)], at(13, 14)),
        TimedStep("e", [], at(19, 20)),
    ]
    store = Store(tmp_path)
    store.write_run(bundle_of("r", steps))
    found = trace_backward(store, run_id="r", event_id="e9")
    assert moments(found) == {
        "c": (10.0, 9.0),
        "b": (7.0, None),
        "a": (5.0, None),
        "d": (5.0, 4.0),
    }
    assert chains(found)["a"] == [("e1", x1, "e2"), ("e3", x2, "e4"), ("e5", x3, "e8")]
    assert chains(found)["d"] == [("e7", y2, "e8")]


def test_among_actors_at_one_moment_the_one_with_fewer_steps_hands_on_first(
    tmp_path: Path,
) -> None:
    # Every event lasts from second 0 to 10, so every actor must hold the content by second
    # 10 and only the steps differ. x has two ways into the event of e: through p and q
    # (three steps) and through y (two steps). x and w both read the file of z, and the scan
    # lists the read of w first. Through x, z is three steps away; through w, four. A search
    # that takes x before y, because of the names, hands on the three steps of x and not
    # its two, and then the two reads of z look equal and the read of w wins.
    fq, fy, fp, fx, fw, fz = "/n/q", "/n/y", "/n/p", "/n/x", "/n/w", "/n/z"
    always = at(0, 10)
    steps = [
        TimedStep("z", [Fp(Effect.WRITE, fz)], always),
        TimedStep("w", [Fp(Effect.READ, fz)], always),
        TimedStep("x", [Fp(Effect.READ, fz)], always),
        TimedStep("w", [Fp(Effect.WRITE, fw)], always),
        TimedStep("x", [Fp(Effect.WRITE, fx)], always),
        TimedStep("p", [Fp(Effect.READ, fx), Fp(Effect.READ, fw)], always),
        TimedStep("y", [Fp(Effect.READ, fx)], always),
        TimedStep("p", [Fp(Effect.WRITE, fp)], always),
        TimedStep("y", [Fp(Effect.WRITE, fy)], always),
        TimedStep("q", [Fp(Effect.READ, fp)], always),
        TimedStep("q", [Fp(Effect.WRITE, fq)], always),
        TimedStep("e", [Fp(Effect.READ, fq), Fp(Effect.READ, fy)], always),
    ]
    store = Store(tmp_path)
    store.write_run(bundle_of("r", steps))
    found = trace_backward(store, run_id="r", event_id="e12")
    assert moments(found) == dict.fromkeys("qypxwz", (10.0, None))
    through_q = [("e8", fp, "e10"), ("e11", fq, "e12")]
    through_y = [("e5", fx, "e7"), ("e9", fy, "e12")]
    assert chains(found) == {
        "q": through_q[1:],
        "y": through_y[1:],
        "p": through_q,
        "x": through_y,
        "w": [("e4", fw, "e6"), *through_q],
        "z": [("e1", fz, "e3"), *through_y],
    }


@pytest.mark.parametrize(("middle", "fourth"), [("b", "c"), ("c", "b")])
def test_an_actor_has_the_deadline_of_its_best_way_and_hands_that_one_back(
    tmp_path: Path, middle: str, fourth: str
) -> None:
    # The middle actor has two ways into the event of e: its old file x, which e read
    # itself, and its later file z, which went through the fourth actor. The second way
    # gives it the later deadline, and only with that deadline does its read of w from a
    # count. A search that takes the actors in the order of their names, in either
    # direction, settles the middle actor with its first way in one of the two cases.
    w, x, y, z = "/n/w", "/n/x", "/n/y", "/n/z"

    steps = [
        TimedStep(middle, [Fp(Effect.WRITE, x)], at(0, 1)),
        TimedStep("a", [Fp(Effect.WRITE, w)], at(5, 6)),
        TimedStep(middle, [Fp(Effect.READ, w)], at(6.25, 6.5)),
        TimedStep(middle, [Fp(Effect.WRITE, z)], at(7, 8)),
        TimedStep(fourth, [Fp(Effect.READ, z)], at(8.25, 8.5)),
        TimedStep(fourth, [Fp(Effect.WRITE, y)], at(9, 10)),
        TimedStep("e", [Fp(Effect.READ, x), Fp(Effect.READ, y)], at(11, 12)),
        TimedStep("e", [], at(19, 20)),
    ]
    store = Store(tmp_path)
    store.write_run(bundle_of("r", steps))
    found = trace_backward(store, run_id="r", event_id="e8")
    assert moments(found) == {fourth: (10.0, 9.0), middle: (8.0, 7.0), "a": (6.0, 5.0)}
    way = [("e2", w, "e3"), ("e4", z, "e5"), ("e6", y, "e7")]
    assert chains(found) == {fourth: way[2:], middle: way[1:], "a": way}
    assert chain(found.actors[2].certain) == way
    assert versions(found) == [("e1", x, True), ("e2", w, True), ("e4", z, True), ("e6", y, True)]


def test_actors_that_explain_each_other_get_a_chain_that_ends_at_the_event(
    tmp_path: Path,
) -> None:
    # The events of a and b all span seconds 0 to 10. a reads what b wrote and b reads what
    # a wrote. Only the read of c leads to the event.
    found = trace_to(
        tmp_path,
        ("a", [write("/n/a")]),
        ("b", [write("/n/b")]),
        ("a", [read("/n/b")]),
        ("b", [read("/n/a")]),
        ("c", [read("/n/a")]),
        event="5",
        spans=[(0, 10), (0, 10), (0, 10), (0, 10), (5, 6)],
    )
    assert moments(found) == {"a": (6.0, None), "b": (6.0, None)}
    assert chains(found) == {
        "a": [("1", "/n/a", "5")],
        "b": [("2", "/n/b", "3"), ("1", "/n/a", "5")],
    }


def test_the_times_decide_and_not_the_order_of_the_log(tmp_path: Path) -> None:
    # By the times, b reads f, then writes g, then c reads g. The log lists the read of c
    # first.
    found = trace_to(
        tmp_path,
        ("c", [read(G)]),
        ("a", [write(F)]),
        ("b", [write(G)]),
        ("b", [read(F)]),
        ("c", []),
        event="5",
        spans=[(6, 7), (0, 1), (4, 5), (2, 3), (8, 9)],
    )
    assert moments(found) == {"b": (5.0, 4.0), "a": (1.0, 0.0)}
    assert chain(found.actors[1].certain) == [("2", F, "4"), ("3", G, "1")]


def test_an_event_without_a_time_puts_the_run_on_the_sequence_clock(tmp_path: Path) -> None:
    # On the clock of the times, the write of event 3 is before the read of event 2.
    steps = [
        TimedStep("b", [], None),
        TimedStep("b", [Fp(Effect.READ, F)], (5_000_000, 0.0)),
        TimedStep("a", [Fp(Effect.WRITE, F)], (1_000_000, 0.0)),
        TimedStep("b", [], (9_000_000, 0.0)),
    ]
    store = Store(tmp_path)
    store.write_run(bundle_of("r", steps))
    timed = trace_backward(store, run_id="r", event_id="e4")
    assert timed.timed
    assert moments(timed) == {"a": (1.0, 1.0)}
    # Event 1 has no time. On the sequence numbers, the write comes after the read.
    found = trace_backward(store, run_id="r", event_id="e1")
    assert not found.timed
    assert found.actors == ()
    # One call for both events has one clock.
    both = trace_backward_each(store, events_by_run={"r": ["e4", "e1"]})["r"]
    assert not both["e4"].timed
    assert both["e4"].actors == ()


def test_a_read_of_a_pattern_counts_and_a_write_to_a_pattern_does_not(tmp_path: Path) -> None:
    found = trace_to(
        tmp_path,
        ("a", [write(F), write("/n/*", is_glob=True)]),
        ("b", [read("/n/*", is_glob=True)]),
        ("b", []),
        event="3",
    )
    assert versions(found) == [("1", F, True)]


def test_the_trace_backward_follows_only_the_chosen_origins(tmp_path: Path) -> None:
    steps: list[Step] = [
        ("a", [write(F)]),
        ("b", [read(F, origin=Origin.INFERRED)]),
        ("b", []),
    ]
    every = trace_to(tmp_path / "every", *steps, event="3")
    observed = trace_to(tmp_path / "observed", *steps, event="3", read_origins=(Origin.OBSERVED,))
    assert moments(every) == {"a": (1.0, 1.0)}
    assert observed.actors == ()


def test_the_traces_backward_from_events_of_several_runs_come_from_one_call(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path)
    store.write_run(make_run("r", RELAY, RELAY_SPANS))
    store.write_run(make_run("s", [("c", [write(F)]), ("a", [read(F)])]))
    store.write_run(make_run("t", [("c", [write(F)])]))
    found = trace_backward_each(store, events_by_run={"s": ["2", "1"], "r": ["5"], "t": []})
    assert list(found) == ["s", "r", "t"]
    assert list(found["s"]) == ["2", "1"]
    assert [source.actor for source in found["s"]["2"].actors] == ["c"]
    assert found["s"]["1"].actors == ()
    assert found["r"]["5"] == trace_backward(store, run_id="r", event_id="5")
    assert found["t"] == {}
    assert trace_backward_each(store, events_by_run={}) == {}


@pytest.fixture
def one_run(tmp_path: Path) -> Store:
    store = Store(tmp_path)
    store.write_run(make_run("r", RELAY, RELAY_SPANS))
    return store


def test_a_run_that_the_store_does_not_hold_is_an_error(one_run: Store) -> None:
    with pytest.raises(ValueError, match="no row of run 'x'"):
        trace_backward(one_run, run_id="x", event_id="1")


def test_an_event_that_is_no_event_of_the_run_is_an_error_that_names_it(one_run: Store) -> None:
    with pytest.raises(ValueError, match="no event 'nine'"):
        trace_backward(one_run, run_id="r", event_id="nine")


def test_a_call_without_origins_or_with_one_string_for_the_events_is_an_error(
    one_run: Store,
) -> None:
    with pytest.raises(ValueError, match="at least one origin"):
        trace_backward(one_run, run_id="r", event_id="5", read_origins=())
    with pytest.raises(TypeError, match="not one string"):
        trace_backward_each(one_run, events_by_run={"r": "5"})


def test_a_store_directory_that_does_not_exist_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError):
        trace_backward(Store(tmp_path / "missing"), run_id="r", event_id="1")


def test_the_command_prints_the_source_actors_the_chains_and_the_versions(tmp_path: Path) -> None:
    Store(tmp_path).write_run(make_run("r", RELAY, RELAY_SPANS))
    arguments = ["trace", "--store", str(tmp_path), "--run", "r", "--to", "5", "--show", "1"]
    result = CliRunner().invoke(app, [*arguments, "--versions"])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "r\tto 5\tclock: time",
        "2 actors may have fed the event, 2 fed its actor by the order of the log"
        "\t2 file versions lie on a chain into it, 2 by the order of the log",
        "b\tmay have fed it: its writes that began by 2026-11-27T12:00:05Z (1 step from event 3)"
        "\tby the order of the log: its 1 version and its writes that ended before"
        " 2026-11-27T12:00:04Z (1 step from event 3)\t1 version on a chain",
        "a\tmay have fed it: its writes that began by 2026-11-27T12:00:01Z (2 steps from event 1)"
        "\tby the order of the log: its 1 version and its writes that ended before"
        " 2026-11-27T12:00:00Z (2 steps from event 1)\t1 version on a chain",
        "b: may have fed it",
        f"    b (event 3) -> c (event 4)\t{POOL}{G}",
        "b: fed its actor by the order of the log",
        f"    b (event 3) -> c (event 4)\t{POOL}{G}",
        f"version\ta (event 1)\t{POOL}{F}\tby the order of the log",
        f"version\tb (event 3)\t{POOL}{G}\tby the order of the log",
    ]


def test_the_command_prints_sequence_numbers_for_a_run_without_times(tmp_path: Path) -> None:
    Store(tmp_path).write_run(make_run("r", RELAY))
    arguments = ["trace", "--store", str(tmp_path), "--run", "r", "--to", "4", "--versions"]
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "r\tto 4\tclock: sequence numbers",
        "2 actors may have fed the event, 0 fed its actor by the order of the log"
        "\t2 file versions lie on a chain into it, 0 by the order of the log",
        "b\tmay have fed it: its writes that began by sequence number 3 (1 step from event 3)"
        "\tby the order of the log: -\t1 version on a chain",
        "a\tmay have fed it: its writes that began by sequence number 1 (2 steps from event 1)"
        "\tby the order of the log: -\t1 version on a chain",
        f"version\ta (event 1)\t{POOL}{F}\tpossible",
        f"version\tb (event 3)\t{POOL}{G}\tpossible",
    ]


def test_the_command_prints_the_carrying_versions_of_a_trace_forward(tmp_path: Path) -> None:
    Store(tmp_path).write_run(make_run("r", RELAY))
    arguments = ["trace", "--store", str(tmp_path), "--run", "r", "--from", "1", "--versions"]
    result = CliRunner().invoke(app, arguments)
    assert result.exit_code == 0, result.output
    assert result.output.splitlines()[-2:] == [
        f"version\ta (event 1)\t{POOL}{F}\tby the order of the log",
        f"version\tb (event 3)\t{POOL}{G}\tby the order of the log",
    ]


def test_the_command_needs_one_direction_and_refuses_both(tmp_path: Path) -> None:
    Store(tmp_path).write_run(make_run("r", RELAY))
    arguments = ["trace", "--store", str(tmp_path), "--run", "r"]
    for directions in ([], ["--from", "1", "--to", "5"]):
        result = CliRunner().invoke(app, [*arguments, *directions])
        assert result.exit_code == 2, result.output
        assert "give --to, and not both" in result.output
    both = CliRunner().invoke(app, [*arguments, "--from-file", f"{POOL}{F}", "--to", "5"])
    assert both.exit_code == 2, both.output
