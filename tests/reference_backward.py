"""The trace backward in Python: the reference for the Rust core.

`fieldkit.crossrun.trace` states the definition: a write event of another actor is an origin
of an event when the trace forward from that write event lets the actor of the event hold
the seed in time. This module takes the origins from the definition and from nothing else.
It runs the rules of the reference trace forward from every write event of the run and
collects. That is one trace for each write event, and each trace repeats the rules until
nothing changes. The Rust core must not work that way. The reference must.

It works in three parts.

The first part is the definition. For the origins it starts the rules at each write event.
For the versions it starts them at each transfer: a version lies on a chain into the event
when the rules let the reader of the transfer, who holds the content from the transfer on,
pass it to the actor of the event in time.

The second part finds the moments and the witness chains. It gives each actor a deadline
and hands the deadlines back through the transfers until nothing changes. It has no order
of work that it would have to justify.

The third part checks that the two agree. The moments and the versions of the second part
must state exactly the origins of the first part, and its versions must be the versions of
the first part. `trace_backward_each` raises when they do not.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, replace

import duckdb
from reference_flow import FollowedRun, Link, Span, follow_run
from reference_trace import ALL_ORIGINS, Levels, solve

from fieldkit.crossrun.trace import BackwardTrace, CarryingVersion, Feed, SourceActor, Step
from fieldkit.model import Origin

NEVER = math.inf
# The deadline of an actor at the possible level: the latest moment at which it can get
# something that may still reach the event, and the number of steps that the chain to the
# event needs at that moment.
Label = tuple[float, int]
# A file version: the file and the event that wrote it.
Version = tuple[str, str]
# The id of the stand-in seed of `ForwardTraces.after_transfer`. No event of a store has it.
READER_AFTER_TRANSFER = "\0the reader after the transfer"


@dataclass(frozen=True)
class Origins:
    """What the definition gives for one event.

    `write_events` maps each write event of another actor that is an origin to its level:
    True when it is a certain origin. `versions` does the same for the file versions that
    lie on a chain into the event.
    """

    write_events: dict[str, bool]
    versions: dict[Version, bool]


class ForwardTraces:
    """The traces forward of one run that the definition asks for. Each is computed once."""

    def __init__(self, followed: FollowedRun) -> None:
        self.followed = followed
        self._from_write_event: dict[str, Levels] = {}
        self._after_transfer: dict[int, Levels] = {}

    def from_write_event(self, write: Span) -> Levels:
        """The rules with the write event as the one seed."""
        if write.event_id not in self._from_write_event:
            seeded = replace(self.followed, named={write.event_id: write})
            self._from_write_event[write.event_id] = solve(seeded, {write.event_id})
        return self._from_write_event[write.event_id]

    def after_transfer(self, index: int) -> Levels:
        """The rules from the reader of a transfer on, when the write of the transfer is a seed.

        Rule 3 gives the reader the seed possibly from `max(r.start, w.start)`, and certainly
        from the end of the read when the write is the only version the read can have seen.
        A seed with that span, of the reader, stands for it. The caller counts the certain
        level only for such a transfer.
        """
        if index not in self._after_transfer:
            link = self.followed.links[index]
            holds = Span(
                READER_AFTER_TRANSFER,
                link.read.seq,
                link.read.actor,
                max(link.read.start, link.write.start),
                link.read.end,
            )
            seeded = replace(self.followed, named={READER_AFTER_TRANSFER: holds})
            self._after_transfer[index] = solve(seeded, {READER_AFTER_TRANSFER})
        return self._after_transfer[index]


def trace_backward(
    connection: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    event_id: str,
    read_origins: tuple[Origin, ...] = ALL_ORIGINS,
    write_origins: tuple[Origin, ...] = ALL_ORIGINS,
) -> BackwardTrace:
    """Follow the file transfers of one run backward from an event of the run."""
    found = trace_backward_each(
        connection,
        run_id=run_id,
        event_ids=[event_id],
        read_origins=read_origins,
        write_origins=write_origins,
    )
    return found[event_id]


def trace_backward_each(
    connection: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    event_ids: Sequence[str],
    read_origins: tuple[Origin, ...] = ALL_ORIGINS,
    write_origins: tuple[Origin, ...] = ALL_ORIGINS,
) -> dict[str, BackwardTrace]:
    """Follow the file transfers of one run backward from each of the events."""
    followed = follow_run(
        connection,
        run_id=run_id,
        named_events=event_ids,
        read_origins=read_origins,
        write_origins=write_origins,
    )
    forward = ForwardTraces(followed)
    return {
        event_id: _trace_from(run_id, followed, forward, followed.named[event_id])
        for event_id in event_ids
    }


def origins_by_definition(forward: ForwardTraces, event: Span) -> Origins:
    """Collect the origins of an event from traces forward: the first part."""
    followed = forward.followed
    write_events: dict[str, bool] = {}
    for write in _write_events(followed).values():
        if write.actor == event.actor:
            continue
        levels = forward.from_write_event(write)
        if levels.possible_from.get(event.actor, NEVER) <= event.end:
            write_events[write.event_id] = levels.certain_from.get(event.actor, NEVER) < event.start

    versions: dict[Version, bool] = {}
    for index, link in enumerate(followed.links):
        if link.write.actor == event.actor:
            continue
        levels = forward.after_transfer(index)
        if levels.possible_from.get(event.actor, NEVER) <= event.end:
            settled = levels.certain_from.get(event.actor, NEVER) < event.start
            version = (link.transfer.resource, link.transfer.write_event)
            versions[version] = versions.get(version, False) or (link.only_source and settled)
    return Origins(write_events, versions)


def possible_deadlines(followed: FollowedRun, event: Span) -> dict[str, Label]:
    """Give each actor that may have fed the event its best label: the second part."""
    labels: dict[str, Label] = {event.actor: (event.end, 0)}
    changed = True
    while changed:
        changed = False
        for link in followed.links:
            if link.write.actor == event.actor or link.read.actor not in labels:
                continue
            offered = _handed_back(link, labels[link.read.actor])
            if offered is None:
                continue
            kept = labels.get(link.write.actor)
            if kept is None or _rank(offered) < _rank(kept):
                labels[link.write.actor] = offered
                changed = True
    return labels


def certain_deadlines(followed: FollowedRun, event: Span) -> dict[str, float]:
    """Give each actor that fed the actor of the event by the order of the log its deadline.

    What the actor certainly holds before the deadline, the actor of the event certainly
    holds before the event begins.
    """
    deadlines: dict[str, float] = {event.actor: event.start}
    changed = True
    while changed:
        changed = False
        for link in followed.links:
            if link.write.actor == event.actor or not _settles(link, deadlines):
                continue
            if link.write.start > deadlines.get(link.write.actor, -NEVER):
                deadlines[link.write.actor] = link.write.start
                changed = True
    return deadlines


def _trace_from(
    run_id: str, followed: FollowedRun, forward: ForwardTraces, event: Span
) -> BackwardTrace:
    labels = possible_deadlines(followed, event)
    deadlines = certain_deadlines(followed, event)

    versions: dict[Version, bool] = {}
    for link in followed.links:
        if link.write.actor == event.actor or link.read.actor not in labels:
            continue
        if _handed_back(link, labels[link.read.actor]) is not None:
            version = (link.transfer.resource, link.transfer.write_event)
            versions[version] = versions.get(version, False) or _settles(link, deadlines)

    _check_against_the_definition(
        followed, event, origins_by_definition(forward, event), labels, deadlines, versions
    )

    actors = [
        SourceActor(
            actor,
            Feed(moment, _possible_chain(followed, event, labels, actor)),
            Feed(deadlines[actor], _certain_chain(followed, event, deadlines, actor))
            if actor in deadlines
            else None,
        )
        for actor, (moment, _) in labels.items()
        if actor != event.actor
    ]
    writes = _write_events(followed)
    return BackwardTrace(
        run_id=run_id,
        event_id=event.event_id,
        timed=followed.timed,
        actors=tuple(sorted(actors, key=lambda source: (-source.possible.moment, source.actor))),
        versions=tuple(
            sorted(
                (
                    CarryingVersion(
                        resource,
                        write_event,
                        writes[write_event].seq,
                        writes[write_event].actor,
                        certain,
                    )
                    for (resource, write_event), certain in versions.items()
                ),
                key=lambda version: (version.write_seq, version.resource, version.write_event),
            )
        ),
    )


def _check_against_the_definition(
    followed: FollowedRun,
    event: Span,
    defined: Origins,
    labels: dict[str, Label],
    deadlines: dict[str, float],
    versions: dict[Version, bool],
) -> None:
    """Raise when the moments and versions do not state the origins of the definition: the
    third part."""
    certain_writes = {write_event for (_, write_event), certain in versions.items() if certain}
    stated: dict[str, bool] = {}
    for write in _write_events(followed).values():
        if write.actor == event.actor or write.actor not in labels:
            continue
        if write.start <= labels[write.actor][0]:
            stated[write.event_id] = (
                write.end < deadlines.get(write.actor, -NEVER) or write.event_id in certain_writes
            )
    if stated != defined.write_events:
        raise AssertionError(
            f"the two parts disagree on the origins of {event.event_id}: {stated} from the "
            f"moments, {defined.write_events} from the traces forward"
        )
    if versions != defined.versions:
        raise AssertionError(
            f"the two parts disagree on the versions behind {event.event_id}: {versions} from "
            f"the deadlines, {defined.versions} from the traces forward"
        )


def _write_events(followed: FollowedRun) -> dict[str, Span]:
    """Return the write events of the run, by id."""
    return {span.event_id: span for span, _ in followed.writes}


def _handed_back(link: Link, label: Label) -> Label | None:
    """Return the label that a transfer hands from its reader, who has `label`, to its writer.

    The writer must hold the seed before its write ends, before the read ends, and by the
    deadline of the reader. None when the write or the read began after that deadline:
    then the transfer cannot lie before it.
    """
    moment, depth = label
    if link.read.start > moment or link.write.start > moment:
        return None
    handed = min(link.write.end, link.read.end, moment)
    return (handed, 0 if handed < moment else depth + 1)


def _rank(label: Label) -> tuple[float, int]:
    """Order labels: the latest moment first, then the fewest steps at that moment."""
    moment, depth = label
    return (-moment, depth)


def _settles(link: Link, deadlines: dict[str, float]) -> bool:
    """Whether a transfer gives its reader the seed for certain before the reader's deadline."""
    return link.only_source and link.read.end < deadlines.get(link.read.actor, -NEVER)


