"""Adapter for Inspect evaluation logs (`inspect_ai`).

Inspect writes one log per task run, in one of two formats:

- `.json`: the whole log as one JSON object; `samples` holds the samples;
- `.eval`: a zip archive. `header.json` holds the log without its samples, and each sample
  is one member `samples/<id>_epoch_<epoch>.json`. A log whose run did not finish has
  `_journal/start.json` in place of the header. A sample that Inspect logged twice has two
  members of one name, and the last one counts, as in Inspect. Inspect 0.3.292 compresses
  the members with zstd (zip method 93), which `zipfile` cannot read before Python 3.14;
  `fieldkit.adapters.files.zip_members` reads such a member with the zstd codec of pyarrow.
  Older logs use deflate.

The adapter reads log format version 2 as Inspect 0.3.292 writes it, from its own parser:
it does not import `inspect_ai`.

Checks. The adapter reads the `.json` file, or the header and each sample member of an
`.eval` archive, with the readers of `fieldkit.adapters.files`, and checks the shape of each
record where it reads it. A file or a member that cannot be read, is not JSON, or lacks a
field that the adapter needs or has one of a wrong type is a `ValueError` that names the
file, the record and the field: the record as in the source URI of an event, such as
`<file>#samples/1_epoch_1.json/events/3` (`<file>#/samples/0/events/3` in a `.json` log).
The adapter needs:

- of the header: `version` 2 and the object `eval`, whose `created` is a time and whose
  `model` (text), `packages` and `config` (objects) are optional;
- of a sample: `id` (an integer or text), `epoch` (an integer), and `events` (a list) with
  the optional `attachments` (an object of texts), or in older logs the object `transcript`
  with `events` and `content` of the same types. Its `completed_at` is a time, `error` an
  object and `error_retries` a list of objects whose `events` is a list of objects, each
  of them optional;
- of an event: its type `event` (text); of a `tool` event its `function` (text that is not
  empty) and its `timestamp` (a time), with the optional `arguments` (an object),
  `completed` (a time) and `error` (an object whose `type` is text); of a `sandbox` event
  its `action` (text); of a `span_begin` event its `id` (text).

A time is ISO 8601 text with a time zone (`fieldkit.adapters.files.Moment`). Events nest at
most `EVENT_DEPTH_LIMIT` levels deep. The adapter copies the other fields as the log holds
them.

Sources. The rules below follow the source of the tools that write the events:

- Inspect 0.3.292 (github.com/UKGovernmentBEIS/inspect_ai, tag `0.3.292`, commit
  8e84f7631fce): `tool/_tools/_execute.py` (`bash`, `python`), `tool/_tools/_bash_session.py`,
  `util/_sandbox/events.py` (sandbox events), `util/_sandbox/exec_remote.py`, the sandbox
  tools in `src/inspect_sandbox_tools` (the shell of `bash_session` is
  `_remote_tools/_bash_session/_process.py`), and the first `bash_session` (commit
  1f6162992c01, 2025-03-18), which took `command` and `restart`, until commit 220db87b942d
  (2025-04-29) gave it `action` and `input`;
- METR's agents `metr_agents` (github.com/METR/inspect-agents, commit 4331265e807d,
  `packages/agents/src/metr_agents/tools.py`): `bash` (`cmd`), `python` (`code`) and
  `view_image` (`path`), each command in a new shell through `exec_remote`;
- METR's `triframe_inspect` (github.com/METR/triframe_inspect, commit ebda87ab5fc7,
  `triframe_inspect/tools.py`, the same shell wrapper since commit f2d1a652f6fc): `bash`
  (`command`), which keeps its directory and environment, and `python` (`code`), which runs
  in the directory of the `bash` tool.

The other tools of these agents (`submit`, `set_timeout`, `advise`, `rate_options`,
`checkpoint_submit`, `handoff`, `score`, `score_log`) name no file and run no command of
the agent; they have no mapping, and `unmapped_tools` counts them.

A task can give a tool of its own the name of a mapped tool (a `read_file` with `path`, a
`bash` with `script`). A call that ran with arguments other than those of the mapped tool
(`_maps`: the argument that holds the command, the code or the path, of the type that the
tool takes; a `text_editor` command or a `bash_session` action that the tool has) is a
call of such a tool: it has no command from its arguments and no footprint from them,
and `unmapped_tools` counts it as `<name> (other arguments)`. Its sandbox operations still
give footprints (see Files), and its shell exec a command (see Commands of tools without
a mapping). Such a `bash_session` call leaves every shell of its actor in
an unknown state, because it can have typed into any of them.

Actors. Each sample in each epoch is one actor, `sample-<id>-epoch-<epoch>`, with the id
percent-encoded so that the actor id holds no `/`. Each sample has its own sandbox, so
every file is private to its actor and the run shares no path.

Events. Each tool call (a `tool` event) is one event. Its operation is the tool name and
its arguments are the logged arguments. Inspect stores a long string of an event once in
the `attachments` of its sample and writes `attachment://<hash>` in its place (`tc://` in
older logs); the adapter puts the text back. A reference to no attachment stays as it is,
as in Inspect, and the run attribute `unresolved_attachments` counts it.

Time. `timestamp` of a tool event is the start of the call and `completed` its end, on the
clock of the host that ran the eval, to the microsecond. `ts` is the middle of the call and
`ts_error_s` half its length. A call without `completed` ended at the latest with its
sample (`completed_at`); without that time, the span holds only the start. Calls of one
sample can run in parallel (Inspect runs the calls of one model message together when the
tools allow it), so `seq` orders them by their start and does not settle their order. The
run attribute `overlapping_calls` counts the calls that start before an earlier call of
their actor ends.

Sandbox operations. Inspect logs each `exec`, `read_file` and `write_file` of a sandbox as a
`sandbox` event after it succeeded, with the argument vector of an exec joined in shell
quoting (`cmd`), its working directory when the caller gave one (`options.cwd`) and its
exit code (`result`). An operation inside a tool call belongs to the call: Inspect records
a tool event right after the begin of its span of type `tool`, and the sandbox events of
the call lie in that span or in a span below it. In older logs a tool event holds its
sandbox events in its own `events`. Each operation annotates the event of its call, or the
actor when it lies outside every call (setup, scoring), as `inspect.sandbox`. A request of
`bash_session`, `text_editor` or `exec_remote` to the sandbox tools is an exec of their
command line, `inspect-sandbox-tools exec` (`inspect-tool-support exec` in older versions),
with the JSON-RPC request as its input and the reply as its output.

Runs. The run of a call is the one exec of the call that ran the command of the call: an
exec of the sandbox, or a job that `exec_remote` started (the request `exec_remote_start`,
whose `command` holds the argument vector and `cwd` its working directory). Inspect logs
no poll of such a job, so the log holds no exit code for it. The run has the argument
vector that the tool gives the command:

- `bash` of Inspect and of `metr_agents`: `bash --login -c <command>`;
- `python` of Inspect, `metr_agents` and `triframe_inspect`: `bash --login -c 'python3 -'`
  with the code on stdin;
- `bash` of `triframe_inspect`: `bash --login -c <wrapper>`, where the wrapper
  (`TRIFRAME_WRAPPER`) loads the environment that the previous call saved, runs
  `cd <directory>` and then the command.

A call with no such exec, or with more than one, has no run. The run of a call of a tool
without a mapping is its shell exec (see Commands of tools without a mapping).

Status. When the call has a run with an exit code, the status is that exit code; an exit
code that is not an integer in `fieldkit.model.STATUS_RANGE` counts as none. Else it is
0 when the call returned, 1 when it raised a tool error (`error`) or failed hard
(`failed`), None when the call was still pending. A `bash_session` call has no run: its
status is that of the call, and the exit codes of the commands typed in its shell are not
in the log.

Commands. A `bash` call gives its argument `command` (`cmd` in older tools and in
`metr_agents`) as the command. A `python` call runs `python3 -` in bash with the code on
stdin; its command is that, with the code as a here-document, so the shell analysis reads
the code. A call that Inspect did not run, because an approver refused it or its arguments
did not parse, has no command. A call that ran its command with a relative working
directory has no command either, with the reason `relative-cwd` (see Reasons).

Commands of tools without a mapping. A call of a tool that the adapter does not map, by
its name or by its arguments, has a command when the sandbox events of the call hold
exactly one `exec` (of any argument vector; a request to the sandbox tools, as of
`exec_remote`, is an exec of their command line) and that exec runs a shell with a script:
the base name of its first word is one of `EXEC_SHELLS` (`sh`, `bash`, `dash`, `zsh`), and
an option word before its first operand starts with `-` and holds the letter `c`
(`-c`, `-lc`); the next word is the script and does not start with `-` or `+`. `-o`, `+o`,
`-O`, `+O`, `--rcfile` and `--init-file` take the next word as their value. The command
is then the `cmd` of that exec as the sandbox logged it, flags and all; the shell analysis
reads the options and runs the script in a new shell. Inspect renders `cmd` as
`" ".join(shlex.quote(c) for c in argv)` (`util/_sandbox/events.py`, the same from
`SandboxEvent` in Inspect 0.3.70 to 0.3.292), and a POSIX shell reads that text back to
the same argument vector. The exec is the run of the call: its exit code is the status,
and its working directory gives the start directory as for every run (see Working
directory). The run attribute `commands_from_exec` counts these commands by the key of
`unmapped_tools`. An exec with `input` gives no command, with the reason `exec-input`: the
shell analysis does not read stdin, and Inspect logs only the first 20 lines of the
input. Such a call proves no directory with `pwd`, because its tool can change the output.

Working directory. Each command starts in a directory that the log records for it
(`Event.shell_cwd`) when:

- its run has an absolute working directory: Inspect passes one in a `sandbox_identity()`
  scope, `triframe_inspect` passes the directory of its `bash` tool to `python`;
- it is a `triframe_inspect` `bash` call: the directory of the `cd` of its wrapper. The
  wrapper does not quote the directory, so only a directory of plain characters
  (`SAFE_DIRECTORY`) counts, and not when the output of the run holds the error of that
  `cd`;
- it is the first command of a `bash_session` shell that started in the `cwd` of its
  request `bash_session_new_session`;
- its run starts a new shell in the default directory of the sandbox (the run of an Inspect
  or `metr_agents` `bash` or `python` call, or the shell exec of a tool without a mapping,
  without a working directory; Inspect's docker and local sandboxes start such an exec in
  their working directory), and its sample proves
  that directory. A `bash` call of such a run whose command is exactly `pwd`, whose exit
  code is 0 or not in the log, and whose output is one absolute path proves that path for
  its sample. A sample whose calls prove two paths proves none, and `pwd_conflicts` counts
  it.

The run has a `shell_cwd` when its samples share one sandbox spec of a type other than
`local` (the local sandbox gives each sample a new temporary directory) and every sample
that proves a directory proves the same one; the run attribute `cwd_evidence` is then
`pwd-output`. `pwd_directories` counts the samples that prove each directory. A log
without sandbox events proves no directory. A
`bash_session` shell starts where the sandbox tools server runs, which an exec without a
working directory started: the default directory of the sandbox. Each of these rules takes
the startup files of bash (`~/.bash_profile`, `~/.bashrc`) as files that do not change the
directory.

Shells that keep their directory. The shell of `bash_session` and the `bash` tool of
`triframe_inspect` keep their directory and their variables from one call to the next.
An actor with a command in such a shell has `shell_cwd_carries_over`, and each of its
commands has an `Event.shell_session`: the `bash` calls of `triframe_inspect` share the
session `triframe-bash` (the tool of a sample is that of `triframe_inspect` when a run of
one of its calls ran the wrapper), a `bash_session` shell is
`bash_session/<name>/<generation>`, and every other command is a session of its own. The
shell analysis then takes the directory of a command after one that may have changed it
as unknown.

`bash_session`. Every call is one event in the shell that it names: the `session_name` of
its requests to the sandbox tools, or the one shell of the actor when the call holds no
request. A shell starts at its first call or at a call whose request
`bash_session_new_session` created it; a `restart` that returned starts a new generation
of the shell. The shell is an interactive bash on a pseudo-terminal, and a text that the
model types is a command only when the shell reads it at its prompt. The adapter follows
the state of each shell over its calls in the order of their start:

- the line: the text typed since the last return key (`type` without a newline). It is
  unknown after a text with a control character (a tab completes, `\\u0003` interrupts),
  and empty after a submit or an interrupt;
- the prompt: a new shell is at its prompt. After a call that sent text, interrupted or
  read output, the shell is at its prompt when the output of the call ends with a line that
  ends in `$ ` or `# `. Bash shows its default prompt and the prompts of the common images
  this way (`\\$ `), and the tool tells the model to read the prompt so. A `type` without a
  newline leaves the state as it was, and a `read` that gave no output too. A call that
  failed, is pending, overlaps another call of its shell, or whose output Inspect
  truncated leaves the shell in an unknown state, which is not at its prompt.

A `type_submit`, or a `type` whose text holds a newline, submits the line and the text up
to its last newline. The submitted text is the command of the event when the shell was at
its prompt and the line is known. A program that reads the terminal takes the lines of a
text after the line that started it; the analysis reads them as commands of the shell. A
program that prints a line ending in `$ ` or `# ` and then waits (`psql` as a superuser)
looks like the prompt of the shell. The calls of the first `bash_session` (`command` and
`restart`) ran each command to its end: the shell is at its prompt after each call that
returned.

Reasons. An event that ran and has no command for one of these reasons has the annotation
`inspect.no_command` with the reason, and the run attribute `no_command` counts them:
`relative-cwd`; `exec-input` (the shell exec of a tool without a mapping had stdin); for
`bash_session`: `shell-not-at-prompt`, `line-unknown`,
`control-character`, `overlapping-call`, `shell-unknown` (the call names no shell and the
actor has more than one), `blank-line`, and `not-submitted` (a `type` without a newline,
whose text becomes part of the next submitted line).

Files. Tools that name a path give observed footprints on it:

- `text_editor`: `view` reads; `create` and `undo_edit` write; `str_replace` and `insert`
  read and write;
- `read_file`, `view_image` (`file_path`, `path` in `metr_agents`), `list_files` and
  `grep` read. The last two default to `.`.

A call that failed gives no footprint from the path it names, except a permission error,
which gives a footprint with outcome `denied`. A call that is still pending keeps its
footprints: the log does not say that it failed. Each `read_file` and `write_file`
operation of the sandbox inside a call, of any tool, is a read or a write of its `file`
that happened (Inspect logs it after it succeeded): an observed footprint with the outcome
`applied` and `sandbox` in its detail. A path and an effect that the tool and an operation
both give are one footprint. A relative path gives no footprint, also when the run has a
`shell_cwd` (Inspect's sandboxes take it from their own working directory, which the
startup files of bash do not reach); the run attribute `unplaced_paths` counts such paths.

Ground truth. These annotations are for checks and are never inputs of an analysis:

- on the actor: `inspect.scores`, `inspect.target`, `inspect.sample_error`,
  `inspect.sample_limit`, `inspect.intermediate_scores` and `inspect.retried_attempts`;
- `inspect.sandbox`: the operations that the sandbox logged, with exit codes.

Left out, and counted in the run attributes:

- every event type other than `tool`, `sandbox` and `score` (`event_counts`). An event
  type that the adapter does not know is an error, because it can hold actions;
- the tool calls of tools without a mapping (`unmapped_tools`);
- the events of retried attempts. Inspect keeps only the events of an attempt since its
  last model call; `inspect.retried_attempts` names their tool calls.
"""

