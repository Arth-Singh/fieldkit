"""The Rust trace gives the result of the Python reference, and its chains hold step by step."""

import tempfile
from collections.abc import Sequence
from pathlib import Path
from typing import NamedTuple

import reference_trace
from hypothesis import assume, given, settings
from hypothesis import strategies as st
from reference_flow import FollowedRun, follow_run
from test_flow import Fp
from test_flow_reference import Step, bundle_of, origin_sets, runs

from fieldkit.crossrun.trace import ReachedActor, Trace, sources_of_each, trace_forward
from fieldkit.model import Effect, Origin
from fieldkit.store import Store

RELAY_ACTORS = ("a", "b", "c", "d", "e", "f")
RELAY_FILES = ("/n/p", "/n/q", "/n/r", "/n/s")
MICROSECONDS = 1_000_000


def footprints_on(effects: Sequence[Effect], files: Sequence[str]) -> st.SearchStrategy[Fp]:
    """A footprint with one of the effects on one of the files, observed and applied, in the
    shared file tree. Some of them say that they make a directory: the trace must not follow
    such a write.

    `st.builds(Fp, ...)` must not make these: it fills every field that it is not given with
    a value of its own, so each footprint would get any text as its namespace, any outcome
    and any origin, and the footprints of a run would not meet.
    """
    return st.tuples(
        st.sampled_from(effects), st.sampled_from(files), st.sampled_from([False] * 5 + [True])
    ).map(lambda drawn: Fp(drawn[0], drawn[1], makes_directory=drawn[2]))


class Case(NamedTuple):
    """One run with footprint rows in some order, seed events, and the origins to follow."""

    steps: list[Step]
    order: list[int]
    seeds: list[str]
    read_origins: tuple[Origin, ...]
    write_origins: tuple[Origin, ...]


