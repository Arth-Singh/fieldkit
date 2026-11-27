"""Parser for Claude Code `stream-json` logs.

The records the parser reads:

- `system` with subtype `init` gives `cwd` and `model`. A turn can hold more than one
  `init` record; a later one reports the directory at that moment.
- `assistant` gives `timestamp` and `message.content`, a list of blocks. A `tool_use` block
  is one tool call with `id`, `name` and `input`.
- `user` gives `timestamp` and `message.content` with `tool_result` blocks. Each names its
  call through `tool_use_id`. `is_error` is true for a failed call and can be absent for a
  success. The time of the record is the time at which the call had ended.

All other record types are ignored. The tool calls of a subagent are in the same stream,
in records with a `parent_tool_use_id`. They are calls of the turn like the others.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from fieldkit.model import Effect
from fieldkit.streams import (
    StreamCall,
    StreamEffect,
    StreamTurn,
    file_effect,
    network_effect,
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


@dataclass(frozen=True)
class _ToolUse:
    name: str
    arguments: dict[str, Any]
    ts: datetime | None
    cwd: str | None


@dataclass
class _State:
    turn_cwd: str | None = None
    cwd: str | None = None
    model: str | None = None
    initialised: bool = False
    uses: dict[str, _ToolUse] = field(default_factory=dict)
    failed: dict[str, bool] = field(default_factory=dict)
    ended: dict[str, datetime] = field(default_factory=dict)


def parse_claude_code(records: Iterable[Mapping[str, Any]]) -> StreamTurn:
    """Return the tool calls of one Claude Code turn.

    Each `tool_use` block is paired with its `tool_result` block by id. A relative file path
    is resolved against the directory of the latest `init` record before the call.
    """
    state = _State()
    malformed = 0
    for record in records:
        if not _consume(record, state):
            malformed += 1
    return StreamTurn(
        cwd=state.turn_cwd,
        model=state.model,
        calls=tuple(
            _call(use, state.failed.get(use_id), state.ended.get(use_id))
            for use_id, use in state.uses.items()
        ),
        malformed=malformed,
    )


def _consume(record: object, state: _State) -> bool:
    """Take one record into the state. Returns False when the record is malformed."""
    if not isinstance(record, Mapping):
        return False
    kind = record.get("type")
    if not isinstance(kind, str):
        return False
    if kind == "system" and record.get("subtype") == "init":
        _initialise(record, state)
        return True
    if kind not in ("assistant", "user"):
        return True
    message = record.get("message")
    content = message.get("content") if isinstance(message, Mapping) else None
    if kind == "user" and isinstance(content, str):
        return True
    if not isinstance(content, list):
        return False
    ts = _timestamp(record.get("timestamp"))
    well_formed = True
    for block in content:
        if kind == "assistant":
            taken = _take_tool_use(block, ts, state)
        else:
            taken = _take_tool_result(block, ts, state)
        well_formed = well_formed and taken
    return well_formed


def _initialise(record: Mapping[str, Any], state: _State) -> None:
    cwd = record.get("cwd")
    state.cwd = cwd if isinstance(cwd, str) and cwd else None
    if state.initialised:
        return
    state.initialised = True
    state.turn_cwd = state.cwd
    model = record.get("model")
    state.model = model if isinstance(model, str) and model else None


def _take_tool_use(block: object, ts: datetime | None, state: _State) -> bool:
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
    state.uses.setdefault(use_id, _ToolUse(name, dict(arguments), ts, state.cwd))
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


def _timestamp(value: object) -> datetime | None:
    """Parse an ISO 8601 time. A time without a UTC offset is not usable and gives None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo is not None else None


def _call(use: _ToolUse, failed: bool | None, ended: datetime | None) -> StreamCall:
    command = use.arguments.get("command") if use.name in SHELL_TOOLS else None
    return StreamCall(
        operation=use.name,
        arguments=use.arguments,
        command=unwrap_shell_command(command) if isinstance(command, str) else None,
        status=None if failed is None else ERROR_STATUS if failed else 0,
        ts=use.ts,
        ended=ended,
        effects=() if failed else _effects(use),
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
