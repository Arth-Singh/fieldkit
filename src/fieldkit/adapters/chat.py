"""Adapter for agent trajectories in chat format.

The adapter `chat` reads the trajectory of one agent as the list of messages that its model
saw, in one of two formats:

- OpenAI chat: each message has `role` and `content` (text, a list of parts with `text`, or
  null). An `assistant` message lists its tool calls in `tool_calls`, each with `id` and
  `function` (`name`, and `arguments` as JSON text; an object is read too). A message with
  the role `tool` holds the result of the call `tool_call_id`.
- Anthropic Messages: `content` is a list of blocks. A `tool_use` block is a call with `id`,
  `name` and `input`; a `tool_result` block is the result of the call `tool_use_id`, with
  `content` (text or a list of blocks with `text`) and `is_error`.

One file is one run of one actor, `agent`: a `.json` file that holds the list of messages or
an object with the list in `messages`, or a `.jsonl` (or `.jsonl.gz`) file with one message
per line. Blank lines are not messages.

Checks. The adapter reads the file with the readers of `fieldkit.adapters.files` and checks
the shape of each message where it reads it (`Shape` models). A message that is not an
object, lacks a field that the adapter needs or has one of a wrong type is a `ValueError`
that names the file and the message: `<file> message 3` in a `.json` file, `<file>:12` in a
`.jsonl` file. So is a message of a role other than `system`, `developer`, `user`,
`assistant` and `tool` (a legacy `function` message, which can hold the result of an
action), a non-null legacy `function_call`, and a file without messages.

A result belongs to the last earlier call with its id. Models give a new call the id of an
earlier one (200 of the 2,019 public OpenHands trajectories of SWE-Gym do), so an id can name
a call again once its earlier call has a result. A call whose id names a call that still
waits for its result is an error, and so is a second result for one call. A result whose
call no earlier message holds is counted in `chat.ignored`, not read, and so is a content
block of a type other than `text`, `thinking`, `redacted_thinking`, `image`, `document`,
`tool_use` and `tool_result`. A user message in the form in which OpenHands shows a command
that the user ran in the shell of the agent (`User executed the command:`, or `Observed
result of command executed by user:`) stops the load: the shell then moved in a way that no
call of the agent shows.

Events. Each tool call is one event, in the order of the messages and, in one message, of
the calls. Call `k` of message `m` (block `k` of an Anthropic message) is the event
`call/<m>/<k>`, with `m` and `k` counted from 0; its source is
`<file>#/messages/<m>/tool_calls/<k>` (`#/<m>/...` when the file is a list, `#<line>/...`
in a `.jsonl` file, `content/<k>` for an Anthropic block). Its operation is the tool name and
its arguments the parsed arguments. Arguments that are not a JSON object give an event with
no arguments, no command and no footprint; `unparsed_arguments` counts them. The messages
carry no time, so `ts` is None: the order of the messages is the order of the run, and the
run holds one actor. The output of the calls is not stored.

Sources. The rules follow the source of the tools at these commits:

- OpenHands 0.13.0 (github.com/OpenHands/OpenHands, commit 4ce3b9094a10, CodeAct with function
  calling): `openhands/agenthub/codeact_agent/function_calling.py` (the tools
  `execute_bash` with `command`, `str_replace_editor`, `execute_ipython_cell` and `finish`),
  `openhands/runtime/utils/bash.py` (the pexpect `BashSession`, its PS1 and its
  `split_bash_commands`), `openhands/agenthub/codeact_agent/codeact_agent.py` (how a result
  becomes the text of a message) and
  `openhands/runtime/plugins/agent_skills/file_editor/` (the editor). OpenHands 0.12.0 to
  0.18.0 write the same form of a command result; 0.12.0 and 0.13.0 put `OBSERVATION:\\n`
  before it.
- OpenHands 0.12.3 (commit 24117143aef4): `openhands/runtime/impl/remote/remote_runtime.py`
  and `openhands/runtime/impl/eventstream/eventstream_runtime.py` (the texts of the errors
  of the runtime; 0.13.0 no longer writes them).
- OpenHands 0.62.0 (commit 7fbb48c40679): `openhands/agenthub/codeact_agent/function_calling.py`
  and `tools/` (`execute_bash` with `command`, `is_input` and `timeout`;
  `str_replace_editor`, `execute_ipython_cell` with `code`, `think` with `thought`,
  `finish`), `openhands/runtime/utils/bash.py` (the tmux `BashSession`),
  `openhands/events/observation/commands.py` (`CmdOutputMetadata`, the PS1 of JSON, and
  `to_agent_observation`), `openhands/memory/conversation_memory.py`,
  `openhands/runtime/base.py` and `openhands/controller/agent_controller.py` (an error of the
  runtime), and `openhands/runtime/action_execution_server.py` with openhands-aci 0.3.2
  (github.com/OpenHands/openhands-aci, commit 8fc0592b0668, `openhands_aci/editor/editor.py`).
  OpenHands 0.19.0 (commit 3733c646aff0) and 0.20.0 write this form without its last line
  `[Command finished with exit code N]`, which 0.25.0 and 0.62.0 write.
- Anthropic's reference tools (github.com/anthropics/anthropic-quickstarts,
  `computer-use-demo/computer_use_demo/tools/`): `bash.py` at commit ef0bbbd0b327 (`bash`
  with `command` and `restart`) and `edit.py` at commit 4b2549e8093a
  (`str_replace_based_edit_tool`). The OpenHands editor is a copy of an earlier version of
  this editor (`str_replace_editor`) and writes the same texts.

Tools. `execute_bash` and `bash` run shell commands. `str_replace_editor` and
`str_replace_based_edit_tool` give footprints. `execute_ipython_cell`, `finish` and `think`
are events without a command or a footprint. A call of any other tool is an event without a
command or a footprint, and the actor annotation `chat.ignored` counts it as
`tool:<name>`. A call of a mapped tool whose arguments are not those of the tool (no
`command` text for a shell, no `command` or `path` text for the editor) has no command and no
footprint, and `other_arguments` counts it.

Commands of `execute_bash`. The command is the text of `command`, except in these cases,
where the event has no command and the event annotation `chat.no_command` names the reason
(the run attribute `no_command` counts them):

- `continue`: the text is blank. OpenHands then reads more output of the command that runs.
- `interrupt`: the text is `ctrl+c` (in any case, after the white space is stripped).
  OpenHands 0.13.0 sends SIGINT for it. OpenHands 0.62.0 types it as a command, which runs no
  program unless one of that name is on the path.
- `key`: the text is `C-` and one more character, after the white space is stripped.
  OpenHands 0.62.0 sends it to tmux as a key. OpenHands 0.13.0 types it as a command, which
  runs no program unless one of that name is on the path.
- `not-sent`: the result says that OpenHands did not send the text: `[Your command "<text>"
  is NOT executed. ...]` at its end, `ERROR: No previous running command to interact with.`,
  or `ERROR: Cannot execute multiple commands at once.` (OpenHands 0.62.0).

The text of `is_input` "true" goes to the program that runs, as OpenHands 0.62.0 does it.
When that program has ended, the shell reads the text as a command. The event keeps the
text as its command, because the shell may have run it. A program that reads the text takes
it as input, and the analysis of the command that started the program already covers what
the program can do.

Each `execute_bash` call runs in the one shell of the trajectory (`Event.shell_session`
`execute_bash`): OpenHands keeps one bash for the whole run, and the shell keeps its
directory. The status of a call is None when the call has no result.

The directory of the next command. A result proves the directory in which the next
`execute_bash` call starts (its `Event.shell_cwd`) only in one of these two forms. Calls of
other tools between the two calls do not move the shell: the editor and the IPython kernel
run in other processes.

- The prompt form (OpenHands 0.12.0 to 0.18.0). OpenHands sets the PS1
  `[PEXPECT_BEGIN]\\n$(which python >/dev/null 2>&1 && echo "[Python Interpreter: $(which
  python)]\\n")\\u@\\h:\\w\\n[PEXPECT_END]`, finds it in the output, and shows the prompt as
  `<user>@openhands-workspace:<directory> #` (`$` for a user other than root) after the
  output, with `[Python Interpreter: <path>]` before it when bash finds python. The text of
  the message ends with that prompt line, a space, and the line `[Command finished with exit
  code N]`. The directory is the `\\w` of bash: it proves the directory only when it is an
  absolute path (a `~` path is not). The proof holds only while the shell and OpenHands are
  in step: up to the first `execute_bash` call whose result is in neither this form with N
  other than -1 nor the `interrupt` form below (a call without a result is such a call).
  After a result with exit code -1 (the command still runs) or an error, a later text can
  go to the program that runs, and a later prompt can be one that bash printed before the
  command of its call ran. OpenHands splits a text into its top-level commands, runs them one
  after the other, and keeps the interpreter line of the last one that showed it: when the
  text before that line ends with a prompt line of its own, the last command did not show
  it, and the result proves no directory.
- The metadata form (OpenHands 0.19.0 and later). The PS1 prints a JSON block between
  `###PS1JSON###` and `###PS1END###` with the `$(pwd)` and the `$?` of the shell. A result of
  a command that ended ends with `[The command completed with exit code N.]` (with `CTRL+X
  was sent.` for a key), then `[Current working directory: <directory>]`, an optional
  `[Python interpreter: <path>]`, and, in OpenHands 0.25.0 and later, `[Command finished
  with exit code N]` with N not -1. The directory proves the start of the next command when
  it is absolute.

A result in any other form proves nothing: a timeout, an interrupt, a text that went to a
running program, an error, or no result. The next command then has no recorded directory;
the shell analysis starts it where the earlier commands leave the shell, or in an unknown
directory (see `fieldkit.enrich.infer_shell_footprints`). The first command has no proof:
OpenHands starts the shell in the work directory of the sandbox, which the messages do not
name. Declare it with `fieldkit ingest --shell-cwd`.

Status of `execute_bash`. In the prompt form, N of `[Command finished with exit code N]`; in
the metadata form, N of that line or, without it, of the `[The command completed with exit
code N.]` line. None for -1 (the command still runs, or OpenHands read no exit code), and
None when the output ends with `SIGINT was sent to interrupt the command, but failed. The
command was killed.]`: N is then the status of the `kill` that OpenHands ran. The
`interrupt` form of OpenHands 0.13.0, `[SIGINT was sent to interrupt the command.]` and
`[Command finished with exit code 130]` with no prompt, gives 130, the value that OpenHands
sets for an interrupt. A result in no other form gives the N of its last line
`[Command finished with exit code N]`, or None.

`bash`. Anthropic's tool writes `command` and an `echo` of a sentinel to the stdin of one
bash process, so the shell keeps its directory. `restart` true starts a new bash, the next
`Event.shell_session` `bash/<n>`; the event has no command (reason `restart`). The output
holds no directory and no exit code: no call has a proven directory or a status. A harness
that starts a new shell for each call has fewer ways to move the directory, so the same
rules hold for it.

Files. An editor call (`str_replace_editor`, `str_replace_based_edit_tool`) with an
absolute `path` gives observed footprints on that path: `view` reads (a file or a
directory), `create` and `undo_edit` write, `str_replace` and `insert` read and write. The
editors refuse a relative path; such a path gives no footprint, and `unplaced_paths` counts
it. Only a refusal of the editor removes the footprints of a call (outcome `failed`): a
result that starts with `ERROR:\\n` (the error of the editor, as OpenHands writes it), or a
result with `is_error`. The editors check their arguments and the path before they change a
file, with one exception: a write that fails (`Ran into <error> while trying to write to
<path>`) can leave the file cut off, so that error keeps the footprints (`write-failed`),
unless the error is one with which `open` refuses the file before it empties it (`[Errno 2]
No such file or directory`, `[Errno 13] Permission denied`, `[Errno 20] Not a directory`,
`[Errno 21] Is a directory`).

An error of OpenHands, a result whose last line is `[Error occurred in processing last
action]`, keeps the footprints. OpenHands writes that line after each error, also after an
error of its runtime, which can come after the action server started the action. The
outcome is `runtime-error` for the texts of the runtime: `[Runtime (ID=<id>)] Action
execution failed: <error>` (a 503 or a 504 of its HTTP request, for example), `[Runtime
(ID=<id>)] Action execution timed out`, `Action execution failed: <error>` and `Action
execution timed out after <N> seconds.` (OpenHands 0.12.3), and the two texts with which
the controller of OpenHands 0.62.0 answers an action that has no result when the agent
stops, without knowledge of what the runtime did (`The action has not been executed due to
a runtime error. ...`, `Stop button pressed. The action has not been executed.`). It is
`openhands-error` for any other text. OpenHands 0.12.3 makes its texts a fatal error that
stops the agent; the SWE-Gym trajectories show them with the error line and with calls
after them, so the OpenHands that wrote them differs from the release there. A call without
a result (`no-result`) keeps its footprints too: the log does not say that it failed.

The footprints of a call with the outcome `write-failed`, `runtime-error`,
`openhands-error` or `no-result` have that outcome under `unconfirmed` in their `detail`
(`{"unconfirmed": "runtime-error"}`, for example): the result does not show what the call
did. Their `Footprint.outcome` stays `applied`, so the shell analysis and the checks count
their writes as changes. A result in another form,
such as the traceback of the IPython cell that ran the editor of OpenHands 0.13.0, is
`applied` and keeps the footprints without that detail. The run attribute `editor` counts
the calls by command and outcome. The text of a created file is not given to the shell
analysis, which takes file contents only from shell commands: a later run of the file is
analysed as a run of a file of unknown content.

`execute_ipython_cell`. The code runs in a Jupyter kernel that keeps its names, imports and
working directory from one cell to the next, and IPython reads `!` lines as shell commands
and `%` lines as magics, both with values of Python in them. No analysis of one cell alone
can say what it does, so the event has no command, with the reason `ipython-cell`. The cell
does not move the directory of the bash shell.

The run. The actor keeps its directory from one command to the next
(`Actor.shell_cwd_carries_over`) when an event has a command. The run has no `shell_cwd`:
the messages prove the directory of single commands, not of the run. Its attributes count
what the file held: `messages`; `tool_calls` and `calls_without_result` by tool;
`unparsed_arguments` and `other_arguments`; `no_command` by reason; `bash_results`, the
results of `execute_bash` by form (`prompt`, `metadata`, `interrupt`, `other`, and `none`
for no result); `editor`, the editor calls by command and outcome (`applied`, `failed`,
`write-failed`, `runtime-error`, `openhands-error`, `no-result`); `unplaced_paths`;
`cwd_proofs`, the events with a proven start directory; and `out_of_step_at`, the
`execute_bash` event after which the prompt form proves no directory, or None.

What the adapter cannot know. OpenHands finds its prompt with a regular expression on the
output of the shell. A program that prints text of the form of a PS1 makes OpenHands read a
false prompt, and the message cannot show it. OpenHands strips white space at the end of the
directory of the prompt form, so a directory whose name ends in white space shows as
another one. An error of the runtime of OpenHands does not say whether the action ran: the
footprints of an editor call stay with an unknown outcome, the next `execute_bash` command
has no proven start, and what a command did before the error is not in the log. OpenHands
0.62.0 removes a call that has no result from the messages that the model sees
(`ConversationMemory._filter_unmatched_tool_calls`), so a trajectory made of those messages
does not show that call.
"""

