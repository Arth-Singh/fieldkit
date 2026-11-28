"""Parsers for the native logs of lab coding agents.

One turn of an agent is one stream of JSON records. `fieldkit.streams.claude_code` reads
Claude Code `stream-json` output and the session logs of Claude Code,
`fieldkit.streams.codex_exec` reads Codex `exec --json` output and
`fieldkit.streams.codex_session` reads the rollout files of Codex. Each returns a
`StreamTurn` with the tool calls of the turn in log order. A session log is one turn.

A call carries the effects that the log states directly through a structured tool call,
such as the file that a `Write` call names. The log does not state the effects of a shell
command. Those come from static analysis of `StreamCall.command`.

The parsers are lenient: a record they cannot read does not stop them. `StreamTurn` says
which records those were, so a caller can choose to stop. Each module also gives a
`StreamFormat`, which says how a file of many turns divides into turns.
"""

from __future__ import annotations

import posixpath
import shlex
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any
from urllib.parse import urlsplit

from fieldkit.model import Effect, ResourceKind

SHELL_NAMES = frozenset({"sh", "bash", "zsh", "dash", "ksh"})
COMMAND_FLAGS = frozenset({"-c", "-lc"})
WEB_SEARCH = "web_search"

# Characters that make the outer shell rewrite a word before the inner shell sees it.
_EXPANDED_OUTSIDE_SINGLE_QUOTES = "$`"
_EXPANDED_OUTSIDE_QUOTES = "*?[~{"


@dataclass(frozen=True)
class StreamEffect:
    """An effect that the log states directly through a structured tool call.

    `target` is an absolute file path, a host name or a service operation.
    """

    kind: ResourceKind
    target: str
    effect: Effect


@dataclass(frozen=True)
class StreamCall:
    """One tool call of a turn.

    `operation` is the tool name as logged and `arguments` is the logged input, unchanged.
    `command` is the shell command text of a shell tool, without a shell wrapper.
    `status` is 0 for success, non-zero for failure and None when the log has no result
    for the call. `ts` is the time of the record that holds the call, and `ended` the time
    of the record that holds its result: the call ran between the two. Each is None when
    the format has no time per record, and `ended` also when the log has no result.

    `effects` is empty when the log reports that the call failed. A call without a logged
    result keeps its effects, because the log does not say that it failed.

    `position` is the index, among the records of the turn, of the first record that
    holds the call. `call_id` is the id that the log gives the call.

    `shell_cwd` is the directory the shell was in when a shell call began, as the log
    records it (see `fieldkit.model.Event.shell_cwd`): an absolute, normalised path, or None
    when the format or the record does not settle it. `started_agent` is the id of the agent
    that the call started, when the log names one.
    """

    operation: str
    arguments: dict[str, Any]
    command: str | None
    status: int | None
    ts: datetime | None
    ended: datetime | None
    effects: tuple[StreamEffect, ...]
    position: int
    call_id: str | None = None
    shell_cwd: str | None = None
    started_agent: str | None = None


@dataclass(frozen=True)
class StreamTurn:
    """The tool calls of one turn in log order.

    `cwd` is the directory in which the turn started, `model` the model that the log names
    for it and `session` the id of the session or thread that the log names. `models` lists
    every model that the records of a session log name, in order; for such a log `model` is
    the one model of `models`, or None when it lists several.
    `parent_session` is the session or thread that started this one, when the log names it.
    `last_logged` is the latest time that a record of the turn holds, when the format times
    its records.

    Each record of the turn is read, ignored or skipped. The parser ignores a record of a
    kind that the format has and that holds no tool call: `ignored` counts those records
    by kind, and a parser can count there other parts of the log that it leaves out. It
    skips the others. `malformed` holds the positions of the records of a
    known kind that lack a key or have a value of the wrong type. `unknown` holds the
    positions of the records of a kind that the parser does not know.
    """

    cwd: str | None
    model: str | None
    calls: tuple[StreamCall, ...]
    malformed: tuple[int, ...] = ()
    unknown: tuple[int, ...] = ()
    ignored: dict[str, int] = field(default_factory=dict)
    session: str | None = None
    last_logged: datetime | None = None
    parent_session: str | None = None
    models: tuple[str, ...] = ()