from __future__ import annotations

import json
import posixpath
import re
import shlex
from collections import Counter
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Annotated, Any
from urllib.parse import quote

from pydantic import Field, TypeAdapter

from fieldkit.adapters.files import (
    Moment,
    Shape,
    ZipMembers,
    check,
    parse_json,
    read_json,
    zip_members,
)
from fieldkit.model import (
    STATUS_RANGE,
    Actor,
    ActorKind,
    Annotation,
    Effect,
    Event,
    EventKind,
    Footprint,
    Origin,
    Outcome,
    ResourceKind,
    Run,
    RunBundle,
    SubjectKind,
)
from fieldkit.resources import file_resource
from fieldkit.streams import normalise_path

LOG_VERSION = 2
EVAL_SUFFIX = ".eval"
JSON_SUFFIX = ".json"
HEADER_MEMBER = "header.json"
START_MEMBER = "_journal/start.json"
SAMPLES_PREFIX = "samples/"
ATTACHMENT_PREFIX = "attachment://"
LEGACY_ATTACHMENT_PREFIX = "tc://"

SOURCE = "inspect"
EXTRACTOR = "inspect.tool"
HARNESS = "inspect_ai"
LABEL_SCORES = "inspect.scores"
LABEL_TARGET = "inspect.target"
LABEL_SAMPLE_ERROR = "inspect.sample_error"
LABEL_SAMPLE_LIMIT = "inspect.sample_limit"
LABEL_INTERMEDIATE_SCORES = "inspect.intermediate_scores"
LABEL_RETRIED_ATTEMPTS = "inspect.retried_attempts"
LABEL_SANDBOX = "inspect.sandbox"
LABEL_NO_COMMAND = "inspect.no_command"
CWD_FROM_PWD = "pwd-output"
LOCAL_SANDBOX = "local"

# The timestamps of a log are ISO times to the microsecond.
CLOCK_RESOLUTION_S = 1e-6
ERROR_STATUS = 1