from __future__ import annotations

import json
import re
from collections import Counter
from collections.abc import Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, TypeAdapter

from fieldkit.adapters.files import Shape, check, read_json
from fieldkit.adapters.transcripts import read_records
from fieldkit.model import (
    UNCONFIRMED_KEY,
    Actor,
    ActorKind,
    Annotation,
    Effect,
    Event,
    EventKind,
    Footprint,
    Origin,
    ResourceKind,
    Run,
    RunBundle,
    SubjectKind,
)
from fieldkit.resources import file_resource
from fieldkit.streams import normalise_path

ADAPTER = "chat"
ACTOR_ID = "agent"
EXTRACTOR = "chat.tool"
LABEL_IGNORED = "chat.ignored"
LABEL_NO_COMMAND = "chat.no_command"
JSON_SUFFIX = ".json"
JSONL_SUFFIXES = (".jsonl", ".jsonl.gz")

READ_ROLES = frozenset({"system", "developer", "user", "assistant", "tool"})
# Content blocks and parts that hold no tool call and no result.
PLAIN_BLOCKS = frozenset({"text", "thinking", "redacted_thinking", "image", "document"})
TOOL_USE_BLOCK = "tool_use"
TOOL_RESULT_BLOCK = "tool_result"
UNPAIRED_RESULT = "result without its call"
# The user messages with which OpenHands shows a command that the user ran in the shell.
USER_COMMAND_TEXTS = (
    "User executed the command:\n",
    "Observed result of command executed by user:",
)

