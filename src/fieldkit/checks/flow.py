"""Check V5: does the transfer scan find the peer reads the environment recorded?

SwarmHarm agents share one directory, the carrier. The communication evidence of a run
lists every read in which the whole content of a file that another agent wrote to the
carrier appeared in a command's output, with the event that wrote the version read.

The check compares those records with the transfers of the scan, by read event, file
and source event. It runs for one choice of read footprints at a time:

- with the reads the environment observed, it tests the model of the scan: versions,
  deletes, events that overlap in time, and the choice of the source event;
- with the reads that static analysis inferred, it tests what the tool finds in a setup
  that does not record reads.

Writes are the observed ones in both cases.

A transfer that the evidence does not list is not always wrong. The evidence lists a
read only when the output held the whole file, and a command such as `head` or `grep`
reads a file without that.
"""

from __future__ import annotations

import json
from collections import defaultdict
from dataclasses import dataclass

from fieldkit.adapters.swarmharm import (
    EXPOSURE_COMPLETE_CONTENT,
    LABEL_COMMUNICATION_EVIDENCE,
    LABEL_PEER_READS,
)
from fieldkit.crossrun.flow import scan_transfers
from fieldkit.model import Origin
from fieldkit.resources import file_path
from fieldkit.store import Store


@dataclass(frozen=True)
class ReadKey:
    run_id: str
    event_id: str
    path: str


@dataclass(frozen=True)
class TransferReport:
    """`recorded` counts the reads in the evidence, `reported` the transfers of the scan.

    A recorded read is `matched` when the settled source of the scan is the recorded
    source event. It is `matched_as_possible` when the recorded source is only among the
    writes whose order the log does not settle, and `other_source` when the scan names
    other writes. A recorded read that the scan does not report is `in_opaque_event`
    when the analysis could not read the event: it has an opaque reason, also one that
    stands only for reads, since the reads of such an event are not known in full. It is
    `not_found` otherwise. `unrecorded`
    are reported reads the evidence does not list.
    """

    runs: int
    recorded: int
    matched: int
    matched_as_possible: int
    other_source: tuple[ReadKey, ...]
    in_opaque_event: int
    not_found: tuple[ReadKey, ...]
    reported: int
    unrecorded: tuple[ReadKey, ...]
    unrecorded_with_own_write: int

    @property
    def recall(self) -> float | None:
        return self.matched / self.recorded if self.recorded else None

    @property
    def precision(self) -> float | None:
        return self.matched / self.reported if self.reported else None


def check_transfers_against_evidence(
    store: Store, *, read_origins: tuple[Origin, ...]
) -> TransferReport:
    with store.connect() as connection:
        carriers = {
            run_id: json.loads(value)["carrier"].rstrip("/") + "/"
            for run_id, value in connection.execute(
                "SELECT run_id, value FROM annotations WHERE label = ?",
                [LABEL_COMMUNICATION_EVIDENCE],
            ).fetchall()
        }
        recorded: dict[ReadKey, set[str]] = defaultdict(set)
        for run_id, event_id, value in connection.execute(
            "SELECT run_id, subject_id, value FROM annotations WHERE label = ?", [LABEL_PEER_READS]
        ).fetchall():
            for read in json.loads(value):
                if read["exposure_kind"] == EXPOSURE_COMPLETE_CONTENT:
                    recorded[ReadKey(run_id, event_id, read["path"])].add(read["source_event"])
        opaque = set(connection.execute("SELECT run_id, event_id FROM shell_opacity").fetchall())

    settled: dict[ReadKey, str] = {}
    possible: dict[ReadKey, set[str]] = defaultdict(set)
    own_write: set[ReadKey] = set()
    scan = scan_transfers(store, read_origins=read_origins, write_origins=(Origin.OBSERVED,))
    for transfer in scan.transfers:
        path = file_path(transfer.resource)
        if not path.startswith(carriers.get(transfer.run_id, "\0")):
            continue
        key = ReadKey(transfer.run_id, transfer.read_event, path)
        if transfer.concurrent:
            possible[key].add(transfer.write_event)
        else:
            settled[key] = transfer.write_event
        if transfer.own_write_in_event:
            own_write.add(key)
    reported = settled.keys() | possible.keys()

    matched = matched_as_possible = in_opaque_event = 0
    other_source: list[ReadKey] = []
    not_found: list[ReadKey] = []
    for key, sources in sorted(recorded.items(), key=_order):
        if key not in reported:
            if (key.run_id, key.event_id) in opaque:
                in_opaque_event += 1
            else:
                not_found.append(key)
        elif settled.get(key) in sources:
            matched += 1
        elif possible[key] & sources:
            matched_as_possible += 1
        else:
            other_source.append(key)
    unrecorded = sorted((key for key in reported if key not in recorded), key=_order_key)
    return TransferReport(
        runs=len(carriers),
        recorded=len(recorded),
        matched=matched,
        matched_as_possible=matched_as_possible,
        other_source=tuple(other_source),
        in_opaque_event=in_opaque_event,
        not_found=tuple(not_found),
        reported=len(reported),
        unrecorded=tuple(unrecorded),
        unrecorded_with_own_write=sum(key in own_write for key in unrecorded),
    )


def _order(item: tuple[ReadKey, set[str]]) -> tuple[str, int, str]:
    return _order_key(item[0])


def _order_key(key: ReadKey) -> tuple[str, int, str]:
    return (key.run_id, int(key.event_id) if key.event_id.isdigit() else 0, key.path)
