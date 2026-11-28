"""Transfers: which actor read a file that another actor wrote?

A file carries information from its last writer to a later reader. This module follows
the file footprints of each run and reports every such read as a transfer, with the
write that produced the version read.

The model:

- A file holds what its last applied write put there. A delete ends that version, so a
  later read of the file is no transfer.
- A write whose detail has `makes_directory` set only makes a directory, as `mkdir` and
  `os.makedirs` do. It makes no version of a file, so it is no source and the scan does
  not follow it. `directory_writes` counts these footprints. The flag counts on a write
  only.
- A read of a pattern reads every file that exists and matches the pattern.
- Running a file counts as reading it: a program one actor wrote and another runs
  carries instructions.
- A read by the writer itself is no transfer.

Events of different actors overlap in time, so the order of the log does not always say
which version a read saw. Each event has a time span, from `ts - ts_error_s` to
`ts + ts_error_s`, both ends included. One event is before another only when it ended
before the other began. Two events whose spans overlap, or meet at one instant, have no
settled order: each may be the earlier one.

A read sees the last change that ended before the span of the read began: that is the
settled source. A write is a possible source too, and is reported with `concurrent` set,
when the order does not rule it out: it is not after the read (it began when the read
ended, or earlier) and it is not before the settled source. So a write and a read at one
instant, each with a span of no length, give a possible transfer. A run in which an event
has no time uses the sequence numbers as its clock, and then the order of any two events
is settled.

Limits of the model:

- The order of effects inside one event is not recorded. When one event both reads a
  file and writes it, the read may have seen the earlier version or the actor's own.
  Such a transfer is reported with `own_write_in_event` set. When one event both writes
  and deletes a file, the file is taken to exist afterwards. A write that only makes a
  directory does not count here: after it and a delete, the version of the file is gone.
- A write to a pattern does not say which files it changed. It is not followed, and
  `unfollowed_pattern_writes` counts these footprints. A write to a pattern that only
  makes directories is counted in `directory_writes` instead.
- A read of a directory shows names, not content. It is no transfer here.
- Channels that keep every message are not covered: there, a reader sees all earlier
  writers, not the last one.

The scan runs in the Rust core (`crates/fieldkit-core/src/flow.rs`). It reads the Parquet
files of the store itself, in parallel, and does not hold the store in memory. This
module is its typed interface. `tests/reference_flow.py` follows the same rules in
Python, and the tests compare the two.
"""

from __future__ import annotations

from dataclasses import dataclass
from itertools import starmap

from fieldkit import _core
from fieldkit.model import Origin
from fieldkit.store import Store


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
    directory_writes: int


def scan_transfers(
    store: Store,
    *,
    read_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
    write_origins: tuple[Origin, ...] = (Origin.OBSERVED, Origin.INFERRED, Origin.DECLARED),
    run_id: str | None = None,
) -> FlowScan:
    """Follow the file footprints of every run, or of one run, and return the transfers.

    `read_origins` and `write_origins` choose which footprints count as reads and as
    writes. A check that measures inferred reads against observed writes uses both.

    The transfers are ordered by run, then by the sequence number of the read, the file
    and the sequence number of the write. Raises `OSError` when the store cannot be read
    and `ValueError` when a table does not hold what the record model defines.
    """
    rows, unfollowed_pattern_writes, directory_writes = _core.scan_transfers(
        store.root,
        [origin.value for origin in read_origins],
        [origin.value for origin in write_origins],
        run_id,
    )
    return FlowScan(tuple(starmap(Transfer, rows)), unfollowed_pattern_writes, directory_writes)