EXECUTE_BASH = "execute_bash"
BASH = "bash"
EDITORS = frozenset({"str_replace_editor", "str_replace_based_edit_tool"})
IPYTHON = "execute_ipython_cell"
MAPPED_TOOLS = frozenset({EXECUTE_BASH, BASH, *EDITORS, IPYTHON, "finish", "think"})
EDITOR_EFFECTS: dict[str, tuple[Effect, ...]] = {
    "view": (Effect.READ,),
    "create": (Effect.WRITE,),
    "str_replace": (Effect.READ, Effect.WRITE),
    "insert": (Effect.READ, Effect.WRITE),
    "undo_edit": (Effect.WRITE,),
}

# Reasons for an event of a shell tool, or an IPython cell, without a command.
CONTINUE = "continue"
INTERRUPT = "interrupt"
KEY = "key"
NOT_SENT = "not-sent"
RESTART = "restart"
IPYTHON_CELL = "ipython-cell"

INTERRUPT_TEXT = "ctrl+c"
# A key that OpenHands 0.62.0 sends to tmux: `C-` and one character.
KEY_PREFIX = "C-"
KEY_LENGTH = 3
# The whole result of an `is_input` text when no command runs, and the start of the error
# for a text of several commands (OpenHands 0.62.0).
NO_RUNNING_COMMAND = "ERROR: No previous running command to interact with."
MULTIPLE_COMMANDS = "ERROR: Cannot execute multiple commands at once.\n"
NOT_EXECUTED = '[Your command "{command}" is NOT executed. The previous command is still running'

