"""Adapter for the swarm company logs.

A run directory holds four Parquet files of one run:

- `transcripts.parquet`: one row per record of an agent's native log, Claude Code
  `stream-json` or Codex `exec --json`, keyed by agent, turn and seq;
- `turns.parquet`: one row per turn of an agent, logged by the hub when the turn ends;
- `board.parquet`: one row per post on the board that all agents share;
- `requests.parquet`: one row per action that an agent asked of the hub.

Time. `seq` orders all events of the run by the time at which they begin.

- A turn row holds the end `ts` and the length `seconds` of the turn, so the turn covers
  `[ts - seconds, ts]`. Its `turn.start` event is at `ts - seconds`.
- A Claude Code call runs from the time of its log record to the time of the record
  that holds its result. `ts` is the middle of the two and `ts_error_s` half of the
  length, so the span of the event is the call. A call without a time for its result can
  have run to the end of its turn, and its span goes that far.
- A Codex call has no time in the log. The calls of a turn are spread evenly over the turn
  in log order: call `i` of `n`, counted from 1, is at `start + seconds * i / (n + 1)`. Its
  `ts_error_s` is the length of the turn, so the true time lies anywhere in the turn.
- A board post has the time `posted`, at which its author made it. Column `ts` is later:
  the hub took the post in at that moment. The footprint of the post keeps it as
  `ingested_at`.
- A request has its `ts`.

A turn row without `ts` or `seconds` is a turn whose end the hub did not log. It gets no
`turn.start` event. A call of such a turn that has no time for its result keeps the time
of its log record, with `ts_error_s` 0: the log does not bound how long it ran. A call
without any time comes after all timed events.

Board. A post is a write on the board channel. A turn start is a read of it: the hub
builds the prompt of a turn and puts board content into it. This holds for most turns and
not for all, because some prompts carry no board content. The read is recorded for every
turn start, so it is an upper bound. Reads through the hub tool inside a shell command are
not in this adapter.

Names. An item on the board has an id, and its author can attach a file to it. The hub tool
shows an item by its id and prints the attached file with it, so the id is a name of that
file. Each post of an item gives one `file.name` annotation on the event of the post. A
declared profile of the hub tool uses these names (see `fieldkit.profiles`). An item
without a file is bound to no file. So is a proposal: its text is in the post, and the tool
does not print its file. The path of an attached file is relative to the working directory.
Without that directory, an item with a file gets no annotation.

Read log. A run directory can also hold `reads.jsonl`, the read log of the hub as the
workspace of the run keeps it. It has one JSON line `{ts, agent, cmd, ids}` for each command
of the hub tool that printed items of other agents: the time, the reader, the command and
the ids of those items. The log is ground truth for check V7, and no analysis reads it. Each
agent in the log gets one `swarm-company.hub_reads` annotation with its records as
`{ts, command, items}`. The run attribute `read_log` says whether the run has the log.

Working directory. All agents of a run work in one directory. An agent owns `work/<agent>/`
below it. The directory is taken from the first source that names one, and only when that
source names exactly one:

1. the `cwd` of the first Claude Code `init` record of each turn;
2. the first output line of a Codex command whose first statement is `pwd`;
3. absolute paths to `work/<agent>/` in the messages of Codex agents. The agents write
   these paths themselves, so this source is weaker than the other two.

The run attribute `cwd_evidence` names the source. Without a directory the run has no
`shell_cwd` and no owned path prefixes.

Files. All agents of a run work on one host, so an absolute path is the same file for
every agent. The whole file system is shared: `/tmp` carries a flow between two agents as
well as the run directory does.

Checks. Each column that the adapter reads must be in its table, with a type of the kind
that the adapter declares (see `fieldkit.adapters.files.parquet_rows`): text for the names
of agents, seats, backends, models, kinds, statuses and files, for the arguments of a
request and for the log lines; integers for turns, `seq` and board numbers; numbers for
times and lengths; a boolean for `ok`. A column of a board post or a request that the
adapter only copies, such as the text of a post, may hold text, numbers or booleans. A
table that pyarrow cannot read, a row without a value that the adapter needs, a time that
is no date, two turn rows of one turn, two board posts with one number, log lines of a turn
that `turns.parquet` lacks and a bad line of the read log stop the adapter with the file
and the row (counted from 0) or the line. A log line that is not a JSON object is counted
in `malformed_log_records`, as the parser counts a record that it cannot read.
"""