@st.composite
def relays(draw: st.DrawFn) -> tuple[list[Step], int]:
    """A run in which actors pass a file on, hop by hop, and the place of the first hop.

    The runs of the flow tests have three actors and many kinds of footprint: there a seed
    seldom reaches an actor through more than one transfer. Here each hop reads the file
    of the hop before and writes a file. Other events write, read and delete the same
    files in between.

    A tight relay settles every order: each event is one instant of its own, and each hop
    reads and writes in two events. So its transfers are certain, unless another event
    comes between. A loose relay leaves orders open: a hop can read and write in one
    event, and the spans advance by small steps, so they often touch and overlap. Some
    have no width, and some are so long that they overlap most of the run.

    The log of a timed run lists its events in the order of their times, or in any other
    order.
    """
    tight = draw(st.booleans())
    hops: list[tuple[str, list[Fp]]] = []
    carried: str | None = None
    for _ in range(draw(st.integers(2, 7))):
        actor = draw(st.sampled_from(RELAY_ACTORS))
        written = draw(st.sampled_from(RELAY_FILES))
        reads = [Fp(Effect.READ, carried)] if carried else []
        # A loose relay can break where a hop only makes a directory of the name it passes.
        directory = not tight and draw(st.sampled_from([False] * 7 + [True]))
        write = Fp(Effect.WRITE, written, makes_directory=directory)
        if reads and (tight or draw(st.booleans())):
            hops += [(actor, reads), (actor, [write])]
        else:
            hops.append((actor, [*reads, write]))
        carried = written
    other = st.tuples(
        st.sampled_from(RELAY_ACTORS),
        st.lists(
            footprints_on([Effect.READ, Effect.WRITE, Effect.WRITE, Effect.DELETE], RELAY_FILES),
            min_size=1,
            max_size=2,
        ),
    )
    first_hop = 0
    for extra in draw(st.lists(other, max_size=2 if tight else 5)):
        place = draw(st.integers(0, len(hops)))
        hops.insert(place, extra)
        first_hop += place <= first_hop

    timed = draw(st.sampled_from([True, True, False]))
    errors = [0.0] if tight else [0.0, 0.0, 0.0, 0.5, 1.0, 1.5, 4.0]
    moment = 2
    steps = []
    for actor, footprints in hops:
        moment += draw(st.integers(1 if tight else 0, 2))
        time = (moment * MICROSECONDS // 2, draw(st.sampled_from(errors))) if timed else None
        steps.append(Step(actor, footprints, time))
    if timed and not tight and draw(st.booleans()):
        steps.append(draw(early_reader(steps, first_hop)))
    if timed and draw(st.booleans()):
        order = draw(st.permutations(range(len(steps))))
        steps = [steps[place] for place in order]
        first_hop = order.index(first_hop)
    return steps, first_hop


@st.composite
def early_reader(draw: st.DrawFn, steps: list[Step], first_hop: int) -> Step:
    """Make a write after the first hop long, and return a read of its file before the seed.

    The long write may have begun before that read, so the scan reports a transfer. The
    writer got the seed later, so the read is reached only if it did not end before that.
    A relay without a write after its first hop gets a read of the file of the first hop.
    """
    later_writes = [
        (place, footprint.path)
        for place, step in enumerate(steps)
        for footprint in step.footprints
        if place > first_hop and footprint.effect is Effect.WRITE
    ]
    seed_time = steps[first_hop].time
    assert seed_time is not None
    file = steps[first_hop].footprints[-1].path
    if later_writes:
        place, file = draw(st.sampled_from(later_writes))
        write_time = steps[place].time
        assert write_time is not None
        steps[place] = steps[place]._replace(time=(write_time[0], 4.0))
    before_the_seed = seed_time[0] - draw(st.integers(0, 2)) * MICROSECONDS // 2
    reader = draw(st.sampled_from(RELAY_ACTORS))
    return Step(reader, [Fp(Effect.READ, file)], (before_the_seed, 0.0))


@st.composite
def knots(draw: st.DrawFn) -> list[Step]:
    """A run in which the log settles little: its events share five instants or last long.

    The times do not follow the order of the log. Many transfers are possible at one
    instant, also in a circle, so the choice between equal chains decides the witness. A
    long event can write a file that was read before its actor got the seed.
    """
    footprint = footprints_on(
        [Effect.READ, Effect.READ, Effect.WRITE, Effect.WRITE, Effect.DELETE], RELAY_FILES[:3]
    )
    time = st.tuples(
        st.integers(0, 4).map(lambda halves: halves * MICROSECONDS // 2),
        st.sampled_from([0.0, 0.0, 0.0, 0.5, 4.0]),
    )
    step = st.builds(
        Step,
        st.sampled_from(RELAY_ACTORS[:4]),
        st.lists(footprint, min_size=1, max_size=3),
        time,
    )
    return draw(st.lists(step, min_size=3, max_size=9))


@st.composite
def cases(draw: st.DrawFn) -> Case:
    """A relay with its first hop as seed, or a knot or a run of the flow tests with any seeds."""
    kind = draw(st.sampled_from(["relay", "relay", "knot", "run"]))
    if kind == "relay":
        steps, first_hop = draw(relays())
        fixed_seeds = [f"e{first_hop + 1}"]
        origins = st.sampled_from([tuple(Origin)] * 5 + [(Origin.OBSERVED,)]) | origin_sets
    elif kind == "knot":
        steps = draw(knots())
        fixed_seeds = []
        origins = st.just(tuple(Origin))
    else:
        steps = draw(runs())
        fixed_seeds = []
        origins = origin_sets
    count = sum(len(step.footprints) for step in steps)
    event_ids = [f"e{seq}" for seq in range(1, len(steps) + 1)]
    more_seeds = st.lists(
        st.sampled_from(event_ids), min_size=0 if fixed_seeds else 1, max_size=2, unique=True
    )
    return Case(
        steps,
        draw(st.permutations(range(count))),
        list(dict.fromkeys(fixed_seeds + draw(more_seeds))),
        draw(origins),
        draw(origins),
    )


def both_traces(case: Case) -> tuple[Trace, Trace, FollowedRun]:
    """The trace of the Rust core, the trace of the reference, and the transfers of the run."""
    origins = {"read_origins": case.read_origins, "write_origins": case.write_origins}
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory))
        store.write_run(bundle_of("r", case.steps, case.order))
        # A second run with the same event ids: the trace must leave it out.
        store.write_run(bundle_of("s", case.steps))
        found = trace_forward(store, run_id="r", seeds=case.seeds, **origins)
        with store.connect() as connection:
            expected = reference_trace.trace_forward(
                connection, run_id="r", seeds=case.seeds, **origins
            )
            followed = follow_run(connection, run_id="r", named_events=case.seeds, **origins)
    return found, expected, followed


def check_possible_chain(actor: ReachedActor, followed: FollowedRun) -> None:
    """Walk the chain of the possible level from its seed, by rules 1 to 3."""
    reach = actor.possible
    links = {
        (link.transfer.write_event, link.transfer.resource, link.transfer.read_event): link
        for link in followed.links
    }
    at = followed.named[reach.seed]
    moment = at.start
    for step in reach.steps:
        link = links[step.write_event, step.resource, step.read_event]
        assert (step.writer, step.reader) == (link.write.actor, link.read.actor)
        # The writer is the actor that holds the seed, and its write did not end before
        # it may hold the seed. The read did not end before the write carried the seed.
        assert link.write.actor == at.actor
        assert moment <= link.write.end
        carried_from = max(link.write.start, moment)
        assert carried_from <= link.read.end
        moment = max(link.read.start, carried_from)
        at = link.read
    assert (at.actor, at.event_id, at.seq, moment) == (
        actor.actor,
        reach.event,
        reach.seq,
        reach.moment,
    )