# Results of the editors and of OpenHands.
OBSERVATION_PREFIX = "OBSERVATION:\n"
EDITOR_ERROR_PREFIX = "ERROR:\n"
OPENHANDS_ERROR_LINE = "\n[Error occurred in processing last action]"
WRITE_ERROR = re.compile(r"Ran into (.*) while trying to write to ", re.DOTALL)
# The errors with which Python's `open` refuses to open a file for writing, before it empties
# the file (as `str` of the `OSError` on Linux).
OPEN_ERRORS = (
    "[Errno 2] No such file or directory",
    "[Errno 13] Permission denied",
    "[Errno 20] Not a directory",
    "[Errno 21] Is a directory",
)
# The errors of the runtime of OpenHands, which can come after the action server started the
# action: the remote and the event stream runtime of OpenHands 0.12.3, and the texts that the
# controller of OpenHands 0.62.0 gives an action that has no result when the agent stops.
RUNTIME_ID = r"\[Runtime \(ID=[^\n]*?\)\] "
RUNTIME_ERRORS = re.compile(
    "|".join(
        (
            rf"(?:{RUNTIME_ID})?Action execution failed: .*",
            rf"{RUNTIME_ID}Action execution timed out",
            r"Action execution timed out after [0-9.]+ seconds\.",
            re.escape(
                "The action has not been executed due to a runtime error. The runtime system may"
                " have crashed and restarted due to resource constraints. Any previously"
                " established system state, dependencies, or environment variables may have"
                " been lost."
            ),
            re.escape("Stop button pressed. The action has not been executed."),
        )
    ),
    re.DOTALL,
)
APPLIED = "applied"
FAILED = "failed"
WRITE_FAILED = "write-failed"
RUNTIME_ERROR = "runtime-error"
OPENHANDS_ERROR = "openhands-error"
NO_RESULT = "no-result"
# The outcomes of a call whose result does not show what it did to the file. Its footprints
# stay, with the outcome under UNCONFIRMED_KEY in their detail.
UNCONFIRMED_OUTCOMES = frozenset({WRITE_FAILED, RUNTIME_ERROR, OPENHANDS_ERROR, NO_RESULT})

