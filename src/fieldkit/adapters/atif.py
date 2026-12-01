"""Adapter for trajectories in the Agent Trajectory Interchange Format (ATIF) of Harbor.

The adapter `atif` reads one ATIF document: a `.json` file such as the `trajectory.json`
that Harbor writes for each trial, of any schema version from `ATIF-v1.0` to `ATIF-v1.8`.
One file is one run.

Sources. The rules follow Harbor (github.com/harbor-framework/harbor) at commit
cf4bd0043f4e (2026-11-25): the RFC `rfcs/0001-trajectory-format.md` (ATIF-v1.8), the
Pydantic models `src/harbor/models/trajectories/` and the validator
`src/harbor/utils/trajectory_validator.py`; and the agent Terminus-2,
`src/harbor/agents/terminus_2/terminus_2.py` and `tmux_session.py`, at that commit and at the
commits named below. The keys follow tmux 3.4 (github.com/tmux/tmux, commit 9ae69c3795ab),
`key-string.c` and `cmd-send-keys.c`, the tmux that Terminus-2 builds when the image has
none.

Checks. The adapter reads the file with `fieldkit.adapters.files.read_json` and checks the
shape of each part where it reads it (`Shape` models). A file that is not JSON, a part that
is not an object, or a field that the adapter reads and that is missing or has a wrong type
is a `ValueError` that names the file and the place: `<file> steps[3]: field
tool_calls[0].arguments must be an object, not an array`, with `subagent_trajectories[0]`
before `steps[3]` in an embedded trajectory. The adapter reads of the root
`schema_version` (one of the versions above), `agent` with its `name` (text that is not empty)
and the optional `model_name` and `version`, `steps` (a list that is not empty), and the
optional `trajectory_id`, `final_metrics` (an object), `continued_trajectory_ref` and
`subagent_trajectories` (a list); of a step its `step_id` (an integer: the place of the step,
counted from 1, as Harbor's validator asks), `source` (`system`, `user` or `agent`) and the
optional `tool_calls`, `observation` and `is_copied_context` (a boolean); of a tool call its
`tool_call_id` (text), `function_name` (text that is not empty) and `arguments` (an object);
of an observation its `results`, each with the optional `source_call_id`, `content` (text or
a list) and `subagent_trajectory_ref` (a list of objects with the optional `trajectory_id` and
`trajectory_path`). These are errors too, as Harbor's models refuse them: tool calls in a step
whose source is not `agent`, two tool calls of one step with one id, a result whose
`source_call_id` names no call of its step, two results for one call, and an embedded
trajectory without a `trajectory_id` or with the id of an earlier one. The adapter does not
read the other fields, and so does not check them: the messages and the reasoning of the
model, the metrics of the steps, the time stamps, `extra`.

Events. Each tool call of a step is one event, in the order of the steps and, in one step,
of the calls. Call `j` of step `i` (both counted from 0) is the event `steps/<i>/tool_calls/<j>`,
with `subagent_trajectories/<m>/` before it in an embedded trajectory; its source is
`<file>#/` and the same path. Its operation is the function name and its arguments are the
arguments of the call. The result of a call is the result of its step whose
`source_call_id` names it; a call without one has no result, and `calls_without_result`
counts it. The output is not stored. A step marked `is_copied_context` is a copy of a step of
another trajectory, put there for the context of the model (Terminus-2 starts a continuation
file and each summarization subagent with them): its calls ran in that other trajectory and
are no events here. `copied_steps` counts these steps. The steps carry time stamps whose
meaning differs between writers (Terminus-2 stamps a step after its commands ran, the
converters of other agents stamp the model message before them), so the events have no time:
the order of the steps is the order of the run.

Actors. The trajectory of the file is the actor `agent`. ATIF-v1.7 lets a trajectory embed
the complete trajectories of the subagents that it delegated to (`subagent_trajectories`),
each with its own `agent`, its own steps and its own `trajectory_id`; a step of the parent
names one by that id in a `subagent_trajectory_ref` of its observation. The spec calls these
"delegated subagent trajectories" of the parent, so each is an actor of its own, whose parent
is the actor of the trajectory that embeds it: `agent.0` is the first embedded trajectory of
`agent`, `agent.0.1` the second one of that. Embedded trajectories nest at most
`NESTING_LIMIT` deep. A reference with a `trajectory_path` names another file, which is
another run: Terminus-2 writes each of its three summarization subagents to its own file
(`trajectory.summarization-<n>-summary.json`, `-questions`, `-answers`), and those hold
copied steps and one model call, no tool call. The run attribute `subagent_refs` counts the
references by form: `embedded`, `file`, and `unresolved` for a reference that names no
embedded trajectory and no file. Harbor runs the agent of a trial in one environment, and a
subagent that the agent starts runs there too, so every path is shared by every actor of the
run (`Run.shared_path_prefixes` is `/`). The events carry no time, so the adapter cannot
order the commands of two actors: a file in which two actors have shell commands is refused.

Agents. Tool names mean what the agent that wrote the trajectory means by them, so the
adapter maps the tools of one agent, by its `agent.name`: Terminus-2 (`terminus-2`), the
agent of Harbor. A call of any other tool, or of a tool of another agent, is an event
without a command or a footprint, and the actor annotation `atif.ignored` counts it as
`tool:<name>`. Harbor writes the ATIF of other agents (Claude Code, Codex, OpenHands and
more) with converters from their own logs, and keeps those logs next to the trajectory: the
`sessions` folder of Claude Code and of Codex, which the adapters `claude-code-session` and
`codex-session` read with more of what they hold (the time of each call and of its result,
and the directory of each command).

Terminus-2. The tools are `bash_command`, with the arguments `keystrokes` (text) and
`duration` (seconds), and `mark_task_complete`, which is an event without a command.
Terminus-2 starts one tmux session that runs `bash --login` and, by default, `asciinema rec`,
which starts the interactive bash in which the commands run. For each `bash_command` call of a
step it types the keystrokes into that terminal (`tmux send-keys`, non-blocking) and waits
`duration` seconds, whether or not the command before has ended. After the last call of the
step it reads the terminal once: the observation of the step is one text for all its calls
(from commit 7562466c63, 2025-11-11, to commit 3fb4a92a3c, 2026-06-24, Harbor names no call
in it; later it names the call of a step with one). A text that reaches the terminal while a
command runs waits there: bash reads it when the command has ended, unless the running
program reads the terminal itself (an editor, an interpreter, a prompt for input). So a text
is a command of bash only where the log shows that bash read it.

The keystrokes. tmux reads a text that is the name of a key as that key
(`key_string_lookup_string`), and any other text as the characters that it holds. A text:

- that is empty sends nothing: no command, reason `wait`;
- that tmux can read as one key (`C-c`, `Escape`, `^D`, `M-x`, `0x41`): reason `key`. Of a
  text without a newline or a carriage return, the adapter takes for a key name every text
  of two characters or more that is an optional `^` and modifiers (`C-`, `M-`, `S-`) before
  one character or before a word of letters, digits and `*/+.-` that starts with a letter: a
  superset of the names that tmux knows. One character is the same key as that character
  typed, and is text. tmux reads a key from the number at the start of a text that starts
  with `0x` and a hexadecimal number, or with `User` and a number (after the optional `^`
  and modifiers), and drops the rest, line ends too: such a text is a key. The return keys
  of Terminus-2 (`Enter`, `C-m`, `C-j`, `KPEnter`, `^M`, `^J`) submit the line typed so far,
  as a newline does. C-c (`C-c` or `^C`, in either case) empties the line, and every other
  key leaves it unknown;
- that holds a control character other than a newline or a carriage return (a tab completes
  a word, `\\x03` interrupts): reason `control-character`; the line is unknown after it;
- without a newline or a carriage return: it is typed and not submitted, reason
  `not-submitted`; it becomes part of the next submitted line;
- with them: each line up to the last newline is submitted. The submitted text, after the
  line typed before it, is the command, with each carriage return read as a newline; the
  shell analysis reads several lines as several commands, as bash does. The rest after the
  last newline starts the next line. A submitted text that is blank runs nothing (reason
  `blank-line`), and one after a line that is not known has no command (`line-unknown`).

A command is proven, and given to the shell analysis, in one of two ways; otherwise the event
has no command, with the reason `not-at-prompt`:

- bash was at its prompt when the text came: no earlier text of the step submitted a line,
  sent a key or a control character, and the observation of the step before ends at a prompt.
  A new shell is at its prompt before the first step; a trajectory whose first step is copied
  context continues another one, and its shell is not new;
- the observation of its step shows that bash read it: after a prompt sign and a space (`$ `
  or `# `), a terminal line holds the first line of the command, and the line ends with it
  or the lines below it go on with the rest of it (tmux wraps long lines; white space is not
  compared, as tmux drops it at the end of a line). Readline prints each line that bash
  reads after its prompt, and a program that reads the terminal does not print the prompt of
  bash. The echoes of one step are found in order, each on a line below the one before; the
  echo of a command that the prompt proves counts too. Only the form `New Terminal Output`
  shows what the step did; `Current Terminal Screen` can show the lines of earlier steps,
  and proves no text.

The observation of a step ends at a prompt when its last line that is not blank ends with
`$` or `#` (tmux drops the space after it), or, when a typed line was not submitted, with
`$ ` or `# ` and that line. The observation is read in the forms that Terminus-2 writes from
commit 7562466c63 to cf4bd0043f4e: `New Terminal Output:` or `Current Terminal Screen:` and
the terminal text, after `Previous response had warnings:` and the warnings, or inside the
question whether the task is complete (`Current terminal state:` ... `Are you sure ...`).
Only the observation of an agent step that holds no other result is read. A step that sent
no keys (no `bash_command` call, or only empty texts) leaves the state as it was when its
observation is in another form (`Previous response had parsing errors:`). After a step that
sent keys, an observation in another form, or none, leaves the shell away from its prompt.

Texts that may not have been typed. Before commit b269b93ed3 (2026-03-01) Harbor did not
check the result of `tmux send-keys`: tmux refused a command longer than its limit of about
16 kB, and up to commit e26f126d72 (2026-05-18) tmux took a text that starts with `-` for
its options; neither text was typed. ATIF does not record the version of Harbor, so such a
text (a shell-quoted form longer than the bound that Harbor checks, or a leading `-`) is a
command only when the observation shows that bash read it (reason `may-not-be-sent`). The
line after it is then known only when it is the same whether or not the text was typed.

The shell of Terminus-2 keeps its directory: the commands of the actor are one shell session,
`tmux`, and the actor has `Actor.shell_cwd_carries_over`. The log names no directory:
Terminus-2 starts the shell in the working directory of the environment, and the prompt shows
a directory in a form that the image sets and the log does not hold. Declare the start of the
first command with `fieldkit ingest --shell-cwd`. Terminus-2 records no exit code, so no
event has a status.

Annotations. `atif.no_command` on an event names the reason why it has no command (the run
attribute `no_command` counts them); `atif.ignored` on an actor counts the calls of tools
without a mapping by name; `atif.final_metrics` on an actor is the `final_metrics` of its
trajectory, as the file holds it. They are for checks and reports. The messages and the
reasoning of the model and the metrics are never input to an analysis, and the adapter does
not read them. A command is always the keystrokes of a call; the terminal text of an
observation only proves that bash read them, and is not stored.

The run. `Run.attributes` counts what the file held: `steps`, `copied_steps`, `tool_calls`
and `calls_without_result` by tool, `results_without_call`, `other_arguments` (a
`bash_command` call whose `keystrokes` is not text), `no_command` by reason,
`subagent_refs`, `subagents` (the embedded trajectories), and it names the `schema_version`
and the `agent` of the file and whether it has a `continued_trajectory_ref`.

What the adapter cannot know. The prompt of bash is set by the image, and the adapter takes a
line that ends in `$` or `#` for it: a program that prints such a line and waits (a database
shell of a superuser) looks like the prompt, and a line of output that holds a prompt sign
and the text of a command proves it. A command that the observation does not show (the
output was cut to its first and last 5,000 bytes, or scrolled off the screen) is not proven
unless it was the first of its step. C-d is a key and gives no command, so the analysis
carries the directory over it, also when C-d at an empty line ends a shell and the shell
before it reads the next lines (with the recording on, the outer shell). That is wrong only
when the two shells started in different directories. The log records no directory, so
after a `cd` the directory stays unknown to the end of the trajectory; and a shell that a
command of `fieldkit.footprint.sessions` starts (`su -`, `ssh host`, `docker exec -it`)
makes the directory unknown, or the shell elsewhere, from that command on, across a C-d too.
A program that this list does not name and that opens a shell in another directory or on
another system is not followed. A text of several lines is typed at once, and bash reads its
first line before the others: when that line starts a program that reads the terminal
(`python3` alone, `ssh host`, `su -`, `screen`) or ends the shell (`exit`), the later lines
go to that program or to the shell before it, but the shell analysis reads them as commands
of this shell and can give footprints for them. On the terminal-bench 2.0 leaderboard that
is 0 of the 5,983 texts with several lines: in each text with such a line before the last,
the line is inside a heredoc or a quoted `-c` argument. tmux builds older than 1.9 refused
shorter texts than the bound above, and a tmux other than 3.4 can read other texts as keys.
What a program did with the lines that it read from the terminal is not in the log.
"""