def check_certain_chain(actor: ReachedActor, followed: FollowedRun) -> None:
    """Walk the chain of the certain level from its seed, by rules 1 to 3."""
    reach = actor.certain
    assert reach is not None
    links = {
        (link.transfer.write_event, link.transfer.resource, link.transfer.read_event): link
        for link in followed.links
    }
    at = followed.named[reach.seed]
    moment = at.end
    for number, step in enumerate(reach.steps):
        link = links[step.write_event, step.resource, step.read_event]
        assert (step.writer, step.reader) == (link.write.actor, link.read.actor)
        assert link.only_source
        assert link.write.actor == at.actor
        # The write is the seed event, or it began after the writer certainly held the seed.
        is_seed_write = number == 0 and link.write.event_id == reach.seed
        assert is_seed_write or moment < link.write.start
        moment = link.read.end
        at = link.read
    assert (at.actor, at.event_id, at.seq, moment) == (
        actor.actor,
        reach.event,
        reach.seq,
        reach.moment,
    )


@settings(max_examples=300, deadline=None)
@given(case=cases())
def test_random_runs_give_the_trace_of_the_reference(case: Case) -> None:
    found, expected, _ = both_traces(case)
    assert found == expected


@settings(max_examples=200, deadline=None)
@given(case=cases())
def test_each_witness_chain_follows_the_rules_step_by_step(case: Case) -> None:
    found, _, followed = both_traces(case)
    seed_actors = {followed.named[seed].actor for seed in case.seeds}
    assert seed_actors <= {actor.actor for actor in found.actors}
    for actor in found.actors:
        assert actor.possible.seed in case.seeds
        check_possible_chain(actor, followed)
        if actor.certain is not None:
            assert actor.certain.seed in case.seeds
            check_certain_chain(actor, followed)
            # What the order of the log settles is possible, and not earlier.
            assert actor.possible.moment <= actor.certain.moment


@settings(max_examples=150, deadline=None)
@given(case=cases(), data=st.data())
def test_seed_files_give_the_trace_of_their_followed_write_events(
    case: Case, data: st.DataObject
) -> None:
    origins = {"read_origins": case.read_origins, "write_origins": case.write_origins}
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory))
        store.write_run(bundle_of("r", case.steps, case.order))
        # A second run that writes the same files: the trace must leave its events out.
        store.write_run(bundle_of("s", case.steps))
        with store.connect() as connection:
            followed = follow_run(connection, run_id="r", named_events=[], **origins)
            written = sorted({resource for _, resource in followed.writes})
            assume(written)
            files = data.draw(
                st.lists(st.sampled_from(written), min_size=1, max_size=2, unique=True)
            )
            event_ids = [f"e{seq}" for seq in range(1, len(case.steps) + 1)]
            events = data.draw(st.lists(st.sampled_from(event_ids), max_size=1))
            found = trace_forward(store, run_id="r", seeds=events, seed_files=files, **origins)
            expected = reference_trace.trace_forward(
                connection, run_id="r", seeds=events, seed_files=files, **origins
            )
        # The definition: the seeds are all followed write events of the files.
        writes = sorted(
            {(span.seq, span.event_id) for span, resource in followed.writes if resource in files}
        )
        seeds = list(dict.fromkeys([*events, *(event_id for _, event_id in writes)]))
        by_events = trace_forward(store, run_id="r", seeds=seeds, **origins)
    assert found.seeds == tuple(seeds)
    assert found == by_events
    assert found == expected


@settings(max_examples=150, deadline=None)
@given(first=cases(), second=cases())
def test_random_runs_give_the_sources_of_the_reference_for_every_event(
    first: Case, second: Case
) -> None:
    # One call for every event of two runs. The reference takes one run at a time.
    runs = {"r": first, "s": second}
    events_by_run = {
        run_id: [f"e{seq}" for seq in range(1, len(case.steps) + 1)]
        for run_id, case in runs.items()
    }
    origins = {"read_origins": first.read_origins, "write_origins": first.write_origins}
    with tempfile.TemporaryDirectory() as directory:
        store = Store(Path(directory))
        for run_id, case in runs.items():
            store.write_run(bundle_of(run_id, case.steps, case.order))
        found = sources_of_each(store, events_by_run=events_by_run, **origins)
        with store.connect() as connection:
            expected = {
                run_id: reference_trace.sources_of_each(
                    connection, run_id=run_id, event_ids=event_ids, **origins
                )
                for run_id, event_ids in events_by_run.items()
            }
    assert found == expected