# The results of `execute_bash`.
FINISHED_LINE = re.compile(r"\n\[Command finished with exit code (-?[0-9]+)\]\Z")
PROMPT_LINE = re.compile(r"\n([a-z0-9_-]*)@openhands-workspace:([^\n]*) ([#$]) \Z")
INTERPRETER = "[Python Interpreter: "
ROOT = "root"
ROOT_SIGN = "#"
SIGINT_NOTE = "[SIGINT was sent to interrupt the command.]"
KILLED_NOTE = "SIGINT was sent to interrupt the command, but failed. The command was killed.]"
# The status that OpenHands 0.13.0 gives a command that SIGINT interrupted.
SIGINT_STATUS = 130
METADATA_TAIL = re.compile(
    r"\n\[The command completed with exit code (-?[0-9]+)\.(?: CTRL\+. was sent\.)?\]"
    r"\n\[Current working directory: ([^\n]*)\]"
    r"(?:\n\[Python interpreter: [^\n]*\])?"
    r"(?:\n\[Command finished with exit code (-?[0-9]+)\])?\Z"
)
NOT_FINISHED = -1
PROMPT_FORM = "prompt"
METADATA_FORM = "metadata"
INTERRUPT_FORM = "interrupt"
OTHER_FORM = "other"

Text = Annotated[str, Field(min_length=1)]


class _Conversation(Shape):
    messages: list[Any]


class _Function(Shape):
    name: Text
    arguments: str | dict[str, Any]


class _ToolCall(Shape):
    id: Text
    function: _Function


class _Message(Shape):
    role: str
    content: str | list[dict[str, Any]] | None = None
    tool_calls: list[_ToolCall] | None = None
    function_call: Any = None


class _ToolMessage(Shape):
    tool_call_id: Text


class _Block(Shape):
    type: str


class _TextBlock(Shape):
    text: str


class _ToolUse(Shape):
    id: Text
    name: Text
    input: dict[str, Any]


class _ToolResult(Shape):
    tool_use_id: Text
    content: str | list[dict[str, Any]] | None = None
    is_error: bool = False


_OBJECT: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])
_CONVERSATION = TypeAdapter(_Conversation)
_MESSAGE = TypeAdapter(_Message)
_TOOL_MESSAGE = TypeAdapter(_ToolMessage)
_BLOCK = TypeAdapter(_Block)
_TEXT_BLOCK = TypeAdapter(_TextBlock)
_TOOL_USE = TypeAdapter(_ToolUse)
_TOOL_RESULT = TypeAdapter(_ToolResult)


@dataclass(frozen=True)
class _Result:
    text: str
    is_error: bool


@dataclass
class _Call:
    """One tool call. `arguments` is None when they are not a JSON object."""

    event_id: str
    source: str
    name: str
    arguments: dict[str, Any] | None
    result: _Result | None = None


@dataclass(frozen=True)
class _Placed:
    """Message `index` of the file: where an error names it, and its place in a source URI."""

    value: Any
    index: int
    where: str
    place: str


@dataclass
class _Counts:
    """What the file held that gave no record. It becomes run attributes."""

    tool_calls: Counter[str] = field(default_factory=Counter)
    without_result: Counter[str] = field(default_factory=Counter)
    unparsed_arguments: Counter[str] = field(default_factory=Counter)
    other_arguments: Counter[str] = field(default_factory=Counter)
    no_command: Counter[str] = field(default_factory=Counter)
    bash_results: Counter[str] = field(default_factory=Counter)
    unplaced_paths: Counter[str] = field(default_factory=Counter)
    editor: dict[str, Counter[str]] = field(default_factory=dict)

    def as_attributes(self) -> dict[str, Any]:
        return {
            "tool_calls": dict(sorted(self.tool_calls.items())),
            "calls_without_result": dict(sorted(self.without_result.items())),
            "unparsed_arguments": dict(sorted(self.unparsed_arguments.items())),
            "other_arguments": dict(sorted(self.other_arguments.items())),
            "no_command": dict(sorted(self.no_command.items())),
            "bash_results": dict(sorted(self.bash_results.items())),
            "unplaced_paths": dict(sorted(self.unplaced_paths.items())),
            "editor": {
                command: dict(sorted(outcomes.items()))
                for command, outcomes in sorted(self.editor.items())
            },
        }


class ChatAdapter:
    name = ADAPTER

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        ignored: Counter[str] = Counter()
        placed = list(_messages(location))
        if not placed:
            raise ValueError(f"{location} holds no messages")
        calls = _calls(placed, ignored)
        builder = _Builder(run_id, source_uri, ignored)
        for seq, call in enumerate(calls):
            builder.add(seq, call)
        annotations = [
            Annotation(
                run_id=run_id,
                subject_kind=SubjectKind.ACTOR,
                subject_id=ACTOR_ID,
                label=LABEL_IGNORED,
                value=dict(sorted(ignored.items())),
                source=EXTRACTOR,
            ),
            *builder.annotations,
        ]
        has_command = any(event.command is not None for event in builder.events)
        return RunBundle(
            run=Run(
                run_id=run_id,
                adapter=self.name,
                source_uri=source_uri,
                attributes={
                    "messages": len(placed),
                    "cwd_proofs": sum(event.shell_cwd is not None for event in builder.events),
                    "out_of_step_at": builder.out_of_step_at,
                    **builder.counts.as_attributes(),
                },
            ),
            actors=(
                Actor(
                    run_id=run_id,
                    actor_id=ACTOR_ID,
                    kind=ActorKind.AGENT,
                    shell_cwd_carries_over=has_command,
                    attributes={"tools": sorted(builder.counts.tool_calls)},
                ),
            ),
            events=tuple(builder.events),
            footprints=tuple(builder.footprints),
            annotations=tuple(annotations),
        )