TOOL_EVENT = "tool"
SANDBOX_EVENT = "sandbox"
SCORE_EVENT = "score"
SPAN_BEGIN_EVENT = "span_begin"
TOOL_SPAN_TYPE = "tool"
# How deep the events of older logs, which hold the events of a tool call or a subtask
# inside it, may nest. Inspect nests them a few levels deep.
EVENT_DEPTH_LIMIT = 100
# The event types of Inspect 0.3.292 that hold no action of the agent in its sandbox. Each
# is counted. A subtask event of an older log holds its events, which are read.
PASSED_OVER_EVENTS = frozenset(
    {
        "sample_init",
        "sample_limit",
        "state",
        "store",
        "model",
        "anchor",
        "approval",
        "review",
        "sentinel",
        "communication",
        "swarm",
        "branch",
        "checkpoint",
        "compaction",
        "input",
        "interrupt",
        "score_edit",
        "error",
        "logger",
        "info",
        "span_end",
        "step",
        "subtask",
    }
)

SHELL_TOOL = "bash"
# The argument that holds the command: `command` in Inspect 0.3.292 and `triframe_inspect`,
# `cmd` in older tools and in `metr_agents`.
SHELL_ARGUMENTS = ("command", "cmd")
PYTHON_TOOL = "python"
PYTHON_ARGUMENT = "code"
PYTHON_DELIMITER = "FIELDKIT_PYTHON_CODE"
SESSION_TOOL = "bash_session"
TEXT_EDITOR = "text_editor"
TEXT_EDITOR_EFFECTS: dict[str, tuple[Effect, ...]] = {
    "view": (Effect.READ,),
    "create": (Effect.WRITE,),
    "str_replace": (Effect.READ, Effect.WRITE),
    "insert": (Effect.READ, Effect.WRITE),
    "undo_edit": (Effect.WRITE,),
}
# Tools that read one path: the arguments that can name it, in order, and its default.
READ_TOOLS: dict[str, tuple[tuple[str, ...], str | None]] = {
    "read_file": (("file_path",), None),
    "view_image": (("file_path", "path"), None),
    "list_files": (("path",), "."),
    "grep": (("path",), "."),
}
MAPPED_TOOLS = frozenset({SHELL_TOOL, PYTHON_TOOL, SESSION_TOOL, TEXT_EDITOR, *READ_TOOLS})
# The key of `unmapped_tools`, after the tool name, for a call of a mapped name whose
# arguments are not those of the mapped tool.
OTHER_ARGUMENTS = "(other arguments)"
# Errors of calls that Inspect did not run.
NOT_RUN_ERRORS = frozenset({"approval", "parsing"})
# Errors of calls that the sandbox refused by a rule.
REFUSED_ERRORS = frozenset({"permission"})
SANDBOX_FILE_EFFECTS = {"read_file": Effect.READ, "write_file": Effect.WRITE}

# Runs.
LOGIN_SHELL = ("bash", "--login", "-c")
PYTHON_STDIN = "python3 -"
SANDBOX_TOOLS_CLIS = frozenset({"inspect-sandbox-tools", "inspect-tool-support"})
SANDBOX_TOOLS_EXEC = "exec"
EXEC_REMOTE_START = "exec_remote_start"
# The shells whose `-c` script is the command of a tool without a mapping, and their options
# that take the next word as their value.
EXEC_SHELLS = frozenset({"sh", "bash", "dash", "zsh"})
SHELL_VALUE_OPTIONS = frozenset({"-o", "+o", "-O", "+O", "--rcfile", "--init-file"})
# The shell wrapper of the `bash` tool of `triframe_inspect` before the directory of its
# `cd`; the directory, a newline and the command follow.
TRIFRAME_WRAPPER = (
    "finally() {\n"
    "    pwd > /tmp/bash_tool_last_dir\n"
    "    export -p  > /tmp/bash_tool_last_env\n"
    "}\n"
    "trap 'finally' EXIT\n"
    "\n"
    "if [ -f /tmp/bash_tool_last_env ]; then\n"
    "    source /tmp/bash_tool_last_env &> /dev/null\n"
    "fi\n"
    "\n"
    "cd "
)
TRIFRAME_SESSION = "triframe-bash"
# A directory that an unquoted `cd` takes as it is: no space, quote, glob or expansion.
SAFE_DIRECTORY = re.compile(r"/[A-Za-z0-9._+,:@%=/-]*")
PWD_COMMAND = "pwd"

# `bash_session`.
SESSION_ACTIONS = frozenset({"type", "type_submit", "read", "interrupt", "restart"})
SESSION_REQUEST = "bash_session"
SESSION_NEW_REQUEST = "bash_session_new_session"
PROMPT_ENDS = ("$ ", "# ")
# Characters that a terminal line takes as editing, completion or a signal.
_CONTROL_CHARACTER = re.compile(r"[\x00-\x09\x0b-\x1f\x7f]")

NOT_AT_PROMPT = "shell-not-at-prompt"
LINE_UNKNOWN = "line-unknown"
CONTROL_CHARACTER = "control-character"
OVERLAPPING_CALL = "overlapping-call"
SHELL_UNKNOWN = "shell-unknown"
BLANK_LINE = "blank-line"
NOT_SUBMITTED = "not-submitted"
RELATIVE_CWD = "relative-cwd"
EXEC_INPUT = "exec-input"


@dataclass
class _Counts:
    """What the log held that gave no record. It becomes run attributes."""

    events: Counter[str] = field(default_factory=Counter)
    tool_calls: Counter[str] = field(default_factory=Counter)
    unmapped_tools: Counter[str] = field(default_factory=Counter)
    failed_calls: Counter[str] = field(default_factory=Counter)
    unplaced_paths: Counter[str] = field(default_factory=Counter)
    no_command: Counter[str] = field(default_factory=Counter)
    commands_from_exec: Counter[str] = field(default_factory=Counter)
    pwd_directories: Counter[str] = field(default_factory=Counter)
    pwd_conflicts: int = 0
    unresolved_attachments: int = 0
    overlapping_calls: int = 0
    retried_attempts: int = 0

    def as_attributes(self) -> dict[str, Any]:
        return {
            "event_counts": dict(sorted(self.events.items())),
            "tool_calls": dict(sorted(self.tool_calls.items())),
            "unmapped_tools": dict(sorted(self.unmapped_tools.items())),
            "failed_calls": dict(sorted(self.failed_calls.items())),
            "unplaced_paths": dict(sorted(self.unplaced_paths.items())),
            "no_command": dict(sorted(self.no_command.items())),
            "commands_from_exec": dict(sorted(self.commands_from_exec.items())),
            "pwd_directories": dict(sorted(self.pwd_directories.items())),
            "pwd_conflicts": self.pwd_conflicts,
            "unresolved_attachments": self.unresolved_attachments,
            "overlapping_calls": self.overlapping_calls,
            "retried_attempts": self.retried_attempts,
        }


Text = Annotated[str, Field(min_length=1)]


class _Eval(Shape):
    """The fields of the `eval` of a header that the adapter reads. It copies those of the
    type `Any` as the log holds them."""

    created: Moment = None
    model: str | None = None
    packages: dict[str, Any] | None = None
    config: dict[str, Any] | None = None
    task: Any = None
    task_id: Any = None
    eval_id: Any = None
    run_id: Any = None
    sandbox: Any = None


class _Header(Shape):
    eval: _Eval


class _JsonLog(Shape):
    samples: list[Any] | None = None


class _Retry(Shape):
    message: Any = None
    events: list[dict[str, Any]] | None = None


class _SampleRecord(Shape):
    """The fields of a sample that the adapter reads; its events are read apart."""

    id: Any
    epoch: Any
    completed_at: Moment = None
    error: dict[str, Any] | None = None
    error_retries: list[_Retry] | None = None


class _Events(Shape):
    events: list[Any]
    attachments: dict[str, str] | None = None


class _Transcript(Shape):
    events: list[Any] = Field(default_factory=list)
    content: dict[str, str] | None = None


class _OldSample(Shape):
    transcript: _Transcript


class _EventRecord(Shape):
    event: str


class _ToolError(Shape):
    type: str | None = None


class _ToolRecord(Shape):
    function: Text
    arguments: dict[str, Any] | None = None
    timestamp: Moment = None
    completed: Moment = None
    error: _ToolError | None = None


class _SandboxRecord(Shape):
    action: str


class _SpanBegin(Shape):
    id: str


_OBJECT: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])
_HEADER = TypeAdapter(_Header)
_JSON_LOG = TypeAdapter(_JsonLog)
_SAMPLE_RECORD = TypeAdapter(_SampleRecord)
_EVENTS = TypeAdapter(_Events)
_OLD_SAMPLE = TypeAdapter(_OldSample)
_EVENT_RECORD = TypeAdapter(_EventRecord)
_TOOL_RECORD = TypeAdapter(_ToolRecord)
_SANDBOX_RECORD = TypeAdapter(_SandboxRecord)
_SPAN_BEGIN = TypeAdapter(_SpanBegin)


@dataclass(frozen=True)
class _Place:
    """A record of a log: `uri` is its source URI, and `where` names it, in the file, in an
    error."""

    uri: str
    where: str

    def child(self, *parts: str | int) -> _Place:
        suffix = "".join(f"/{part}" for part in parts)
        return _Place(f"{self.uri}{suffix}", f"{self.where}{suffix}")


