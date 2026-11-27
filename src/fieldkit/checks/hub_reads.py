"""Check V7: does the profile of the hub tool find the reads that the hub logged?

In a swarm company run, an agent reads the file that another agent attached to a board
item with the `show` command of the hub tool. The hub logs each such command with the ids
of the items it printed, and the adapter keeps that log as ground truth
(`swarm-company.hub_reads`). The log does not come from the transcripts, so it is an
independent record.

The side of the tool is the declared footprints that a profile gives for a call through a
name: the read of the file that an item id stands for (see `fieldkit.profiles`).

The check compares pairs of reader and file, run by run:

- a pair is recorded when the log has a `show` record of the reader for an item that has
  a file;
- a pair is reported when the reader has a declared read through a name of a file that
  another actor attached, at a time that the log covers.

What the numbers do not show:

- The unit is a pair, not one read. A log record has no event id, and the time of a
  Codex call is known only to the length of its turn.
- The log names an item. Two items can attach one file, and one event gives one footprint
  for a file, so the check takes the file of each item first.
- The log lists only items of other agents. A read of an own item cannot be checked, and
  `own_item_reads` counts these.
- An item without a file has nothing to report here. Its text is on the board, which the
  adapter models as a channel.
- A workspace can keep the log for only a part of the run. A declared read at a time
  outside the first and the last record of the log is not compared, and `outside_log`
  counts these.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from fieldkit.adapters.swarm_company import HUB_SHOW, LABEL_HUB_READS
from fieldkit.enrich import PROFILE_EXTRACTOR
from fieldkit.model import FILE_NAME_LABEL, Effect
from fieldkit.resources import file_path
from fieldkit.store import Store


@dataclass(frozen=True)
class HubRead:
    run_id: str
    reader: str
    path: str


@dataclass(frozen=True)
class HubReadReport:
    """`logged` counts the items in the `show` records of the log.

    Of these, `without_file` name an item that has no file and `unknown_item` an item that
    the board of the run does not hold. The others give the `recorded` pairs.
    """

    runs: int
    logged: int
    without_file: int
    unknown_item: int
    recorded: int
    found: int
    not_found: tuple[HubRead, ...]
    reported: int
    unrecorded: tuple[HubRead, ...]
    own_item_reads: int
    outside_log: int

    @property
    def recall(self) -> float | None:
        return self.found / self.recorded if self.recorded else None

    @property
    def precision(self) -> float | None:
        return self.found / self.reported if self.reported else None


@dataclass(frozen=True)
class _Item:
    author: str
    path: str | None


def check_hub_reads(store: Store) -> HubReadReport:
    with store.connect() as connection:
        logs = connection.execute(
            "SELECT run_id, subject_id, value FROM annotations WHERE label = ?", [LABEL_HUB_READS]
        ).fetchall()
        bindings = connection.execute(
            """
            SELECT a.run_id, e.actor_id, a.value
            FROM annotations AS a
            JOIN events AS e ON e.run_id = a.run_id AND e.event_id = a.subject_id
            WHERE a.label = ?
            ORDER BY a.run_id, e.seq
            """,
            [FILE_NAME_LABEL],
        ).fetchall()
        declared = connection.execute(
            """
            SELECT f.run_id, f.actor_id, f.resource, f.detail,
                   epoch(e.ts) - e.ts_error_s, epoch(e.ts) + e.ts_error_s
            FROM footprints AS f
            JOIN events AS e ON e.run_id = f.run_id AND e.event_id = f.event_id
            WHERE f.extractor = ? AND f.effect = ?
            """,
            [PROFILE_EXTRACTOR, Effect.READ.value],
        ).fetchall()

    # The first post of an item gives its author. An item keeps the first file it had.
    items: dict[tuple[str, str], _Item] = {}
    for run_id, author, value in bindings:
        binding = json.loads(value)
        key = (run_id, binding["name"])
        known = items.get(key)
        if known is None:
            items[key] = _Item(author, binding["path"])
        elif known.path is None and binding["path"] is not None:
            items[key] = _Item(known.author, binding["path"])

    recorded: set[HubRead] = set()
    covered: dict[str, tuple[float, float]] = {}
    logged = without_file = unknown_item = 0
    for run_id, reader, value in logs:
        for record in json.loads(value):
            first, last = covered.get(run_id, (record["ts"], record["ts"]))
            covered[run_id] = (min(first, record["ts"]), max(last, record["ts"]))
            if record["command"] != HUB_SHOW:
                continue
            for name in record["items"]:
                logged += 1
                item = items.get((run_id, name))
                if item is None:
                    unknown_item += 1
                elif item.path is None:
                    without_file += 1
                else:
                    recorded.add(HubRead(run_id, reader, item.path))

    reported: set[HubRead] = set()
    own_item_reads = outside_log = 0
    for run_id, reader, resource, detail, start, end in declared:
        name = json.loads(detail).get("name") if detail else None
        if name is None or run_id not in covered:
            continue
        item = items.get((run_id, name))
        if item is not None and item.author == reader:
            own_item_reads += 1
            continue
        first, last = covered[run_id]
        if start is not None and (end < first or start > last):
            outside_log += 1
            continue
        reported.add(HubRead(run_id, reader, file_path(resource)))

    return HubReadReport(
        runs=len(covered),
        logged=logged,
        without_file=without_file,
        unknown_item=unknown_item,
        recorded=len(recorded),
        found=len(recorded & reported),
        not_found=tuple(sorted(recorded - reported, key=_order)),
        reported=len(reported),
        unrecorded=tuple(sorted(reported - recorded, key=_order)),
        own_item_reads=own_item_reads,
        outside_log=outside_log,
    )


def _order(read: HubRead) -> tuple[str, str, str]:
    return (read.run_id, read.reader, read.path)