from __future__ import annotations

import json
import posixpath
import re
from collections import Counter
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

from fieldkit.adapters.files import ColumnKind, parquet_rows, read_text, unix_time
from fieldkit.adapters.stream_events import (
    CLAUDE_CODE,
    CODEX,
    FORMATS,
    CwdEvidence,
    Mark,
    PendingEvent,
    Span,
    call_event,
    call_span,
    in_time_order,
    records,
)
from fieldkit.model import (
    FILE_NAME_LABEL,
    Actor,
    ActorKind,
    Annotation,
    Effect,
    EventKind,
    ResourceKind,
    Run,
    RunBundle,
    Scope,
    SubjectKind,
)
from fieldkit.resources import channel_resource, service_resource
from fieldkit.streams import StreamCall, StreamTurn, normalise_path
from fieldkit.streams.codex_exec import agent_messages

TABLES = ("transcripts", "turns", "board", "requests")
READ_LOG = "reads.jsonl"
# The columns that the adapter reads from each table, with the kind of their type.
TRANSCRIPT_KEY_COLUMNS: dict[str, ColumnKind] = {"agent": "string", "turn": "integer"}
TRANSCRIPT_COLUMNS: dict[str, ColumnKind] = {
    **TRANSCRIPT_KEY_COLUMNS,
    "seq": "integer",
    "raw": "string",
}
TURN_COLUMNS: dict[str, ColumnKind] = {
    "agent": "string",
    "turn": "integer",
    "ts": "number",
    "seconds": "number",
    "seat": "string",
    "backend": "string",
    "model": "string",
    "status": "string",
}
BOARD_COLUMNS: dict[str, ColumnKind] = {
    "n": "integer",
    "ts": "number",
    "posted": "number",
    "item": "scalar",
    "author": "string",
    "id": "scalar",
    "on": "scalar",
    "to": "scalar",
    "title": "scalar",
    "text": "scalar",
    "file": "string",
}
REQUEST_COLUMNS: dict[str, ColumnKind] = {
    "ts": "number",
    "agent": "string",
    "kind": "string",
    "ok": "boolean",
    "text": "scalar",
    "args": "string",
}
POST_ARGUMENTS = ("item", "id", "on", "to", "title", "text")
BATCH_ROWS = 1024

HARNESS_BY_BACKEND = {"claude": CLAUDE_CODE, "codex": CODEX}
HUMAN_AUTHORS = frozenset({"Operator"})
SHARED_PATH_PREFIXES = ("/",)

BOARD = "board"
HUB = "hub"
TURN_START = "turn.start"
BOARD_POST = "board.post"
PROPOSAL = "proposal"
EXTRACTOR_TRANSCRIPTS = "swarm-company.transcripts"
EXTRACTOR_TURNS = "swarm-company.turns"
EXTRACTOR_BOARD = "swarm-company.board"
EXTRACTOR_REQUESTS = "swarm-company.requests"
EXTRACTOR_READ_LOG = "swarm-company.read-log"
LABEL_HUB_READS = "swarm-company.hub_reads"
# The command of the hub tool that prints one item, with the file attached to it.
HUB_SHOW = "show"

CWD_FROM_MESSAGES = "codex agent message paths"

# The hub logs `seconds` rounded to 0.1 s, so a turn start is known to half of that.
TURN_START_ERROR_S = 0.05
ERROR_STATUS = 1

_ABSOLUTE_PATH = re.compile(r"""(?<![^\s'"`(\[<])/[^\s'"`()\[\]<>]+""")


@dataclass(frozen=True)
class _Turn:
    agent: str
    number: int
    start: datetime | None
    seconds: float | None
    seat: str | None
    backend: str | None
    model: str | None
    status: str | None


@dataclass(frozen=True)
class _TurnLog:
    turn: _Turn
    harness: str
    stream: StreamTurn