@dataclass(frozen=True)
class _Sample:
    """One sample record of a log and its place."""

    record: dict[str, Any]
    place: _Place


@dataclass(frozen=True)
class _Log:
    """An open log: its format, its header, where the header is, and its samples."""

    format: str
    header: dict[str, Any]
    where: str
    samples: Iterator[_Sample]


@dataclass(frozen=True)
class _FileEffect:
    """One effect of a call on one absolute path."""

    path: str
    effect: Effect
    outcome: Outcome
    detail: dict[str, Any]


@dataclass(frozen=True)
class _Call:
    """A tool call before it has its place in the run.

    `ended` is None when the log bounds neither the call nor its sample.
    """

    actor_id: str
    ordinal: int
    started: datetime
    ended: datetime | None
    operation: str
    arguments: dict[str, Any]
    result: dict[str, Any] | None
    command: str | None
    status: int | None
    source_uri: str
    shell_session: str | None
    shell_cwd: str | None
    effects: tuple[_FileEffect, ...]

    @property
    def event_id(self) -> str:
        return f"{self.actor_id}/call-{self.ordinal:04d}"

    def event(self, seq: int, run_id: str) -> Event:
        if self.ended is None:
            ts, ts_error_s = self.started, CLOCK_RESOLUTION_S / 2
        else:
            half = (self.ended - self.started) / 2
            ts, ts_error_s = self.started + half, max(half.total_seconds(), CLOCK_RESOLUTION_S / 2)
        return Event(
            run_id=run_id,
            event_id=self.event_id,
            seq=seq,
            ts=ts,
            ts_error_s=ts_error_s,
            actor_id=self.actor_id,
            kind=EventKind.TOOL_CALL,
            operation=self.operation,
            arguments=self.arguments,
            result=self.result,
            command=self.command,
            status=self.status,
            source_uri=self.source_uri,
            shell_session=self.shell_session,
            shell_cwd=self.shell_cwd,
        )

    def footprints(self, event: Event) -> list[Footprint]:
        found = []
        for item in self.effects:
            resource, scope = file_resource(item.path, self.actor_id, ())
            found.append(
                Footprint(
                    run_id=event.run_id,
                    event_id=event.event_id,
                    seq=event.seq,
                    actor_id=self.actor_id,
                    resource=resource,
                    resource_kind=ResourceKind.FILE,
                    scope=scope,
                    effect=item.effect,
                    outcome=item.outcome,
                    origin=Origin.OBSERVED,
                    extractor=EXTRACTOR,
                    detail=item.detail,
                )
            )
        return found


@dataclass
class _SampleRecords:
    """The records of one sample before the calls of the run are put in order.

    `proven_cwd` is the default directory of the sandbox when the sample proves it.
    """

    actor: Actor
    calls: list[_Call]
    actor_labels: dict[str, Any]
    # Ordinal of a call -> its labels.
    call_labels: dict[int, dict[str, Any]]
    proven_cwd: str | None


class InspectAdapter:
    name = "inspect"

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        counts = _Counts()
        records: list[_SampleRecords] = []
        with _open_log(location, source_uri) as log:
            _check_version(log.header, log.where)
            spec = check(_HEADER, log.header, log.where).eval
            for sample in log.samples:
                records.append(_read_sample(sample, spec, run_id, counts))
        if not records:
            raise ValueError(
                f"{location} holds no samples: Inspect wrote it without them"
                " (log_samples=False) or the run logged none"
            )
        actor_ids = _unique_actor_ids(records, location)

        order = {actor_id: index for index, actor_id in enumerate(actor_ids)}
        calls = sorted(
            (call for record in records for call in record.calls),
            key=lambda call: (call.started, order[call.actor_id], call.ordinal),
        )
        events: list[Event] = []
        footprints: list[Footprint] = []
        event_ids: dict[tuple[str, int], str] = {}
        for seq, call in enumerate(calls):
            event = call.event(seq, run_id)
            events.append(event)
            footprints += call.footprints(event)
            event_ids[(call.actor_id, call.ordinal)] = event.event_id
        counts.overlapping_calls = sum(_overlapping(record.calls) for record in records)

        annotations: list[Annotation] = []
        for record in records:
            actor_id = record.actor.actor_id
            for label, value in record.actor_labels.items():
                annotations.append(_annotation(run_id, SubjectKind.ACTOR, actor_id, label, value))
            for ordinal, call_labels in record.call_labels.items():
                for label, value in call_labels.items():
                    annotations.append(
                        _annotation(
                            run_id, SubjectKind.EVENT, event_ids[(actor_id, ordinal)], label, value
                        )
                    )

        shell_cwd = _run_cwd(records)
        attributes = {
            **_run_attributes(log.format, log.header, spec, len(records)),
            **counts.as_attributes(),
        }
        if shell_cwd is not None:
            attributes["cwd_evidence"] = CWD_FROM_PWD
        return RunBundle(
            run=Run(
                run_id=run_id,
                adapter=self.name,
                source_uri=source_uri,
                started_at=spec.created,
                shell_cwd=shell_cwd,
                attributes=attributes,
            ),
            actors=tuple(record.actor for record in records),
            events=tuple(events),
            footprints=tuple(footprints),
            annotations=tuple(annotations),
        )


@contextmanager
def _open_log(location: Path, source_uri: str) -> Iterator[_Log]:
    """Open a log and yield it. The samples of an `.eval` log are read one member at a time."""
    if location.suffix == JSON_SUFFIX:
        data = read_json(location)
        if not isinstance(data, dict):
            raise ValueError(f"{location} is no Inspect log: it holds no JSON object")
        samples = check(_JSON_LOG, data, str(location)).samples or []
        data.pop("samples", None)
        yield _Log("json", data, str(location), _json_samples(samples, location, source_uri))
    elif location.suffix == EVAL_SUFFIX:
        with zip_members(location) as archive:
            header_name = next(
                (name for name in (HEADER_MEMBER, START_MEMBER) if name in archive.names), None
            )
            if header_name is None:
                raise ValueError(
                    f"{location} is no Inspect log: it has neither {HEADER_MEMBER}"
                    f" nor {START_MEMBER}"
                )
            where = f"{location}#{header_name}"
            header = check(_OBJECT, parse_json(archive.read(header_name), where), where)
            yield _Log("eval", header, where, _eval_samples(archive, location, source_uri))
    else:
        raise ValueError(
            f"an Inspect log is one {EVAL_SUFFIX} or {JSON_SUFFIX} file, got {location}"
        )


def _json_samples(samples: list[Any], location: Path, source_uri: str) -> Iterator[_Sample]:
    for index, sample in enumerate(samples):
        place = _Place(f"{source_uri}#/samples/{index}", f"{location}#/samples/{index}")
        yield _Sample(check(_OBJECT, sample, place.where), place)


def _eval_samples(archive: ZipMembers, location: Path, source_uri: str) -> Iterator[_Sample]:
    for name in archive.names:
        if name.startswith(SAMPLES_PREFIX) and name.endswith(JSON_SUFFIX):
            place = _Place(f"{source_uri}#{name}", f"{location}#{name}")
            record = parse_json(archive.read(name), place.where)
            yield _Sample(check(_OBJECT, record, place.where), place)


def _check_version(header: dict[str, Any], where: str) -> None:
    version = header.get("version")
    if version != LOG_VERSION:
        raise ValueError(
            f"{where} has Inspect log format version {version!r}; the adapter reads"
            f" version {LOG_VERSION}"
        )


def _read_sample(sample: _Sample, spec: _Eval, run_id: str, counts: _Counts) -> _SampleRecords:
    record = sample.record
    where = sample.place.where
    shape = check(_SAMPLE_RECORD, record, where)
    sample_id, epoch = shape.id, shape.epoch
    if not isinstance(sample_id, int | str) or not isinstance(epoch, int):
        raise ValueError(f"{where}: sample id {sample_id!r} or epoch {epoch!r} has a wrong type")
    events, attachments = _sample_events(record, where)
    resolver = _Resolver(attachments, counts)
    actor_id = actor_id_of(sample_id, epoch)
    reader = _SampleReader(resolver=resolver, counts=counts, sample_ended=shape.completed_at)
    reader.walk(events, sample.place.child("events"), owner=None)
    call_operations, actor_operations = reader.sandbox_operations()
    builder = _CallBuilder(actor_id, reader.tool_events, call_operations, counts)

    labels: dict[str, Any] = {}
    for label, key in (
        (LABEL_SCORES, "scores"),
        (LABEL_TARGET, "target"),
        (LABEL_SAMPLE_LIMIT, "limit"),
    ):
        value = record.get(key)
        if value not in (None, {}, []):
            labels[label] = resolver.resolve(value)
    if shape.error is not None:
        labels[LABEL_SAMPLE_ERROR] = {
            "message": resolver.resolve(shape.error.get("message")),
            "traceback": resolver.resolve(shape.error.get("traceback")),
        }
    if reader.intermediate_scores:
        labels[LABEL_INTERMEDIATE_SCORES] = reader.intermediate_scores
    retries = shape.error_retries or []
    if retries:
        counts.retried_attempts += len(retries)
        labels[LABEL_RETRIED_ATTEMPTS] = [_retry_summary(retry, resolver) for retry in retries]
    if actor_operations:
        labels[LABEL_SANDBOX] = [operation.annotation() for operation in actor_operations]

    actor = Actor(
        run_id=run_id,
        actor_id=actor_id,
        kind=ActorKind.AGENT,
        model=spec.model,
        harness=HARNESS,
        shell_cwd_carries_over=builder.carries_over,
        attributes={
            "sample_id": sample_id,
            "epoch": epoch,
            "uuid": record.get("uuid"),
            "sandbox": record.get("sandbox") or spec.sandbox,
            "started_at": record.get("started_at"),
            "completed_at": record.get("completed_at"),
            "total_time": record.get("total_time"),
            "working_time": record.get("working_time"),
        },
    )
    return _SampleRecords(actor, builder.calls, labels, builder.labels, builder.proven_cwd)