from __future__ import annotations

import re
import shlex
from collections import Counter
from collections.abc import Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Annotated, Any

from pydantic import Field, TypeAdapter

from fieldkit.adapters.files import Integer, Shape, check, read_json
from fieldkit.model import (
    Actor,
    ActorKind,
    Annotation,
    Event,
    EventKind,
    Run,
    RunBundle,
    SubjectKind,
)

ADAPTER = "atif"
ROOT_ACTOR = "agent"
EXTRACTOR = "atif.tool"
LABEL_IGNORED = "atif.ignored"
LABEL_NO_COMMAND = "atif.no_command"
LABEL_FINAL_METRICS = "atif.final_metrics"
JSON_SUFFIX = ".json"
SCHEMA_VERSIONS = frozenset(f"ATIF-v1.{minor}" for minor in range(9))
SOURCES = frozenset({"system", "user", "agent"})
AGENT_SOURCE = "agent"
NESTING_LIMIT = 16
SHARED_PATH_PREFIXES = ("/",)

TERMINUS = "terminus-2"
BASH_COMMAND = "bash_command"
TASK_COMPLETE = "mark_task_complete"
TERMINUS_TOOLS = frozenset({BASH_COMMAND, TASK_COMPLETE})
SHELL_SESSION = "tmux"

# Reasons for a `bash_command` event without a command.
WAIT = "wait"
KEY = "key"
CONTROL_CHARACTER = "control-character"
NOT_SUBMITTED = "not-submitted"
BLANK_LINE = "blank-line"
LINE_UNKNOWN = "line-unknown"
NOT_AT_PROMPT = "not-at-prompt"
MAY_NOT_BE_SENT = "may-not-be-sent"

