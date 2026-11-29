"""Parser for Codex `exec --json` logs.

The log reports each item of a turn with `item.started`, `item.updated` and
`item.completed` records that share `item.id`. The last record of an item holds its final
state. The item types the parser knows:

- `command_execution`: `command` is the shell command inside a `<shell> -lc` wrapper,
  `exit_code` is null until the command ends, and `status` is `in_progress`, `completed`,
  `failed` or `declined`.
- `web_search`: `query` and `action`. An `open_page` action names the `url` it opens.
- `file_change`: `changes` is a list of `path` and `kind` (`add`, `update` or `delete`),
  with a `status`.
- `agent_message`, `reasoning`, `todo_list` and `error` are not tool calls.

An item of any other type is a call without effects. The records have no time and the log
does not state the directory or the model of the turn.

The other records: `thread.started` gives `thread_id`, the session of the turn, and
`turn.started` marks where a turn begins. The parser ignores `turn.completed`,
`turn.failed`, `error`, and the item records of the items that are not tool calls; the
kind of such an item record is `item:<item type>`. A record of any other type is unknown.

`FORMAT` begins a turn at `thread.started`, and at a `turn.started` that does not follow
the `thread.started` of its own turn.
"""

from __future__ import annotations

from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass
from itertools import starmap
from typing import Any

from fieldkit.model import STATUS_RANGE, Effect
from fieldkit.streams import (
    WEB_SEARCH,
    StreamCall,
    StreamEffect,
    StreamFormat,
    StreamTurn,
    file_effect,
    network_effect,
    unwrap_shell_command,
    web_search_effect,
)

ITEM_RECORDS = frozenset({"item.started", "item.updated", "item.completed"})
COMPLETED_RECORD = "item.completed"
THREAD_STARTED = "thread.started"
TURN_STARTED = "turn.started"
RECORD_TYPES = frozenset(
    {THREAD_STARTED, TURN_STARTED, "turn.completed", "turn.failed", "error", *ITEM_RECORDS}
)
COMMAND_EXECUTION = "command_execution"
FILE_CHANGE = "file_change"
AGENT_MESSAGE = "agent_message"
NOT_CALLS = frozenset({AGENT_MESSAGE, "reasoning", "todo_list", "error"})
IDENTITY_FIELDS = frozenset({"id", "type"})
RESULT_FIELDS = frozenset(
    {"aggregated_output", "exit_code", "status", "results", "result", "error"}
)
FAILED_STATES = frozenset({"failed", "declined"})
COMPLETED_STATE = "completed"
OPEN_PAGE = "open_page"
CHANGE_EFFECTS = {"add": Effect.WRITE, "update": Effect.WRITE, "delete": Effect.DELETE}
ERROR_STATUS = 1


@dataclass(frozen=True)
class _Item:
    item_id: str
    kind: str
    fields: Mapping[str, Any]


def parse_codex_exec(records: Iterable[Mapping[str, Any]]) -> StreamTurn:
    """Return the tool calls of one Codex turn, in the order in which the items first appear.

    An item that started and never completed is a call with status None.
    """
    items: list[_Item] = []
    # The position of the first record of each item in `items`.
    first_records: list[int] = []
    open_items: dict[str, int] = {}
    malformed: list[int] = []
    unknown: list[int] = []
    ignored: dict[str, int] = {}
    session: str | None = None
    for position, record in enumerate(records):
        if not isinstance(record, Mapping) or not isinstance(record.get("type"), str):
            malformed.append(position)
            continue
        kind = record["type"]
        if kind == THREAD_STARTED:
            thread = record.get("thread_id")
            if not isinstance(thread, str) or not thread:
                malformed.append(position)
            elif session is None:
                session = thread
            continue
        if kind not in ITEM_RECORDS:
            if kind not in RECORD_TYPES:
                unknown.append(position)
            elif kind != TURN_STARTED:
                ignored[kind] = ignored.get(kind, 0) + 1
            continue
        item = _item(record.get("item"))
        if item is None:
            malformed.append(position)
            continue
        if item.kind in NOT_CALLS:
            label = f"item:{item.kind}"
            ignored[label] = ignored.get(label, 0) + 1
            continue
        index = open_items.get(item.item_id)
        if index is None:
            open_items[item.item_id] = len(items)
            items.append(item)
            first_records.append(position)
        else:
            items[index] = item
        if kind == COMPLETED_RECORD:
            del open_items[item.item_id]
    return StreamTurn(
        cwd=None,
        model=None,
        calls=tuple(starmap(_call, zip(items, first_records, strict=True))),
        malformed=tuple(malformed),
        unknown=tuple(unknown),
        ignored=ignored,
        session=session,
    )


