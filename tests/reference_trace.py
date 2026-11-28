"""The trace in Python: the reference for the Rust trace.

`fieldkit.crossrun.trace` states the rules and calls the Rust core. This module applies the
same rules again and again until nothing changes. It has no order of work that it would
have to justify, and it is slow. The tests compare the two on written cases, on random runs
and on the runs of the public store.

It works in two parts. The first part is the rules as the module docstring gives them, with
one moment for each actor. The second part finds the witness chains. For that it gives
each event that may receive the seed a label: its earliest moment, and the number of steps
a chain needs at that moment. The two parts must agree on the moment of each actor, and
`trace_forward` checks that they do.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace

import duckdb
from reference_flow import FollowedRun, Link, Span, follow_run

from fieldkit.crossrun.trace import CarryingVersion, Reach, ReachedActor, Source, Step, Trace
from fieldkit.model import Origin

ALL_ORIGINS = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED)
NEVER = math.inf
# The label of an event: the earliest moment at which it may hold the seed, and the number
# of steps that the chain needs at that moment.
Label = tuple[float, int]


@dataclass(frozen=True)
class Levels:
    """The least solution of the rules for one run and one set of seeds."""

    possible_from: dict[str, float]
    certain_from: dict[str, float]
    # The write events that carry the seed, by event id.
    carries_possibly: set[str]
    carries_certainly: set[str]
    # The transfers that give the seed to their reader, by their place in the scan result.
    certain_links: set[int]


def trace_forward(
    connection: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    seeds: Sequence[str] = (),
    seed_files: Sequence[str] = (),
    read_origins: tuple[Origin, ...] = ALL_ORIGINS,
    write_origins: tuple[Origin, ...] = ALL_ORIGINS,
) -> Trace:
    """Follow the seed events of one run forward through the file transfers of the run.

    A seed file stands for the events that write it, among the writes the scan follows.
    """
    followed = follow_run(
        connection,
        run_id=run_id,
        named_events=seeds,
        read_origins=read_origins,
        write_origins=write_origins,
    )
    writes_of_files = sorted(
        (span for span, resource in followed.writes if resource in seed_files),
        key=lambda span: (span.seq, span.event_id),
    )
    for file in seed_files:
        if not any(resource == file for _, resource in followed.writes):
            raise ValueError(f"run '{run_id}': the trace follows no write of the file '{file}'")
    followed = replace(
        followed, named={**{span.event_id: span for span in writes_of_files}, **followed.named}
    )
    seeds = list(dict.fromkeys([*seeds, *(span.event_id for span in writes_of_files)]))
    events = spans_by_event(followed)
    levels = solve(followed, set(seeds))
    labels = possible_labels(followed, events, set(seeds))
    earliest: dict[str, float] = {}
    for event, (moment, _) in labels.items():
        actor = events[event].actor
        earliest[actor] = min(earliest.get(actor, NEVER), moment)
    if earliest != levels.possible_from:
        raise AssertionError(
            f"the two parts disagree: {earliest} from the labels of the events, "
            f"{levels.possible_from} from the rules"
        )

    actors = []
    for actor, moment in levels.possible_from.items():
        own = [event for event in labels if events[event].actor == actor]
        first = min(own, key=lambda event: (labels[event], events[event].seq, event))
        chain = _possible_chain(followed, events, labels, set(seeds), first)
        possible = _reach(moment, events[first], chain)
        certain = None
        if actor in levels.certain_from:
            first = _first_certain(followed, events, levels, set(seeds), actor)
            chain = _certain_chain(followed, events, levels, set(seeds), first)
            certain = _reach(levels.certain_from[actor], events[first], chain)
        actors.append(ReachedActor(actor, possible, certain))
    versions = {
        CarryingVersion(
            resource, span.event_id, span.seq, span.actor, span.event_id in levels.carries_certainly
        )
        for span, resource in followed.writes
        if span.event_id in levels.carries_possibly
    }
    return Trace(
        run_id=run_id,
        seeds=tuple(seeds),
        timed=followed.timed,
        actors=tuple(sorted(actors, key=lambda reached: (reached.possible.moment, reached.actor))),
        versions=tuple(
            sorted(versions, key=lambda v: (v.write_seq, v.resource, v.write_event)),
        ),
    )


def sources_of(
    connection: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    event_id: str,
    read_origins: tuple[Origin, ...] = ALL_ORIGINS,
    write_origins: tuple[Origin, ...] = ALL_ORIGINS,
) -> tuple[Source, ...]:
    """Return the transfers into the actor of an event that it read before the event."""
    found = sources_of_each(
        connection,
        run_id=run_id,
        event_ids=[event_id],
        read_origins=read_origins,
        write_origins=write_origins,
    )
    return found[event_id]


def sources_of_each(
    connection: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    event_ids: Sequence[str],
    read_origins: tuple[Origin, ...] = ALL_ORIGINS,
    write_origins: tuple[Origin, ...] = ALL_ORIGINS,
) -> dict[str, tuple[Source, ...]]:
    """Return, for each event, the transfers into its actor that it read before the event."""
    followed = follow_run(
        connection,
        run_id=run_id,
        named_events=event_ids,
        read_origins=read_origins,
        write_origins=write_origins,
    )
    found = {}
    for event_id in event_ids:
        event = followed.named[event_id]
        sources = []
        for link in followed.links:
            if link.read.actor != event.actor:
                continue
            # The reader may hold the content from `max(r.start, w.start)`: rule 3.
            if max(link.read.start, link.write.start) <= event.end:
                sources.append(Source(link.transfer, link.read.end < event.start))
        found[event_id] = tuple(sources)
    return found


def spans_by_event(followed: FollowedRun) -> dict[str, Span]:
    """Return the span of every event that takes part in a trace."""
    events = dict(followed.named)
    for link in followed.links:
        events[link.read.event_id] = link.read
        events[link.write.event_id] = link.write
    for span, _ in followed.writes:
        events[span.event_id] = span
    return events


def solve(followed: FollowedRun, seeds: set[str]) -> Levels:
    """Apply rules 1 to 3 until nothing changes."""
    write_events = {span.event_id: span for span, _ in followed.writes}
    possible_from: dict[str, float] = {}
    certain_from: dict[str, float] = {}
    for seed in seeds:
        span = followed.named[seed]
        possible_from[span.actor] = min(possible_from.get(span.actor, NEVER), span.start)
        certain_from[span.actor] = min(certain_from.get(span.actor, NEVER), span.end)
    # The moment from which each write event carries the seed possibly.
    carried_from: dict[str, float] = {}
    carries_certainly: set[str] = set()
    certain_links: set[int] = set()

    changed = True
    while changed:
        changed = False
        for event, write in write_events.items():
            held = possible_from.get(write.actor, NEVER)
            if held <= write.end:
                moment = max(write.start, held)
                if moment < carried_from.get(event, NEVER):
                    carried_from[event] = moment
                    changed = True
            holds = certain_from.get(write.actor, NEVER) < write.start
            if (holds or event in seeds) and event not in carries_certainly:
                carries_certainly.add(event)
                changed = True
        for index, link in enumerate(followed.links):
            carried = carried_from.get(link.write.event_id, NEVER)
            if carried <= link.read.end:
                moment = max(link.read.start, carried)
                if moment < possible_from.get(link.read.actor, NEVER):
                    possible_from[link.read.actor] = moment
                    changed = True
            if link.only_source and link.write.event_id in carries_certainly:
                if link.read.end < certain_from.get(link.read.actor, NEVER):
                    certain_from[link.read.actor] = link.read.end
                    changed = True
                certain_links.add(index)
    return Levels(possible_from, certain_from, set(carried_from), carries_certainly, certain_links)


def _offered(link: Link, source: Span, label: Label) -> Label | None:
    """Return the label a transfer gives its read event when the chain comes from `source`.

    `source` is an event of the writer that holds the seed with `label`. None when the
    rules do not let the seed pass.
    """
    moment, depth = label
    if source.actor != link.write.actor:
        return None
    if not moment <= link.write.end:
        return None
    carried = max(link.write.start, moment)
    if not carried <= link.read.end:
        return None
    offered = max(link.read.start, carried)
    return (offered, 0 if offered > moment else depth + 1)


def possible_labels(
    followed: FollowedRun, events: dict[str, Span], seeds: set[str]
) -> dict[str, Label]:
    """Give each event that may receive the seed its least label."""
    labels: dict[str, Label] = {seed: (followed.named[seed].start, 0) for seed in seeds}
    changed = True
    while changed:
        changed = False
        for link in followed.links:
            for source, label in list(labels.items()):
                offered = _offered(link, events[source], label)
                if offered is not None and offered < labels.get(link.read.event_id, (NEVER, 0)):
                    labels[link.read.event_id] = offered
                    changed = True
    return labels


def _possible_chain(
    followed: FollowedRun,
    events: dict[str, Span],
    labels: dict[str, Label],
    seeds: set[str],
    event: str,
) -> tuple[str, tuple[Step, ...]]:
    """Return the seed and the transfers through which an event may hold the seed.

    A step back takes the transfer that gives the event its label and comes first in the
    scan result, and from the events of the writer that can pass the seed on, the one with
    the least label, then the lowest sequence number and id. A seed event has no step.
    """
    steps: list[Step] = []
    while event not in seeds:
        choices = [
            (index, labels[source], events[source].seq, source)
            for index, link in enumerate(followed.links)
            if link.read.event_id == event
            for source in labels
            if _offered(link, events[source], labels[source]) == labels[event]
        ]
        index, _, _, source = min(choices)
        steps.append(_step(followed.links[index]))
        event = source
    return event, tuple(reversed(steps))


def _first_certain(
    followed: FollowedRun, events: dict[str, Span], levels: Levels, seeds: set[str], actor: str
) -> str:
    """Return the first event from which an actor certainly holds the seed."""
    holding = {seed for seed in seeds if events[seed].actor == actor}
    holding.update(
        followed.links[index].read.event_id
        for index in levels.certain_links
        if followed.links[index].read.actor == actor
    )
    return min(holding, key=lambda event: (events[event].end, events[event].seq, event))


def _certain_chain(
    followed: FollowedRun, events: dict[str, Span], levels: Levels, seeds: set[str], event: str
) -> tuple[str, tuple[Step, ...]]:
    """Return the seed and the transfers through which an event certainly holds the seed.

    A step back takes the certain transfer into the event that comes first in the scan
    result. The chain starts at its write event when that is a seed, and else continues at
    the first event from which the writer certainly holds the seed.
    """
    steps: list[Step] = []
    while event not in seeds:
        index = min(i for i in levels.certain_links if followed.links[i].read.event_id == event)
        link = followed.links[index]
        steps.append(_step(link))
        if link.write.event_id in seeds:
            event = link.write.event_id
        else:
            event = _first_certain(followed, events, levels, seeds, link.write.actor)
    return event, tuple(reversed(steps))


def _reach(moment: float, event: Span, chain: tuple[str, tuple[Step, ...]]) -> Reach:
    seed, steps = chain
    return Reach(moment, event.event_id, event.seq, seed, steps)


def _step(link: Link) -> Step:
    transfer = link.transfer
    return Step(
        transfer.writer,
        transfer.write_event,
        transfer.resource,
        transfer.reader,
        transfer.read_event,
    )
