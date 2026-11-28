"""Traces: which actors and files may a seed event have reached, and what may have fed an
event?

The flow scan gives single steps: a transfer says that a read event saw the version of a
file that a write event of another actor made. A trace joins the steps of one run over
time. An actor that read something may put it into everything it writes later, so the join
goes through actors.

The model:

Each event has the span of the flow scan, on the clock of the run: the time, or the
sequence number when an event that the scan uses has no time. A seed, and an event of
`sources_of`, count as events the scan uses.

The spans are closed, as in the scan. "X is before Y" means that X ended before Y began.
Two events that overlap, or that meet at one instant, have no settled order. What is
certain needs a settled order. What is possible needs only an order that the log does not
rule out.

An actor holds the seed from a moment on, at two levels:

- `possible_from`: the earliest moment at which the actor may hold it;
- `certain_from`: the earliest moment from which the order of the log settles that the
  actor holds it.

The rules:

1. The actor of a seed event `s` may hold the seed from the start of `s` and certainly
   holds it from the end of `s`. Every file that `s` writes carries the seed, at both
   levels.
2. A write event `w` carries the seed possibly unless it ended before its actor may hold
   the seed: when `possible_from <= w.end`. It carries it from the moment
   `max(w.start, possible_from)`. It carries the seed certainly when its actor certainly
   holds the seed before `w` begins (`certain_from < w.start`).
3. A transfer from `w` to a read event `r` of another actor is possible when `w` carries
   possibly, from a moment that is not after `r` (`moment <= r.end`). The reader then may
   hold the seed from `max(r.start, moment)`. The transfer is certain when `w` carries
   certainly and `w` is the only version that `r` can have seen. The reader then certainly
   holds the seed from the end of `r`.
4. The result is the least solution of the rules. With several seeds it is the result for
   the set of seeds.

A trace can also start from files. A seed file stands for its write events: every write of
the file that the trace follows is a seed event, whoever wrote it. Rule 1 then holds for
each of these events, so the other files that such an event writes carry the seed as well.

A write event is an event with a change that the scan follows: an applied write, of the
chosen origins, to a path that is not a pattern, and not a write that only makes a
directory. An event whose writes only make directories passes nothing on.

"The only version that `r` can have seen" asks more than a transfer that is not
`concurrent`. That flag marks the settled source, the last change that ended before the
read began. The read can still have seen another version: a write of another actor or of
the reader that overlaps the read or the settled source, or no version after a delete that
does. A change that begins at the instant the read ends is in reach of the read. And an
event that reads a file and changes it may have read its own version. In each of these
cases the transfer is possible and not certain.

Limits of the model:

- The order inside one event is not recorded. An event that reads a file and writes
  another (`cp tainted out`) carries the seed possibly and never certainly: its read did
  not end before its write began. `mv tainted out` reads and deletes `tainted` in one
  event. The transfer into that event is not certain either, because the event changes the
  file it reads.
- A trace follows the file transfers of the scan and nothing else. It does not cover
  channels that keep every message, the network, writes to a pattern, or the names in a
  directory.
- A trace does not say that the content was used. It is an upper bound on what the seed
  reached through files, not a finding of influence. `certain` is about the order of the
  events, under the assumption that an actor puts what it holds into all it writes.

Witnesses: for each actor the trace names the first event at which the actor may hold the
seed, and the first event from which it certainly does. Each comes with a seed and the
chain of transfers from the seed to that event, which an assessor can check step by step
against the rules. When several chains give the same moment, the choice is a rule on the
data: the fewest steps at that moment, then the transfer that comes first in the scan
result. `crates/fieldkit-core/src/trace.rs` states the rule in full.

The trace backward:

An incident starts at the other end: an event is bad, and the question is which earlier
events of other actors can have fed it. `trace_backward` answers with the same rules, read
the other way. A write event `S` of another actor is an origin of an event `E`

- possibly, when the trace forward from `S` lets the actor of `E` hold the seed from a
  moment that is not after `E` (`possible_from <= E.end`);
- certainly, when it lets the actor of `E` hold the seed certainly before `E` begins
  (`certain_from < E.start`).

The result does not list the origins. An actor can have many, also write events whose
files nobody read, because the actor wrote something else later. The result gives, for
each actor with an origin, one moment for each level, and the file versions that lie on a
chain of transfers into `E`. They state the same relation:

- a write event of the actor is a possible origin exactly when it began at the moment of
  the possible level, or earlier;
- a write event of the actor is a certain origin exactly when it ended before the moment
  of the certain level, or wrote a version that is marked certain.

A chain into `E` is a chain of transfers that ends at a read of the actor of `E`, and that
the rules let the seed pass when its first write event is the seed. A version lies on a
chain into `E` when a transfer of the chain reads it. Writes of the actor of `E` are no
origins and no versions of the result: what that actor wrote and read again, it held
before.

The witness of an actor at a level is one chain from a write event of the actor into `E`,
chosen by a rule on the data: the chain that leaves the actor last. `SourceActor` states
the rule.

The traces run in the Rust core (`fieldkit._core`, source in `crates/fieldkit-core`). Each
call reads the store once. `tests/reference_trace.py` computes the trace forward in Python
by repeating the rules until nothing changes. `tests/reference_backward.py` computes the
trace backward from its definition, by a trace forward from every write event. The tests
compare each with the core.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from itertools import starmap

from fieldkit import _core
from fieldkit.crossrun.flow import Transfer
from fieldkit.model import Origin
from fieldkit.store import Store


@dataclass(frozen=True)
class Step:
    """One transfer of a witness chain."""

    writer: str
    write_event: str
    resource: str
    reader: str
    read_event: str


@dataclass(frozen=True)
class Reach:
    """The first event at which an actor holds the seed at one level, and the witness.

    `moment` is `possible_from` or `certain_from` of the actor, on the clock of the run.
    `steps` are the transfers from the event `seed` to `event`; a seed event has none.
    """

    moment: float
    event: str
    seq: int
    seed: str
    steps: tuple[Step, ...]


@dataclass(frozen=True)
class ReachedActor:
    """An actor that may hold the seed. `certain` is None when the log does not settle it."""

    actor: str
    possible: Reach
    certain: Reach | None


@dataclass(frozen=True)
class CarryingVersion:
    """A version of a file that carries the seed.

    `certain` says whether the order of the log settles that the writer held the seed.
    """

    resource: str
    write_event: str
    write_seq: int
    writer: str
    certain: bool


@dataclass(frozen=True)
class Trace:
    """What a set of seed events may have reached in one run.

    `timed` says whether the moments are seconds since the epoch; if not, they are sequence
    numbers. `seeds` are the seed events: the ones the call named, then the write events
    of its seed files in the order of the log. The actors are ordered by the moment from
    which they may hold the seed, then by name; the actors of the seeds are among them.
    The versions are ordered by the sequence number of the write, then by file.
    """

    run_id: str
    seeds: tuple[str, ...]
    timed: bool
    actors: tuple[ReachedActor, ...]
    versions: tuple[CarryingVersion, ...]


@dataclass(frozen=True)
class Feed:
    """How an actor can have fed an event at one level, and the witness.

    At the possible level, a write event of the actor that began at `moment` or earlier is
    a possible origin of the event. At the certain level, a write event of the actor that
    ended before `moment` is a certain origin. `steps` are the transfers from a write
    event of the actor to a read of the actor of the event.
    """

    moment: float
    steps: tuple[Step, ...]


@dataclass(frozen=True)
class SourceActor:
    """An actor that an event may have its content from.

    `certain` is None when the order of the log does not settle that the actor fed the
    actor of the event before the event began.

    The witness of a level is the chain that leaves the actor last. At the possible level
    it goes through the transfer that gives the latest moment, then the fewest steps at
    that moment, then the transfer that comes first in the scan result, and so on from the
    reader of that transfer. At the certain level it goes through the transfer whose write
    began last, then the one that comes first in the scan result.
    """

    actor: str
    possible: Feed
    certain: Feed | None


@dataclass(frozen=True)
class BackwardTrace:
    """What may have fed one event of a run.

    `timed` says whether the moments are seconds since the epoch; if not, they are sequence
    numbers. The actors are ordered by the moment of the possible level, the latest first,
    then by name; the actor of the event is not among them. `versions` are the file
    versions that lie on a chain of transfers into the event, ordered by the sequence
    number of the write, then by file. A version is `certain` when it lies on a chain that
    the order of the log settles.

    The result has no list of the origins. The moments and the versions state which write
    events of other actors are origins of the event:

    - a write event of an actor of `actors` is a possible origin exactly when it began at
      the moment of the possible level of its actor, or earlier;
    - it is a certain origin exactly when it ended before the moment of the certain level
      of its actor, or wrote a version that is marked certain;
    - a write event of any other actor is no origin.

    So a write whose file nobody read can be an origin. Say `a` wrote `notes` at second 1
    and `report` from second 4 to second 5, and the actor of the event read `report` at
    second 7, before the event. The moments of `a` are second 5 and second 4: what `a` got
    by the end of the write of `report` may be in it, and what `a` held before that write
    began is in it. The write of `notes` began before second 5 and ended before second 4,
    so it is an origin at both levels: what `a` held when it wrote `notes`, it held when
    it wrote `report`. `versions` lists `report` and not `notes`.
    """

    run_id: str
    event_id: str
    timed: bool
    actors: tuple[SourceActor, ...]
    versions: tuple[CarryingVersion, ...]


@dataclass(frozen=True)
class Source:
    """A transfer into the actor of an event, read before the event or possibly before it.

    `certain` says whether the read ended before the event began. If not, the order of the
    read and the event is not settled; a read of the event itself is of this kind.

    A source that is `certain` can be a possible-only origin in `trace_backward`. `certain`
    here settles when the actor read, and not what it read: a certain origin also needs
    that the write is the only version the read can have seen.
    """

    transfer: Transfer
    certain: bool


def trace_forward(
    store: Store,
    *,
    run_id: str,
    seeds: Sequence[str] = (),
    seed_files: Sequence[str] = (),
    read_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
    write_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
) -> Trace:
    """Follow the seed events of one run forward through the file transfers of the run.

    `seeds` are event ids of the run. `seed_files` are files, each named as the store has
    it in `resource`: `file://shared/a/b` for a shared file, `file://<actor>/a/b` for a
    private file of an actor. Every write of a seed file that the trace follows is a seed
    event, whoever wrote it. `read_origins` and `write_origins` choose which footprints
    count as reads and as writes, as in the flow scan.

    Raises `ValueError` when the store holds no row of the run, when the run has no event
    with the id of a seed, when the trace follows no write of a seed file, or when a table
    does not hold what the record model defines. Raises `OSError` when the store cannot be
    read.
    """
    if isinstance(seeds, str):
        raise TypeError("seeds is a sequence of event ids, not one string")
    if isinstance(seed_files, str):
        raise TypeError("seed_files is a sequence of file names, not one string")
    timed, seed_events, actors, versions = _core.trace_forward(
        store.root,
        run_id,
        list(seeds),
        list(seed_files),
        [origin.value for origin in read_origins],
        [origin.value for origin in write_origins],
    )
    named = set(seeds)
    return Trace(
        run_id=run_id,
        seeds=(*seeds, *(event for event in seed_events if event not in named)),
        timed=timed,
        actors=tuple(
            ReachedActor(actor, _reach(possible), _reach(certain) if certain else None)
            for actor, possible, certain in actors
        ),
        versions=tuple(starmap(CarryingVersion, versions)),
    )


def trace_backward(
    store: Store,
    *,
    run_id: str,
    event_id: str,
    read_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
    write_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
) -> BackwardTrace:
    """Follow the file transfers of one run backward from an event of the run.

    The result names the actors with a write event that is an origin of the event, and the
    file versions on a chain of transfers into it. The module docstring states the
    definition. `read_origins` and `write_origins` choose which footprints count as reads
    and as writes, as in the flow scan.

    Raises the errors of `trace_forward`. For many events, `trace_backward_each` reads the
    store once.
    """
    found = trace_backward_each(
        store,
        events_by_run={run_id: [event_id]},
        read_origins=read_origins,
        write_origins=write_origins,
    )
    return found[run_id][event_id]


def trace_backward_each(
    store: Store,
    *,
    events_by_run: Mapping[str, Sequence[str]],
    read_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
    write_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
) -> dict[str, dict[str, BackwardTrace]]:
    """Return what `trace_backward` gives for each of many events, by run id and event id.

    `events_by_run` gives the event ids to start from for each run. The store is read once
    for all of them. A run with no event ids gets an empty result; it must be in the
    store all the same.

    The versions of one event can be all versions of the run that an actor read. For all
    events of a run, the size grows with the number of events times that number.
    """
    _check_event_ids(events_by_run)
    rows = _core.trace_backward(
        store.root,
        [(run_id, list(event_ids)) for run_id, event_ids in events_by_run.items()],
        [origin.value for origin in read_origins],
        [origin.value for origin in write_origins],
    )
    return {
        run_id: {
            event_id: BackwardTrace(
                run_id=run_id,
                event_id=event_id,
                timed=timed,
                actors=tuple(
                    SourceActor(actor, _feed(possible), _feed(certain) if certain else None)
                    for actor, possible, certain in actors
                ),
                versions=tuple(starmap(CarryingVersion, versions)),
            )
            for event_id, (timed, actors, versions) in zip(event_ids, traces_of_run, strict=True)
        }
        for (run_id, event_ids), traces_of_run in zip(events_by_run.items(), rows, strict=True)
    }


def sources_of(
    store: Store,
    *,
    run_id: str,
    event_id: str,
    read_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
    write_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
) -> tuple[Source, ...]:
    """Return the transfers one step back from an event.

    These are the transfers into the actor of the event that the actor read before the
    event, or may have read before it. A read that ended before the event began is before
    it (`certain`). A transfer may have been read before the event unless its read or its
    write began after the event ended: the reader may hold the content from
    `max(r.start, w.start)`, as rule 3 says. The reads of the event itself are of this
    kind. The transfers come in the order of the scan result.

    These are the transfers that end a chain of `trace_backward` from the event. A source
    that is `certain` is not always a certain origin: that also asks that the write is the
    only version the read can have seen.

    Raises the errors of `trace_forward`. For many events, `sources_of_each` reads the
    store once.
    """
    found = sources_of_each(
        store,
        events_by_run={run_id: [event_id]},
        read_origins=read_origins,
        write_origins=write_origins,
    )
    return found[run_id][event_id]


def sources_of_each(
    store: Store,
    *,
    events_by_run: Mapping[str, Sequence[str]],
    read_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
    write_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
) -> dict[str, dict[str, tuple[Source, ...]]]:
    """Return what `sources_of` gives for each of many events, by run id and event id.

    `events_by_run` gives the event ids to look at for each run. The store is read once
    for all of them. A run with no event ids gets an empty result; it must be in the
    store all the same.

    The result for one event holds every earlier transfer into its actor. For all events
    of an actor that reads often, the size grows with the square of the number of reads.
    """
    _check_event_ids(events_by_run)
    rows = _core.sources_of(
        store.root,
        [(run_id, list(event_ids)) for run_id, event_ids in events_by_run.items()],
        [origin.value for origin in read_origins],
        [origin.value for origin in write_origins],
    )
    return {
        run_id: {
            event_id: tuple(Source(Transfer(*transfer), certain) for transfer, certain in sources)
            for event_id, sources in zip(event_ids, sources_of_run, strict=True)
        }
        for (run_id, event_ids), sources_of_run in zip(events_by_run.items(), rows, strict=True)
    }


def _check_event_ids(events_by_run: Mapping[str, Sequence[str]]) -> None:
    for run_id, event_ids in events_by_run.items():
        if isinstance(event_ids, str):
            raise TypeError(
                f"the events of run '{run_id}' are a sequence of event ids, not one string"
            )


def _reach(row: tuple[float, str, int, str, list[tuple[str, str, str, str, str]]]) -> Reach:
    moment, event, seq, seed, steps = row
    return Reach(moment, event, seq, seed, tuple(starmap(Step, steps)))


def _feed(row: tuple[float, list[tuple[str, str, str, str, str]]]) -> Feed:
    moment, steps = row
    return Feed(moment, tuple(starmap(Step, steps)))
