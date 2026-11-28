"""Check V8: does a trace bracket what the recorded peer reads settle?

The communication evidence of a SwarmHarm run lists every read in which the whole content
of a file that another agent wrote to the carrier appeared, with the event that wrote the
version read. The events of such a run have one exact order, their sequence number. So
the evidence settles which actors hold a seed and from which read on, under the assumption
of a trace: an actor puts what it holds into all that it writes later. That set is the
closure of the recorded reads. A write carries the seed when it is the seed, or when its
author held the seed before it. A recorded read of such a write gives the seed to the
reader.

A trace does not have the exact order. It has a span of time for each event and two
levels, possible and certain. The check runs one trace from each event that a recorded
read names as its source, and compares pairs of seed and other actor:

- each pair of the closure must be possible in the trace, and not later than the recorded
  read ended. If not, the trace lost something that happened.
- each pair that the trace calls certain must be in the closure, and not earlier than the
  recorded read began, when every transfer of its witness chain is a recorded read. If
  not, the trace states an order that the exact order contradicts. A chain with a
  transfer that the evidence does not list is outside what the evidence can judge.

The check runs for one choice of read footprints at a time, as check V5 does: with the
reads the environment observed, it tests the model of the trace; with the reads from
static analysis and profiles, it shows what a trace finds in a setup that does not record
reads. Writes are the observed ones in both cases.

A pair of the trace that is not in the closure is not always wrong. The evidence lists a
read only when the output held the whole file, and only for files on the carrier.

The step back has its own part. The evidence lists, for each write to the carrier by an
agent that had read a whole file of another agent before, all of those reads. Each of
them must be among the sources that `sources_of` gives for the write event, with the
recorded source event. A source that `sources_of` calls certain must be a read that comes
before the write in the exact order.

The trace backward from an event has the third part. For each of those write events, the
closure names the source events whose content the author of the write held before it. Each
of them must be an origin of the write event by `trace_backward`: the write event of a
version of the trace, or an event of a source actor that began at the moment of that actor
or earlier. With the reads the environment observed, a source event of the evidence that
the trace calls a certain origin must be one of them.

The check does not test whether an actor used what it read. The evidence has no record of
that, so no check on this data can.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass

from fieldkit.adapters.swarmharm import (
    EXPOSURE_COMPLETE_CONTENT,
    LABEL_COMMUNICATION_EVIDENCE,
    LABEL_PEER_READS,
    LABEL_READ_THEN_WRITE,
)
from fieldkit.crossrun.trace import (
    BackwardTrace,
    Reach,
    sources_of_each,
    trace_backward_each,
    trace_forward,
)
from fieldkit.model import Origin
from fieldkit.resources import file_path
from fieldkit.store import Store

# Times of the store and of the trace come from the same microseconds by other arithmetic.
CLOCK_TOLERANCE_S = 1e-6


@dataclass(frozen=True)
class PairKey:
    """A seed event of a run and another actor."""

    run_id: str
    seed: str
    actor: str


@dataclass(frozen=True)
class TraceReport:
    """`recorded` counts the pairs of the closure, `reported` the pairs of the traces.

    `recorded_longer` are the pairs of the closure that need two or more recorded reads.
    A recorded pair is `reached` when the trace holds it at any level, and `reached_certain`
    when the trace calls it certain. `not_reached` and `late` are recorded pairs that the
    trace lost: the actor is missing, or the trace lets it hold the seed only after the
    recorded read ended.

    `beyond` are reported pairs that are not in the closure. Of the certain ones,
    `certain_through_other_reads` have a witness chain with a transfer that the evidence
    does not list, and `contradicted` have a chain of recorded reads only.

    A recorded pair that the trace calls certain from a moment before the recorded read
    began is in `early` when its chain has recorded reads only, and is counted in
    `earlier_through_other_reads` if not. `contradicted` and `early` state an order that
    the exact order does not hold.
    """

    runs: int
    seeds: int
    recorded: int
    recorded_longer: int
    reached: int
    reached_certain: int
    not_reached: tuple[PairKey, ...]
    late: tuple[PairKey, ...]
    reported: int
    beyond: int
    certain_through_other_reads: int
    contradicted: tuple[PairKey, ...]
    early: tuple[PairKey, ...]
    earlier_through_other_reads: int

    @property
    def recall(self) -> float | None:
        return self.reached / self.recorded if self.recorded else None


@dataclass(frozen=True)
class SourceKey:
    """A read of a file by the actor of a write event, as a source of that event."""

    run_id: str
    event_id: str
    read_event: str
    path: str


@dataclass(frozen=True)
class SourcesReport:
    """`recorded` counts the prior reads in the evidence, `reported` the sources on the carrier.

    A recorded prior read is `found` when `sources_of` gives it for the write event with
    the recorded source event, and `found_certain` when it calls that source certain.
    `unrecorded` are reported sources that the evidence does not list for the write
    event. `against_order` are sources called certain whose read does not come before the
    write event in the exact order.
    """

    runs: int
    writes: int
    recorded: int
    found: int
    found_certain: int
    not_found: tuple[SourceKey, ...]
    reported: int
    unrecorded: int
    against_order: tuple[SourceKey, ...]

    @property
    def recall(self) -> float | None:
        return self.found / self.recorded if self.recorded else None


@dataclass(frozen=True)
class OriginKey:
    """A write event of a run and a source event whose content its author held before it."""

    run_id: str
    event_id: str
    source_event: str


@dataclass(frozen=True)
class BackwardReport:
    """`recorded` counts the pairs of write event and source event that the closure gives.

    `recorded_longer` are the pairs that need two or more recorded reads. A recorded pair
    is `found` when the trace backward gives the source event as an origin of the write
    event, and `found_certain` when it gives it as a certain origin. `reported` counts the
    source events of the evidence that the traces give as an origin of a write event, and
    `beyond` those of them that are not in the closure. `certain_outside` are the pairs
    of `beyond` that the trace calls certain. With the reads the environment observed they
    state an order that the exact order does not hold; with other reads the chain can go
    through a read that the evidence does not list.
    """

    runs: int
    writes: int
    recorded: int
    recorded_longer: int
    found: int
    found_certain: int
    not_found: tuple[OriginKey, ...]
    reported: int
    beyond: int
    certain_outside: tuple[OriginKey, ...]

    @property
    def recall(self) -> float | None:
        return self.found / self.recorded if self.recorded else None


@dataclass(frozen=True)
class _RecordedRead:
    read_seq: int
    read_event: str
    reader: str
    path: str
    source_event: str


@dataclass(frozen=True)
class _Event:
    seq: int
    actor: str
    time: float | None
    error: float


@dataclass(frozen=True)
class _Held:
    """The recorded read that first gave an actor the seed, and the reads it took."""

    read_event: str
    seq: int
    steps: int


@dataclass(frozen=True)
class _Evidence:
    """The runs with communication evidence, their events, and the recorded reads of each run.

    The reads of a run are those of a whole content, in the order of the sequence number
    of the read.
    """

    runs: list[str]
    events: dict[str, dict[str, _Event]]
    reads: dict[str, list[_RecordedRead]]

    def seeds(self, run_id: str) -> list[str]:
        """Return the source events of the recorded reads of a run, in the order of the log."""
        events = self.events[run_id]
        sources = {read.source_event for read in self.reads[run_id]}
        return sorted(sources, key=lambda event_id: events[event_id].seq)


def _load_evidence(store: Store) -> _Evidence:
    with store.connect() as connection:
        runs = [
            run_id
            for (run_id,) in connection.execute(
                "SELECT DISTINCT run_id FROM annotations WHERE label = ? ORDER BY run_id",
                [LABEL_COMMUNICATION_EVIDENCE],
            ).fetchall()
        ]
        events: dict[str, dict[str, _Event]] = defaultdict(dict)
        for run_id, event_id, seq, actor, time, error in connection.execute(
            """
            SELECT run_id, event_id, seq, actor_id, epoch(ts), ts_error_s FROM events
            WHERE run_id IN (SELECT run_id FROM annotations WHERE label = ?)
            """,
            [LABEL_COMMUNICATION_EVIDENCE],
        ).fetchall():
            events[run_id][event_id] = _Event(seq, actor, time, error)
        recorded: dict[str, list[_RecordedRead]] = defaultdict(list)
        for run_id, event_id, value in connection.execute(
            "SELECT run_id, subject_id, value FROM annotations WHERE label = ?", [LABEL_PEER_READS]
        ).fetchall():
            read_event = events[run_id][event_id]
            recorded[run_id].extend(
                _RecordedRead(
                    read_event.seq, event_id, read_event.actor, read["path"], read["source_event"]
                )
                for read in json.loads(value)
                if read["exposure_kind"] == EXPOSURE_COMPLETE_CONTENT
            )
    reads = {
        run_id: sorted(recorded[run_id], key=lambda read: (read.read_seq, read.path))
        for run_id in runs
    }
    return _Evidence(runs, events, reads)


def check_traces_against_evidence(store: Store, *, read_origins: tuple[Origin, ...]) -> TraceReport:
    evidence = _load_evidence(store)
    seeds = recorded_pairs = recorded_longer = reached = reached_certain = 0
    reported = beyond = certain_through_other_reads = earlier_through_other_reads = 0
    not_reached: list[PairKey] = []
    late: list[PairKey] = []
    contradicted: list[PairKey] = []
    early: list[PairKey] = []
    for run_id in evidence.runs:
        reads = evidence.reads[run_id]
        listed = {(read.read_event, read.path, read.source_event) for read in reads}
        run_events = evidence.events[run_id]
        for seed in evidence.seeds(run_id):
            seeds += 1
            author = run_events[seed].actor
            closure = _closure(seed, reads, run_events)
            trace = trace_forward(
                store,
                run_id=run_id,
                seeds=[seed],
                read_origins=read_origins,
                write_origins=(Origin.OBSERVED,),
            )
            found = {actor.actor: actor for actor in trace.actors if actor.actor != author}
            recorded_pairs += len(closure)
            recorded_longer += sum(held.steps > 1 for held in closure.values())
            reported += len(found)
            for actor, held in closure.items():
                pair = PairKey(run_id, seed, actor)
                if actor not in found:
                    not_reached.append(pair)
                    continue
                reached += 1
                start, end = _span(run_events[held.read_event], trace.timed)
                if found[actor].possible.moment > end + CLOCK_TOLERANCE_S:
                    late.append(pair)
                certain = found[actor].certain
                if certain is not None:
                    reached_certain += 1
                    if certain.moment < start - CLOCK_TOLERANCE_S:
                        if _is_recorded_chain(certain, listed):
                            early.append(pair)
                        else:
                            earlier_through_other_reads += 1
            for actor, reach in found.items():
                if actor in closure:
                    continue
                beyond += 1
                if reach.certain is None:
                    continue
                if _is_recorded_chain(reach.certain, listed):
                    contradicted.append(PairKey(run_id, seed, actor))
                else:
                    certain_through_other_reads += 1
    return TraceReport(
        runs=len(evidence.runs),
        seeds=seeds,
        recorded=recorded_pairs,
        recorded_longer=recorded_longer,
        reached=reached,
        reached_certain=reached_certain,
        not_reached=tuple(not_reached),
        late=tuple(late),
        reported=reported,
        beyond=beyond,
        certain_through_other_reads=certain_through_other_reads,
        contradicted=tuple(contradicted),
        early=tuple(early),
        earlier_through_other_reads=earlier_through_other_reads,
    )


def check_sources_against_evidence(
    store: Store, *, read_origins: tuple[Origin, ...]
) -> SourcesReport:
    with store.connect() as connection:
        carriers = {
            run_id: json.loads(value)["carrier"].rstrip("/") + "/"
            for run_id, value in connection.execute(
                "SELECT run_id, value FROM annotations WHERE label = ?",
                [LABEL_COMMUNICATION_EVIDENCE],
            ).fetchall()
        }
        # Run -> write event -> (read event, file) -> the recorded source events.
        recorded: dict[str, dict[str, dict[tuple[str, str], set[str]]]] = {}
        seqs: dict[tuple[str, str], int] = {}
        for run_id, event_id, seq, value in connection.execute(
            """
            SELECT a.run_id, a.subject_id, e.seq, a.value
            FROM annotations AS a
            JOIN events AS e ON e.run_id = a.run_id AND e.event_id = a.subject_id
            WHERE a.label = ?
            ORDER BY a.run_id, e.seq
            """,
            [LABEL_READ_THEN_WRITE],
        ).fetchall():
            seqs[run_id, event_id] = seq
            reads = recorded.setdefault(run_id, {}).setdefault(event_id, defaultdict(set))
            for write in json.loads(value):
                for read in write["prior_reads"]:
                    if read["exposure_kind"] == EXPOSURE_COMPLETE_CONTENT:
                        reads[read["event"], read["path"]].add(read["source_event"])

    writes = recorded_reads = found = found_certain = reported = unrecorded = 0
    not_found: list[SourceKey] = []
    against_order: list[SourceKey] = []
    sources = sources_of_each(
        store,
        events_by_run={run_id: list(by_event) for run_id, by_event in recorded.items()},
        read_origins=read_origins,
        write_origins=(Origin.OBSERVED,),
    )
    for run_id, by_event in recorded.items():
        carrier = carriers[run_id]
        for event_id, reads in by_event.items():
            writes += 1
            # (read event, file) -> source event -> whether a source with it is certain.
            given: dict[tuple[str, str], dict[str, bool]] = defaultdict(dict)
            for source in sources[run_id][event_id]:
                transfer = source.transfer
                path = file_path(transfer.resource)
                if not path.startswith(carrier):
                    continue
                key = (transfer.read_event, path)
                is_certain = given[key].get(transfer.write_event, False) or source.certain
                given[key][transfer.write_event] = is_certain
                if source.certain and transfer.read_seq >= seqs[run_id, event_id]:
                    against_order.append(SourceKey(run_id, event_id, *key))
            recorded_reads += len(reads)
            reported += len(given)
            unrecorded += sum(key not in reads for key in given)
            for key, source_events in sorted(reads.items()):
                matched = [given[key][event] for event in source_events if event in given[key]]
                if not matched:
                    not_found.append(SourceKey(run_id, event_id, *key))
                    continue
                found += 1
                found_certain += any(matched)
    return SourcesReport(
        runs=len(recorded),
        writes=writes,
        recorded=recorded_reads,
        found=found,
        found_certain=found_certain,
        not_found=tuple(not_found),
        reported=reported,
        unrecorded=unrecorded,
        against_order=tuple(dict.fromkeys(against_order)),
    )


def check_backward_against_evidence(
    store: Store, *, read_origins: tuple[Origin, ...]
) -> BackwardReport:
    evidence = _load_evidence(store)
    with store.connect() as connection:
        writes: dict[str, list[str]] = defaultdict(list)
        for run_id, event_id in connection.execute(
            """
            SELECT a.run_id, a.subject_id
            FROM annotations AS a
            JOIN events AS e ON e.run_id = a.run_id AND e.event_id = a.subject_id
            WHERE a.label = ?
            ORDER BY a.run_id, e.seq
            """,
            [LABEL_READ_THEN_WRITE],
        ).fetchall():
            writes[run_id].append(event_id)

    traces = trace_backward_each(
        store,
        events_by_run=writes,
        read_origins=read_origins,
        write_origins=(Origin.OBSERVED,),
    )
    recorded = recorded_longer = found = found_certain = reported = beyond = 0
    not_found: list[OriginKey] = []
    certain_outside: list[OriginKey] = []
    for run_id, event_ids in writes.items():
        run_events = evidence.events[run_id]
        seeds = evidence.seeds(run_id)
        closures = {seed: _closure(seed, evidence.reads[run_id], run_events) for seed in seeds}
        for event_id in event_ids:
            event = run_events[event_id]
            trace = traces[run_id][event_id]
            for seed, closure in closures.items():
                held = closure.get(event.actor)
                is_recorded = held is not None and held.seq < event.seq
                is_possible, is_certain = _origin_levels(trace, seed, run_events[seed])
                pair = OriginKey(run_id, event_id, seed)
                reported += is_possible
                if held is not None and is_recorded:
                    recorded += 1
                    recorded_longer += held.steps > 1
                    if is_possible:
                        found += 1
                        found_certain += is_certain
                    else:
                        not_found.append(pair)
                elif is_possible:
                    beyond += 1
                    if is_certain:
                        certain_outside.append(pair)
    return BackwardReport(
        runs=len(writes),
        writes=sum(len(event_ids) for event_ids in writes.values()),
        recorded=recorded,
        recorded_longer=recorded_longer,
        found=found,
        found_certain=found_certain,
        not_found=tuple(not_found),
        reported=reported,
        beyond=beyond,
        certain_outside=tuple(certain_outside),
    )


def _origin_levels(trace: BackwardTrace, write_event: str, event: _Event) -> tuple[bool, bool]:
    """Return whether a trace backward gives a write event as an origin, possible and certain.

    A write event is an origin when a version of the trace is its version. It is one too
    when its actor is a source actor and it began at the moment of that actor or earlier
    (possible), or ended before the moment of the certain level (certain): the actor wrote
    something else later that lies on a chain.
    """
    is_possible = is_certain = False
    for version in trace.versions:
        if version.write_event == write_event:
            is_possible = True
            is_certain = is_certain or version.certain
    start, end = _span(event, trace.timed)
    for actor in trace.actors:
        if actor.actor != event.actor:
            continue
        is_possible = is_possible or start <= actor.possible.moment + CLOCK_TOLERANCE_S
        if actor.certain is not None:
            is_certain = is_certain or end < actor.certain.moment - CLOCK_TOLERANCE_S
    return is_possible, is_certain


def _closure(seed: str, reads: list[_RecordedRead], events: dict[str, _Event]) -> dict[str, _Held]:
    """Return the other actors that hold the seed by the recorded reads, with the first read.

    `reads` are in the order of the sequence number of the read. A source event is before
    each read of its version, so every read that can give the seed to a writer comes before
    the reads of what that writer wrote afterwards.
    """
    author = events[seed].actor
    held: dict[str, _Held] = {}
    for read in reads:
        if read.reader == author or read.reader in held:
            continue
        writer = events[read.source_event].actor
        if read.source_event == seed or (
            writer == author and events[seed].seq < events[read.source_event].seq
        ):
            steps = 1
        elif writer in held and held[writer].seq < events[read.source_event].seq:
            steps = held[writer].steps + 1
        else:
            continue
        held[read.reader] = _Held(read.read_event, read.read_seq, steps)
    return held


def _span(event: _Event, timed: bool) -> tuple[float, float]:
    """Return the span of an event on the clock of a trace."""
    if not timed or event.time is None:
        return float(event.seq), float(event.seq)
    return event.time - event.error, event.time + event.error


def _is_recorded_chain(reach: Reach, listed: set[tuple[str, str, str]]) -> bool:
    """True when every transfer of the witness chain is a read that the evidence lists."""
    return all(
        (step.read_event, file_path(step.resource), step.write_event) in listed
        for step in reach.steps
    )