def _messages(location: Path) -> Iterator[_Placed]:
    """Yield each message of the file, with where an error names it."""
    name = location.name
    if name.endswith(JSONL_SUFFIXES):
        for index, (number, record) in enumerate(read_records(location)):
            yield _Placed(record, index, f"{location}:{number}", str(number))
    elif name.endswith(JSON_SUFFIX):
        data = read_json(location)
        if isinstance(data, list):
            messages, pointer = data, ""
        elif isinstance(data, dict):
            messages, pointer = check(_CONVERSATION, data, str(location)).messages, "/messages"
        else:
            raise ValueError(
                f"{location}: a chat file holds a list of messages or an object with"
                " `messages`, not a JSON value of another type"
            )
        for index, message in enumerate(messages):
            yield _Placed(message, index, f"{location} message {index}", f"{pointer}/{index}")
    else:
        raise ValueError(
            f"a chat trajectory is one {JSON_SUFFIX} file or one {' or '.join(JSONL_SUFFIXES)}"
            f" file, got {location}"
        )


def _calls(placed: list[_Placed], ignored: Counter[str]) -> list[_Call]:
    """Read the tool calls of the messages in order, each with its result."""
    calls: list[_Call] = []
    # The id of a call -> the last call with that id.
    by_id: dict[str, _Call] = {}

    def add(call_id: str, call: _Call, where: str) -> None:
        earlier = by_id.get(call_id)
        if earlier is not None and earlier.result is None:
            raise ValueError(
                f"{where}: a second tool call with the id {call_id!r} before the result of"
                " the first"
            )
        by_id[call_id] = call
        calls.append(call)

    def take_result(call_id: str, result: _Result, where: str) -> None:
        call = by_id.get(call_id)
        if call is None:
            ignored[UNPAIRED_RESULT] += 1
            return
        if call.result is not None:
            raise ValueError(f"{where}: a second result for the tool call {call_id!r}")
        call.result = result

    for item in placed:
        place, index = item.place, item.index
        message = check(_MESSAGE, check(_OBJECT, item.value, item.where), item.where)
        if message.function_call is not None:
            raise ValueError(
                f"{item.where}: a legacy `function_call`, which the adapter does not read"
            )
        if message.role not in READ_ROLES:
            raise ValueError(
                f"{item.where}: a message with the role {message.role!r}, which the adapter"
                " does not read"
            )
        if message.tool_calls and message.role != "assistant":
            raise ValueError(f"{item.where}: tool calls in a {message.role} message")
        for position, tool_call in enumerate(message.tool_calls or []):
            add(
                tool_call.id,
                _Call(
                    event_id=f"call/{index}/{position}",
                    source=f"{place}/tool_calls/{position}",
                    name=tool_call.function.name,
                    arguments=_arguments(tool_call.function.arguments),
                ),
                item.where,
            )
        if message.role == "tool":
            call_id = check(_TOOL_MESSAGE, item.value, item.where).tool_call_id
            text = _text(message.content, item.where)
            take_result(call_id, _Result(text, is_error=False), item.where)
            continue
        if not isinstance(message.content, list):
            if message.role == "user":
                _check_user_text(message.content or "", item.where)
            continue
        for position, raw in enumerate(message.content):
            where = f"{item.where} content {position}"
            kind = check(_BLOCK, raw, where).type
            if kind == TOOL_USE_BLOCK:
                use = check(_TOOL_USE, raw, where)
                add(
                    use.id,
                    _Call(
                        event_id=f"call/{index}/{position}",
                        source=f"{place}/content/{position}",
                        name=use.name,
                        arguments=use.input,
                    ),
                    where,
                )
            elif kind == TOOL_RESULT_BLOCK:
                result = check(_TOOL_RESULT, raw, where)
                text = _text(result.content, where)
                take_result(result.tool_use_id, _Result(text, result.is_error), where)
            elif kind == "text":
                if message.role == "user":
                    _check_user_text(check(_TEXT_BLOCK, raw, where).text, where)
            elif kind not in PLAIN_BLOCKS:
                ignored[f"block:{kind}"] += 1
    return calls


def _arguments(arguments: str | dict[str, Any]) -> dict[str, Any] | None:
    """The arguments of a call as an object, or None when the text is not a JSON object."""
    if isinstance(arguments, dict):
        return arguments
    try:
        parsed = json.loads(arguments)
    except (ValueError, RecursionError):
        return None
    return parsed if isinstance(parsed, dict) else None


def _text(content: str | list[dict[str, Any]] | None, where: str) -> str:
    """The text of a result: the text itself, or the `text` of its text parts or blocks."""
    if content is None:
        return ""
    if isinstance(content, str):
        return content
    parts = []
    for position, raw in enumerate(content):
        part_where = f"{where} part {position}"
        if check(_BLOCK, raw, part_where).type == "text":
            parts.append(check(_TEXT_BLOCK, raw, part_where).text)
    return "".join(parts)


def _check_user_text(text: str, where: str) -> None:
    for form in USER_COMMAND_TEXTS:
        if text.lstrip("\n").startswith(form):
            raise ValueError(
                f"{where}: a command that the user ran in the shell of the agent"
                f" ({form.strip()!r}), which the adapter does not read"
            )


