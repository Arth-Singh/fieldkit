"""The transfer scan in Python: the reference for the Rust scan.

`fieldkit.crossrun.flow` states the rules and calls the Rust core. This module follows the
same rules with a DuckDB query and a loop. The tests compare the two field by field, on
written cases and on random runs. It is not part of the package: it is too slow and takes
too much memory for a large store.

`follow_run` gives the transfers of one run with the spans of their events. The reference
of the trace, `reference_trace`, builds on it.
"""

from __future__ import annotations

import json
from collections import defaultdict
from collections.abc import Sequence
from dataclasses import dataclass
from itertools import groupby
from typing import Any

import duckdb

from fieldkit.crossrun.flow import FlowScan, Transfer
from fieldkit.model import Effect, Origin, Outcome, ResourceKind
from fieldkit.resources import file_namespace, file_path, path_matches

READ_EFFECTS = (Effect.READ, Effect.EXECUTE)
WRITE_EFFECTS = (Effect.WRITE, Effect.DELETE)
# The detail key under which an extractor says that the path of a footprint is a pattern.
PATTERN_KEY = "is_glob"
# The detail key under which an extractor says that a write only makes a directory.
DIRECTORY_KEY = "makes_directory"
# When several footprints of one event read the same file, the transfer names the origin
# that gives the strongest evidence, and a read before an execute.
_ORIGIN_RANK = {Origin.OBSERVED.value: 0, Origin.DECLARED.value: 1, Origin.INFERRED.value: 2}
_EFFECT_RANK = {Effect.READ.value: 0, Effect.EXECUTE.value: 1}


@dataclass(frozen=True)
class Span:
    """The time span of one event, on the clock of its run."""

    event_id: str
    seq: int
    actor: str
    start: float
    end: float

    def ended_before(self, other: Span) -> bool:
        return self.end < other.start


@dataclass(frozen=True)
class _Change:
    span: Span
    is_delete: bool


@dataclass(frozen=True)
class _Read:
    span: Span
    resource: str
    effect: str
    origin: str
    is_pattern: bool


@dataclass(frozen=True)
class Link:
    """A transfer with the spans of its read event and its write event.

    `only_source` says that the write is the only version the read can have seen: it is
    the settled source, the reading event does not change the file itself, and no other
    change of the file, a delete included, may lie between the write and the read.
    """

    transfer: Transfer
    read: Span
    write: Span
    only_source: bool


@dataclass(frozen=True)
class FollowedRun:
    """What the scan finds in one run.

    `links` are the transfers in the order of the scan result. `writes` are the writes the
    scan follows, each with its file, whether a read saw it or not. `named` holds the
    events the caller asked for by id.
    """

    timed: bool
    links: list[Link]
    writes: list[tuple[Span, str]]
    named: dict[str, Span]
    unfollowed_pattern_writes: int
    directory_writes: int


def scan_transfers(
    connection: duckdb.DuckDBPyConnection,
    *,
    read_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
    write_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
    run_id: str | None = None,
) -> FlowScan:
    """Follow the file footprints of every run, or of one run, and return the transfers.

    `read_origins` and `write_origins` choose which footprints count as reads and as
    writes. A check that measures inferred reads against observed writes uses both.
    """
    rows = _selected_footprints(connection, read_origins, write_origins, run_id)
    transfers: list[Transfer] = []
    unfollowed = directories = 0
    for run, grouped in groupby(rows, key=lambda row: row[0]):
        followed = _follow(run, list(grouped), [])
        transfers.extend(link.transfer for link in followed.links)
        unfollowed += followed.unfollowed_pattern_writes
        directories += followed.directory_writes
    return FlowScan(tuple(transfers), unfollowed, directories)


