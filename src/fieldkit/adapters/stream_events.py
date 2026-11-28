"""Events and footprints from the native logs of agent harnesses.

The adapters that read Claude Code or Codex logs share this module: the swarm company
adapter (`fieldkit.adapters.swarm_company`) and the plain transcript adapters
(`fieldkit.adapters.transcripts`). It turns each tool call of a parsed turn (see
`fieldkit.streams`) into an event, and each effect that the call states into a footprint.
It also gives the events of a run their order, and it collects what the logs say about
the working directory of the run.

Origin. Every footprint of this module is observed. The harness ran the tool, and its log
records the call and its result: that is the record of the environment, not an inference
from text. A call without a logged result keeps its effects (see `fieldkit.streams`). A
shell command states no effects here: `fieldkit.enrich` infers them from `Event.command`.

Order. `seq` follows the time at which each event begins. Events without a time come after
all timed events. The sort is stable, so events at the same time, and the events without a
time, keep the order in which the adapter lists them.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from typing import Any

from fieldkit.model import Effect, Event, EventKind, Footprint, Origin, ResourceKind, Scope
from fieldkit.resources import file_resource, network_resource, service_resource
from fieldkit.streams import (
    StreamCall,
    StreamEffect,
    StreamFormat,
    StreamTurn,
    claude_code,
    codex_exec,
    normalise_path,
    shell_words,
    unwrap_shell_command,
)

FORMATS: dict[str, StreamFormat] = {
    stream_format.name: stream_format for stream_format in (claude_code.FORMAT, codex_exec.FORMAT)
}
CLAUDE_CODE = claude_code.FORMAT.name
CODEX = codex_exec.FORMAT.name

CWD_FROM_INIT = "claude-code init.cwd"
CWD_FROM_PWD = "codex pwd output"
PWD_SEPARATORS = frozenset({"&&", ";"})

_EPOCH = datetime.fromtimestamp(0, tz=UTC)

# The span of an event: when it begins, when it had ended (None when the log does not
# bound that) and how far the begin can be off.
Span = tuple[datetime | None, datetime | None, float]


@dataclass(frozen=True)
class Mark:
    """A footprint that waits for the `seq` of its event."""

    resource: str
    resource_kind: ResourceKind
    scope: Scope
    effect: Effect
    extractor: str
    detail: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class PendingEvent:
    """An event that waits for its place in the order of the run.

    `ts` is the time at which the event begins, and it gives the place in the order. `ends`
    is the time at which the event had ended, when the log bounds that. `source` is the
    place of the event in the files of the run, relative to the source URI of the run.
    `shell_session` names the shell that ran the event (see `Event.shell_session`), and
    `shell_cwd` the directory that the log records for its start (see `Event.shell_cwd`).
    """

    ts: datetime | None
    event_id: str
    actor_id: str
    kind: EventKind
    operation: str
    arguments: dict[str, Any]
    source: str
    marks: tuple[Mark, ...]
    ts_error_s: float = 0.0
    ends: datetime | None = None
    command: str | None = None
    status: int | None = None
    shell_session: str | None = None
    shell_cwd: str | None = None

    def span(self) -> tuple[datetime | None, float]:
        """Return `ts` and `ts_error_s` of the event record: the middle and half the length."""
        if self.ts is None or self.ends is None:
            return self.ts, self.ts_error_s
        half = (self.ends - self.ts) / 2
        return self.ts + half, half.total_seconds()


def in_time_order(pending: Iterable[PendingEvent]) -> list[PendingEvent]:
    """Return the events sorted by the time at which they begin, the untimed ones last."""
    return sorted(pending, key=lambda item: (item.ts is None, item.ts or _EPOCH))


def records(
    ordered: Sequence[PendingEvent], run_id: str, source_uri: str
) -> tuple[list[Event], list[Footprint]]:
    """Give each event its `seq`, the position in `ordered`, and build the records."""
    events: list[Event] = []
    footprints: list[Footprint] = []
    for seq, item in enumerate(ordered):
        ts, ts_error_s = item.span()
        events.append(
            Event(
                run_id=run_id,
                event_id=item.event_id,
                seq=seq,
                ts=ts,
                ts_error_s=ts_error_s,
                actor_id=item.actor_id,
                kind=item.kind,
                operation=item.operation,
                arguments=item.arguments,
                command=item.command,
                status=item.status,
                shell_session=item.shell_session,
                shell_cwd=item.shell_cwd,
                source_uri=f"{source_uri}/{item.source}",
            )
        )
        for mark in item.marks:
            footprints.append(
                Footprint(
                    run_id=run_id,
                    event_id=item.event_id,
                    seq=seq,
                    actor_id=item.actor_id,
                    resource=mark.resource,
                    resource_kind=mark.resource_kind,
                    scope=mark.scope,
                    effect=mark.effect,
                    origin=Origin.OBSERVED,
                    extractor=mark.extractor,
                    detail=mark.detail,
                )
            )
    return events, footprints


def call_span(
    call: StreamCall,
    index: int,
    count: int,
    *,
    start: datetime | None,
    seconds: float | None,
    end: datetime | None,
) -> Span:
    """Return when call `index` of the `count` calls of a turn begins, when it had ended, and
    how far the begin can be off.

    A call that the log times runs from its record to the record of its result. Without a
    result it can have run to `end`, the end of the turn as far as the log knows it. A
    call that the log does not time is placed in the turn of `start` and `seconds`, when
    both are known: call `i` of `n`, counted from 1, is at `start + seconds * i / (n + 1)`,
    and it can be off by the length of the turn. Otherwise it has no time.
    """
    if call.ts is not None:
        ends = call.ended if call.ended is not None else end
        return call.ts, ends if ends is not None and ends >= call.ts else None, 0.0
    if start is None or seconds is None:
        return None, None, 0.0
    offset = seconds * (index + 1) / (count + 1)
    return start + timedelta(seconds=offset), None, seconds


def call_event(
    call: StreamCall,
    *,
    actor_id: str,
    turn: int,
    index: int,
    span: Span,
    source: str,
    harness: str,
    shared_path_prefixes: tuple[str, ...],
    extractor: str,
) -> PendingEvent:
    """Return the event of call `index` of a turn, with a footprint for each effect it states.

    Each turn is one process of the harness, so its calls run in a shell of their own:
    the shell session of the event is its turn. The event keeps the directory that the log
    records for the start of the call.
    """
    ts, ends, ts_error_s = span
    return PendingEvent(
        ts=ts,
        ends=ends,
        ts_error_s=ts_error_s,
        event_id=f"call/{actor_id}/{turn}/{index}",
        actor_id=actor_id,
        kind=EventKind.TOOL_CALL,
        operation=call.operation,
        arguments=call.arguments,
        command=call.command,
        status=call.status,
        shell_session=f"{actor_id}/{turn}",
        shell_cwd=call.shell_cwd,
        source=source,
        marks=tuple(
            effect_mark(effect, actor_id, harness, shared_path_prefixes, extractor)
            for effect in call.effects
        ),
    )


def effect_mark(
    effect: StreamEffect,
    actor_id: str,
    harness: str,
    shared_path_prefixes: tuple[str, ...],
    extractor: str,
) -> Mark:
    """Name the resource of an effect that a call states. A service is one of the harness."""
    if effect.kind == ResourceKind.FILE:
        resource, scope = file_resource(effect.target, actor_id, shared_path_prefixes)
    elif effect.kind == ResourceKind.NETWORK:
        resource, scope = network_resource(effect.target), Scope.EXTERNAL
    elif effect.kind == ResourceKind.SERVICE:
        resource, scope = service_resource(harness, effect.target), Scope.EXTERNAL
    else:
        raise ValueError(f"no resource name for a stream effect of kind {effect.kind!r}")
    return Mark(resource, effect.kind, scope, effect.effect, extractor)


@dataclass
class CwdEvidence:
    """The directories that the logs of a run name as its working directory.

    `init` holds the directory of the first `init` record of each Claude Code turn. `pwd`
    holds the first output line of each Codex command whose first statement is `pwd`.
    """

    init: set[str] = field(default_factory=set)
    pwd: set[str] = field(default_factory=set)

    def add_turn(
        self, harness: str, stream: StreamTurn, records: Iterable[Mapping[str, Any]]
    ) -> None:
        """Add what one turn names: `stream` is the parsed turn and `records` its records."""
        if stream.cwd is not None:
            self.init.add(normalise_path(stream.cwd))
        if harness == CODEX:
            for command, output in codex_exec.command_outputs(records):
                directory = pwd_directory(command, output)
                if directory is not None:
                    self.pwd.add(directory)

    def decide(self, *weaker: tuple[str, set[str]]) -> tuple[str | None, str | None]:
        """Return the directory and its source, or two times None when no source proves one.

        The sources are tried from the strongest: `init`, `pwd`, then each of `weaker`, a
        pair of a source name and the directories it names. The first source that names
        any directory decides. It proves the directory when it names exactly one.
        """
        sources = ((CWD_FROM_INIT, self.init), (CWD_FROM_PWD, self.pwd), *weaker)
        for source, directories in sources:
            if len(directories) == 1:
                return next(iter(directories)), source
            if directories:
                return None, None
        return None, None


def pwd_directory(command: str, output: str) -> str | None:
    """Return the directory that a command printed when its first statement is `pwd`.

    Codex runs each command in a new shell, so no earlier command moves this `pwd`.
    `pwd` after another statement does not count: a `cd` can precede it.
    """
    if "pwd" not in command:
        return None
    words = shell_words(unwrap_shell_command(command))
    if not words or words[0] != "pwd":
        return None
    if len(words) > 1 and words[1] not in PWD_SEPARATORS:
        return None
    first_line = output.split("\n", 1)[0].strip()
    return normalise_path(first_line) if first_line.startswith("/") else None