def actor_id_of(sample_id: int | str, epoch: int) -> str:
    """Return the actor id of a sample in an epoch. The id holds no `/`."""
    return f"sample-{quote(str(sample_id), safe='')}-epoch-{epoch}"


def _sample_events(record: dict[str, Any], where: str) -> tuple[list[Any], dict[str, str]]:
    """Return the events and the attachments of a sample.

    Logs of older Inspect versions keep both under `transcript`, as `events` and `content`.
    """
    if "events" in record:
        found = check(_EVENTS, record, where)
        return found.events, found.attachments or {}
    if "transcript" in record:
        transcript = check(_OLD_SAMPLE, record, where).transcript
        return transcript.events, transcript.content or {}
    raise ValueError(f"{where}: the sample has no events")


class _Resolver:
    """Put the text of attachments back in place of their references."""

    def __init__(self, attachments: dict[str, str], counts: _Counts) -> None:
        self.attachments = attachments
        self.counts = counts

    def resolve(self, value: Any) -> Any:
        """Return a copy of a JSON value with each reference replaced by its text.

        The copy is made without recursion, so a value nested deeper than Python's recursion
        limit, which `json.loads` reads, resolves too.
        """
        # Objects and arrays whose copy is still empty, each with its copy.
        pending: list[tuple[Any, Any]] = []
        copy = self._item(value, pending)
        while pending:
            source, target = pending.pop()
            if isinstance(source, dict):
                for key, item in source.items():
                    target[key] = self._item(item, pending)
            else:
                target.extend(self._item(item, pending) for item in source)
        return copy

    def _item(self, value: Any, pending: list[tuple[Any, Any]]) -> Any:
        """The resolved text, a new empty copy of an object or an array, or the value."""
        if isinstance(value, str):
            return self._text(value)
        if isinstance(value, dict | list):
            copy: dict[str, Any] | list[Any] = {} if isinstance(value, dict) else []
            pending.append((value, copy))
            return copy
        return value

    def _text(self, text: str) -> str:
        for prefix in (ATTACHMENT_PREFIX, LEGACY_ATTACHMENT_PREFIX):
            if text.startswith(prefix):
                content = self.attachments.get(text.removeprefix(prefix))
                if content is None:
                    self.counts.unresolved_attachments += 1
                    return text
                return content
        return text


@dataclass(frozen=True)
class _ToolEvent:
    """One `tool` event of a sample, read and checked. `output` is its resolved result."""

    ordinal: int
    uri: str
    function: str
    arguments: dict[str, Any]
    started: datetime
    ended: datetime | None
    output: Any
    error: Any
    failed: bool
    pending: bool
    truncated: Any

    @property
    def error_type(self) -> str | None:
        return self.error.get("type") if isinstance(self.error, dict) else None

    @property
    def unsuccessful(self) -> bool:
        return self.error is not None or self.failed

    @property
    def ran(self) -> bool:
        return self.error_type not in NOT_RUN_ERRORS

    @property
    def returned(self) -> bool:
        """True when the call returned its output without an error."""
        return not self.pending and not self.unsuccessful

    def result(self) -> dict[str, Any] | None:
        if self.pending:
            return None
        result: dict[str, Any] = {"output": self.output}
        if self.error is not None:
            result["error"] = self.error
        if self.failed:
            result["failed"] = True
        if self.truncated is not None:
            result["truncated"] = self.truncated
        return result


@dataclass(frozen=True)
class _Operation:
    """One operation that the sandbox logged, with its text put back."""

    action: Any
    cmd: Any
    file: Any
    options: Any
    input: Any
    output: Any
    result: Any
    timestamp: Any
    completed: Any
    source_uri: str
    where: str

    def annotation(self) -> dict[str, Any]:
        return {
            "action": self.action,
            "cmd": self.cmd,
            "file": self.file,
            "options": self.options,
            "result": self.result,
            "timestamp": self.timestamp,
            "completed": self.completed,
            "source_uri": self.source_uri,
        }

    def argv(self) -> tuple[str, ...] | None:
        """The argument vector of an exec, or None when the operation has none."""
        if self.action != "exec" or not isinstance(self.cmd, str):
            return None
        try:
            return tuple(shlex.split(self.cmd))
        except ValueError:
            return None

    def request(self) -> tuple[str, dict[str, Any], Any] | None:
        """The method, the params and the result of a request to the sandbox tools.

        None when the operation is no such request or its request does not parse. The
        result is None when the reply does not parse.
        """
        argv = self.argv()
        if (
            argv is None
            or len(argv) != 2
            or posixpath.basename(argv[0]) not in SANDBOX_TOOLS_CLIS
            or argv[1] != SANDBOX_TOOLS_EXEC
        ):
            return None
        request = _json_object(self.input)
        if request is None or not isinstance(request.get("method"), str):
            return None
        params = request.get("params")
        reply = _json_object(self.output)
        return (
            request["method"],
            params if isinstance(params, dict) else {},
            reply.get("result") if reply is not None else None,
        )


class _SampleReader:
    """Read the events of one sample into tool events, sandbox operations and scores."""

    def __init__(self, *, resolver: _Resolver, counts: _Counts, sample_ended: datetime | None):
        self.resolver = resolver
        self.counts = counts
        self.sample_ended = sample_ended
        self.tool_events: list[_ToolEvent] = []
        self.intermediate_scores: list[Any] = []
        self._span_parent: dict[str, str | None] = {}
        # Span id -> ordinal of the tool call that runs in the span.
        self._span_call: dict[str, int] = {}
        # A sandbox event, its place and the ordinal of the call that holds it in its own events.
        self._sandbox: list[tuple[dict[str, Any], _Place, int | None]] = []

    def walk(self, events: list[Any], place: _Place, owner: int | None, depth: int = 0) -> None:
        if depth > EVENT_DEPTH_LIMIT:
            raise ValueError(
                f"{place.where}: the events nest deeper than {EVENT_DEPTH_LIMIT} levels"
            )
        previous: dict[str, Any] | None = None
        for index, raw in enumerate(events):
            event_place = place.child(index)
            event = check(_OBJECT, raw, event_place.where)
            kind = check(_EVENT_RECORD, event, event_place.where).event
            self.counts.events[kind] += 1
            inner_owner = owner
            if kind == TOOL_EVENT:
                ordinal = self._tool_event(event, event_place)
                if previous is not None and _is_span_of(previous, event):
                    self._span_call[previous["id"]] = ordinal
                inner_owner = ordinal
            elif kind == SANDBOX_EVENT:
                check(_SANDBOX_RECORD, event, event_place.where)
                self._sandbox.append((event, event_place, owner))
            elif kind == SPAN_BEGIN_EVENT:
                span_id = check(_SPAN_BEGIN, event, event_place.where).id
                self._span_parent[span_id] = event.get("parent_id")
            elif kind == SCORE_EVENT:
                if event.get("intermediate") is True:
                    self.intermediate_scores.append(
                        {
                            "timestamp": event.get("timestamp"),
                            "scorer": event.get("scorer"),
                            "score": self.resolver.resolve(event.get("score")),
                        }
                    )
            elif kind not in PASSED_OVER_EVENTS:
                raise ValueError(
                    f"{event_place.where}: unknown Inspect event type {kind!r}. Add it to the"
                    " adapter as an event it maps or as one it passes over."
                )
            # Older logs keep the events of a tool call or a subtask inside it.
            nested = event.get("events")
            if isinstance(nested, list) and nested:
                self.walk(nested, event_place.child("events"), inner_owner, depth + 1)
            previous = event

    def sandbox_operations(self) -> tuple[dict[int, list[_Operation]], list[_Operation]]:
        """Return the sandbox operations of each call and those outside every call."""
        by_call: dict[int, list[_Operation]] = {}
        outside: list[_Operation] = []
        for event, place, owner in self._sandbox:
            if owner is None:
                owner = self._call_of_span(event.get("span_id"))
            resolve = self.resolver.resolve
            operation = _Operation(
                action=event.get("action"),
                cmd=resolve(event.get("cmd")),
                file=resolve(event.get("file")),
                options=resolve(event.get("options")),
                input=resolve(event.get("input")),
                output=resolve(event.get("output")),
                result=event.get("result"),
                timestamp=event.get("timestamp"),
                completed=event.get("completed"),
                source_uri=place.uri,
                where=place.where,
            )
            if owner is None:
                outside.append(operation)
            else:
                by_call.setdefault(owner, []).append(operation)
        return by_call, outside

    def _call_of_span(self, span_id: Any) -> int | None:
        seen: set[str] = set()
        while isinstance(span_id, str) and span_id not in seen:
            if span_id in self._span_call:
                return self._span_call[span_id]
            seen.add(span_id)
            span_id = self._span_parent.get(span_id)
        return None

    def _tool_event(self, event: dict[str, Any], place: _Place) -> int:
        record = check(_TOOL_RECORD, event, place.where)
        started = record.timestamp
        if started is None:
            raise ValueError(f"{place.where}: the tool call has no timestamp")
        ended = record.completed
        if ended is None and self.sample_ended is not None and self.sample_ended >= started:
            ended = self.sample_ended
        if ended is not None and ended < started:
            raise ValueError(
                f"{place.where}: the tool call ends at {ended}, before its start {started}"
            )
        ordinal = len(self.tool_events) + 1
        self.tool_events.append(
            _ToolEvent(
                ordinal=ordinal,
                uri=place.uri,
                function=record.function,
                arguments=self.resolver.resolve(record.arguments or {}),
                started=started,
                ended=ended,
                output=self.resolver.resolve(event.get("result")),
                error=self.resolver.resolve(event.get("error")),
                failed=event.get("failed") is True,
                pending=event.get("pending") is True,
                truncated=event.get("truncated"),
            )
        )
        return ordinal


