"""Parsers for Claude Code logs: `stream-json` output and the session logs.

`parse_claude_code` reads `stream-json` output. The records it reads:

- `system` with subtype `init` gives `cwd`, `model` and `session_id`. A turn can hold more
  than one `init` record; a later one reports the directory at that moment.
- `assistant` gives `timestamp` and `message.content`, a list of blocks. A `tool_use` block
  is one tool call with `id`, `name` and `input`.
- `user` gives `timestamp` and `message.content` with `tool_result` blocks. Each names its
  call through `tool_use_id`. `is_error` is true for a failed call and can be absent for a
  success. The time of the record is the time at which the call had ended.

The parser ignores the records of the other kinds that the format has: `result`,
`stream_event`, `rate_limit_event`, `tool_progress`, `auth_status`, and `system` records of
any subtype but `init`. The kind of a `system` record is `system/<subtype>`. A record of any
other type is unknown. A `tool_result` block whose call the turn does not hold is counted
among the ignored as `tool_result without its call`. The tool calls of a subagent are in the
same stream, in records with a `parent_tool_use_id`. They are calls of the turn like the
others.

`FORMAT` begins a turn at each `init` record. Claude Code prints one when a run starts,
and again when the same session takes up a new query, such as after a background task.

`parse_claude_code_session` reads one session log: the file `<session>.jsonl` that Claude
Code writes for each session in `~/.claude/projects/<project>/`, or the file
`<session>/subagents/agent-<id>.jsonl` of one subagent of the session. The whole file is
one turn. The parser reads the `assistant` and `user` records as above, and each of them
must also hold `timestamp`, a time with a UTC offset, and `cwd`, an absolute path: a record
without them is malformed. It ignores the records of every other kind, which the format
has many of and changes often, and counts them by kind. `cwd` is the directory that Claude
Code keeps as the directory of the shell when it writes the record. A relative file path
of a call is resolved against the `cwd` of its record. The turn starts in the `cwd` of its
first record, its session is the first `sessionId`, and its model is the one model that the
`assistant` records name in `message.model`, or None when they name several. The name
`<synthetic>` does not count: Claude Code gives it to the messages that it writes itself.

Claude Code runs each Bash command in a new shell that starts in the directory that it
keeps, and keeps the directory in which a command ends when the command succeeds. So the
record of a Bash call names the directory in which the command started, when the record
was written after every earlier call of the file had ended: that directory is the
`StreamCall.shell_cwd` of the call. A record that was written while an earlier call still
ran, such as the record of the second call of one message, can name the directory from
before that call: such a call has no `shell_cwd`. The adapter `claude-code-session` in
`fieldkit.adapters.sessions` gives the evidence for this from real logs.

The `toolUseResult.agentId` of a session `user` record with one `tool_result` block names
the subagent that the call started: `StreamCall.started_agent`.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from enum import Enum, auto
from typing import Any

from fieldkit.model import Effect
from fieldkit.streams import (
    StreamCall,
    StreamEffect,
    StreamFormat,
    StreamTurn,
    file_effect,
    network_effect,
    normalise_path,
    unwrap_shell_command,
    web_search_effect,
)

SHELL_TOOLS = frozenset({"Bash"})
READ_TOOLS = frozenset({"Read"})
WRITE_TOOLS = frozenset({"Write", "Edit", "MultiEdit", "NotebookEdit"})
FETCH_TOOL = "WebFetch"
SEARCH_TOOL = "WebSearch"
PATH_KEYS = ("file_path", "notebook_path")
ERROR_STATUS = 1
SYSTEM = "system"
INIT = "system/init"
UNPAIRED_RESULT = "tool_result without its call"
SYNTHETIC_MODEL = "<synthetic>"
MESSAGE_TYPES = frozenset({"assistant", "user"})
KNOWN_TYPES = frozenset(
    {
        SYSTEM,
        *MESSAGE_TYPES,
        "result",
        "stream_event",
        "rate_limit_event",
        "tool_progress",
        "auth_status",
    }
)


class _Taken(Enum):
    READ = auto()
    IGNORED = auto()
    MALFORMED = auto()
    UNKNOWN = auto()


@dataclass(frozen=True)
class _ToolUse:
    use_id: str
    name: str
    arguments: dict[str, Any]
    ts: datetime | None
    cwd: str | None
    position: int


@dataclass
class _State:
    # True for a session log, False for stream-json output.
    session_log: bool
    turn_cwd: str | None = None
    cwd: str | None = None
    model: str | None = None
    session: str | None = None
    last_logged: datetime | None = None
    initialised: bool = False
    uses: dict[str, _ToolUse] = field(default_factory=dict)
    failed: dict[str, bool] = field(default_factory=dict)
    ended: dict[str, datetime] = field(default_factory=dict)
    # Session logs: the models that the records name, in order, and the agent each call started.
    models: dict[str, None] = field(default_factory=dict)
    started: dict[str, str] = field(default_factory=dict)


def parse_claude_code(records: Iterable[Mapping[str, Any]]) -> StreamTurn:
    """Return the tool calls of one Claude Code `stream-json` turn.

    Each `tool_use` block is paired with its `tool_result` block by id. A relative file path
    is resolved against the directory of the latest `init` record before the call.
    """
    return _parse(records, _State(session_log=False))


def parse_claude_code_session(records: Iterable[Mapping[str, Any]]) -> StreamTurn:
    """Return the tool calls of one Claude Code session log, read as one turn.

    Each `tool_use` block is paired with its `tool_result` block by id. A relative file path
    is resolved against the `cwd` of the record of the call.
    """
    return _parse(records, _State(session_log=True))


def _parse(records: Iterable[Mapping[str, Any]], state: _State) -> StreamTurn:
    malformed: list[int] = []
    unknown: list[int] = []
    ignored: dict[str, int] = {}
    for position, record in enumerate(records):
        taken = _consume(record, position, state)
        if taken is _Taken.MALFORMED:
            malformed.append(position)
        elif taken is _Taken.UNKNOWN:
            unknown.append(position)
        elif taken is _Taken.IGNORED:
            kind = record_kind(record)
            ignored[kind] = ignored.get(kind, 0) + 1
    unpaired = sum(1 for use_id in state.failed if use_id not in state.uses)
    if unpaired:
        ignored[UNPAIRED_RESULT] = unpaired
    shell_cwds = _shell_cwds(state) if state.session_log else {}
    if state.session_log:
        state.model = next(iter(state.models)) if len(state.models) == 1 else None
    return StreamTurn(
        cwd=state.turn_cwd,
        model=state.model,
        calls=tuple(
            _call(
                use,
                state.failed.get(use_id),
                state.ended.get(use_id),
                shell_cwd=shell_cwds.get(use_id),
                started_agent=state.started.get(use_id),
            )
            for use_id, use in state.uses.items()
        ),
        malformed=tuple(malformed),
        unknown=tuple(unknown),
        ignored=ignored,
        session=state.session,
        last_logged=state.last_logged,
        models=tuple(state.models),
    )


def record_kind(record: Mapping[str, Any]) -> str:
    """Name the kind of a record: its `type`, or `system/<subtype>` for a `system` record.
    A record without a type has the empty kind."""
    kind = record.get("type")
    if not isinstance(kind, str):
        return ""
    subtype = record.get("subtype")
    return f"{kind}/{subtype}" if kind == SYSTEM and isinstance(subtype, str) else kind


def _consume(record: object, position: int, state: _State) -> _Taken:
    """Take one record into the state, and say what became of it."""
    if not isinstance(record, Mapping):
        return _Taken.MALFORMED
    kind = record.get("type")
    if not isinstance(kind, str):
        return _Taken.MALFORMED
    if not state.session_log and kind == SYSTEM and record.get("subtype") == "init":
        _initialise(record, state)
        return _Taken.READ
    if kind not in MESSAGE_TYPES:
        return _Taken.IGNORED if state.session_log or kind in KNOWN_TYPES else _Taken.UNKNOWN
    message = record.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    ts = timestamp(record.get("timestamp"))
    if state.session_log and not _take_session_record(record, ts, state):
        return _Taken.MALFORMED
    if kind == "user" and isinstance(content, str):
        return _Taken.READ
    if not isinstance(content, list):
        return _Taken.MALFORMED
    if ts is not None and (state.last_logged is None or ts > state.last_logged):
        state.last_logged = ts
    well_formed = True
    for block in content:
        if kind == "assistant":
            taken = _take_tool_use(block, ts, position, state)
        else:
            taken = _take_tool_result(block, ts, state)
        well_formed = well_formed and taken
    if state.session_log and kind == "user" and well_formed:
        well_formed = _take_started_agent(record, content, state)
    return _Taken.READ if well_formed else _Taken.MALFORMED


def _take_session_record(record: Mapping[str, Any], ts: datetime | None, state: _State) -> bool:
    """Take the time, the directory, the session and the model of a session log record.
    Return False when the record lacks its time or its directory."""
    cwd = record.get("cwd")
    if ts is None or not isinstance(cwd, str) or not cwd.startswith("/"):
        return False
    state.cwd = normalise_path(cwd)
    if state.turn_cwd is None:
        state.turn_cwd = state.cwd
    session = record.get("sessionId")
    if state.session is None and isinstance(session, str) and session:
        state.session = session
    message = record["message"] if isinstance(record.get("message"), Mapping) else {}
    model = message.get("model")
    if isinstance(model, str) and model and model != SYNTHETIC_MODEL:
        state.models.setdefault(model)
    return True


def _take_started_agent(record: Mapping[str, Any], content: list[Any], state: _State) -> bool:
    """Take the agent that the call of a `user` record with one `tool_result` started.
    Return False when the record names the agent with a value that is not a string."""
    result = record.get("toolUseResult")
    if not isinstance(result, Mapping) or "agentId" not in result:
        return True
    agent = result["agentId"]
    if not isinstance(agent, str) or not agent:
        return False
    use_ids = [block["tool_use_id"] for block in content if block.get("type") == "tool_result"]
    if len(use_ids) == 1:
        state.started[use_ids[0]] = agent
    return True


def _shell_cwds(state: _State) -> dict[str, str]:
    """Return the directory of each Bash call of a session log whose record was written after
    every earlier call of the log had ended. A call without a result never ended."""
    directories: dict[str, str] = {}
    latest_end: datetime | None = None
    running = False
    for use_id, use in state.uses.items():
        written_after = use.ts is not None and (latest_end is None or latest_end <= use.ts)
        if written_after and not running and use.name in SHELL_TOOLS and use.cwd is not None:
            directories[use_id] = use.cwd
        ended = state.ended.get(use_id)
        if ended is None:
            running = True
        elif latest_end is None or ended > latest_end:
            latest_end = ended
    return directories


def _initialise(record: Mapping[str, Any], state: _State) -> None:
    cwd = record.get("cwd")
    state.cwd = cwd if isinstance(cwd, str) and cwd else None
    if state.initialised:
        return
    state.initialised = True
    state.turn_cwd = state.cwd
    model = record.get("model")
    state.model = model if isinstance(model, str) and model else None
    session = record.get("session_id")
    state.session = session if isinstance(session, str) and session else None


def _take_tool_use(block: object, ts: datetime | None, position: int, state: _State) -> bool:
    if not isinstance(block, Mapping):
        return False
    if block.get("type") != "tool_use":
        return True
    use_id, name, arguments = block.get("id"), block.get("name"), block.get("input")
    if not isinstance(use_id, str) or not isinstance(name, str) or not name:
        return False
    if not isinstance(arguments, Mapping):
        return False
    # A tool call has one id. A second record with the same id repeats the call.
    state.uses.setdefault(use_id, _ToolUse(use_id, name, dict(arguments), ts, state.cwd, position))
    return True


def _take_tool_result(block: object, ts: datetime | None, state: _State) -> bool:
    if not isinstance(block, Mapping):
        return False
    if block.get("type") != "tool_result":
        return True
    use_id = block.get("tool_use_id")
    if not isinstance(use_id, str):
        return False
    state.failed[use_id] = bool(block.get("is_error", False))
    if ts is not None:
        # A second record with the same id repeats the result: the call ended at the first.
        state.ended.setdefault(use_id, ts)
    return True


def timestamp(value: object) -> datetime | None:
    """Parse an ISO 8601 time. A time without a UTC offset is not usable and gives None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _call(
    use: _ToolUse,
    failed: bool | None,
    ended: datetime | None,
    *,
    shell_cwd: str | None,
    started_agent: str | None,
) -> StreamCall:
    command = use.arguments.get("command") if use.name in SHELL_TOOLS else None
    return StreamCall(
        operation=use.name,
        arguments=use.arguments,
        command=unwrap_shell_command(command) if isinstance(command, str) else None,
        status=None if failed is None else ERROR_STATUS if failed else 0,
        ts=use.ts,
        ended=ended,
        effects=() if failed else _effects(use),
        position=use.position,
        call_id=use.use_id,
        shell_cwd=shell_cwd,
        started_agent=started_agent,
    )


def _effects(use: _ToolUse) -> tuple[StreamEffect, ...]:
    if use.name in READ_TOOLS:
        effect = _path_effect(use, Effect.READ)
    elif use.name in WRITE_TOOLS:
        effect = _path_effect(use, Effect.WRITE)
    elif use.name == FETCH_TOOL:
        effect = network_effect(use.arguments.get("url"))
    elif use.name == SEARCH_TOOL:
        effect = web_search_effect()
    else:
        effect = None
    return () if effect is None else (effect,)


def _path_effect(use: _ToolUse, effect: Effect) -> StreamEffect | None:
    for key in PATH_KEYS:
        if key in use.arguments:
            return file_effect(use.arguments[key], effect, use.cwd)
    return None


FORMAT = StreamFormat(name="claude-code", parse=parse_claude_code, kind=record_kind, starts=(INIT,))