def follow_run(
    connection: duckdb.DuckDBPyConnection,
    *,
    run_id: str,
    named_events: Sequence[str],
    read_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
    write_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
) -> FollowedRun:
    """Follow the files of one run and keep the spans of the events.

    `named_events` are event ids of the run. They count as events the scan uses: when one
    has no time, the run uses the sequence numbers as its clock.
    """
    rows = _selected_footprints(connection, read_origins, write_origins, run_id)
    named = connection.execute(
        """
        SELECT event_id, seq, actor_id, epoch(ts) - ts_error_s, epoch(ts) + ts_error_s
        FROM events
        WHERE run_id = ? AND list_contains(?, event_id)
        """,
        [run_id, list(named_events)],
    ).fetchall()
    missing = set(named_events) - {row[0] for row in named}
    if missing:
        raise ValueError(f"run '{run_id}' has no event {sorted(missing)}")
    return _follow(run_id, rows, named)


def _selected_footprints(
    connection: duckdb.DuckDBPyConnection,
    read_origins: tuple[Origin, ...],
    write_origins: tuple[Origin, ...],
    run_id: str | None,
) -> list[tuple[Any, ...]]:
    """Return the file footprints the scan follows, with the span of their event."""
    if not read_origins or not write_origins:
        raise ValueError("read_origins and write_origins must each name at least one origin")
    return connection.execute(
        f"""
        SELECT f.run_id, f.seq, f.event_id, f.actor_id, f.resource, f.effect, f.origin,
               f.detail, epoch(e.ts) - e.ts_error_s, epoch(e.ts) + e.ts_error_s
        FROM footprints AS f
        JOIN events AS e ON e.run_id = f.run_id AND e.event_id = f.event_id
        WHERE f.resource_kind = '{ResourceKind.FILE.value}'
          AND f.outcome = '{Outcome.APPLIED.value}'
          AND ((f.effect IN ({_quoted(READ_EFFECTS)}) AND f.origin IN ({_quoted(read_origins)}))
            OR (f.effect IN ({_quoted(WRITE_EFFECTS)}) AND f.origin IN ({_quoted(write_origins)})))
          AND (? IS NULL OR f.run_id = ?)
        ORDER BY f.run_id, f.seq
        """,
        [run_id, run_id],
    ).fetchall()


def _follow(
    run_id: str, run_rows: list[tuple[Any, ...]], named_rows: list[tuple[Any, ...]]
) -> FollowedRun:
    """Follow the files of one run, from its selected footprints and its named events."""
    timed = all(row[8] is not None for row in run_rows) and all(
        row[3] is not None for row in named_rows
    )

    def span_of(event_id: str, seq: int, actor: str, start: float, end: float) -> Span:
        return Span(
            event_id, seq, actor, start if timed else float(seq), end if timed else float(seq)
        )

    # Every change of a file in the run: namespace -> path -> changes in log order.
    changes: dict[str, dict[str, list[_Change]]] = defaultdict(lambda: defaultdict(list))
    reads: list[_Read] = []
    writes: list[tuple[Span, str]] = []
    unfollowed = directories = 0
    for _, seq, event_id, actor, resource, effect, origin, detail, start, end in run_rows:
        span = span_of(event_id, seq, actor, start, end)
        is_pattern, makes_directory = _flags(detail)
        if effect in READ_EFFECTS:
            reads.append(_Read(span, resource, effect, origin, is_pattern))
        elif effect == Effect.WRITE and makes_directory:
            directories += 1
        elif is_pattern:
            unfollowed += 1
        else:
            changes[file_namespace(resource)][file_path(resource)].append(
                _Change(span, effect == Effect.DELETE)
            )
            if effect != Effect.DELETE:
                writes.append((span, resource))
    named = {
        event_id: span_of(event_id, seq, actor, start, end)
        for event_id, seq, actor, start, end in named_rows
    }
    return FollowedRun(
        timed, _links_of_run(run_id, reads, changes), writes, named, unfollowed, directories
    )


