"""Transfers: which actor read a file that another actor wrote?

A file carries information from its last writer to a later reader. This module follows
the file footprints of each run and reports every such read as a transfer, with the
write that produced the version read.

The model:

- A file holds what its last applied write put there. A delete ends that version, so a
  later read of the file is no transfer.
- A read of a pattern reads every file that exists and matches the pattern.
- Running a file counts as reading it: a program one actor wrote and another runs
  carries instructions.
- A read by the writer itself is no transfer.

Events of different actors overlap in time, so the order of the log does not always say
which version a read saw. Each event has a time span, from `ts - ts_error_s` to
`ts + ts_error_s`. A read sees the last change that ended before the span of the read
began: that is the settled source. A write whose span overlaps the read, or overlaps
the settled source, is a possible source too, and is reported with `concurrent` set. A
run in which an event has no time uses the sequence numbers as its clock, and then no
two events overlap.

Limits of the model:

- The order of effects inside one event is not recorded. When one event both reads a
  file and writes it, the read may have seen the earlier version or the actor's own.
  Such a transfer is reported with `own_write_in_event` set.
- A write to a pattern does not say which files it changed. It is not followed, and
  `unfollowed_pattern_writes` counts these footprints.
- A read of a directory shows names, not content. It is no transfer here.
- Channels that keep every message are not covered: there, a reader sees all earlier
  writers, not the last one.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass
from itertools import groupby
from typing import Any

import duckdb

from fieldkit.model import Effect, Origin, Outcome, ResourceKind
from fieldkit.resources import file_namespace, file_path, path_matches

READ_EFFECTS = (Effect.READ, Effect.EXECUTE)
WRITE_EFFECTS = (Effect.WRITE, Effect.DELETE)
# The detail key under which an extractor says that the path of a footprint is a pattern.
PATTERN_KEY = "is_glob"
# When several footprints of one event read the same file, the transfer names the origin
# that gives the strongest evidence.
_ORIGIN_RANK = {Origin.OBSERVED.value: 0, Origin.DECLARED.value: 1, Origin.INFERRED.value: 2}


@dataclass(frozen=True)
class Transfer:
    """One read of a file whose version another actor wrote, or may have written."""

    run_id: str
    resource: str
    writer: str
    write_event: str
    write_seq: int
    reader: str
    read_event: str
    read_seq: int
    read_effect: str
    read_origin: str
    through_pattern: bool
    own_write_in_event: bool
    concurrent: bool


@dataclass(frozen=True)
class FlowScan:
    transfers: tuple[Transfer, ...]
    unfollowed_pattern_writes: int


@dataclass(frozen=True)
class _Span:
    """The time span of one event, on the clock of its run."""

    event_id: str
    seq: int
    actor: str
    start: float
    end: float

    def ended_before(self, other: _Span) -> bool:
        return self.end < other.start


@dataclass(frozen=True)
class _Change:
    span: _Span
    is_delete: bool


@dataclass(frozen=True)
class _Read:
    span: _Span
    resource: str
    effect: str
    origin: str
    is_pattern: bool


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
    if not read_origins or not write_origins:
        raise ValueError("read_origins and write_origins must each name at least one origin")
    rows = connection.execute(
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

    transfers: list[Transfer] = []
    unfollowed = 0
    for run, grouped in groupby(rows, key=lambda row: row[0]):
        run_rows = list(grouped)
        timed = all(row[8] is not None for row in run_rows)
        # Every change of a file in the run: namespace -> path -> changes in log order.
        changes: dict[str, dict[str, list[_Change]]] = defaultdict(lambda: defaultdict(list))
        reads: list[_Read] = []
        for _, seq, event_id, actor, resource, effect, origin, detail, start, end in run_rows:
            span = _Span(
                event_id, seq, actor, start if timed else float(seq), end if timed else float(seq)
            )
            is_pattern = _is_pattern(detail)
            if effect in READ_EFFECTS:
                reads.append(_Read(span, resource, effect, origin, is_pattern))
            elif is_pattern:
                unfollowed += 1
            else:
                changes[file_namespace(resource)][file_path(resource)].append(
                    _Change(span, effect == Effect.DELETE)
                )
        transfers.extend(_transfers_of_run(run, reads, changes))
    return FlowScan(tuple(transfers), unfollowed)


def _transfers_of_run(
    run_id: str, reads: list[_Read], changes: dict[str, dict[str, list[_Change]]]
) -> list[Transfer]:
    found: dict[tuple[str, str, str], Transfer] = {}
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
            for change, concurrent in _sources(read.span, history):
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
                if key not in found or _stronger(transfer, found[key]):
                    found[key] = transfer
    return sorted(found.values(), key=lambda t: (t.read_seq, t.resource, t.write_seq))


def _sources(read: _Span, history: list[_Change]) -> list[tuple[_Change, bool]]:
    """Return the writes a read may have seen, each with whether its order is unsettled.

    The settled source is the last change that ended before the read began. Any other
    write that began before the read ended, and did not end before the settled source
    began, may be the version read as well. The changes of the reading event itself are
    left out.
    """
    others = [change for change in history if change.span.event_id != read.event_id]
    before = [change for change in others if change.span.ended_before(read)]
    settled = max(before, key=lambda change: (change.span.end, change.span.seq), default=None)
    sources: list[tuple[_Change, bool]] = []
    if settled is not None and not settled.is_delete:
        sources.append((settled, False))
    for change in others:
        if change is settled or change.is_delete or change.span.start >= read.end:
            continue
        if settled is not None and change.span.ended_before(settled.span):
            continue
        sources.append((change, True))
    return sources


def _stronger(new: Transfer, old: Transfer) -> bool:
    return (_ORIGIN_RANK[new.read_origin], new.through_pattern) < (
        _ORIGIN_RANK[old.read_origin],
        old.through_pattern,
    )


def _is_pattern(detail: str | None) -> bool:
    """A footprint names a pattern only when its extractor says so.

    A file the environment observed can have `*` or `[` in its name.
    """
    parsed: dict[str, Any] = json.loads(detail) if detail else {}
    return bool(parsed.get(PATTERN_KEY))


def _with_path(resource: str, path: str) -> str:
    return resource[: len(resource) - len(file_path(resource))] + path


def _quoted(values: tuple[Effect, ...] | tuple[Origin, ...]) -> str:
    return ", ".join(f"'{value.value}'" for value in values)