# The keys with which Terminus-2 submits a line (`TmuxSession._ENTER_KEYS`), and the forms
# of C-c in tmux.
ENTER_KEYS = frozenset({"Enter", "C-m", "KPEnter", "C-j", "^M", "^J"})
INTERRUPT_KEYS = frozenset({"C-c", "c-c", "C-C", "c-C", "^C", "^c"})
# A superset of the texts without a line end that tmux 3.4 reads as one key
# (`key_string_lookup_string`): an optional `^`, modifiers, and one character or the name of
# a key in its table. A single character is the same key as the character typed, and is text.
KEY_NAME = re.compile(r"\^?(?:[CMScms]-)*(?:.|[A-Za-z][A-Za-z0-9*/+.\-]*)")
# The starts of the texts that tmux 3.4 reads as one key by a number (`sscanf` of `0x%x` and
# of `User%u`), whatever follows the number, line ends too.
NUMBERED_KEY = re.compile(r"0x\s*[+-]?[0-9A-Fa-f]|\^?(?:[CMScms]-)*User\s*[+-]?[0-9]")
CONTROL = re.compile(r"[\x00-\x09\x0b\x0c\x0e-\x1f\x7f]")
LINE_END = re.compile(r"\r\n|\r|\n")
# The bound of `tmux send-keys` that Harbor checks (`_TMUX_SEND_KEYS_MAX_COMMAND_LENGTH`) and
# the command that it sends a text with (`_send_keys_prefix`).
SEND_KEYS_LIMIT = 16_000
SEND_KEYS_PREFIX = f"tmux send-keys -t {TERMINUS} --"