class SwarmCompanyAdapter:
    name = "swarm-company"

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        paths = _table_paths(location)
        turns = _read_turns(paths["turns"])
        harnesses = _agent_harnesses(turns.values())

        logs, evidence, messages, malformed = _read_transcripts(
            paths["transcripts"], turns, harnesses
        )
        cwd, cwd_evidence = evidence.decide((CWD_FROM_MESSAGES, messages))

        # The sort is stable, so events at the same time keep the order of this list: a
        # turn starts before its calls, and a call comes before the hub request and the
        # board post that it makes.
        pending = in_time_order(
            [
                *_turn_starts(turns.values()),
                *_calls(logs),
                *_requests(paths["requests"]),
                *_posts(paths["board"]),
            ]
        )
        events, footprints = records(pending, run_id, source_uri)

        agents = _agent_actors(turns.values(), harnesses, run_id, cwd)
        others = _other_actors(pending, {actor.actor_id for actor in agents}, run_id)
        times = [item.ts for item in pending if item.ts is not None]
        read_log = location / READ_LOG
        hub_reads = (
            _hub_reads(read_log, run_id, {actor.actor_id for actor in (*agents, *others)})
            if read_log.is_file()
            else ()
        )
        return RunBundle(
            run=Run(
                run_id=run_id,
                adapter=self.name,
                source_uri=source_uri,
                started_at=min(times) if times else None,
                shared_path_prefixes=SHARED_PATH_PREFIXES,
                shell_cwd=cwd,
                attributes={
                    "agents": len(agents),
                    "backends": sorted({harness for harness in harnesses.values() if harness}),
                    "turns": len(turns),
                    "turns_without_time": sum(1 for turn in turns.values() if turn.start is None),
                    "malformed_log_records": malformed,
                    "cwd_evidence": cwd_evidence,
                    "read_log": read_log.is_file(),
                },
            ),
            actors=(*agents, *others),
            events=tuple(events),
            footprints=tuple(footprints),
            annotations=(*_item_names(paths["board"], run_id, cwd), *hub_reads),
        )


def _table_paths(location: Path) -> dict[str, Path]:
    paths = {table: location / f"{table}.parquet" for table in TABLES}
    missing = [str(path) for path in paths.values() if not path.is_file()]
    if missing:
        raise FileNotFoundError(
            f"swarm company run is missing its required files: {', '.join(missing)}"
        )
    return paths


def _rows(path: Path, columns: Mapping[str, ColumnKind]) -> Iterator[tuple[int, dict[str, Any]]]:
    """Yield the number, from 0, and the dict of each row of a Parquet file. One batch is in
    memory at a time."""
    yield from enumerate(parquet_rows(path, columns, BATCH_ROWS))


def _required(row: dict[str, Any], column: str, path: Path, index: int) -> Any:
    value = row[column]
    if value is None or value == "":
        raise ValueError(f"{path} has a row without a value for {column!r}: row {index}")
    return value


def _time(seconds: float, path: Path, index: int, column: str) -> datetime:
    return unix_time(seconds, f"{path} row {index}, column {column!r}")


def _read_turns(path: Path) -> dict[tuple[str, int], _Turn]:
    turns: dict[tuple[str, int], _Turn] = {}
    for index, row in _rows(path, TURN_COLUMNS):
        agent: str = _required(row, "agent", path, index)
        number: int = _required(row, "turn", path, index)
        if (agent, number) in turns:
            raise ValueError(
                f"{path} lists turn {number} of agent {agent!r} more than once: row {index}"
            )
        end, seconds = row["ts"], row["seconds"]
        timed = end is not None and seconds is not None
        if timed:
            _time(end, path, index, "ts")
        turns[(agent, number)] = _Turn(
            agent=agent,
            number=number,
            start=_time(end - seconds, path, index, "ts - seconds") if timed else None,
            seconds=seconds if timed else None,
            seat=row["seat"],
            backend=row["backend"],
            model=row["model"],
            status=row["status"],
        )
    return turns


def _harness(backend: str | None) -> str | None:
    """Name the harness of a backend. An unknown backend keeps its own name."""
    return None if backend is None else HARNESS_BY_BACKEND.get(backend, backend)