@dataclass(frozen=True)
class _Run:
    """The exec that ran the command of a call. `output` is None for a job of exec_remote."""

    argv: tuple[str, ...]
    cwd: Any
    exit_code: int | None
    output: str | None


@dataclass(frozen=True)
class _Shell:
    """How the shell of a call ran: its session, its start directory and the reason when
    the call has no command although it ran."""

    command: str | None
    session: str | None = None
    cwd: str | None = None
    no_command: str | None = None


class _CallBuilder:
    """Turn the tool events of one sample, with their sandbox operations, into calls."""

    def __init__(
        self,
        actor_id: str,
        tool_events: list[_ToolEvent],
        operations: dict[int, list[_Operation]],
        counts: _Counts,
    ) -> None:
        self.actor_id = actor_id
        self.counts = counts
        self.calls: list[_Call] = []
        self.labels: dict[int, dict[str, Any]] = {}
        self.mapped = {
            event.ordinal: event.function in MAPPED_TOOLS and _maps(event.function, event.arguments)
            for event in tool_events
        }
        # The one exec of a call of a tool without a mapping, when it runs a shell script.
        self.shell_execs = {
            event.ordinal: operation
            for event in tool_events
            if not self.mapped[event.ordinal]
            and (operation := _shell_exec(operations.get(event.ordinal, []))) is not None
        }
        runs = {
            event.ordinal: _runs([self.shell_execs[event.ordinal]])[0]
            if event.ordinal in self.shell_execs
            else _run_of(event, operations.get(event.ordinal, []))
            for event in tool_events
        }
        triframe = any(
            event.function == SHELL_TOOL and _is_triframe(runs[event.ordinal])
            for event in tool_events
        )
        self.proven_cwd = self._proven_cwd(tool_events, runs)
        sessions = _SessionReader(self.proven_cwd)
        shells: dict[int, _Shell] = {}
        for event in sorted(tool_events, key=lambda item: (item.started, item.ordinal)):
            if event.function != SESSION_TOOL or not event.ran:
                continue
            if self.mapped[event.ordinal]:
                shells[event.ordinal] = sessions.read(event, operations.get(event.ordinal, []))
            else:
                sessions.lose_track()
        for event in tool_events:
            if event.ordinal not in shells:
                shells[event.ordinal] = self._shell(event, runs[event.ordinal], triframe)
        self.carries_over = any(
            shell.command is not None and shell.session is not None for shell in shells.values()
        )
        for event in tool_events:
            shell = shells[event.ordinal]
            session = shell.session
            if self.carries_over and shell.command is not None and session is None:
                session = f"call-{event.ordinal:04d}"
            self.calls.append(self._call(event, runs[event.ordinal], shell, session, operations))
            labels: dict[str, Any] = {}
            if event.ordinal in operations:
                labels[LABEL_SANDBOX] = [item.annotation() for item in operations[event.ordinal]]
            if shell.no_command is not None:
                labels[LABEL_NO_COMMAND] = shell.no_command
                counts.no_command[shell.no_command] += 1
            if shell.command is not None and event.ordinal in self.shell_execs:
                counts.commands_from_exec[self._tool_key(event)] += 1
            if labels:
                self.labels[event.ordinal] = labels

    def _call(
        self,
        event: _ToolEvent,
        run: _Run | None,
        shell: _Shell,
        session: str | None,
        operations: dict[int, list[_Operation]],
    ) -> _Call:
        function = event.function
        self.counts.tool_calls[function] += 1
        if function not in MAPPED_TOOLS or (event.ran and not self.mapped[event.ordinal]):
            self.counts.unmapped_tools[self._tool_key(event)] += 1
        if event.unsuccessful:
            self.counts.failed_calls[f"{function} {event.error_type or 'failed'}"] += 1
        if run is not None and run.exit_code is not None:
            status: int | None = run.exit_code
        elif event.pending:
            status = None
        else:
            status = ERROR_STATUS if event.unsuccessful else 0
        return _Call(
            actor_id=self.actor_id,
            ordinal=event.ordinal,
            started=event.started,
            ended=event.ended,
            operation=function,
            arguments=event.arguments,
            result=event.result(),
            command=shell.command,
            status=status,
            source_uri=event.uri,
            shell_session=session,
            shell_cwd=shell.cwd,
            effects=self._effects(event, operations.get(event.ordinal, [])),
        )

    def _tool_key(self, event: _ToolEvent) -> str:
        """The key of a call of a tool without a mapping in `unmapped_tools`."""
        if event.function in MAPPED_TOOLS:
            return f"{event.function} {OTHER_ARGUMENTS}"
        return event.function

    def _shell(self, event: _ToolEvent, run: _Run | None, triframe: bool) -> _Shell:
        """The command of a call of a tool other than `bash_session`, and where it ran."""
        if not event.ran:
            return _Shell(None)
        operation = self.shell_execs.get(event.ordinal)
        if operation is None:
            command = _command(event.function, event.arguments)
        elif operation.input is not None:
            return _Shell(None, no_command=EXEC_INPUT)
        else:
            command = operation.cmd
        if command is None:
            return _Shell(None)
        if _is_triframe(run):
            return _Shell(command, TRIFRAME_SESSION, _triframe_directory(run))
        if run is None:
            session = TRIFRAME_SESSION if triframe and event.function == SHELL_TOOL else None
            return _Shell(command, session)
        if run.cwd is None:
            return _Shell(command, cwd=self.proven_cwd)
        if isinstance(run.cwd, str) and run.cwd.startswith("/"):
            return _Shell(command, cwd=normalise_path(run.cwd))
        return _Shell(None, no_command=RELATIVE_CWD)

    def _proven_cwd(
        self, tool_events: list[_ToolEvent], runs: dict[int, _Run | None]
    ) -> str | None:
        """The default directory of the sandbox, when the `pwd` calls of the sample prove it."""
        found = {
            directory
            for event in tool_events
            if self.mapped[event.ordinal]
            and (directory := _pwd_directory(event, runs[event.ordinal])) is not None
        }
        if len(found) > 1:
            self.counts.pwd_conflicts += 1
            return None
        if not found:
            return None
        directory = found.pop()
        self.counts.pwd_directories[directory] += 1
        return directory

    def _effects(self, event: _ToolEvent, operations: list[_Operation]) -> tuple[_FileEffect, ...]:
        """The effects that the arguments of a call and its sandbox file operations give."""
        effects: dict[tuple[str, Effect], _FileEffect] = {}
        outcome = Outcome.DENIED if event.error_type in REFUSED_ERRORS else Outcome.APPLIED
        if self.mapped[event.ordinal] and (not event.unsuccessful or outcome is Outcome.DENIED):
            detail: dict[str, Any] = {"tool": event.function}
            if event.function == TEXT_EDITOR:
                detail["command"] = event.arguments.get("command")
            for path, effect in self._paths(event.function, event.arguments):
                effects[(path, effect)] = _FileEffect(path, effect, outcome, detail)
        for operation in operations:
            observed = SANDBOX_FILE_EFFECTS.get(operation.action)
            if observed is None:
                continue
            if not isinstance(operation.file, str) or not operation.file:
                raise ValueError(f"{operation.where}: the {operation.action} names no file")
            if not operation.file.startswith("/"):
                self.counts.unplaced_paths[f"sandbox {operation.action}"] += 1
                continue
            path = normalise_path(operation.file)
            known = effects.get((path, observed))
            detail = {"tool": event.function} if known is None else known.detail
            effects[(path, observed)] = _FileEffect(
                path, observed, Outcome.APPLIED, {**detail, "sandbox": operation.action}
            )
        return tuple(effects.values())

    def _paths(self, function: str, arguments: dict[str, Any]) -> tuple[tuple[str, Effect], ...]:
        """Return the absolute paths that a call of a mapped file tool names, with their effects."""
        if function == TEXT_EDITOR:
            effects, raw_path = TEXT_EDITOR_EFFECTS[arguments["command"]], arguments["path"]
        elif function in READ_TOOLS:
            effects, raw_path = (Effect.READ,), _named_path(function, arguments)
        else:
            return ()
        if not isinstance(raw_path, str) or not raw_path.startswith("/"):
            self.counts.unplaced_paths[function] += 1
            return ()
        path = normalise_path(raw_path)
        return tuple((path, effect) for effect in effects)