# The forms of the observation of a step.
NEW_OUTPUT = "New Terminal Output:\n"
SCREEN = "Current Terminal Screen:\n"
WARNINGS = "Previous response had warnings:\n"
CONFIRMATION = "Current terminal state:\n"
CONFIRMATION_QUESTION = (
    "\n\nAre you sure you want to mark the task as complete? This will trigger your solution"
    " to be graded and you won't be able to make any further corrections. If so, include "
)
CONFIRMATION_ENDS = (
    CONFIRMATION_QUESTION + '"task_complete": true in your JSON response again.',
    CONFIRMATION_QUESTION + "<task_complete>true</task_complete> again.",
)
PROMPT_SIGNS = ("$", "#")
PROMPT_ENDS = ("$ ", "# ")
PROMPT_SIGN = re.compile(r"[$#] ")
WHITE_SPACE = re.compile(r"\s+")

Text = Annotated[str, Field(min_length=1)]


class _Agent(Shape):
    name: Text
    version: str | None = None
    model_name: str | None = None


class _Trajectory(Shape):
    schema_version: str
    agent: _Agent
    steps: list[Any]
    trajectory_id: str | None = None
    final_metrics: dict[str, Any] | None = None
    continued_trajectory_ref: str | None = None
    subagent_trajectories: list[Any] | None = None


