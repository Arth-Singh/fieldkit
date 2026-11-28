"""Adapters for plain folders of Claude Code and Codex logs.

The adapter `claude-code` reads the output of `claude -p --output-format stream-json
--verbose`, and the adapter `codex` the output of `codex exec --json`: one JSON object per
line. Blank lines are not records.

Layout. A run directory holds one log per agent, in one of two forms:

- a file `<agent>.jsonl` or `<agent>.jsonl.gz` with the records of all turns of the agent,
  in order;
- a folder `<agent>/` of such files, read in the natural order of their names (`2.jsonl`
  before `10.jsonl`), for example one file per turn.

The name of the file without its suffix, or the name of the folder, is the actor id. An
entry whose name starts with `.` is not read. Any other entry is an error, so that a log
with a misspelt suffix is not missed.

Turns. A turn begins at a record of the kind that begins one (see `StreamFormat`): each
`system`/`init` record of Claude Code; each `thread.started` of Codex, and each
`turn.started` that does not follow the `thread.started` of its own turn. Each file begins
a turn too. The records before the first such record of a file belong to its first turn.
The turns of an agent are numbered from 1 in log order. Call `i` of turn `n` of agent `a`
is the event `call/a/n/i`, and its source is `<file>#<line>`: the line of the first record
that holds the call.

What the formats give:

- Claude Code: the working directory, the model and the session of each turn from its
  `init` record, and the time of each `assistant` and `user` record.
- Codex: the thread id of each turn. It gives no time, no directory and no model.

Actors. Each agent is an actor with the harness of the adapter. Its model is the one model
that its turns name, or None when they name none or more than one. Its attributes list
the turns, the files, the models and the sessions.

Time. A Claude Code call runs from the time of its record to the time of the record that
holds its result: `ts` is the middle of the two and `ts_error_s` half of the length. A call
without a result can have run to the latest time that its turn logged, and its span goes
that far. A Codex call has no time.

Order. The events of a run with one agent keep the order of the log, which is a true
order. The events of a run with more agents are ordered by time. An analysis orders all
events of a run by `seq` when one event has no time (see `fieldkit.crossrun.flow`), and
between agents that order would be the order of the files, which the logs do not state. So
a run of two or more agents in which an event has no time fails at load: ingest each agent
as a run of its own. This is a limit of the Codex format: `codex exec --json` records carry
no time, so a Codex run holds one agent. A Claude Code run of several agents needs a
`timestamp` on the record of every call.

Working directory. The run has a `shell_cwd` when the logs name exactly one directory: the
`cwd` of the Claude Code `init` records, or the output of the Codex commands whose first
statement is `pwd` (see `fieldkit.adapters.stream_events.CwdEvidence`). The run attribute
`cwd_evidence` names the source.

Files. The agents of a run are taken to work on one host, so an absolute path is the same
file for every agent: the shared path prefix is `/`. No agent owns a path.

Checks. The adapter stops, with the file and the line, at a line that is not a JSON object,
at a record of a kind that the parser does not know, and at a record of a known kind that
the parser cannot read. It also stops at a file without records and at a run without an
agent. It does not skip data silently: each agent has one `transcript.ignored` annotation
that counts, by kind, the records that the parser ignored, such as `result` records. The
text of messages and the output of calls are not stored.
"""

from __future__ import annotations

import gzip
import json
import re
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any, TextIO

from fieldkit.adapters.stream_events import (
    CwdEvidence,
    PendingEvent,
    call_event,
    call_span,
    in_time_order,
    records,
)
from fieldkit.model import Actor, ActorKind, Annotation, Run, RunBundle, SubjectKind
from fieldkit.streams import StreamFormat, StreamTurn, claude_code, codex_exec

SUFFIXES = (".jsonl.gz", ".jsonl")
SHARED_PATH_PREFIXES = ("/",)
LABEL_IGNORED = "transcript.ignored"

_DIGITS = re.compile(r"([0-9]+)")


@dataclass(frozen=True)
class _Turn:
    """One parsed turn of an agent. `lines` holds the line number of each record."""

    actor_id: str
    number: int
    file: str
    lines: tuple[int, ...]
    stream: StreamTurn