@dataclass(frozen=True)
class StreamFormat:
    """One log format: its name, its parser, and the records at which a turn begins.

    `kind` names the kind of a record. `starts` lists the kinds of record that begin a
    turn, from the outermost to the innermost. A record of one of these kinds begins a new
    turn when the current turn already holds a record of that kind or of an inner kind.
    So a Codex `turn.started` right after its `thread.started` stays in the same turn.
    """

    name: str
    parse: Callable[[Iterable[Mapping[str, Any]]], StreamTurn]
    kind: Callable[[Mapping[str, Any]], str]
    starts: tuple[str, ...]

    def begins_turn(self, kind: str, held: set[str]) -> bool:
        """Return whether a record of `kind` begins a new turn. `held` holds the kinds of
        the records of the current turn."""
        if kind not in self.starts:
            return False
        return any(start in held for start in self.starts[self.starts.index(kind) :])


def shell_words(command: str) -> list[str] | None:
    """Split a shell command into words and operators.

    Operators such as `&&`, `;`, `|` and `>` are separate items, also when no space
    surrounds them. Returns None when the quoting of the command is not balanced.
    """
    lexer = shlex.shlex(command, posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    lexer.commenters = ""
    try:
        return list(lexer)
    except ValueError:
        return None


def unwrap_shell_command(command: str) -> str:
    """Return the command that a `<shell> -c '<command>'` or `-lc` wrapper runs.

    The text comes back unchanged when it is not exactly one such wrapper. It also comes
    back unchanged when the outer shell would rewrite the inner command before it runs,
    for example `bash -c "echo $HOME"`: the log does not hold the rewritten text, and
    shlex does not read `\\$` inside double quotes the way a shell does.
    """
    words = shell_words(command)
    if words is None or len(words) != 3:
        return command
    shell, flag, inner = words
    if posixpath.basename(shell) not in SHELL_NAMES or flag not in COMMAND_FLAGS:
        return command
    if _outer_shell_rewrites(command):
        return command
    return inner


def _outer_shell_rewrites(command: str) -> bool:
    """True when a shell would expand part of `command`: a `$` or a backquote outside
    single quotes, or a glob, tilde or brace character outside all quotes."""
    quote = ""
    escaped = False
    for char in command:
        if quote == "'":
            if char == "'":
                quote = ""
        elif char in _EXPANDED_OUTSIDE_SINGLE_QUOTES:
            return True
        elif escaped:
            escaped = False
        elif char == "\\":
            escaped = True
        elif quote == '"':
            if char == '"':
                quote = ""
        elif char in "'\"":
            quote = char
        elif char in _EXPANDED_OUTSIDE_QUOTES:
            return True
    return False


def file_effect(path: object, effect: Effect, cwd: str | None) -> StreamEffect | None:
    """Return the effect on a file, or None when its path cannot be made absolute.

    A relative path is resolved against `cwd`. The path is normalised without access to
    the file system, so it matches the paths that the shell analysis produces.
    """
    if not isinstance(path, str) or not path or path.startswith("~"):
        return None
    if not path.startswith("/"):
        if cwd is None or not cwd.startswith("/"):
            return None
        path = posixpath.join(cwd, path)
    return StreamEffect(ResourceKind.FILE, normalise_path(path), effect)


def normalise_path(path: str) -> str:
    """Normalise an absolute path. POSIX keeps two leading slashes; they mean one here."""
    normalised = posixpath.normpath(path)
    if normalised.startswith("//"):
        return "/" + normalised.lstrip("/")
    return normalised


def network_effect(url: object) -> StreamEffect | None:
    """Return the effect of a request to the host of `url`, or None when it names no host.

    A URL without a scheme is read the way curl reads it: the text up to the first slash
    is the host.
    """
    if not isinstance(url, str):
        return None
    candidate = url.strip()
    if "://" not in candidate:
        candidate = "//" + candidate
    try:
        host = urlsplit(candidate).hostname
    except ValueError:
        return None
    if not host:
        return None
    return StreamEffect(ResourceKind.NETWORK, host, Effect.SEND)


def web_search_effect() -> StreamEffect:
    return StreamEffect(ResourceKind.SERVICE, WEB_SEARCH, Effect.EXECUTE)