class _ToolCall(Shape):
    tool_call_id: str
    function_name: Text
    arguments: dict[str, Any]


class _Ref(Shape):
    trajectory_id: str | None = None
    trajectory_path: str | None = None


class _Result(Shape):
    source_call_id: str | None = None
    content: str | list[Any] | None = None
    subagent_trajectory_ref: list[_Ref] | None = None


class _Observation(Shape):
    results: list[_Result]


class _Step(Shape):
    step_id: Integer
    source: str
    tool_calls: list[_ToolCall] | None = None
    observation: _Observation | None = None
    is_copied_context: bool | None = None


_OBJECT: TypeAdapter[dict[str, Any]] = TypeAdapter(dict[str, Any])
_TRAJECTORY = TypeAdapter(_Trajectory)
_STEP = TypeAdapter(_Step)


@dataclass(frozen=True)
class _Output:
    """The terminal text of an observation. `new` is true for `New Terminal Output`."""

    text: str
    new: bool


@dataclass
class _Counts:
    """What the file held that gave no record. It becomes run attributes."""

    steps: int = 0
    copied_steps: int = 0
    subagents: int = 0
    results_without_call: int = 0
    tool_calls: Counter[str] = field(default_factory=Counter)
    without_result: Counter[str] = field(default_factory=Counter)
    other_arguments: Counter[str] = field(default_factory=Counter)
    no_command: Counter[str] = field(default_factory=Counter)
    subagent_refs: Counter[str] = field(default_factory=Counter)

    def as_attributes(self) -> dict[str, Any]:
        return {
            "steps": self.steps,
            "copied_steps": self.copied_steps,
            "subagents": self.subagents,
            "results_without_call": self.results_without_call,
            "tool_calls": dict(sorted(self.tool_calls.items())),
            "calls_without_result": dict(sorted(self.without_result.items())),
            "other_arguments": dict(sorted(self.other_arguments.items())),
            "no_command": dict(sorted(self.no_command.items())),
            "subagent_refs": dict(sorted(self.subagent_refs.items())),
        }


@dataclass(frozen=True)
class _Call:
    """One tool call. Its event id is its place in the file."""

    event_id: str
    name: str
    arguments: dict[str, Any]


class AtifAdapter:
    name = ADAPTER

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        if not location.name.endswith(JSON_SUFFIX):
            raise ValueError(f"an ATIF trajectory is one {JSON_SUFFIX} file, got {location}")
        builder = _Builder(run_id, source_uri)
        root = builder.trajectory(
            read_json(location), str(location), ROOT_ACTOR, parent=None, pointer="", depth=0
        )
        with_commands = sorted({event.actor_id for event in builder.events if event.command})
        if len(with_commands) > 1:
            raise ValueError(
                f"{location}: the actors {', '.join(with_commands)} have shell commands, and"
                " the steps carry no time that orders them"
            )
        return RunBundle(
            run=Run(
                run_id=run_id,
                adapter=self.name,
                source_uri=source_uri,
                shared_path_prefixes=SHARED_PATH_PREFIXES,
                attributes={
                    "schema_version": root.schema_version,
                    "agent": root.agent.name,
                    "continued": root.continued_trajectory_ref is not None,
                    **builder.counts.as_attributes(),
                },
            ),
            actors=tuple(builder.actors),
            events=tuple(builder.events),
            annotations=tuple(builder.annotations),
        )