@dataclass(frozen=True)
class _BashResult:
    """What the result of an `execute_bash` call proves.

    `cwd_after` is the directory in which the next command starts, when the result proves
    it. `in_step` is false when the shell and OpenHands can be out of step after the call.
    """

    form: str
    status: int | None
    cwd_after: str | None
    in_step: bool


NO_BASH_RESULT = _BashResult(OTHER_FORM, None, None, in_step=False)


def read_bash_result(text: str) -> _BashResult:
    """Read the result of an `execute_bash` call. See the module docstring."""
    metadata = METADATA_TAIL.search(text)
    # The metadata form has no line `[Command finished with exit code -1]`: such a line is
    # the end of a result of the prompt form whose output ends with the metadata lines.
    if metadata is not None and metadata.group(3) != str(NOT_FINISHED):
        code = int(metadata.group(3) if metadata.group(3) is not None else metadata.group(1))
        return _BashResult(METADATA_FORM, _status(code), _absolute(metadata.group(2)), True)
    finished = FINISHED_LINE.search(text)
    if finished is None:
        return NO_BASH_RESULT
    code = int(finished.group(1))
    body = text[: finished.start()]
    if code == NOT_FINISHED:
        return _BashResult(OTHER_FORM, None, None, in_step=False)
    prompt = PROMPT_LINE.search(body)
    if prompt is None or (prompt.group(1) == ROOT) != (prompt.group(3) == ROOT_SIGN):
        if body.endswith(SIGINT_NOTE) and code == SIGINT_STATUS:
            return _BashResult(INTERRUPT_FORM, code, None, in_step=True)
        if body.endswith(KILLED_NOTE):
            return _BashResult(INTERRUPT_FORM, None, None, in_step=True)
        return _BashResult(OTHER_FORM, code, None, in_step=False)
    output = _output_before_prompt(body[: prompt.start()])
    if output is None:
        return _BashResult(PROMPT_FORM, code, None, in_step=True)
    status = None if output.rstrip().endswith(KILLED_NOTE) else code
    return _BashResult(PROMPT_FORM, status, _absolute(prompt.group(2)), in_step=True)


def _output_before_prompt(before: str) -> str | None:
    """The output of the command before the prompt line, or None when the prompt line is
    that of an earlier command: the last command showed its own prompt line and no
    interpreter line, and OpenHands put the interpreter line of an earlier one after it."""
    last_line = before[before.rfind("\n") + 1 :]
    if INTERPRETER not in last_line:
        return before
    output = before[: before.rfind(INTERPRETER)]
    return None if PROMPT_LINE.search(output) else output


def _status(code: int) -> int | None:
    return None if code == NOT_FINISHED else code


def _absolute(directory: str) -> str | None:
    return normalise_path(directory) if directory.startswith("/") else None


def _not_sent(text: str, result: _Result | None) -> bool:
    """True when the result says that OpenHands did not send the text to the shell."""
    if result is None:
        return False
    body = result.text.removeprefix(OBSERVATION_PREFIX)
    if body == NO_RUNNING_COMMAND:
        return True
    if body.startswith(MULTIPLE_COMMANDS) and body.endswith(OPENHANDS_ERROR_LINE):
        return True
    # OpenHands ends every result with a text of its own, so the output of a command cannot
    # stand at the end in the place of this one.
    marker = "\n" + NOT_EXECUTED.format(command=text.strip())
    at = body.rfind(marker)
    return at != -1 and body.endswith("]") and "\n[" not in body[at + len(marker) :]


def no_command_reason(text: str, result: _Result | None) -> str | None:
    """Why the text of an `execute_bash` call is not a command, or None when it is one."""
    stripped = text.strip()
    if not stripped:
        return CONTINUE
    if stripped.lower() == INTERRUPT_TEXT:
        return INTERRUPT
    if stripped.startswith(KEY_PREFIX) and len(stripped) == KEY_LENGTH:
        return KEY
    if _not_sent(text, result):
        return NOT_SENT
    return None


def editor_outcome(command: str, result: _Result | None) -> str:
    """Whether an editor call changed what it names. See the module docstring."""
    if result is None:
        return NO_RESULT
    body = result.text.removeprefix(OBSERVATION_PREFIX)
    if body.startswith(EDITOR_ERROR_PREFIX):
        return _refusal(command, body.removeprefix(EDITOR_ERROR_PREFIX))
    if body.endswith(OPENHANDS_ERROR_LINE):
        if RUNTIME_ERRORS.fullmatch(body.removesuffix(OPENHANDS_ERROR_LINE)):
            return RUNTIME_ERROR
        return OPENHANDS_ERROR
    if result.is_error:
        return _refusal(command, body)
    return APPLIED


def _refusal(command: str, error: str) -> str:
    """The outcome of an editor call whose result is the error of the editor."""
    write_error = WRITE_ERROR.match(error)
    if (
        write_error is None
        or Effect.WRITE not in EDITOR_EFFECTS.get(command, ())
        or write_error.group(1).startswith(OPEN_ERRORS)
    ):
        return FAILED
    return WRITE_FAILED