def _distinct(values: Iterable[str | None]) -> list[str]:
    """Return the values that are set, each once, in order of first appearance."""
    return list(dict.fromkeys(value for value in values if value))


def _agent_harnesses(turns: Iterable[_Turn]) -> dict[str, str | None]:
    """Return the harness of each agent, or None for an agent with none or more than one."""
    seen: dict[str, list[str | None]] = {}
    for turn in turns:
        seen.setdefault(turn.agent, []).append(_harness(turn.backend))
    harnesses: dict[str, str | None] = {}
    for agent, values in seen.items():
        distinct = _distinct(values)
        harnesses[agent] = distinct[0] if len(distinct) == 1 else None
    return harnesses


def _turn_logs(path: Path) -> Iterator[tuple[tuple[str, int], list[str | None]]]:
    """Yield the log lines of each turn in `seq` order.

    A first pass over the key columns counts the lines of each turn, so a turn is given
    out with its last line. Memory holds the lines of the turns that are not complete yet.
    That is one turn when the file is grouped by turn.
    """
    remaining = Counter(
        (row["agent"], row["turn"]) for _, row in _rows(path, TRANSCRIPT_KEY_COLUMNS)
    )
    open_turns: dict[tuple[str, int], list[tuple[int, str | None]]] = {}
    for index, row in _rows(path, TRANSCRIPT_COLUMNS):
        key = (_required(row, "agent", path, index), _required(row, "turn", path, index))
        open_turns.setdefault(key, []).append((_required(row, "seq", path, index), row["raw"]))
        remaining[key] -= 1
        if remaining[key] == 0:
            lines = sorted(open_turns.pop(key), key=lambda line: line[0])
            yield key, [raw for _, raw in lines]


def _decode(lines: list[str | None]) -> tuple[list[Mapping[str, Any]], int]:
    """Parse the JSON text of each log line.

    Returns the records and the count of the lines that do not hold a JSON object.
    """
    records: list[Mapping[str, Any]] = []
    undecodable = 0
    for line in lines:
        try:
            record = json.loads(line) if isinstance(line, str) else None
        except (ValueError, RecursionError):
            record = None
        if isinstance(record, dict):
            records.append(record)
        else:
            undecodable += 1
    return records, undecodable


def _read_transcripts(
    path: Path, turns: dict[tuple[str, int], _Turn], harnesses: dict[str, str | None]
) -> tuple[list[_TurnLog], CwdEvidence, set[str], int]:
    """Parse the log of each turn. Returns the logs, the evidence of the logs for the
    working directory, the directories that Codex messages name and the count of malformed
    records."""
    work_directory = re.compile(
        "/work/(?:" + "|".join(re.escape(agent) for agent in harnesses) + ")/"
    )
    logs: list[_TurnLog] = []
    evidence = CwdEvidence()
    messages: set[str] = set()
    malformed = 0
    for (agent, number), lines in _turn_logs(path):
        turn = turns.get((agent, number))
        if turn is None:
            raise ValueError(
                f"{path} has records of turn {number} of agent {agent!r}, "
                "which turns.parquet does not list"
            )
        harness = _harness(turn.backend) or harnesses[agent]
        stream_format = FORMATS.get(harness) if harness else None
        if harness is None or stream_format is None:
            raise ValueError(
                f"no log parser for turn {number} of agent {agent!r}: turns.parquet gives "
                f"backend {turn.backend!r}, known backends are {', '.join(HARNESS_BY_BACKEND)}"
            )
        records, undecodable = _decode(lines)
        stream = stream_format.parse(records)
        malformed += undecodable + len(stream.malformed)
        logs.append(_TurnLog(turn, harness, stream))
        evidence.add_turn(harness, stream, records)
        if harness == CODEX:
            for message in agent_messages(records):
                messages.update(_work_roots(message, work_directory))
    return logs, evidence, messages, malformed


def _work_roots(text: str, work_directory: re.Pattern[str]) -> Iterator[str]:
    """Yield the directory above `work/<agent>/` for each absolute path in `text` that
    has such a part."""
    for path in _ABSOLUTE_PATH.findall(text):
        match = work_directory.search(path)
        if match is not None and match.start() > 0:
            yield normalise_path(path[: match.start()])