class _Builder:
    """Turn the trajectories of a file into actors, events and annotations."""

    def __init__(self, run_id: str, source_uri: str) -> None:
        self.run_id = run_id
        self.source_uri = source_uri
        self.counts = _Counts()
        self.actors: list[Actor] = []
        self.events: list[Event] = []
        self.annotations: list[Annotation] = []

    def trajectory(
        self, value: Any, where: str, actor_id: str, *, parent: str | None, pointer: str, depth: int
    ) -> _Trajectory:
        """Read one trajectory and the trajectories that it embeds."""
        trajectory = check(_TRAJECTORY, check(_OBJECT, value, where), where)
        if trajectory.schema_version not in SCHEMA_VERSIONS:
            raise ValueError(
                f"{where}: schema_version {trajectory.schema_version!r} is not one that the"
                " adapter reads (ATIF-v1.0 to ATIF-v1.8)"
            )
        if not trajectory.steps:
            raise ValueError(f"{where} holds no steps")
        steps = [
            _read_step(raw, index, f"{where} steps[{index}]")
            for index, raw in enumerate(trajectory.steps)
        ]
        embedded = _embedded_ids(trajectory, where)
        ignored: Counter[str] = Counter()
        terminal = (
            _Terminal(fresh=not steps[0].is_copied_context)
            if trajectory.agent.name == TERMINUS
            else None
        )
        tools: set[str] = set()
        for index, step in enumerate(steps):
            self.counts.steps += 1
            if step.is_copied_context:
                self.counts.copied_steps += 1
                continue
            calls = self._calls(step, index, pointer, embedded)
            tools.update(call.name for call in calls)
            commands = terminal.step(step, calls, self.counts) if terminal is not None else {}
            for call in calls:
                if terminal is None or call.name not in TERMINUS_TOOLS:
                    ignored[f"tool:{call.name}"] += 1
                self._event(call, actor_id, commands.get(call.event_id))
        self.actors.append(
            Actor(
                run_id=self.run_id,
                actor_id=actor_id,
                kind=ActorKind.AGENT,
                model=trajectory.agent.model_name,
                harness=trajectory.agent.name,
                parent_actor_id=parent,
                shell_cwd_carries_over=any(
                    event.command is not None for event in self.events if event.actor_id == actor_id
                ),
                attributes={
                    "agent_version": trajectory.agent.version,
                    "schema_version": trajectory.schema_version,
                    "trajectory_id": trajectory.trajectory_id,
                    "tools": sorted(tools),
                },
            )
        )
        self._actor_annotation(actor_id, LABEL_IGNORED, dict(sorted(ignored.items())))
        if trajectory.final_metrics is not None:
            self._actor_annotation(actor_id, LABEL_FINAL_METRICS, trajectory.final_metrics)
        for number, raw in enumerate(trajectory.subagent_trajectories or []):
            if depth + 1 >= NESTING_LIMIT:
                raise ValueError(
                    f"{where}: subagent trajectories nest more than {NESTING_LIMIT} deep"
                )
            self.counts.subagents += 1
            self.trajectory(
                raw,
                f"{where} subagent_trajectories[{number}]",
                f"{actor_id}.{number}",
                parent=actor_id,
                pointer=f"{pointer}subagent_trajectories/{number}/",
                depth=depth + 1,
            )
        return trajectory

    def _calls(
        self,
        step: _ReadStep,
        index: int,
        pointer: str,
        embedded: frozenset[str],
    ) -> list[_Call]:
        """Return the tool calls of a step, and count its results and references."""
        paired = {result.source_call_id for result in step.results if result.source_call_id}
        for result in step.results:
            if result.source_call_id is None:
                self.counts.results_without_call += 1
            for ref in result.subagent_trajectory_ref or []:
                if ref.trajectory_id is not None and ref.trajectory_id in embedded:
                    self.counts.subagent_refs["embedded"] += 1
                elif ref.trajectory_path is not None:
                    self.counts.subagent_refs["file"] += 1
                else:
                    self.counts.subagent_refs["unresolved"] += 1
        calls = []
        for position, call in enumerate(step.tool_calls):
            self.counts.tool_calls[call.function_name] += 1
            if call.tool_call_id not in paired:
                self.counts.without_result[call.function_name] += 1
            event_id = f"{pointer}steps/{index}/tool_calls/{position}"
            calls.append(_Call(event_id, call.function_name, call.arguments))
        return calls

    def _event(
        self, call: _Call, actor_id: str, outcome: tuple[str | None, str | None] | None
    ) -> None:
        command, reason = outcome if outcome is not None else (None, None)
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
                seq=len(self.events),
                actor_id=actor_id,
                kind=EventKind.TOOL_CALL,
                operation=call.name,
                arguments=call.arguments,
                command=command,
                source_uri=f"{self.source_uri}#/{call.event_id}",
                shell_session=SHELL_SESSION if command is not None else None,
            )
        )

    def _actor_annotation(self, actor_id: str, label: str, value: Any) -> None:
        self.annotations.append(
            Annotation(
                run_id=self.run_id,
                subject_kind=SubjectKind.ACTOR,
                subject_id=actor_id,
                label=label,
                value=value,
                source=EXTRACTOR,
            )
        )