class TranscriptAdapter:
    """Read a folder of plain logs of one format. See the module docstring."""

    name: str
    stream_format: StreamFormat
    # Why a call of the format can lack a time, for the error on a run of several agents.
    untimed_reason: str

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        extractor = f"{self.name}.transcript"
        evidence = CwdEvidence()
        actors: list[Actor] = []
        annotations: list[Annotation] = []
        pending: list[PendingEvent] = []
        for actor_id, files in _agent_logs(location).items():
            turns = list(self._turns(location, actor_id, files, evidence))
            actors.append(self._actor(run_id, actor_id, files, location, turns))
            annotations.append(
                Annotation(
                    run_id=run_id,
                    subject_kind=SubjectKind.ACTOR,
                    subject_id=actor_id,
                    label=LABEL_IGNORED,
                    value=count_ignored(turn.stream.ignored for turn in turns),
                    source=extractor,
                )
            )
            pending.extend(self._calls(turns, extractor))

        untimed = sum(1 for item in pending if item.ts is None)
        if len(actors) > 1 and untimed:
            raise ValueError(
                f"{location}: {self.untimed_reason}, so the order between agents is unknown: "
                f"{untimed} of {len(pending)} calls of this run of {len(actors)} agents have no "
                "time. Ingest each agent as a run of its own."
            )
        ordered = in_time_order(pending) if len(actors) > 1 else pending
        events, footprints = records(ordered, run_id, source_uri)
        cwd, cwd_evidence = evidence.decide()
        times = [item.ts for item in ordered if item.ts is not None]
        return RunBundle(
            run=Run(
                run_id=run_id,
                adapter=self.name,
                source_uri=source_uri,
                started_at=min(times) if times else None,
                shared_path_prefixes=SHARED_PATH_PREFIXES,
                shell_cwd=cwd,
                attributes={
                    "agents": len(actors),
                    "turns": sum(actor.attributes["turns"] for actor in actors),
                    "calls_without_time": untimed,
                    "cwd_evidence": cwd_evidence,
                },
            ),
            actors=tuple(actors),
            events=tuple(events),
            footprints=tuple(footprints),
            annotations=tuple(annotations),
        )

    def _turns(
        self, location: Path, actor_id: str, files: list[Path], evidence: CwdEvidence
    ) -> Iterator[_Turn]:
        """Parse the turns of one agent, and add what they say about the directory."""
        number = 0
        for path in files:
            for lines, turn_records in _file_turns(path, self.stream_format):
                stream = self.stream_format.parse(turn_records)
                stop_at_problem(
                    self.name, self.stream_format.kind, path, lines, turn_records, stream
                )
                evidence.add_turn(self.name, stream, turn_records)
                number += 1
                yield _Turn(actor_id, number, path.relative_to(location).as_posix(), lines, stream)

    def _calls(self, turns: Iterable[_Turn], extractor: str) -> Iterator[PendingEvent]:
        for turn in turns:
            calls = turn.stream.calls
            for index, call in enumerate(calls):
                yield call_event(
                    call,
                    actor_id=turn.actor_id,
                    turn=turn.number,
                    index=index,
                    span=call_span(
                        call,
                        index,
                        len(calls),
                        start=None,
                        seconds=None,
                        end=turn.stream.last_logged,
                    ),
                    source=f"{turn.file}#{turn.lines[call.position]}",
                    harness=self.name,
                    shared_path_prefixes=SHARED_PATH_PREFIXES,
                    extractor=extractor,
                )

    def _actor(
        self, run_id: str, actor_id: str, files: list[Path], location: Path, turns: list[_Turn]
    ) -> Actor:
        models = distinct(turn.stream.model for turn in turns)
        return Actor(
            run_id=run_id,
            actor_id=actor_id,
            kind=ActorKind.AGENT,
            model=models[0] if len(models) == 1 else None,
            harness=self.name,
            # The Bash tool of Claude Code keeps one shell, and so its directory, from one
            # call to the next. Codex runs each command in a shell of its own.
            shell_cwd_carries_over=self.name == claude_code.FORMAT.name,
            attributes={
                "turns": len(turns),
                "files": [path.relative_to(location).as_posix() for path in files],
                "models": models,
                "sessions": distinct(turn.stream.session for turn in turns),
            },
        )


class ClaudeCodeAdapter(TranscriptAdapter):
    name = claude_code.FORMAT.name
    stream_format = claude_code.FORMAT
    untimed_reason = "Claude Code records without a timestamp give calls without a time"


class CodexAdapter(TranscriptAdapter):
    name = codex_exec.FORMAT.name
    stream_format = codex_exec.FORMAT
    untimed_reason = "Codex exec --json records carry no time"