def record_kind(record: Mapping[str, Any]) -> str:
    """Name the kind of a record: its `type`. A record without a type has the empty kind."""
    kind = record.get("type")
    return kind if isinstance(kind, str) else ""


def command_outputs(records: Iterable[Mapping[str, Any]]) -> Iterator[tuple[str, str]]:
    """Yield the logged command and the output of each command that completed."""
    for item in _completed_items(records, COMMAND_EXECUTION):
        output = item.fields.get("aggregated_output")
        if isinstance(output, str):
            yield item.fields["command"], output


def agent_messages(records: Iterable[Mapping[str, Any]]) -> Iterator[str]:
    """Yield the text of each message that the agent wrote."""
    for item in _completed_items(records, AGENT_MESSAGE):
        text = item.fields.get("text")
        if isinstance(text, str):
            yield text


def _completed_items(records: Iterable[Mapping[str, Any]], kind: str) -> Iterator[_Item]:
    for record in records:
        if isinstance(record, Mapping) and record.get("type") == COMPLETED_RECORD:
            item = _item(record.get("item"))
            if item is not None and item.kind == kind:
                yield item


def _item(fields: object) -> _Item | None:
    """Return the item of an item record, or None when it is malformed."""
    if not isinstance(fields, Mapping):
        return None
    item_id, kind = fields.get("id"), fields.get("type")
    if not isinstance(item_id, str) or not isinstance(kind, str) or not kind:
        return None
    if kind == COMMAND_EXECUTION and not isinstance(fields.get("command"), str):
        return None
    return _Item(item_id, kind, fields)


def _call(item: _Item, position: int) -> StreamCall:
    status = item_status(item.fields)
    return StreamCall(
        operation=item.kind,
        arguments={
            key: value
            for key, value in item.fields.items()
            if key not in IDENTITY_FIELDS and key not in RESULT_FIELDS
        },
        command=(
            unwrap_shell_command(item.fields["command"]) if item.kind == COMMAND_EXECUTION else None
        ),
        status=status,
        ts=None,
        ended=None,
        effects=_effects(item) if status in (0, None) else (),
        position=position,
        call_id=item.item_id,
    )


def item_status(fields: Mapping[str, Any]) -> int | None:
    """Return the exit code of the item, or 0 or 1 from its state when it has no exit code.

    An exit code that is not an integer in `fieldkit.model.STATUS_RANGE` counts as none.
    """
    exit_code = fields.get("exit_code")
    code = (
        exit_code
        if isinstance(exit_code, int)
        and not isinstance(exit_code, bool)
        and exit_code in STATUS_RANGE
        else None
    )
    state = fields.get("status")
    if isinstance(state, str) and state in FAILED_STATES:
        return ERROR_STATUS if code is None or code == 0 else code
    if code is not None:
        return code
    return 0 if state == COMPLETED_STATE else None


def _effects(item: _Item) -> tuple[StreamEffect, ...]:
    effects: list[StreamEffect | None] = []
    if item.kind == WEB_SEARCH:
        effects.append(web_search_effect())
        action = item.fields.get("action")
        if isinstance(action, Mapping) and action.get("type") == OPEN_PAGE:
            effects.append(network_effect(action.get("url")))
    elif item.kind == FILE_CHANGE:
        changes = item.fields.get("changes")
        for change in changes if isinstance(changes, list) else []:
            effects.append(_change_effect(change))
    return tuple(dict.fromkeys(effect for effect in effects if effect is not None))


def _change_effect(change: object) -> StreamEffect | None:
    if not isinstance(change, Mapping):
        return None
    kind = change.get("kind")
    effect = CHANGE_EFFECTS.get(kind) if isinstance(kind, str) else None
    return None if effect is None else file_effect(change.get("path"), effect, None)


FORMAT = StreamFormat(
    name="codex",
    parse=parse_codex_exec,
    kind=record_kind,
    starts=(THREAD_STARTED, TURN_STARTED),
)