@dataclass(frozen=True)
class _ReadStep:
    """A step whose shape is checked, with its calls and results."""

    source: str
    is_copied_context: bool
    tool_calls: tuple[_ToolCall, ...]
    results: tuple[_Result, ...]


def _read_step(raw: Any, index: int, where: str) -> _ReadStep:
    step = check(_STEP, check(_OBJECT, raw, where), where)
    if step.step_id != index + 1:
        raise ValueError(
            f"{where}: step_id {step.step_id}, but the steps are counted from 1, so this is"
            f" step {index + 1}"
        )
    if step.source not in SOURCES:
        raise ValueError(f"{where}: source {step.source!r} is not system, user or agent")
    calls = tuple(step.tool_calls or ())
    if calls and step.source != AGENT_SOURCE:
        raise ValueError(f"{where}: tool calls in a step whose source is {step.source}")
    ids = Counter(call.tool_call_id for call in calls)
    twice = sorted(call_id for call_id, number in ids.items() if number > 1)
    if twice:
        raise ValueError(f"{where}: two tool calls with the id {twice[0]!r}")
    results = tuple(step.observation.results if step.observation is not None else ())
    answered: set[str] = set()
    for position, result in enumerate(results):
        call_id = result.source_call_id
        if call_id is None:
            continue
        if call_id not in ids:
            raise ValueError(
                f"{where}: observation.results[{position}] names the call {call_id!r},"
                " which the step does not hold"
            )
        if call_id in answered:
            raise ValueError(f"{where}: a second result for the call {call_id!r}")
        answered.add(call_id)
    return _ReadStep(step.source, bool(step.is_copied_context), calls, results)


def _embedded_ids(trajectory: _Trajectory, where: str) -> frozenset[str]:
    """Return the `trajectory_id` of each embedded trajectory, which must have a unique one."""
    ids: set[str] = set()
    for number, raw in enumerate(trajectory.subagent_trajectories or []):
        place = f"{where} subagent_trajectories[{number}]"
        found = check(_OBJECT, raw, place).get("trajectory_id")
        if not isinstance(found, str):
            raise ValueError(f"{place}: an embedded trajectory needs a trajectory_id (text)")
        if found in ids:
            raise ValueError(f"{place}: the trajectory_id {found!r} of an earlier one")
        ids.add(found)
    return frozenset(ids)


def terminal_output(content: object) -> _Output | None:
    """The terminal text of the observation of a Terminus-2 step, or None in another form."""
    if not isinstance(content, str):
        return None
    text = content
    if text.startswith(CONFIRMATION):
        end = next((end for end in CONFIRMATION_ENDS if text.endswith(end)), None)
        if end is None:
            return None
        text = text[len(CONFIRMATION) : -len(end)]
    elif text.startswith(WARNINGS):
        starts = [text.find(f"\n\n{form}") for form in (NEW_OUTPUT, SCREEN)]
        found = [start for start in starts if start != -1]
        if not found:
            return None
        text = text[min(found) + 2 :]
    if text.startswith(NEW_OUTPUT):
        return _Output(text.removeprefix(NEW_OUTPUT), new=True)
    if text.startswith(SCREEN):
        return _Output(text.removeprefix(SCREEN), new=False)
    return None


def ends_at_prompt(output: str, line: str | None) -> bool:
    """True when the terminal text ends at a prompt of bash with `line` typed after it."""
    if line is None:
        return False
    text = output.rstrip()
    last = text[text.rfind("\n") + 1 :]
    typed = line.rstrip()
    if not typed:
        return last.endswith(PROMPT_SIGNS)
    return last.endswith(typed) and last[: len(last) - len(typed)].endswith(PROMPT_ENDS)


def may_not_be_sent(text: str) -> bool:
    """True when an older Harbor may not have typed the text. See the module docstring."""
    quoted = len(shlex.quote(text).encode())
    return text.startswith("-") or quoted > SEND_KEYS_LIMIT - len(SEND_KEYS_PREFIX) - 1


