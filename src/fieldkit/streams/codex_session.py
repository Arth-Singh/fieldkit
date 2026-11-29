"""Parser for the rollout files that Codex writes for each thread.

Codex writes one file per thread under `~/.codex/sessions/YYYY/MM/DD/`, named
`rollout-<time>-<thread id>.jsonl`. Each line is a record with `timestamp`, `type` and
`payload`. The parser reads one file as one turn:

- The first `session_meta` record names the thread: `payload.id`, the directory in which it
  started (`payload.cwd`, an absolute path) and, for a subagent, the thread that started it
  (`payload.parent_thread_id`). A later `session_meta` record describes another thread,
  such as the parent of a subagent, and is ignored.
- `turn_context` names the model of a turn in `payload.model`. The model of the file is the
  one model that these records name, or None when they name several.
- An `event_msg` record whose payload has the type `item_completed` holds one item that
  ended, in `payload.item` with `id` and `type`, and the times at which the item began and
  ended in `payload.started_at_ms` and `payload.completed_at_ms`, milliseconds since the
  epoch. The item types:

  - `CommandExecution`: one shell command. `command` is its argument vector, `cwd` the
    directory in which it ran as a `file://` URI, `exit_code` and `status`. Codex starts
    each command in a new process in `cwd`, so `cwd` is the `StreamCall.shell_cwd` of the
    call.
  - `FileChange`: the changes of one patch. `changes` maps each absolute path to a change
    with a `type`, `add`, `update` or `delete`, and an optional `move_path`, the new path of
    a moved file.
  - `Extension` of the kind `web.search`: a web search. An `openPage` or `findInPage`
    action names the `url` that it fetched.
  - `ImageView`: `path`, the `file://` URI of the image that it read.
  - `Reasoning`, `AgentMessage`, `UserMessage` and `ContextCompaction` are not tool calls.

  An item of any other type, such as `McpToolCall`, is a call without effects. A call
  whose item reports a failure has no effects.

The arguments of a call are the fields of its item without `id`, `type` and the fields that
hold the result. The parser ignores every other record and counts it by kind: the type of
the record and the type of its payload, `<type>:<payload type>`, or the type alone when the
payload has none. It counts an item that is not a tool call as `item:<item type>`. These
records are malformed: one that is not a JSON object with a string `type`, a first
`session_meta` without its id or directory, a `turn_context` whose model is not a string,
and an item record that lacks a key that it needs or has a value of the wrong type, such as
a change of a type that the parser does not know, a time that is no date or an exit code
outside `fieldkit.model.STATUS_RANGE`.

Older versions of Codex logged commands as function calls in `response_item` records, not
as items. `predates_items` tells such a file, so that a caller can stop and not read a file
in which it finds no commands.
"""

from __future__ import annotations

import posixpath
import shlex
from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import UTC, datetime
from typing import Any, TypeGuard
from urllib.parse import unquote, urlsplit

from fieldkit.model import STATUS_RANGE, Effect
from fieldkit.streams import (
    COMMAND_FLAGS,
    SHELL_NAMES,
    StreamCall,
    StreamEffect,
    StreamTurn,
    file_effect,
    network_effect,
    normalise_path,
    web_search_effect,
)
from fieldkit.streams.codex_exec import CHANGE_EFFECTS, item_status

SESSION_META = "session_meta"
TURN_CONTEXT = "turn_context"
EVENT_MSG = "event_msg"
ITEM_COMPLETED = "item_completed"
COMMAND_EXECUTION = "CommandExecution"
FILE_CHANGE = "FileChange"
EXTENSION = "Extension"
IMAGE_VIEW = "ImageView"
WEB_SEARCH_KIND = "web.search"
FETCH_ACTIONS = frozenset({"openPage", "findInPage"})
NOT_CALLS = frozenset({"Reasoning", "AgentMessage", "UserMessage", "ContextCompaction"})
ITEM_PREFIX = "item:"
TOOL_CALL_RECORDS = frozenset(
    {
        "response_item:function_call",
        "response_item:custom_tool_call",
        "response_item:local_shell_call",
    }
)
IDENTITY_FIELDS = frozenset({"id", "type"})
RESULT_FIELDS = frozenset(
    {"aggregated_output", "exit_code", "status", "duration", "durationMs", "stdout", "stderr"}
    | {"results", "result", "error", "failure"}
)
FILE_URI_SCHEME = "file"