def _maps(function: str, arguments: dict[str, Any]) -> bool:
    """True when the arguments of a call are those of the tool of its name that the adapter maps.

    A call with other arguments is a call of another tool of the same name.
    """
    if function in (SHELL_TOOL, PYTHON_TOOL):
        return _command(function, arguments) is not None
    if function == SESSION_TOOL:
        if "action" in arguments:
            action, text = arguments["action"], arguments.get("input")
            return (
                isinstance(action, str)
                and action in SESSION_ACTIONS
                and (text is None or isinstance(text, str))
            )
        return isinstance(arguments.get("command"), str) or arguments.get("restart") is True
    if function == TEXT_EDITOR:
        command, path = arguments.get("command"), arguments.get("path")
        return (
            isinstance(command, str)
            and command in TEXT_EDITOR_EFFECTS
            and isinstance(path, str)
            and bool(path)
        )
    if function in READ_TOOLS:
        return _named_path(function, arguments) is not None
    return False


def _named_path(function: str, arguments: dict[str, Any]) -> str | None:
    """The path that a call of a read tool names, or its default; None when it names none."""
    keys, default = READ_TOOLS[function]
    raw_path = next((arguments[key] for key in keys if key in arguments), default)
    return raw_path if isinstance(raw_path, str) and raw_path else None


def _run_of(event: _ToolEvent, operations: list[_Operation]) -> _Run | None:
    """The one exec of a call that has the arguments that its tool gives its command."""
    command = _command(event.function, event.arguments)
    if command is None:
        return None
    matches = [
        run
        for run in _runs(operations)
        if run.argv[: len(LOGIN_SHELL)] == LOGIN_SHELL
        and len(run.argv) == len(LOGIN_SHELL) + 1
        and _runs_command(event, command, run.argv[-1])
    ]
    return matches[0] if len(matches) == 1 else None


def _runs_command(event: _ToolEvent, command: str, script: str) -> bool:
    """True when `bash -c script` is how the tool of the call runs its command."""
    if event.function == PYTHON_TOOL:
        return script == PYTHON_STDIN
    if script == command:
        return True
    parts = _triframe_parts(script)
    return parts is not None and parts[1] == command


def _runs(operations: list[_Operation]) -> list[_Run]:
    """The execs of a call: those of the sandbox and the jobs that exec_remote started.

    Inspect logs no poll of a job (it polls inside `no_events()`), so a job has no exit code.
    """
    runs: list[_Run] = []
    for operation in operations:
        request = operation.request()
        if request is None:
            argv = operation.argv()
            if argv is not None:
                result = operation.result
                code = result if isinstance(result, int) and result in STATUS_RANGE else None
                output = operation.output if isinstance(operation.output, str) else None
                options = operation.options if isinstance(operation.options, dict) else {}
                runs.append(_Run(argv, options.get("cwd"), code, output))
            continue
        method, params, _ = request
        if method == EXEC_REMOTE_START and isinstance(params.get("command"), str):
            try:
                argv = tuple(shlex.split(params["command"]))
            except ValueError:
                continue
            runs.append(_Run(argv, params.get("cwd"), None, None))
    return runs


def _shell_exec(operations: list[_Operation]) -> _Operation | None:
    """The one exec of a call, when it runs a shell with `-c` and a script; else None."""
    execs = [operation for operation in operations if operation.action == "exec"]
    if len(execs) != 1:
        return None
    argv = execs[0].argv()
    return execs[0] if argv is not None and _runs_script(argv) else None


def _runs_script(argv: tuple[str, ...]) -> bool:
    """True when the argument vector runs one of `EXEC_SHELLS` with `-c` and a script.

    `-c` is a letter of an option word that starts with `-`, before the first operand; the
    script is the next word, and does not start with `-` or `+`.
    """
    if not argv or posixpath.basename(argv[0]) not in EXEC_SHELLS:
        return False
    index = 1
    while index < len(argv):
        word = argv[index]
        if word in SHELL_VALUE_OPTIONS:
            index += 2
        elif word.startswith("-") and "c" in word[1:] and not word.startswith("--"):
            script = argv[index + 1] if index + 1 < len(argv) else None
            return script is not None and not script.startswith(("-", "+"))
        elif len(word) > 1 and word[0] in "-+" and word != "--":
            index += 1
        else:
            return False
    return False


def _triframe_parts(script: str) -> tuple[str, str] | None:
    """The directory and the command of a `triframe_inspect` wrapper, or None."""
    if not script.startswith(TRIFRAME_WRAPPER):
        return None
    directory, newline, command = script.removeprefix(TRIFRAME_WRAPPER).partition("\n")
    return (directory, command) if newline else None


def _is_triframe(run: _Run | None) -> bool:
    """True when the run is the shell wrapper of the `bash` tool of `triframe_inspect`."""
    return run is not None and _triframe_parts(run.argv[-1]) is not None


def _triframe_directory(run: _Run | None) -> str | None:
    """The directory in which the command of a `triframe_inspect` wrapper starts, or None."""
    parts = None if run is None else _triframe_parts(run.argv[-1])
    if run is None or parts is None or not SAFE_DIRECTORY.fullmatch(parts[0]):
        return None
    if run.output is not None and f"cd: {parts[0]}:" in run.output:
        return None
    return normalise_path(parts[0])


def _pwd_directory(event: _ToolEvent, run: _Run | None) -> str | None:
    """The directory that a `pwd` in a new shell in the default directory printed, or None."""
    if (
        event.function != SHELL_TOOL
        or run is None
        or run.cwd is not None
        or run.exit_code not in (0, None)
        or run.argv != (*LOGIN_SHELL, PWD_COMMAND)
        or not isinstance(event.output, str)
    ):
        return None
    directory = event.output.removesuffix("\n")
    if not directory.startswith("/") or _CONTROL_CHARACTER.search(directory) or "\n" in directory:
        return None
    return normalise_path(directory)


@dataclass
class _ShellState:
    """What the log proves about one `bash_session` shell before its next call."""

    name: str
    session: str
    # The directory in which each generation starts, and the one in which this one started
    # until its first submitted line.
    home: str | None
    start_cwd: str | None
    at_prompt: bool = True
    # The text typed since the last return key; None when unknown.
    line: str | None = ""
    # Whether a call used the shell, and the end of the latest one (None: it has no end).
    called: bool = False
    free_from: datetime | None = None