def _agent_logs(location: Path) -> dict[str, list[Path]]:
    """Return the log files of each agent, in order, by actor id."""
    if not location.is_dir():
        raise FileNotFoundError(f"{location} is not a directory")
    logs: dict[str, list[Path]] = {}
    for entry in _visible(location):
        if entry.is_dir():
            actor_id = entry.name
            files = _visible(entry)
            if not files:
                raise ValueError(f"{entry} holds no log files")
            for path in files:
                if not path.is_file() or log_name(path.name) is None:
                    raise ValueError(f"{path} is not a log file: {_LAYOUT}")
        else:
            name = log_name(entry.name)
            if name is None:
                raise ValueError(f"{entry} is not a log file: {_LAYOUT}")
            actor_id, files = name, [entry]
        if actor_id in logs:
            raise ValueError(f"{location} holds more than one log of agent {actor_id!r}")
        logs[actor_id] = files
    if not logs:
        raise ValueError(f"{location} holds no agent logs: {_LAYOUT}")
    return logs


_LAYOUT = (
    "a run directory holds <agent>.jsonl or <agent>.jsonl.gz for each agent, "
    "or a folder <agent>/ of such files"
)


def _visible(directory: Path) -> list[Path]:
    """Return the entries of a directory that do not start with `.`, in natural order."""
    return sorted(
        (entry for entry in directory.iterdir() if not entry.name.startswith(".")),
        key=lambda entry: natural_key(entry.name),
    )


def natural_key(name: str) -> tuple[list[str | int], str]:
    """Order names by their text, and the digits in them by their number."""
    parts = _DIGITS.split(name)
    return [int(part) if index % 2 else part for index, part in enumerate(parts)], name


def stop_at_problem(
    adapter: str,
    kind: Callable[[Mapping[str, Any]], str],
    path: Path,
    lines: tuple[int, ...],
    turn_records: Sequence[Mapping[str, Any]],
    stream: StreamTurn,
) -> None:
    """Stop at the first record that the parser does not know or cannot read.

    `kind` names the kind of a record, `lines` holds the line number of each record of the
    turn, and `stream` is the parsed turn.
    """
    problems = [
        *((position, "of a kind that the parser does not know") for position in stream.unknown),
        *(
            (position, "that lacks a key or has a value of the wrong type")
            for position in stream.malformed
        ),
    ]
    if not problems:
        return
    position, problem = min(problems)
    raise ValueError(
        f"{path}:{lines[position]}: a {adapter} record {problem} "
        f"(kind {kind(turn_records[position])!r})"
    )


def log_name(file_name: str) -> str | None:
    """Return the name of a log file without its suffix, or None for another file."""
    for suffix in SUFFIXES:
        if file_name.endswith(suffix):
            return file_name.removesuffix(suffix)
    return None


def _file_turns(
    path: Path, stream_format: StreamFormat
) -> Iterator[tuple[tuple[int, ...], list[Mapping[str, Any]]]]:
    """Yield the line numbers and the records of each turn of a file."""
    lines: list[int] = []
    turn_records: list[Mapping[str, Any]] = []
    held: set[str] = set()
    for number, record in read_records(path):
        kind = stream_format.kind(record)
        if stream_format.begins_turn(kind, held):
            yield tuple(lines), turn_records
            lines, turn_records, held = [], [], set()
        lines.append(number)
        turn_records.append(record)
        held.add(kind)
    if not turn_records:
        raise ValueError(f"{path} holds no records")
    yield tuple(lines), turn_records


def read_records(path: Path) -> Iterator[tuple[int, dict[str, Any]]]:
    """Yield the line number and the JSON object of each line that is not blank."""
    for number, line in _lines(path):
        if not line.strip():
            continue
        try:
            record = json.loads(line)
        except ValueError as error:
            raise ValueError(f"{path}:{number}: not a JSON record: {error}") from None
        if not isinstance(record, dict):
            raise ValueError(
                f"{path}:{number}: a record must be a JSON object, not {type(record).__name__}"
            )
        yield number, record


def _lines(path: Path) -> Iterator[tuple[int, str]]:
    try:
        with _open(path) as file:
            yield from enumerate(file, 1)
    except (OSError, EOFError, UnicodeDecodeError) as error:
        raise ValueError(f"{path}: the file cannot be read: {error}") from error


def _open(path: Path) -> TextIO:
    if path.name.endswith(".gz"):
        return gzip.open(path, "rt", encoding="utf-8")
    return path.open(encoding="utf-8")


def count_ignored(counts: Iterable[Mapping[str, int]]) -> dict[str, int]:
    """Add up counts of ignored records by kind, such as the `ignored` of several turns."""
    total: dict[str, int] = {}
    for by_kind in counts:
        for kind, count in by_kind.items():
            total[kind] = total.get(kind, 0) + count
    return total


def distinct(values: Iterable[str | None]) -> list[str]:
    """Return the values that are set, each once, in order of first appearance."""
    return list(dict.fromkeys(value for value in values if value))