@dataclass
class _State:
    thread: str | None = None
    cwd: str | None = None
    parent: str | None = None
    models: dict[str, None] = field(default_factory=dict)
    calls: list[StreamCall] = field(default_factory=list)
    malformed: list[int] = field(default_factory=list)
    ignored: dict[str, int] = field(default_factory=dict)

    def ignore(self, kind: str) -> None:
        self.ignored[kind] = self.ignored.get(kind, 0) + 1


def parse_codex_session(records: Iterable[Mapping[str, Any]]) -> StreamTurn:
    """Return the tool calls of one Codex rollout file, in the order of their records."""
    state = _State()
    for position, record in enumerate(records):
        if not _consume(record, position, state):
            state.malformed.append(position)
    return StreamTurn(
        cwd=state.cwd,
        model=next(iter(state.models)) if len(state.models) == 1 else None,
        calls=tuple(state.calls),
        malformed=tuple(state.malformed),
        ignored=state.ignored,
        session=state.thread,
        parent_session=state.parent,
        models=tuple(state.models),
    )


def record_kind(record: Mapping[str, Any]) -> str:
    """Name the kind of a record: `<type>:<payload type>`, or the type alone when the payload
    has no type. A record without a type has the empty kind."""
    kind = record.get("type")
    if not isinstance(kind, str):
        return ""
    payload = record.get("payload")
    payload_type = payload.get("type") if isinstance(payload, Mapping) else None
    return f"{kind}:{payload_type}" if isinstance(payload_type, str) else kind


def predates_items(stream: StreamTurn) -> bool:
    """True when a parsed file holds tool calls among its `response_item` records but no
    item record at all: Codex logged its commands in a form that the parser does not read."""
    tool_records = sum(stream.ignored.get(kind, 0) for kind in TOOL_CALL_RECORDS)
    items = len(stream.calls) + sum(
        count for kind, count in stream.ignored.items() if kind.startswith(ITEM_PREFIX)
    )
    return tool_records > 0 and items == 0


def _consume(record: object, position: int, state: _State) -> bool:
    """Take one record into the state. Return False when it is malformed."""
    if not isinstance(record, Mapping) or not isinstance(record.get("type"), str):
        return False
    kind = record["type"]
    payload = record.get("payload")
    if kind == SESSION_META and state.thread is None:
        return _take_meta(payload, state)
    if kind == TURN_CONTEXT:
        return _take_turn_context(payload, state)
    if kind == EVENT_MSG and isinstance(payload, Mapping) and payload.get("type") == ITEM_COMPLETED:
        return _take_item(payload, position, state)
    state.ignore(record_kind(record))
    return True


def _take_meta(payload: object, state: _State) -> bool:
    if not isinstance(payload, Mapping):
        return False
    thread, cwd, parent = payload.get("id"), payload.get("cwd"), payload.get("parent_thread_id")
    if not isinstance(thread, str) or not thread or not isinstance(cwd, str):
        return False
    if not cwd.startswith("/") or (parent is not None and not isinstance(parent, str)):
        return False
    state.thread, state.cwd, state.parent = thread, normalise_path(cwd), parent or None
    return True


def _take_turn_context(payload: object, state: _State) -> bool:
    if not isinstance(payload, Mapping):
        return False
    model = payload.get("model")
    if model is not None and not isinstance(model, str):
        return False
    if model:
        state.models.setdefault(model)
    return True