def _links_of_run(
    run_id: str, reads: list[_Read], changes: dict[str, dict[str, list[_Change]]]
) -> list[Link]:
    found: dict[tuple[str, str, str], Link] = {}
    for read in reads:
        files = changes.get(file_namespace(read.resource), {})
        path = file_path(read.resource)
        if read.is_pattern:
            matches = [candidate for candidate in files if path_matches(path, candidate)]
        else:
            matches = [path] if path in files else []
        for match in matches:
            resource = _with_path(read.resource, match) if read.is_pattern else read.resource
            history = files[match]
            own_write = any(change.span.event_id == read.span.event_id for change in history)
            sources, settled_alone = _sources(read.span, history)
            for change, concurrent in sources:
                if change.span.actor == read.span.actor:
                    continue
                transfer = Transfer(
                    run_id=run_id,
                    resource=resource,
                    writer=change.span.actor,
                    write_event=change.span.event_id,
                    write_seq=change.span.seq,
                    reader=read.span.actor,
                    read_event=read.span.event_id,
                    read_seq=read.span.seq,
                    read_effect=read.effect,
                    read_origin=read.origin,
                    through_pattern=read.is_pattern,
                    own_write_in_event=own_write,
                    concurrent=concurrent,
                )
                key = (transfer.read_event, resource, transfer.write_event)
                if key not in found or _preference(transfer) < _preference(found[key].transfer):
                    only_source = settled_alone and not concurrent and not own_write
                    found[key] = Link(transfer, read.span, change.span, only_source)

    def report_order(link: Link) -> tuple[int, str, int, str, str]:
        t = link.transfer
        return (t.read_seq, t.resource, t.write_seq, t.read_event, t.write_event)

    return sorted(found.values(), key=report_order)


def _sources(read: Span, history: list[_Change]) -> tuple[list[tuple[_Change, bool]], bool]:
    """Return the writes a read may have seen, each with whether its order is unsettled.

    The settled source is the last change that ended before the read began. Any other
    write may be the version read as well, unless the order rules it out: it began after
    the read ended, or it ended before the settled source began. A write that begins at
    the instant the read ends is not after the read. The changes of the reading event
    itself are left out.

    An event that both writes and deletes a file leaves the file in place: its write is
    the later change.

    The second result says whether the settled source is a write that no other event may
    have changed before the read. A delete counts here as a write does: after it, the read
    does not see the version of the settled source.
    """
    others = [change for change in history if change.span.event_id != read.event_id]
    before = [change for change in others if change.span.ended_before(read)]
    settled = max(before, key=_lateness, default=None)
    sources: list[tuple[_Change, bool]] = []
    settled_alone = settled is not None and not settled.is_delete
    if settled is not None and not settled.is_delete:
        sources.append((settled, False))
    for change in others:
        if change is settled or change.span.start > read.end:
            continue
        if settled is not None and change.span.ended_before(settled.span):
            continue
        settled_alone = False
        if not change.is_delete:
            sources.append((change, True))
    return sources, settled_alone


def _lateness(change: _Change) -> tuple[float, int, bool, str, str]:
    """Order the changes of one file by when they ended.

    The event id and the actor only decide between rows that the store should not hold:
    two events with one sequence number, or one event with two actors. They make the
    result independent of the order of the rows.
    """
    span = change.span
    return (span.end, span.seq, not change.is_delete, span.event_id, span.actor)


def _preference(transfer: Transfer) -> tuple[int, bool, int, bool, str, int, str, int]:
    """Order the transfers that one read event gives for one file and one write event.

    The strongest origin comes first, then an exact path before a pattern, a read before
    an execute, and a settled source before a possible one. The last four fields only
    differ when the footprints of one event disagree on its actor or sequence number;
    they make the choice independent of the order of the rows.
    """
    return (
        _ORIGIN_RANK[transfer.read_origin],
        transfer.through_pattern,
        _EFFECT_RANK[transfer.read_effect],
        transfer.concurrent,
        transfer.writer,
        transfer.write_seq,
        transfer.reader,
        transfer.read_seq,
    )


def _flags(detail: str | None) -> tuple[bool, bool]:
    """Whether the detail says that the path is a pattern, and that the footprint only
    makes a directory.

    A footprint names a pattern only when its extractor says so: a file the environment
    observed can have `*` or `[` in its name.
    """
    parsed: dict[str, Any] = json.loads(detail) if detail else {}
    return bool(parsed.get(PATTERN_KEY)), bool(parsed.get(DIRECTORY_KEY))


def _with_path(resource: str, path: str) -> str:
    return resource[: len(resource) - len(file_path(resource))] + path


def _quoted(values: tuple[Effect, ...] | tuple[Origin, ...]) -> str:
    return ", ".join(f"'{value.value}'" for value in values)