class _Builder:
    """Turn the calls of a trajectory into events, footprints and annotations."""

    def __init__(self, run_id: str, source_uri: str, ignored: Counter[str]) -> None:
        self.run_id = run_id
        self.source_uri = source_uri
        self.ignored = ignored
        self.counts = _Counts()
        self.events: list[Event] = []
        self.footprints: list[Footprint] = []
        self.annotations: list[Annotation] = []
        # The proven start of the next `execute_bash` command, and whether the shell of the
        # prompt form is in step with OpenHands.
        self.next_cwd: str | None = None
        self.in_step = True
        self.out_of_step_at: str | None = None
        self.bash_generation = 0

    def add(self, seq: int, call: _Call) -> None:
        self.counts.tool_calls[call.name] += 1
        if call.result is None:
            self.counts.without_result[call.name] += 1
        command: str | None = None
        session: str | None = None
        cwd: str | None = None
        status: int | None = None
        reason: str | None = None
        effects: tuple[tuple[str, Effect], ...] = ()
        detail: dict[str, Any] = {}
        arguments = call.arguments
        if call.name not in MAPPED_TOOLS:
            self.ignored[f"tool:{call.name}"] += 1
        if arguments is None:
            self.counts.unparsed_arguments[call.name] += 1
            arguments = {}
            if call.name == EXECUTE_BASH:
                self._leave_step(call)
        elif call.name == EXECUTE_BASH:
            text = arguments.get("command")
            if isinstance(text, str):
                cwd, status, reason = self._execute_bash(call, text)
                if reason is None:
                    command, session = text, EXECUTE_BASH
            else:
                self.counts.other_arguments[call.name] += 1
                self._leave_step(call)
        elif call.name == BASH:
            command, session, reason = self._bash(call, arguments)
        elif call.name in EDITORS:
            effects, detail = self._editor(call, arguments)
        elif call.name == IPYTHON:
            reason = IPYTHON_CELL
        if reason is not None:
            self.counts.no_command[reason] += 1
            self.annotations.append(
                Annotation(
                    run_id=self.run_id,
                    subject_kind=SubjectKind.EVENT,
                    subject_id=call.event_id,
                    label=LABEL_NO_COMMAND,
                    value=reason,
                    source=EXTRACTOR,
                )
            )
        self.events.append(
            Event(
                run_id=self.run_id,
                event_id=call.event_id,
                seq=seq,
                actor_id=ACTOR_ID,
                kind=EventKind.TOOL_CALL,
                operation=call.name,
                arguments=arguments,
                command=command,
                status=status,
                source_uri=f"{self.source_uri}#{call.source}",
                shell_session=session,
                shell_cwd=cwd,
            )
        )
        for path, effect in effects:
            resource, scope = file_resource(path, ACTOR_ID, ())
            self.footprints.append(
                Footprint(
                    run_id=self.run_id,
                    event_id=call.event_id,
                    seq=seq,
                    actor_id=ACTOR_ID,
                    resource=resource,
                    resource_kind=ResourceKind.FILE,
                    scope=scope,
                    effect=effect,
                    origin=Origin.OBSERVED,
                    extractor=EXTRACTOR,
                    detail=dict(detail),
                )
            )

    def _leave_step(self, call: _Call) -> None:
        """The call can have left the shell where no later result proves a directory."""
        self.next_cwd = None
        if self.in_step:
            self.in_step = False
            self.out_of_step_at = call.event_id

    def _execute_bash(self, call: _Call, text: str) -> tuple[str | None, int | None, str | None]:
        """Return the start directory, the status and the reason for no command of a call."""
        start = self.next_cwd
        reason = no_command_reason(text, call.result)
        if call.result is None:
            self.counts.bash_results["none"] += 1
            self._leave_step(call)
            return start, None, reason
        result = read_bash_result(call.result.text)
        self.counts.bash_results[result.form] += 1
        if not result.in_step:
            self._leave_step(call)
        if result.form == PROMPT_FORM and not self.in_step:
            self.next_cwd = None
        else:
            self.next_cwd = result.cwd_after
        return start, result.status, reason

    def _bash(
        self, call: _Call, arguments: dict[str, Any]
    ) -> tuple[str | None, str | None, str | None]:
        """Return the command, the shell session and the reason for no command of a call."""
        if arguments.get("restart") is True:
            self.bash_generation += 1
            return None, None, RESTART
        text = arguments.get("command")
        if not isinstance(text, str):
            self.counts.other_arguments[call.name] += 1
            return None, None, None
        return text, f"{BASH}/{self.bash_generation}", None

    def _editor(
        self, call: _Call, arguments: dict[str, Any]
    ) -> tuple[tuple[tuple[str, Effect], ...], dict[str, Any]]:
        """Return the paths and effects that an editor call had, and the detail of each."""
        command, path = arguments.get("command"), arguments.get("path")
        if not isinstance(command, str) or not isinstance(path, str):
            self.counts.other_arguments[call.name] += 1
            return (), {}
        outcome = editor_outcome(command, call.result)
        self.counts.editor.setdefault(command, Counter())[outcome] += 1
        if outcome == FAILED:
            return (), {}
        if not path.startswith("/"):
            self.counts.unplaced_paths[call.name] += 1
            return (), {}
        target = normalise_path(path)
        effects = tuple((target, effect) for effect in EDITOR_EFFECTS.get(command, ()))
        return effects, {UNCONFIRMED_KEY: outcome} if outcome in UNCONFIRMED_OUTCOMES else {}