def _take_item(payload: Mapping[str, Any], position: int, state: _State) -> bool:
    item = payload.get("item")
    started, completed = _time(payload.get("started_at_ms")), _time(payload.get("completed_at_ms"))
    if not isinstance(item, Mapping) or started is None or completed is None:
        return False
    item_id, kind = item.get("id"), item.get("type")
    if not isinstance(item_id, str) or not item_id or not isinstance(kind, str) or not kind:
        return False
    if kind in NOT_CALLS:
        state.ignore(f"{ITEM_PREFIX}{kind}")
        return True
    effects = _effects(kind, item)
    if effects is None:
        return False
    shell_cwd = _uri_path(item.get("cwd")) if kind == COMMAND_EXECUTION else None
    command = _command_text(item.get("command")) if kind == COMMAND_EXECUTION else None
    if kind == COMMAND_EXECUTION and (shell_cwd is None or command is None):
        return False
    reported = item_status(item)
    # An item that completed without a state of its own did not report a failure.
    status = 0 if reported is None else reported
    state.calls.append(
        StreamCall(
            operation=kind,
            arguments={
                key: value
                for key, value in item.items()
                if key not in IDENTITY_FIELDS and key not in RESULT_FIELDS
            },
            command=command,
            status=status,
            ts=started,
            ended=completed,
            effects=effects if status == 0 else (),
            position=position,
            call_id=item_id,
            shell_cwd=shell_cwd,
        )
    )
    return True


def _effects(kind: str, item: Mapping[str, Any]) -> tuple[StreamEffect, ...] | None:
    """Return the effects that an item states, or None when the item is malformed."""
    if not _status_fields_well_formed(item):
        return None
    effects: list[StreamEffect | None] = []
    if kind == FILE_CHANGE:
        changes = item.get("changes")
        if not isinstance(changes, Mapping):
            return None
        for path, change in changes.items():
            change_effects = _change_effects(path, change)
            if change_effects is None:
                return None
            effects.extend(change_effects)
    elif kind == EXTENSION:
        extension = item.get("kind")
        if not isinstance(extension, str):
            return None
        if extension == WEB_SEARCH_KIND:
            effects.append(web_search_effect())
            action = item.get("action")
            if isinstance(action, Mapping) and action.get("type") in FETCH_ACTIONS:
                effects.append(network_effect(action.get("url")))
    elif kind == IMAGE_VIEW:
        path = _uri_path(item.get("path"))
        if path is None:
            return None
        effects.append(file_effect(path, Effect.READ, None))
    return tuple(dict.fromkeys(effect for effect in effects if effect is not None))


def _status_fields_well_formed(item: Mapping[str, Any]) -> bool:
    exit_code, state = item.get("exit_code"), item.get("status")
    if exit_code is not None and (not _is_int(exit_code) or exit_code not in STATUS_RANGE):
        return False
    return state is None or isinstance(state, str)


def _change_effects(path: str, change: object) -> list[StreamEffect | None] | None:
    """Return the effects of one change of a patch, or None when it is malformed."""
    if not isinstance(change, Mapping):
        return None
    kind, moved_to = change.get("type"), change.get("move_path")
    effect = CHANGE_EFFECTS.get(kind) if isinstance(kind, str) else None
    if effect is None or (moved_to is not None and not isinstance(moved_to, str)):
        return None
    if moved_to:
        return [
            file_effect(path, Effect.DELETE, None),
            file_effect(moved_to, Effect.WRITE, None),
        ]
    return [file_effect(path, effect, None)]


def _command_text(argv: object) -> str | None:
    """Return the shell command of an argument vector, or None when it is not one.

    `<shell> -lc <script>` runs the script as it stands, so the script is the command.
    Another vector is joined into one command with the quoting that the shell reads back.
    """
    if not isinstance(argv, list) or not argv or not all(isinstance(word, str) for word in argv):
        return None
    if len(argv) == 3 and posixpath.basename(argv[0]) in SHELL_NAMES and argv[1] in COMMAND_FLAGS:
        script: str = argv[2]
        return script
    return shlex.join(argv)


def _uri_path(value: object) -> str | None:
    """Return the normalised absolute path of a `file://` URI on this host or of an absolute
    path, or None for any other value."""
    if not isinstance(value, str):
        return None
    path = value
    if value.startswith(f"{FILE_URI_SCHEME}:"):
        parts = urlsplit(value)
        if parts.netloc not in ("", "localhost") or parts.query or parts.fragment:
            return None
        path = unquote(parts.path)
    return normalise_path(path) if path.startswith("/") else None


def _is_int(value: object) -> TypeGuard[int]:
    return isinstance(value, int) and not isinstance(value, bool)


def _time(milliseconds: object) -> datetime | None:
    """Return the moment of an integer count of milliseconds since the epoch, or None for
    another value or a count that is no date."""
    if not _is_int(milliseconds):
        return None
    try:
        return datetime.fromtimestamp(milliseconds / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None
