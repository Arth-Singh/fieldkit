"""The Rust trace backward gives the result of the Python reference, it is the trace forward
read the other way, and its chains hold step by step."""

import tempfile
from pathlib import Path

import reference_backward
from hypothesis import given, settings
from hypothesis import strategies as st
from reference_flow import FollowedRun, Link, Span, follow_run
from test_flow import Fp
from test_flow_reference import Step, bundle_of
from test_trace_reference import MICROSECONDS, RELAY_ACTORS, RELAY_FILES, Case, footprints_on
from test_trace_reference import cases as forward_cases

from fieldkit.crossrun.trace import (
    BackwardTrace,
    SourceActor,
    Trace,
    trace_backward,
    trace_backward_each,
    trace_forward,
)
from fieldkit.model import Effect, Origin
from fieldkit.store import Store


@st.composite
def braids(draw: st.DrawFn) -> list[Step]:
    """A run in which the content has many ways and the log settles most orders.

    A few actors read and write a few files, step after step, at instants of their own or
    in short spans. An actor then has several transfers out, with different deadlines, and
    its best way into a later event is often not the direct one. A search that does not
    take the actors by their deadlines gives such an actor the wrong one.
    """
    actors = RELAY_ACTORS[: draw(st.integers(3, 6))]
    footprint = footprints_on(
        [Effect.READ, Effect.READ, Effect.WRITE, Effect.WRITE, Effect.DELETE], RELAY_FILES
    )
    steps = []
    moment = 0
    for _ in range(draw(st.integers(6, 18))):
        moment += draw(st.integers(1, 3))
        steps.append(
            Step(
                draw(st.sampled_from(actors)),
                draw(st.lists(footprint, min_size=1, max_size=2)),
                (moment * MICROSECONDS // 2, draw(st.sampled_from([0.0, 0.0, 0.0, 0.5, 1.5]))),
            )
        )
    return steps


@st.composite
def detours(draw: st.DrawFn) -> list[Step]:
    """A run in which an actor has two ways into the last event, and the better one is not
    the direct one.

    The middle actor wrote a file early, and the target read that file itself. Later the
    middle actor read a file of an upstream actor and wrote a second file. A fourth actor
    read the second file and passed it on to the target. Only this second way lets the
    upstream actor feed the target. So a search must give the middle actor the deadline of
    the second way before it goes on from the middle actor, whatever the names of the four
    actors are. Other events come in between, and some spans touch or overlap.
    """
    target, middle, upstream, fourth = draw(st.permutations(RELAY_ACTORS))[:4]
    early, passed, late, onward = draw(st.permutations(RELAY_FILES))
    events: list[tuple[str, list[Fp]]] = [
        (middle, [Fp(Effect.WRITE, early)]),
        (upstream, [Fp(Effect.WRITE, passed)]),
        (middle, [Fp(Effect.READ, passed)]),
        (middle, [Fp(Effect.WRITE, late)]),
        (fourth, [Fp(Effect.READ, late)]),
        (fourth, [Fp(Effect.WRITE, onward)]),
        (target, [Fp(Effect.READ, early), Fp(Effect.READ, onward)]),
        (target, []),
    ]
    other = st.tuples(
        st.sampled_from(RELAY_ACTORS),
        st.lists(
            footprints_on([Effect.READ, Effect.READ, Effect.WRITE, Effect.DELETE], RELAY_FILES),
            min_size=1,
            max_size=2,
        ),
    )
    for extra in draw(st.lists(other, max_size=3)):
        events.insert(draw(st.integers(0, len(events))), extra)
    errors = draw(st.sampled_from([[0.0], [0.0], [0.0, 0.0, 0.0, 0.5, 1.5]]))
    steps = []
    moment = 0
    for actor, footprints in events:
        moment += draw(st.integers(1, 2))
        steps.append(
            Step(actor, footprints, (moment * MICROSECONDS // 2, draw(st.sampled_from(errors))))
        )
    return steps


@st.composite
def cases(draw: st.DrawFn) -> Case:
    """A case of the tests of the trace forward, or a braid or a detour with footprints in
    any order."""
    kind = draw(st.sampled_from(["forward", "braid", "detour"]))
    if kind == "forward":
        return draw(forward_cases())
    steps = draw(braids() if kind == "braid" else detours())
    count = sum(len(step.footprints) for step in steps)
    return Case(steps, draw(st.permutations(range(count))), [], tuple(Origin), tuple(Origin))


def event_ids_of(case: Case) -> list[str]:
    return [f"e{seq}" for seq in range(1, len(case.steps) + 1)]


def both_traces(
    case: Case,
) -> tuple[dict[str, BackwardTrace], dict[str, BackwardTrace], FollowedRun]:
    """The traces backward from every event of the run: of the Rust core and of the reference.

    The third value holds the transfers of the run and the spans of its events.
    """
    origins = {"read_origins": case.read_origins, "write_origins": case.write_origins}
    event_ids = event_ids_of(case)
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory))
        store.write_run(bundle_of("r", case.steps, case.order))
        # A second run with the same event ids: the trace must leave it out.
        store.write_run(bundle_of("s", case.steps))
        found = trace_backward_each(store, events_by_run={"r": event_ids}, **origins)["r"]
        with store.connect() as connection:
            expected = reference_backward.trace_backward_each(
                connection, run_id="r", event_ids=event_ids, **origins
            )
            followed = follow_run(connection, run_id="r", named_events=event_ids, **origins)
    return found, expected, followed


def links_by_step(followed: FollowedRun) -> dict[tuple[str, str, str], Link]:
    return {
        (link.transfer.write_event, link.transfer.resource, link.transfer.read_event): link
        for link in followed.links
    }


def check_possible_chain(source: SourceActor, event: Span, followed: FollowedRun) -> None:
    """Walk the chain of the possible level with its first write event as the seed, by rules
    1 to 3."""
    links = links_by_step(followed)
    steps = source.possible.steps
    assert steps
    first = links[steps[0].write_event, steps[0].resource, steps[0].read_event]
    holder = source.actor
    # Rule 1: the actor of the seed may hold it from the start of the seed event.
    moment = first.write.start
    latest = event.end
    for step in steps:
        link = links[step.write_event, step.resource, step.read_event]
        assert (step.writer, step.reader) == (link.write.actor, link.read.actor)
        assert link.write.actor == holder
        assert link.write.actor != event.actor
        assert moment <= link.write.end
        carried_from = max(link.write.start, moment)
        assert carried_from <= link.read.end
        moment = max(link.read.start, carried_from)
        holder = link.read.actor
        latest = min(latest, link.write.end, link.read.end)
    assert holder == event.actor
    assert moment <= event.end
    # The moment of the level is the latest at which the actor can get something that
    # still passes along this chain.
    assert source.possible.moment == latest


def check_certain_chain(source: SourceActor, event: Span, followed: FollowedRun) -> None:
    """Walk the chain of the certain level with its first write event as the seed, by rules
    1 to 3."""
    links = links_by_step(followed)
    feed = source.certain
    assert feed is not None
    assert feed.steps
    holder = source.actor
    held_from: float | None = None
    for number, step in enumerate(feed.steps):
        link = links[step.write_event, step.resource, step.read_event]
        assert (step.writer, step.reader) == (link.write.actor, link.read.actor)
        assert link.only_source
        assert link.write.actor == holder
        assert link.write.actor != event.actor
        if held_from is None:
            # The first write is the seed. A write event of the actor that ended before
            # it began lets it carry the seed for certain as well.
            assert number == 0
            assert feed.moment == link.write.start
        else:
            assert held_from < link.write.start
        held_from = link.read.end
        holder = link.read.actor
    assert holder == event.actor
    assert held_from is not None
    assert held_from < event.start


@settings(max_examples=300, deadline=None)
@given(case=cases())
def test_random_runs_give_the_trace_backward_of_the_reference(case: Case) -> None:
    found, expected, _ = both_traces(case)
    assert found == expected


@settings(max_examples=200, deadline=None)
@given(case=cases())
def test_an_event_is_an_origin_exactly_when_the_trace_forward_from_it_says_so(case: Case) -> None:
    origins = {"read_origins": case.read_origins, "write_origins": case.write_origins}
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory))
        store.write_run(bundle_of("r", case.steps, case.order))
        forward: dict[str, Trace] = {}
        for event_id in event_ids_of(case):
            found = trace_backward(store, run_id="r", event_id=event_id, **origins)
            with store.connect() as connection:
                followed = follow_run(connection, run_id="r", named_events=[event_id], **origins)
            assert found.timed == followed.timed
            event = followed.named[event_id]
            actors = {source.actor: source for source in found.actors}
            certain_writes = {version.write_event for version in found.versions if version.certain}
            for write in {span.event_id: span for span, _ in followed.writes}.values():
                if write.actor == event.actor:
                    continue
                if write.event_id not in forward:
                    forward[write.event_id] = trace_forward(
                        store, run_id="r", seeds=[write.event_id], **origins
                    )
                trace = forward[write.event_id]
                if trace.timed != found.timed:
                    # The event has no time and no followed footprint, so only the trace
                    # backward counts it for the clock of the run. The reference covers it.
                    continue
                reached = {actor.actor: actor for actor in trace.actors}.get(event.actor)
                possible = reached is not None and reached.possible.moment <= event.end
                certain = (
                    reached is not None
                    and reached.certain is not None
                    and reached.certain.moment < event.start
                )

                source = actors.get(write.actor)
                stated_possible = source is not None and write.start <= source.possible.moment
                stated_certain = stated_possible and (
                    write.event_id in certain_writes
                    or (
                        source is not None
                        and source.certain is not None
                        and write.end < source.certain.moment
                    )
                )
                assert (stated_possible, stated_certain) == (possible, certain), (
                    event_id,
                    write.event_id,
                )


@settings(max_examples=200, deadline=None)
@given(case=cases())
def test_each_witness_chain_into_the_event_follows_the_rules_step_by_step(case: Case) -> None:
    found, _, followed = both_traces(case)
    for event_id, trace in found.items():
        event = followed.named[event_id]
        versions = {
            (version.resource, version.write_event): version.certain for version in trace.versions
        }
        assert all(version.writer != event.actor for version in trace.versions)
        assert event.actor not in {source.actor for source in trace.actors}
        for source in trace.actors:
            check_possible_chain(source, event, followed)
            assert all(
                (step.resource, step.write_event) in versions for step in source.possible.steps
            )
            if source.certain is not None:
                check_certain_chain(source, event, followed)
                assert all(
                    versions[step.resource, step.write_event] for step in source.certain.steps
                )
                # What the order of the log settles is possible, and not later.
                assert source.certain.moment <= source.possible.moment
        # Each version is the version of an actor of the result.
        assert {version.writer for version in trace.versions} == {
            source.actor for source in trace.actors
        }