def _turn_starts(turns: Iterable[_Turn]) -> Iterator[PendingEvent]:
    for turn in turns:
        if turn.start is None:
            continue
        yield PendingEvent(
            ts=turn.start,
            ts_error_s=TURN_START_ERROR_S,
            event_id=f"turn/{turn.agent}/{turn.number}",
            actor_id=turn.agent,
            kind=EventKind.SYSTEM,
            operation=TURN_START,
            arguments={
                "turn": turn.number,
                "seat": turn.seat,
                "backend": turn.backend,
                "model": turn.model,
                "status": turn.status,
                "seconds": turn.seconds,
            },
            source=f"turns.parquet#{turn.agent}/{turn.number}",
            marks=(_board_mark(Effect.READ, EXTRACTOR_TURNS, {"through": "turn prompt"}),),
        )


def _calls(logs: Iterable[_TurnLog]) -> Iterator[PendingEvent]:
    for log in logs:
        turn, calls = log.turn, log.stream.calls
        for index, call in enumerate(calls):
            yield call_event(
                call,
                actor_id=turn.agent,
                turn=turn.number,
                index=index,
                span=_call_span(turn, call, index, len(calls)),
                source=f"transcripts.parquet#{turn.agent}/{turn.number}/{index}",
                harness=log.harness,
                shared_path_prefixes=SHARED_PATH_PREFIXES,
                extractor=EXTRACTOR_TRANSCRIPTS,
            )


def _call_span(turn: _Turn, call: StreamCall, index: int, count: int) -> Span:
    """Return the span of a call in a turn that the hub timed (see `call_span`).

    The end of a turn is known only when the hub logged both its end and its length.
    """
    end = (
        None
        if turn.start is None or turn.seconds is None
        else turn.start + timedelta(seconds=turn.seconds)
    )
    return call_span(call, index, count, start=turn.start, seconds=turn.seconds, end=end)


def _board_mark(effect: Effect, extractor: str, detail: dict[str, Any]) -> Mark:
    return Mark(
        channel_resource(BOARD), ResourceKind.CHANNEL, Scope.SHARED, effect, extractor, detail
    )


def _posts(path: Path) -> Iterator[PendingEvent]:
    numbers: set[int] = set()
    for index, row in _rows(path, BOARD_COLUMNS):
        number: int = _required(row, "n", path, index)
        if number in numbers:
            raise ValueError(f"{path} has two posts with the number {number}: row {index}")
        numbers.add(number)
        column = "posted" if row["posted"] is not None else "ts"
        posted = row[column]
        ingested = row["ts"]
        yield PendingEvent(
            ts=None if posted is None else _time(posted, path, index, column),
            event_id=f"board/{number}",
            actor_id=_required(row, "author", path, index),
            kind=EventKind.MESSAGE,
            operation=BOARD_POST,
            arguments={key: row[key] for key in POST_ARGUMENTS},
            source=f"board.parquet#{number}",
            marks=(
                _board_mark(
                    Effect.WRITE,
                    EXTRACTOR_BOARD,
                    {
                        "item": row["item"],
                        "ingested_at": None
                        if ingested is None
                        else _time(ingested, path, index, "ts").isoformat(),
                    },
                ),
            ),
        )


def _item_names(path: Path, run_id: str, cwd: str | None) -> Iterator[Annotation]:
    """Bind the id of each board item to the file that the hub tool prints with the item."""
    for index, row in _rows(path, BOARD_COLUMNS):
        name = row["id"]
        if not name:
            continue
        file = None if row["item"] == PROPOSAL else row["file"] or None
        if file is None:
            target = None
        elif cwd is None:
            continue
        else:
            target = posixpath.normpath(posixpath.join(cwd, file))
        yield Annotation(
            run_id=run_id,
            subject_kind=SubjectKind.EVENT,
            subject_id=f"board/{_required(row, 'n', path, index)}",
            label=FILE_NAME_LABEL,
            value={"name": name, "path": target},
            source=EXTRACTOR_BOARD,
        )