def _possible_chain(
    followed: FollowedRun, event: Span, labels: dict[str, Label], actor: str
) -> tuple[Step, ...]:
    """Return the transfers through which an actor may have fed the event.

    A step takes the transfer out of the actor that gives the actor its label and comes
    first in the scan result. The chain goes on from the reader of that transfer.
    """
    steps: list[Step] = []
    while actor != event.actor:
        index = min(
            index
            for index, link in enumerate(followed.links)
            if link.write.actor == actor
            and link.read.actor in labels
            and _handed_back(link, labels[link.read.actor]) == labels[actor]
        )
        steps.append(_step(followed.links[index]))
        actor = followed.links[index].read.actor
    return tuple(steps)


def _certain_chain(
    followed: FollowedRun, event: Span, deadlines: dict[str, float], actor: str
) -> tuple[Step, ...]:
    """Return the transfers through which an actor fed the actor of the event for certain.

    A step takes the certain transfer out of the actor whose write began last, and among
    those the one that comes first in the scan result.
    """
    steps: list[Step] = []
    while actor != event.actor:
        index = min(
            index
            for index, link in enumerate(followed.links)
            if link.write.actor == actor
            and _settles(link, deadlines)
            and link.write.start == deadlines[actor]
        )
        steps.append(_step(followed.links[index]))
        actor = followed.links[index].read.actor
    return tuple(steps)


def _step(link: Link) -> Step:
    transfer = link.transfer
    return Step(
        transfer.writer,
        transfer.write_event,
        transfer.resource,
        transfer.reader,
        transfer.read_event,
    )