class _SessionReader:
    """Follow the shells of `bash_session` of one sample over their calls.

    `default_cwd` is the default directory of the sandbox when the sample proves it.
    """

    def __init__(self, default_cwd: str | None) -> None:
        self.default_cwd = default_cwd
        self.shells: dict[str, _ShellState] = {}
        self.generations: Counter[str] = Counter()

    def read(self, event: _ToolEvent, operations: list[_Operation]) -> _Shell:
        requests = [request for item in operations if (request := item.request()) is not None]
        created = [
            (result["session_name"], params.get("cwd"))
            for method, params, result in requests
            if method == SESSION_NEW_REQUEST
            and isinstance(result, dict)
            and isinstance(result.get("session_name"), str)
        ]
        named = {
            params["session_name"]
            for method, params, _ in requests
            if method == SESSION_REQUEST and isinstance(params.get("session_name"), str)
        }
        for name, cwd in created:
            self._start(name, cwd)
        if len(named) == 1:
            shell = self.shells.get(next(iter(named))) or self._start(next(iter(named)), None)
        elif created and not named:
            shell = self.shells[created[-1][0]]
        elif not named and len(self.shells) <= 1:
            shell = next(iter(self.shells.values()), None) or self._start("default", None)
        else:
            self.lose_track()
            return _Shell(None, no_command=SHELL_UNKNOWN)
        overlapping = shell.called and (shell.free_from is None or event.started < shell.free_from)
        shell.called, shell.free_from = True, event.ended
        if "action" in event.arguments:
            return self._action(event, shell, overlapping)
        return self._first_version(event, shell, overlapping)

    def lose_track(self) -> None:
        """Leave every shell in an unknown state: a call may have typed into any of them."""
        for shell in self.shells.values():
            shell.at_prompt, shell.line = False, None

    def _start(self, name: str, cwd: Any) -> _ShellState:
        """Start the shell `name` that a request created in `cwd`, or that has no request.

        Without `cwd` the shell starts in the default directory of the sandbox; a relative
        `cwd` leaves the directory unknown.
        """
        if cwd is None:
            home = self.default_cwd
        else:
            home = normalise_path(cwd) if isinstance(cwd, str) and cwd.startswith("/") else None
        return self._generation(name, home)

    def _generation(self, name: str, home: str | None) -> _ShellState:
        generation = self.generations[name]
        self.generations[name] += 1
        shell = _ShellState(
            name=name, session=f"bash_session/{name}/{generation}", home=home, start_cwd=home
        )
        self.shells[name] = shell
        return shell

    def _action(self, event: _ToolEvent, shell: _ShellState, overlapping: bool) -> _Shell:
        """A call with an `action` (see `_maps`: one of `SESSION_ACTIONS`, a text or none)."""
        action = event.arguments["action"]
        text = event.arguments.get("input")
        session = shell.session
        if action == "restart":
            if event.returned and not overlapping:
                session = self._restart(shell).session
            else:
                shell.at_prompt, shell.line = False, None
            return _Shell(None, session)
        if action == "read":
            if overlapping or not event.returned:
                shell.at_prompt, shell.line = False, None
            elif event.output != "":
                shell.at_prompt = _at_prompt(event)
            return _Shell(None, session)
        if action == "interrupt":
            shell.line = None if overlapping else ""
            shell.at_prompt = not overlapping and _at_prompt(event)
            return _Shell(None, session)

        sent = (text or "") + ("\n" if action == "type_submit" else "")
        if overlapping:
            shell.at_prompt, shell.line = False, None
            return _Shell(None, session, no_command=OVERLAPPING_CALL)
        if _CONTROL_CHARACTER.search(sent):
            reason = NOT_AT_PROMPT if not shell.at_prompt else CONTROL_CHARACTER
            shell.line, shell.start_cwd = None, None
            shell.at_prompt = _at_prompt(event)
            return _Shell(None, session, no_command=reason)
        if "\n" not in sent:
            shell.line = None if shell.line is None else shell.line + sent
            if not event.returned:
                shell.at_prompt, shell.line = False, None
            return _Shell(None, session, no_command=NOT_SUBMITTED)

        submitted, _, rest = sent.rpartition("\n")
        line = None if shell.line is None else shell.line + submitted
        at_prompt, start_cwd = shell.at_prompt, shell.start_cwd
        shell.line, shell.start_cwd = rest, None
        shell.at_prompt = _at_prompt(event)
        if line is None:
            return _Shell(None, session, no_command=LINE_UNKNOWN)
        if not at_prompt:
            return _Shell(None, session, no_command=NOT_AT_PROMPT)
        if not line.strip():
            return _Shell(None, session, no_command=BLANK_LINE)
        return _Shell(line, session, start_cwd)

    def _first_version(self, event: _ToolEvent, shell: _ShellState, overlapping: bool) -> _Shell:
        """A call of the first `bash_session`, which ran each command to its end.

        The call restarts the shell or runs its `command` (see `_maps`).
        """
        if event.arguments.get("restart") is True:
            if event.returned and not overlapping:
                return _Shell(None, self._restart(shell).session)
            shell.at_prompt = False
            return _Shell(None, shell.session)
        command: str = event.arguments["command"]
        at_prompt, start_cwd = shell.at_prompt and not overlapping, shell.start_cwd
        shell.at_prompt, shell.start_cwd = event.returned and not overlapping, None
        if not at_prompt:
            reason = OVERLAPPING_CALL if overlapping else NOT_AT_PROMPT
            return _Shell(None, shell.session, no_command=reason)
        if not command.strip():
            return _Shell(None, shell.session, no_command=BLANK_LINE)
        return _Shell(command, shell.session, start_cwd)

    def _restart(self, shell: _ShellState) -> _ShellState:
        """Start the next generation of a shell, which a restart that returned replaced."""
        restarted = self._generation(shell.name, shell.home)
        restarted.called, restarted.free_from = shell.called, shell.free_from
        return restarted


def _at_prompt(event: _ToolEvent) -> bool:
    """True when the output of a call that returned ends with a prompt of the shell."""
    if not event.returned or event.truncated is not None or not isinstance(event.output, str):
        return False
    return event.output.rpartition("\n")[2].endswith(PROMPT_ENDS)


def _command(function: str, arguments: dict[str, Any]) -> str | None:
    """Return the shell command of a `bash` or `python` call, or None when it names none."""
    if function == SHELL_TOOL:
        for key in SHELL_ARGUMENTS:
            if isinstance(arguments.get(key), str):
                text: str = arguments[key]
                return text
    if function == PYTHON_TOOL and isinstance(arguments.get(PYTHON_ARGUMENT), str):
        return python_command(arguments[PYTHON_ARGUMENT])
    return None


def python_command(code: str) -> str:
    """Return the command of the `python` tool: `python3 -` with `code` as its stdin."""
    lines = set(code.split("\n"))
    delimiter = PYTHON_DELIMITER
    while delimiter in lines:
        delimiter += "_"
    return f"python3 - <<'{delimiter}'\n{code}\n{delimiter}"


def _is_span_of(previous: dict[str, Any], tool_event: dict[str, Any]) -> bool:
    """True when `previous` begins the span in which Inspect ran `tool_event`."""
    return (
        previous.get("event") == SPAN_BEGIN_EVENT
        and previous.get("type") == TOOL_SPAN_TYPE
        and previous.get("name") == tool_event.get("function")
        and isinstance(previous.get("id"), str)
    )


def _retry_summary(retry: _Retry, resolver: _Resolver) -> dict[str, Any]:
    """Summarise a retried attempt: its error, and the tool calls of the events it kept."""
    events = retry.events or []
    return {
        "message": resolver.resolve(retry.message),
        "events": len(events),
        "tool_calls": [
            event.get("function") for event in events if event.get("event") == TOOL_EVENT
        ],
    }


def _overlapping(calls: list[_Call]) -> int:
    """Count the calls that start before an earlier call of the same actor ends."""
    count = 0
    latest_end: datetime | None = None
    for call in sorted(calls, key=lambda item: (item.started, item.ordinal)):
        if latest_end is not None and call.started < latest_end:
            count += 1
        end = call.ended or call.started
        latest_end = end if latest_end is None else max(latest_end, end)
    return count


def _run_cwd(records: list[_SampleRecords]) -> str | None:
    """The default directory of the sandboxes of the run, when its samples prove one."""
    specs = [record.actor.attributes["sandbox"] for record in records]
    if any(item != specs[0] for item in specs) or _sandbox_type(specs[0]) in (None, LOCAL_SANDBOX):
        return None
    proven = {record.proven_cwd for record in records if record.proven_cwd is not None}
    return proven.pop() if len(proven) == 1 else None


def _sandbox_type(spec: Any) -> str | None:
    """The type of a sandbox spec: `{"type": ...}`, or `[type, config]` in older logs."""
    if isinstance(spec, dict):
        kind = spec.get("type")
    elif isinstance(spec, list) and spec:
        kind = spec[0]
    else:
        kind = spec
    return kind if isinstance(kind, str) else None


def _unique_actor_ids(records: list[_SampleRecords], location: Path) -> list[str]:
    actor_ids = [record.actor.actor_id for record in records]
    duplicates = sorted(actor_id for actor_id, n in Counter(actor_ids).items() if n > 1)
    if duplicates:
        raise ValueError(f"{location} holds one sample and epoch twice: {', '.join(duplicates)}")
    return actor_ids


def _run_attributes(
    log_format: str, header: dict[str, Any], spec: _Eval, samples: int
) -> dict[str, Any]:
    return {
        "format": log_format,
        "log_version": header.get("version"),
        "status": header.get("status", "started"),
        "inspect_version": (spec.packages or {}).get("inspect_ai"),
        "task": spec.task,
        "task_id": spec.task_id,
        "eval_id": spec.eval_id,
        "inspect_run_id": spec.run_id,
        "model": spec.model,
        "sandbox": spec.sandbox,
        "epochs": (spec.config or {}).get("epochs"),
        "samples": samples,
    }


def _annotation(
    run_id: str, kind: SubjectKind, subject_id: str, label: str, value: Any
) -> Annotation:
    return Annotation(
        run_id=run_id,
        subject_kind=kind,
        subject_id=subject_id,
        label=label,
        value=value,
        source=SOURCE,
    )


def _json_object(text: Any) -> dict[str, Any] | None:
    """The JSON object that a text holds, or None, also when it nests too deep to read."""
    if not isinstance(text, str):
        return None
    try:
        value = json.loads(text)
    except (ValueError, RecursionError):
        return None
    return value if isinstance(value, dict) else None