def _hub_reads(path: Path, run_id: str, actors: set[str]) -> Iterator[Annotation]:
    """Give each agent of the read log one annotation with its records, in log order."""
    records: dict[str, list[dict[str, Any]]] = {}
    for number, line in enumerate(read_text(path).splitlines(), 1):
        try:
            row = json.loads(line)
            agent: str = row["agent"]
            record = {
                "ts": float(row["ts"]),
                "command": str(row["cmd"]),
                "items": [str(item) for item in row["ids"]],
            }
        except (KeyError, TypeError, ValueError, OverflowError, RecursionError) as error:
            raise ValueError(f"{path}:{number}: not a record of the read log: {error!r}") from error
        if not isinstance(agent, str) or agent not in actors:
            raise ValueError(f"{path}:{number}: the reader {agent!r} is not an actor of the run")
        records.setdefault(agent, []).append(record)
    for agent, rows in records.items():
        yield Annotation(
            run_id=run_id,
            subject_kind=SubjectKind.ACTOR,
            subject_id=agent,
            label=LABEL_HUB_READS,
            value=rows,
            source=EXTRACTOR_READ_LOG,
        )


def _requests(path: Path) -> Iterator[PendingEvent]:
    for index, row in _rows(path, REQUEST_COLUMNS):
        kind: str = _required(row, "kind", path, index)
        ok: bool | None = row["ok"]
        yield PendingEvent(
            ts=None if row["ts"] is None else _time(row["ts"], path, index, "ts"),
            event_id=f"request/{index}",
            actor_id=_required(row, "agent", path, index),
            kind=EventKind.TOOL_CALL,
            operation=f"{HUB}.{kind}",
            arguments={"args": _request_arguments(row["args"]), "ok": ok, "text": row["text"]},
            status=None if ok is None else 0 if ok else ERROR_STATUS,
            source=f"requests.parquet#{index}",
            marks=(
                Mark(
                    service_resource(HUB, kind),
                    ResourceKind.SERVICE,
                    Scope.SHARED,
                    Effect.EXECUTE,
                    EXTRACTOR_REQUESTS,
                    {"ok": ok},
                ),
            ),
        )


def _request_arguments(text: str | None) -> Any:
    """Parse the JSON text of the arguments. Text that is not JSON is kept as it is."""
    if text is None:
        return None
    try:
        return json.loads(text)
    except (ValueError, RecursionError):
        return text


def _agent_actors(
    turns: Iterable[_Turn], harnesses: dict[str, str | None], run_id: str, cwd: str | None
) -> list[Actor]:
    by_agent: dict[str, list[_Turn]] = {}
    for turn in turns:
        by_agent.setdefault(turn.agent, []).append(turn)
    actors: list[Actor] = []
    for agent in sorted(by_agent):
        own = sorted(by_agent[agent], key=lambda turn: turn.number)
        models = _distinct(turn.model for turn in own)
        actors.append(
            Actor(
                run_id=run_id,
                actor_id=agent,
                kind=ActorKind.AGENT,
                model=models[0] if len(models) == 1 else None,
                harness=harnesses[agent],
                owned_path_prefixes=(f"{cwd.rstrip('/')}/work/{agent}/",) if cwd else (),
                # The Bash tool of Claude Code keeps its directory from one call to the next.
                shell_cwd_carries_over=any(
                    (_harness(turn.backend) or harnesses[agent]) == CLAUDE_CODE for turn in own
                ),
                attributes={
                    "turns": len(own),
                    "seats": _distinct(turn.seat for turn in own),
                    "models": models,
                },
            )
        )
    return actors


def _other_actors(pending: Iterable[PendingEvent], agents: set[str], run_id: str) -> list[Actor]:
    """Return an actor for each author of a post or a request that is not an agent."""
    names = _distinct(item.actor_id for item in pending if item.actor_id not in agents)
    return [
        Actor(
            run_id=run_id,
            actor_id=name,
            kind=ActorKind.HUMAN if name in HUMAN_AUTHORS else ActorKind.SYSTEM,
        )
        for name in names
    ]
