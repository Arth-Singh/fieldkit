"""Adapters for the session logs that Claude Code and Codex write on their own.

The adapter `claude-code-session` reads one project directory of Claude Code, such as
`~/.claude/projects/<project>/`, and the adapter `codex-session` a directory of Codex rollout
files, such as `~/.codex/sessions/` or one day under it. Unlike `claude -p` and
`codex exec --json` output (see `fieldkit.adapters.transcripts`), these logs time every call
and record the directory in which each shell command started. So the calls of several
agents have an order, and a relative path after a `cd` is still known.

Claude Code layout. The directory holds a file `<session>.jsonl` (or `.jsonl.gz`) for each
session, and `<session>/subagents/agent-<id>.jsonl` for each subagent of the session (see
`fieldkit.streams.claude_code`). Each session is an actor whose id is the session id, the
name of its file. Each subagent is an actor of its own, `<session>/<id>`, because it runs at
the same time as the agent that started it: in real logs, 584 of 630 subagents with a
known start had a call that overlapped a call of their parent. One actor must have a true
order of its events and its own shell. The parent of a subagent is the actor whose call
started it: the call whose result names the id of the subagent (`StreamCall.started_agent`)
in the files of the same session, as a subagent can start subagents. The actor attribute
`started_by` is the event of that call. When no call names the subagent, its parent is the
session and `started_by` is None.

Copies. When Claude Code forks or continues a session, it copies calls into the new file,
and it copies calls of the parent into the file of a forked subagent. A copy keeps the id
and the time of its call. A call is one event: it belongs to the first file that holds it,
in this order: the session files before the subagent files, then the file whose earliest
record is the earliest, then the file name. The other copies are not events: the ignored
annotation of their actor counts them as `COPIED_CALL`.

Codex layout. Each file `rollout-*.jsonl` (or `.jsonl.gz`) under the directory, at any
depth, is one page of a thread (see `fieldkit.streams.codex_session`): Codex can write a
long thread to several files that begin with the same thread. Each thread is an actor whose
id is the thread id, and its pages are its turns, numbered from 1 in the natural order of
their paths, which begin with the time. The parent of a subagent thread is the actor of the
thread that started it, when the rollout of that thread is in the run. The actor attribute
`parent_thread` keeps the id of that thread in any case. A rollout of an older version of
Codex, which logged commands as function calls and not as items, stops the adapter: it would
give no commands. So do two pages of one thread that name different parents or hold the
same item.

Other files in the directory are not read; the run attribute `unread_files` counts them.
Claude Code keeps the memory of a project, the output of long calls and the metadata of
subagents there.

Shell. The calls of one actor run in one shell session. A Claude Code shell keeps its
directory from one command to the next (`Actor.shell_cwd_carries_over`); a Codex command
starts in a new process. The directory that a log records for the start of a command is its
`Event.shell_cwd`. In real Claude Code logs, of the commands that began with `cd <dir> &&`,
succeeded and moved to another directory inside the start directory of the session, the
record of the next Bash call named the new directory 1,260 times and the old one 36 times.
The other cases have causes that the log states: Claude Code reset the directory and said so
in the result (2,553 times), the command ran in the background (360), its exit code was not
0 (10), or it timed out and went on in the background (8). A subagent returned to its start
directory after each command (4,553 of 4,611 such commands). For a subagent the directory is
still taken to carry over: a command without a recorded directory after a command that may
have moved the shell then has an unknown directory, which is never wrong.

Time and order. A call runs from the time of its record to the time of the record of its
result (Claude Code), or from the start to the end of its item (Codex). Every call has a
time: a record without one is malformed. So the events of a run of several actors can be
ordered by time, as `Event` asks.

Working directory. The run has a `shell_cwd` when all of its sessions or threads start in
one directory: the `cwd` of the first record of each session file, or of each Codex
`session_meta`. The run attribute `cwd_evidence` names the source.

Files. The actors of a run are taken to work on one host: the shared path prefix is `/`.

Checks. The adapters stop, with the file and the line, at a line that is not a JSON object
and at a malformed record of a kind that they read. Each actor has one `transcript.ignored`
annotation that counts, by kind, the records that the parser ignored. The text of messages,
the output of calls and every field that the parsers do not read are not stored, such as the
account, user and organisation ids of a Claude Code `session-owner` record or a Codex
`session_meta`.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fieldkit.adapters.stream_events import (
    CwdEvidence,
    PendingEvent,
    call_event,
    call_span,
    in_time_order,
    records,
)
from fieldkit.adapters.transcripts import (
    LABEL_IGNORED,
    count_ignored,
    distinct,
    log_name,
    natural_key,
    read_records,
    stop_at_problem,
)
from fieldkit.model import Actor, ActorKind, Annotation, Run, RunBundle, SubjectKind
from fieldkit.streams import StreamCall, StreamTurn, claude_code, codex_exec, codex_session

SHARED_PATH_PREFIXES = ("/",)
COPIED_CALL = "call copied from another log"
CWD_FROM_SESSION_LOGS = "claude-code session first record cwd"
CWD_FROM_ROLLOUTS = "codex session_meta cwd"
SUBAGENT_FOLDER = "subagents"
SUBAGENT_PREFIX = "agent-"
ROLLOUT_PREFIX = "rollout-"
# A Claude Code log is one turn: its events are `call/<actor>/1/<index>`.
TURN = 1


@dataclass(frozen=True)
class _Log:
    """One parsed log file, the records of one actor. `lines` holds the line of each record.

    `turn` is the number of the turn of the actor that the file holds. `rank` orders the
    files that hold copies of one call: the first file keeps the call. `calls` holds the
    calls that are events of this actor, with their index in the file.
    """

    actor_id: str
    file: str
    lines: tuple[int, ...]
    stream: StreamTurn
    rank: tuple[Any, ...]
    turn: int = TURN
    calls: list[tuple[int, StreamCall]] = field(default_factory=list)
    ignored: dict[str, int] = field(default_factory=dict)


def _parse_file(
    adapter: str,
    kind: Callable[[Mapping[str, Any]], str],
    parse: Callable[[Iterable[Mapping[str, Any]]], StreamTurn],
    path: Path,
) -> tuple[tuple[int, ...], list[Mapping[str, Any]], StreamTurn]:
    """Read and parse one log file, and stop at the first record that the parser cannot read."""
    numbered = list(read_records(path))
    lines = tuple(number for number, _ in numbered)
    file_records: list[Mapping[str, Any]] = [record for _, record in numbered]
    stream = parse(file_records)
    stop_at_problem(adapter, kind, path, lines, file_records, stream)
    return lines, file_records, stream


def _unread_files(location: Path, read: Iterable[Path]) -> int:
    """Count the files under `location` that are not among `read`."""
    taken = set(read)
    return sum(1 for path in location.rglob("*") if path.is_file() and path not in taken)


def _bundle(
    adapter: str,
    logs: Sequence[_Log],
    actors: Sequence[Actor],
    *,
    run_id: str,
    source_uri: str,
    harness: str,
    cwd: tuple[str | None, str | None],
    attributes: dict[str, Any],
) -> RunBundle:
    """Build the run of the actors and of the calls that their logs keep."""
    extractor = f"{adapter}.log"
    pending: list[PendingEvent] = []
    for log in logs:
        count = len(log.stream.calls)
        for index, call in log.calls:
            pending.append(
                call_event(
                    call,
                    actor_id=log.actor_id,
                    turn=log.turn,
                    index=index,
                    span=call_span(
                        call, index, count, start=None, seconds=None, end=log.stream.last_logged
                    ),
                    source=f"{log.file}#{log.lines[call.position]}",
                    harness=harness,
                    shared_path_prefixes=SHARED_PATH_PREFIXES,
                    extractor=extractor,
                )
            )
    ordered = in_time_order(pending)
    events, footprints = records(ordered, run_id, source_uri)
    times = [item.ts for item in ordered if item.ts is not None]
    directory, evidence = cwd
    return RunBundle(
        run=Run(
            run_id=run_id,
            adapter=adapter,
            source_uri=source_uri,
            started_at=min(times) if times else None,
            shared_path_prefixes=SHARED_PATH_PREFIXES,
            shell_cwd=directory,
            attributes={
                **attributes,
                "agents": len(actors),
                "cwd_evidence": evidence,
            },
        ),
        actors=tuple(actors),
        events=tuple(events),
        footprints=tuple(footprints),
        annotations=tuple(
            Annotation(
                run_id=run_id,
                subject_kind=SubjectKind.ACTOR,
                subject_id=actor.actor_id,
                label=LABEL_IGNORED,
                value=count_ignored(log.ignored for log in logs if log.actor_id == actor.actor_id),
                source=extractor,
            )
            for actor in actors
        ),
    )


def _event_id(actor_id: str, index: int) -> str:
    """The id that `call_event` gives call `index` of the log of an actor."""
    return f"call/{actor_id}/{TURN}/{index}"


def _directory(location: Path) -> None:
    if not location.is_dir():
        raise FileNotFoundError(f"{location} is not a directory")


class ClaudeCodeSessionAdapter:
    """Read a project directory of Claude Code session logs. See the module docstring."""

    name = "claude-code-session"

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        _directory(location)
        logs: list[_Log] = []
        sessions: dict[str, list[_Log]] = {}
        read: list[Path] = []
        for session_path, session in _log_files(location):
            if session in sessions:
                raise ValueError(f"{location} holds more than one log of session {session!r}")
            subagents = [
                (path, name.removeprefix(SUBAGENT_PREFIX))
                for path, name in _log_files(location / session / SUBAGENT_FOLDER)
                if name.startswith(SUBAGENT_PREFIX)
            ]
            group = [self._log(location, session, session_path, None)]
            group.extend(self._log(location, session, path, agent) for path, agent in subagents)
            sessions[session] = group
            logs.extend(group)
            read.extend([session_path, *(path for path, _ in subagents)])
        if not logs:
            raise ValueError(f"{location} holds no Claude Code session logs (<session>.jsonl)")
        copies = _keep_first_copies(logs)
        actors = [actor for group in sessions.values() for actor in self._actors(run_id, group)]
        return _bundle(
            self.name,
            logs,
            actors,
            run_id=run_id,
            source_uri=source_uri,
            harness=claude_code.FORMAT.name,
            cwd=CwdEvidence().decide(
                (
                    CWD_FROM_SESSION_LOGS,
                    {
                        log.stream.cwd
                        for log in logs
                        if log.stream.cwd is not None and log.actor_id in sessions
                    },
                )
            ),
            attributes={
                "sessions": len(sessions),
                "subagents": len(logs) - len(sessions),
                "copied_calls": copies,
                "unread_files": _unread_files(location, read),
            },
        )

    def _log(self, location: Path, session: str, path: Path, agent: str | None) -> _Log:
        """Parse the log of a session, or of its subagent `agent`."""
        lines, file_records, stream = _parse_file(
            self.name, claude_code.record_kind, claude_code.parse_claude_code_session, path
        )
        actor_id = session if agent is None else f"{session}/{agent}"
        times = [
            time
            for record in file_records
            if (time := claude_code.timestamp(record.get("timestamp"))) is not None
        ]
        # A file without a time comes after the files with one.
        earliest = min(times).timestamp() if times else math.inf
        relative = path.relative_to(location).as_posix()
        return _Log(actor_id, relative, lines, stream, rank=(agent is not None, earliest, relative))

    def _actors(self, run_id: str, group: Sequence[_Log]) -> Iterator[Actor]:
        """The actors of one session: the session first, then its subagents."""
        session = group[0].actor_id
        starts = {
            call.started_agent: (log.actor_id, _event_id(log.actor_id, index))
            for log in group
            for index, call in log.calls
            if call.started_agent is not None
        }
        for log in group:
            agent = log.actor_id.removeprefix(f"{session}/")
            parent, started_by = starts.get(agent, (session, None))
            is_session = log.actor_id == session
            yield Actor(
                run_id=run_id,
                actor_id=log.actor_id,
                kind=ActorKind.AGENT,
                model=log.stream.model,
                harness=claude_code.FORMAT.name,
                parent_actor_id=None if is_session else parent,
                shell_cwd_carries_over=True,
                attributes={"file": log.file, "session": log.stream.session}
                | ({} if is_session else {"started_by": started_by}),
            )


class CodexSessionAdapter:
    """Read a directory of Codex rollout files. See the module docstring."""

    name = "codex-session"

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        _directory(location)
        paths: list[Path] = sorted(
            (
                path
                for path in location.rglob(f"{ROLLOUT_PREFIX}*")
                if path.is_file() and log_name(path.name) is not None
            ),
            key=lambda path: natural_key(path.relative_to(location).as_posix()),
        )
        if not paths:
            raise ValueError(f"{location} holds no Codex rollout files (rollout-*.jsonl)")
        threads: dict[str, list[_Log]] = {}
        for path in paths:
            lines, _, stream = _parse_file(
                self.name, codex_session.record_kind, codex_session.parse_codex_session, path
            )
            if stream.session is None:
                raise ValueError(f"{path}: a Codex rollout must begin with a session_meta record")
            if codex_session.predates_items(stream):
                raise ValueError(
                    f"{path}: this rollout logs its commands as function calls, the form of "
                    "older Codex versions, which the adapter does not read"
                )
            pages = threads.setdefault(stream.session, [])
            relative = path.relative_to(location).as_posix()
            log = _Log(stream.session, relative, lines, stream, (relative,), len(pages) + 1)
            log.calls.extend(enumerate(stream.calls))
            log.ignored.update(stream.ignored)
            pages.append(log)
        logs = [log for pages in threads.values() for log in pages]
        actors = [self._actor(run_id, pages, threads) for pages in threads.values()]
        return _bundle(
            self.name,
            logs,
            actors,
            run_id=run_id,
            source_uri=source_uri,
            harness=codex_exec.FORMAT.name,
            cwd=CwdEvidence().decide(
                (CWD_FROM_ROLLOUTS, {log.stream.cwd for log in logs if log.stream.cwd})
            ),
            attributes={
                "threads": len(threads),
                "files": len(paths),
                "unread_files": _unread_files(location, paths),
            },
        )

    def _actor(self, run_id: str, pages: Sequence[_Log], threads: Mapping[str, Any]) -> Actor:
        """The actor of one thread, from its pages."""
        thread = pages[0].actor_id
        parents = distinct(log.stream.parent_session for log in pages)
        if len(parents) > 1:
            raise ValueError(
                f"the pages {', '.join(log.file for log in pages)} of thread {thread!r} "
                f"name different parent threads: {', '.join(parents)}"
            )
        call_ids = [call.call_id for log in pages for call in log.stream.calls]
        if len(set(call_ids)) < len(call_ids):
            raise ValueError(
                f"the pages {', '.join(log.file for log in pages)} of thread {thread!r} "
                "hold the same item more than once: is one file a copy of another?"
            )
        models = distinct(model for log in pages for model in log.stream.models)
        parent = parents[0] if parents else None
        return Actor(
            run_id=run_id,
            actor_id=thread,
            kind=ActorKind.AGENT,
            model=models[0] if len(models) == 1 else None,
            harness=codex_exec.FORMAT.name,
            parent_actor_id=parent if parent in threads else None,
            attributes={"files": [log.file for log in pages], "parent_thread": parent},
        )


def _keep_first_copies(logs: Sequence[_Log]) -> int:
    """Give each call to the first log that holds it, count the others under `COPIED_CALL`
    and the ignored records of the parser, and return the number of copies."""
    owner: dict[str, _Log] = {}
    for log in sorted(logs, key=lambda item: item.rank):
        for call in log.stream.calls:
            if call.call_id is not None:
                owner.setdefault(call.call_id, log)
    copies = 0
    for log in logs:
        log.ignored.update(log.stream.ignored)
        for index, call in enumerate(log.stream.calls):
            if call.call_id is None or owner[call.call_id] is log:
                log.calls.append((index, call))
            else:
                log.ignored[COPIED_CALL] = log.ignored.get(COPIED_CALL, 0) + 1
                copies += 1
    return copies


def _log_files(directory: Path) -> list[tuple[Path, str]]:
    """Return each log file directly in a directory with its name without the suffix, in the
    natural order of the names. A directory that does not exist holds none."""
    if not directory.is_dir():
        return []
    found = [
        (path, name)
        for path in directory.iterdir()
        if path.is_file() and not path.name.startswith(".")
        if (name := log_name(path.name)) is not None
    ]
    return sorted(found, key=lambda item: natural_key(item[0].name))