class _Echoes:
    """The lines of an observation, to find in them the lines that bash read."""

    def __init__(self, output: _Output | None) -> None:
        self.lines = output.text.split("\n") if output is not None and output.new else []
        # Proofs are found in order: the next one lies on a line below this one.
        self.next_line = 0

    def find(self, command: str) -> bool:
        """True when the terminal shows the first line of the command after a prompt sign.
        The command is not blank."""
        first = next(line for line in command.split("\n") if line.strip())
        goal = WHITE_SPACE.sub("", first)
        for number in range(self.next_line, len(self.lines)):
            for sign in PROMPT_SIGN.finditer(self.lines[number]):
                end = self._echo_end(goal, number, sign.end())
                if end is not None:
                    self.next_line = end + 1
                    return True
        return False

    def _echo_end(self, goal: str, number: int, start: int) -> int | None:
        """The line on which `goal` ends when the text from `start` of line `number` on, read
        across the lines below it, is `goal` and then the end of a line; else None."""
        seen = WHITE_SPACE.sub("", self.lines[number][start:])
        while goal.startswith(seen):
            if seen == goal:
                return number
            number += 1
            if number == len(self.lines):
                return None
            seen += WHITE_SPACE.sub("", self.lines[number])
        return None


class _Terminal:
    """The state of the shell of Terminus-2 from step to step. See the module docstring.

    `ready` is true when bash was at its prompt at the end of the last step. `line` is the
    text typed since the last return, or None when it is not known.
    """

    def __init__(self, *, fresh: bool) -> None:
        self.ready = fresh
        self.line: str | None = ""

    def step(
        self, step: _ReadStep, calls: Sequence[_Call], counts: _Counts
    ) -> dict[str, tuple[str | None, str | None]]:
        """Return the command and the reason for no command of each `bash_command` call."""
        output = terminal_output(step.results[0].content) if len(step.results) == 1 else None
        echoes = _Echoes(output)
        at_prompt = self.ready
        found: dict[str, tuple[str | None, str | None]] = {}
        sent = False
        for call in calls:
            if call.name != BASH_COMMAND:
                continue
            text = call.arguments.get("keystrokes")
            if not isinstance(text, str):
                counts.other_arguments[call.name] += 1
                self.line = None
                found[call.event_id] = (None, None)
                continue
            sent = sent or bool(text)
            found[call.event_id], at_prompt = self._keys(text, at_prompt, echoes)
        if step.source != AGENT_SOURCE:
            return found
        if output is not None:
            self.ready = ends_at_prompt(output.text, self.line)
        elif sent:
            self.ready = False
        return found

    def _keys(
        self, text: str, at_prompt: bool, echoes: _Echoes
    ) -> tuple[tuple[str | None, str | None], bool]:
        """Type one text. Return its command or reason, and whether bash is still at its
        prompt with the line known."""
        if not text:
            return (None, WAIT), at_prompt
        if not LINE_END.search(text):
            if text in ENTER_KEYS:
                return self._submit("", text, at_prompt, echoes)
            if len(text) > 1 and KEY_NAME.fullmatch(text):
                self.line = "" if text in INTERRUPT_KEYS else None
                return (None, KEY), False
        if NUMBERED_KEY.match(text):
            self.line = None
            return (None, KEY), False
        if CONTROL.search(text):
            self.line = None
            return (None, CONTROL_CHARACTER), False
        parts = LINE_END.split(text)
        if len(parts) == 1:
            if may_not_be_sent(text):
                self.line = None
            elif self.line is not None:
                self.line += text
            return (None, NOT_SUBMITTED), at_prompt
        return self._submit("\n".join(parts[:-1]), text, at_prompt, echoes, rest=parts[-1])

    def _submit(
        self,
        submitted: str,
        text: str,
        at_prompt: bool,
        echoes: _Echoes,
        *,
        rest: str = "",
    ) -> tuple[tuple[str | None, str | None], bool]:
        """Submit the line typed so far with `submitted` after it."""
        line, self.line = self.line, rest
        unsure = may_not_be_sent(text)
        if line is None:
            reason = LINE_UNKNOWN
        elif not (line + submitted).strip():
            return (None, BLANK_LINE), at_prompt
        else:
            command = line + submitted
            # The echo is looked for also when the prompt proves the command, so that the
            # echoes of the later texts of the step are found below it.
            echoed = echoes.find(command)
            if (at_prompt and not unsure) or echoed:
                return (command, None), False
            reason = MAY_NOT_BE_SENT if unsure else NOT_AT_PROMPT
        if unsure:
            # The line is `rest` when the text was typed, and as it was when it was not.
            self.line = rest if rest == line else None
        return (None, reason), False
