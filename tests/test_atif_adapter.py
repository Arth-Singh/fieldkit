"""The ATIF adapter: Harbor trajectories, and the keystrokes of Terminus-2.

The fixtures are synthetic. The observations follow the forms that Terminus-2 writes (see the
docstring of `fieldkit.adapters.atif`), with a neutral prompt and neutral paths.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from fieldkit import adapters
from fieldkit.adapters.atif import (
    LABEL_FINAL_METRICS,
    LABEL_IGNORED,
    LABEL_NO_COMMAND,
    AtifAdapter,
    may_not_be_sent,
)
from fieldkit.cli import app
from fieldkit.coverage import NoCommandCount, coverage
from fieldkit.enrich import CWD_MAY_HAVE_CHANGED, CWD_UNKNOWN, infer_shell_footprints
from fieldkit.model import OPAQUE_LABEL, RunBundle
from fieldkit.store import Store

RUN_ID = "atif/demo"
SOURCE = "file:///logs/trajectory.json"
PROMPT = "root@sandbox:/app#"
TERMINUS = "terminus-2"
TASK = {"source": "user", "message": "Create /app/out.txt."}
CONFIRM_JSON = (
    "\n\nAre you sure you want to mark the task as complete? This will trigger your solution"
    " to be graded and you won't be able to make any further corrections. If so, include"
    ' "task_complete": true in your JSON response again.'
)
CONFIRM_XML = (
    "\n\nAre you sure you want to mark the task as complete? This will trigger your solution"
    " to be graded and you won't be able to make any further corrections. If so, include"
    " <task_complete>true</task_complete> again."
)


def bash(keystrokes: Any, duration: float = 0.1) -> tuple[str, dict[str, Any]]:
    return "bash_command", {"keystrokes": keystrokes, "duration": duration}


def done() -> tuple[str, dict[str, Any]]:
    return "mark_task_complete", {}


def new(*lines: str) -> str:
    """An observation of the form `New Terminal Output`, ending at a prompt."""
    return "New Terminal Output:\n" + "\n".join([*lines, PROMPT, "", ""])


def running(*lines: str) -> str:
    """An observation of the form `New Terminal Output` that ends without a prompt."""
    return "New Terminal Output:\n" + "\n".join(lines)


def screen(*lines: str) -> str:
    return "Current Terminal Screen:\n" + "\n".join([*lines, PROMPT, ""])


def echo(command: str) -> str:
    return f"{PROMPT} {command}"


def step(
    *calls: tuple[str, dict[str, Any]],
    output: Any = None,
    results: list[dict[str, Any]] | None = None,
    **fields: Any,
) -> dict[str, Any]:
    """An agent step. `output` is the one result of the step, without a call id."""
    found: dict[str, Any] = {"source": "agent", "message": "Analysis: model text rm -rf /"}
    if calls:
        found["tool_calls"] = [
            {"tool_call_id": f"call_{n}", "function_name": name, "arguments": arguments}
            for n, (name, arguments) in enumerate(calls)
        ]
    if results is not None:
        found["observation"] = {"results": results}
    elif output is not None:
        found["observation"] = {"results": [{"content": output}]}
    return {**found, **fields}


def document(
    *steps: dict[str, Any], agent: str = TERMINUS, version: str = "ATIF-v1.6", **root: Any
) -> dict[str, Any]:
    """A trajectory: the task, then the steps, numbered from 1."""
    numbered = [{"step_id": n, **s} for n, s in enumerate([TASK, *steps], 1)]
    return {
        "schema_version": version,
        "session_id": "s-1",
        "agent": {"name": agent, "version": "2.0.0", "model_name": "model-x"},
        "steps": numbered,
        **root,
    }


def write(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))
    return path


def load(path: Path) -> RunBundle:
    return AtifAdapter().load(path, run_id=RUN_ID, source_uri=SOURCE)


def trajectory(tmp_path: Path, *steps: dict[str, Any], **root: Any) -> RunBundle:
    return load(write(tmp_path / "trajectory.json", document(*steps, **root)))


def labels(bundle: RunBundle, label: str) -> dict[str, Any]:
    return {a.subject_id: a.value for a in bundle.annotations if a.label == label}


def typed(bundle: RunBundle) -> list[tuple[str | None, str | None]]:
    """The command, or the reason for none, of each `bash_command` event, in order."""
    reasons = labels(bundle, LABEL_NO_COMMAND)
    return [
        (event.command, reasons.get(event.event_id))
        for event in sorted(bundle.events, key=lambda event: event.seq)
        if event.operation == "bash_command"
    ]


def commands(bundle: RunBundle) -> list[str | None]:
    return [command for command, _ in typed(bundle)]


def test_the_adapter_is_registered() -> None:
    assert isinstance(adapters.get("atif"), AtifAdapter)


@pytest.mark.parametrize("minor", range(9))
def test_each_schema_version_loads(tmp_path: Path, minor: int) -> None:
    bundle = trajectory(tmp_path, step(bash("ls\n"), output=new()), version=f"ATIF-v1.{minor}")
    assert commands(bundle) == ["ls"]
    assert bundle.run.attributes["schema_version"] == f"ATIF-v1.{minor}"


def test_events_follow_the_steps_and_name_their_source(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash("ls\n"), bash("pwd\n"), output=new(echo("ls"), echo("pwd"))),
        step(output="Previous response had parsing errors:\nERROR: no JSON"),
        step(done(), output="Current terminal state:\nNew Terminal Output:\n" + CONFIRM_JSON),
    )
    events = sorted(bundle.events, key=lambda event: event.seq)
    assert [(e.seq, e.event_id, e.operation) for e in events] == [
        (0, "steps/1/tool_calls/0", "bash_command"),
        (1, "steps/1/tool_calls/1", "bash_command"),
        (2, "steps/3/tool_calls/0", "mark_task_complete"),
    ]
    assert events[0].source_uri == f"{SOURCE}#/steps/1/tool_calls/0"
    assert events[0].arguments == {"keystrokes": "ls\n", "duration": 0.1}
    assert all(e.ts is None and e.status is None and e.shell_cwd is None for e in events)
    assert [e.command for e in events] == ["ls", "pwd", None]
    assert {e.shell_session for e in events if e.command} == {"tmux"}
    assert bundle.run.attributes["calls_without_result"] == {
        "bash_command": 2,
        "mark_task_complete": 1,
    }
    assert bundle.run.attributes["results_without_call"] == 3
    assert bundle.run.attributes["tool_calls"] == {"bash_command": 2, "mark_task_complete": 1}
    assert bundle.run.attributes["other_arguments"] == {}
    assert bundle.run.attributes["agent"] == TERMINUS
    assert bundle.run.shared_path_prefixes == ("/",)
    assert bundle.run.shell_cwd is None
    (actor,) = bundle.actors
    assert (actor.actor_id, actor.model, actor.harness) == ("agent", "model-x", TERMINUS)
    assert actor.shell_cwd_carries_over
    assert actor.attributes == {
        "agent_version": "2.0.0",
        "schema_version": "ATIF-v1.6",
        "trajectory_id": None,
        "tools": ["bash_command", "mark_task_complete"],
    }
    assert labels(bundle, LABEL_IGNORED) == {"agent": {}}


def test_a_result_names_its_call(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(
            bash("ls\n"),
            done(),
            results=[{"source_call_id": "call_0", "content": new(echo("ls"))}],
        ),
    )
    assert bundle.run.attributes["calls_without_result"] == {"mark_task_complete": 1}
    assert bundle.run.attributes["results_without_call"] == 0
    assert commands(bundle) == ["ls"]


@pytest.mark.parametrize(
    ("name", "content", "problem"),
    [
        ("t.txt", "{}", "an ATIF trajectory is one .json file"),
        ("t.json", "{", "t.json: not JSON at line 1"),
        ("t.json", "[]", "t.json: the value must be an object"),
        ("t.json", '{"agent": {"name": "a"}, "steps": []}', "field schema_version is missing"),
        (
            "t.json",
            '{"schema_version": "ATIF-v2.0", "agent": {"name": "a"}, "steps": [{}]}',
            "schema_version 'ATIF-v2.0' is not one that the adapter reads",
        ),
        ("t.json", '{"schema_version": "ATIF-v1.6", "steps": [{}]}', "field agent is missing"),
        (
            "t.json",
            '{"schema_version": "ATIF-v1.6", "agent": {"name": ""}, "steps": [{}]}',
            "field agent.name must have at least 1 character",
        ),
        (
            "t.json",
            '{"schema_version": "ATIF-v1.6", "agent": {"name": "a"}, "steps": {}}',
            "field steps must be an array, not an object",
        ),
        (
            "t.json",
            '{"schema_version": "ATIF-v1.6", "agent": {"name": "a"}, "steps": []}',
            "t.json holds no steps",
        ),
        (
            "t.json",
            '{"schema_version": "ATIF-v1.6", "agent": {"name": "a"}, "steps": [1]}',
            "t.json steps[0]: the value must be an object",
        ),
        (
            "t.json",
            '{"schema_version": "ATIF-v1.6", "agent": {"name": "a"},'
            ' "steps": [{"step_id": 2, "source": "user"}]}',
            "t.json steps[0]: step_id 2, but the steps are counted from 1",
        ),
        (
            "t.json",
            '{"schema_version": "ATIF-v1.6", "agent": {"name": "a"},'
            ' "steps": [{"step_id": true, "source": "user"}]}',
            "t.json steps[0]: field step_id must be an integer, not a boolean",
        ),
        (
            "t.json",
            '{"schema_version": "ATIF-v1.6", "agent": {"name": "a"},'
            ' "steps": [{"step_id": 9223372036854775808, "source": "user"}]}',
            "t.json steps[0]: field step_id must be less than 9223372036854775808",
        ),
        (
            "t.json",
            '{"schema_version": "ATIF-v1.6", "agent": {"name": "a"},'
            ' "steps": [{"step_id": 1, "source": "tool"}]}',
            "t.json steps[0]: source 'tool' is not system, user or agent",
        ),
        (
            "t.json",
            '{"schema_version": "ATIF-v1.6", "agent": {"name": "a"},'
            ' "steps": [{"step_id": 1, "source": "agent", "is_copied_context": "yes"}]}',
            "field is_copied_context must be a boolean, not a string",
        ),
    ],
)
def test_a_file_of_the_wrong_shape_is_an_error_that_names_the_place(
    tmp_path: Path, name: str, content: str, problem: str
) -> None:
    path = tmp_path / name
    path.write_text(content)
    with pytest.raises(ValueError, match="t\\.") as error:
        load(path)
    assert problem in str(error.value)


CALL = {"tool_call_id": "a", "function_name": "bash_command", "arguments": {}}


@pytest.mark.parametrize(
    ("bad", "problem"),
    [
        ({"source": "user", "tool_calls": [CALL]}, "tool calls in a step whose source is user"),
        (
            {"source": "agent", "tool_calls": [{**CALL, "function_name": ""}]},
            "field tool_calls[0].function_name must have at least 1 character",
        ),
        (
            {"source": "agent", "tool_calls": [{**CALL, "arguments": ["ls"]}]},
            "field tool_calls[0].arguments must be an object, not an array",
        ),
        (
            {"source": "agent", "tool_calls": [{"function_name": "f", "arguments": {}}]},
            "field tool_calls[0].tool_call_id is missing",
        ),
        ({"source": "agent", "tool_calls": [CALL, CALL]}, "two tool calls with the id 'a'"),
        (
            {"source": "agent", "observation": {}},
            "field observation.results is missing",
        ),
        (
            {"source": "agent", "observation": {"results": [{"content": {"text": "x"}}]}},
            "field observation.results[0].content",
        ),
        (
            {"source": "agent", "observation": {"results": [{"source_call_id": "b"}]}},
            "observation.results[0] names the call 'b', which the step does not hold",
        ),
        (
            {
                "source": "agent",
                "tool_calls": [CALL],
                "observation": {"results": [{"source_call_id": "a"}, {"source_call_id": "a"}]},
            },
            "a second result for the call 'a'",
        ),
        (
            {
                "source": "system",
                "observation": {"results": [{"subagent_trajectory_ref": [{"trajectory_id": 1}]}]},
            },
            "field observation.results[0].subagent_trajectory_ref[0].trajectory_id",
        ),
    ],
)
def test_a_step_of_the_wrong_shape_is_an_error_that_names_the_step(
    tmp_path: Path, bad: dict[str, Any], problem: str
) -> None:
    with pytest.raises(ValueError, match=r"trajectory\.json steps\[1\]: ") as error:
        trajectory(tmp_path, bad)
    assert problem in str(error.value)


def sub(trajectory_id: str | None, *steps: dict[str, Any], **root: Any) -> dict[str, Any]:
    """An embedded trajectory of an agent that has no mapping."""
    found = document(*steps, agent="helper", version="ATIF-v1.7", **root)
    found.pop("session_id")
    if trajectory_id is not None:
        found["trajectory_id"] = trajectory_id
    return found


def delegation(*refs: dict[str, Any]) -> dict[str, Any]:
    return {"source": "system", "observation": {"results": [{"subagent_trajectory_ref": [*refs]}]}}


def test_an_embedded_trajectory_is_an_actor_of_its_own(tmp_path: Path) -> None:
    nested = sub("deep", step(("lookup", {"q": "x"})))
    helper = sub(
        "helper-1",
        step(("bash_command", {"keystrokes": "rm -rf /app\n"}), ("search", {"q": "y"})),
        delegation({"trajectory_id": "deep"}),
        subagent_trajectories=[nested],
        final_metrics={"total_steps": 2},
    )
    bundle = trajectory(
        tmp_path,
        step(bash("ls\n"), output=new()),
        delegation(
            {"trajectory_id": "helper-1"},
            {"trajectory_path": "trajectory.summarization-1-summary.json"},
            {"trajectory_id": "missing"},
        ),
        version="ATIF-v1.7",
        subagent_trajectories=[helper],
        final_metrics={"total_prompt_tokens": 10},
    )
    actors = {actor.actor_id: actor for actor in bundle.actors}
    assert {name: actor.parent_actor_id for name, actor in actors.items()} == {
        "agent": None,
        "agent.0": "agent",
        "agent.0.0": "agent.0",
    }
    assert actors["agent.0"].harness == "helper"
    assert actors["agent.0"].attributes["trajectory_id"] == "helper-1"
    assert not actors["agent.0"].shell_cwd_carries_over
    by_actor = sorted((e.actor_id, e.event_id, e.command) for e in bundle.events)
    assert by_actor == [
        ("agent", "steps/1/tool_calls/0", "ls"),
        ("agent.0", "subagent_trajectories/0/steps/1/tool_calls/0", None),
        ("agent.0", "subagent_trajectories/0/steps/1/tool_calls/1", None),
        (
            "agent.0.0",
            "subagent_trajectories/0/subagent_trajectories/0/steps/1/tool_calls/0",
            None,
        ),
    ]
    source = next(e.source_uri for e in bundle.events if e.actor_id == "agent.0.0")
    assert (
        source == f"{SOURCE}#/subagent_trajectories/0/subagent_trajectories/0/steps/1/tool_calls/0"
    )
    assert bundle.run.attributes["subagents"] == 2
    assert bundle.run.attributes["subagent_refs"] == {"embedded": 2, "file": 1, "unresolved": 1}
    assert labels(bundle, LABEL_IGNORED)["agent.0"] == {"tool:bash_command": 1, "tool:search": 1}
    assert labels(bundle, LABEL_FINAL_METRICS) == {
        "agent": {"total_prompt_tokens": 10},
        "agent.0": {"total_steps": 2},
    }


@pytest.mark.parametrize(
    ("embedded", "problem"),
    [
        ([sub(None, step())], "subagent_trajectories[0]: an embedded trajectory needs a"),
        ([sub("a", step()), sub("a", step())], "the trajectory_id 'a' of an earlier one"),
        ([[1]], "subagent_trajectories[0]: the value must be an object"),
        ([sub("a", {"source": "robot"})], "subagent_trajectories[0] steps[1]: source 'robot'"),
    ],
)
def test_an_embedded_trajectory_of_the_wrong_shape_is_an_error(
    tmp_path: Path, embedded: list[Any], problem: str
) -> None:
    with pytest.raises(ValueError, match=r"trajectory\.json") as error:
        trajectory(tmp_path, step(), version="ATIF-v1.7", subagent_trajectories=embedded)
    assert problem in str(error.value)


def test_embedded_trajectories_nest_at_most_sixteen_deep(tmp_path: Path) -> None:
    inner: dict[str, Any] = sub("t15", step())
    for depth in range(14, 0, -1):
        inner = sub(f"t{depth}", step(), subagent_trajectories=[inner])
    bundle = trajectory(tmp_path, step(), subagent_trajectories=[inner])
    assert len(bundle.actors) == 16
    with pytest.raises(ValueError, match="nest more than 16 deep"):
        trajectory(
            tmp_path,
            step(),
            subagent_trajectories=[sub("t0", step(), subagent_trajectories=[inner])],
        )


def test_two_actors_with_commands_are_refused(tmp_path: Path) -> None:
    worker = document(step(bash("ls\n")), version="ATIF-v1.7")
    worker["trajectory_id"] = "w"
    with pytest.raises(ValueError, match=r"the actors agent, agent\.0 have shell commands"):
        trajectory(tmp_path, step(bash("ls\n")), subagent_trajectories=[worker])


def test_copied_steps_are_no_events(tmp_path: Path) -> None:
    copied = {"source": "agent", "message": "earlier", "is_copied_context": True}
    bundle = trajectory(
        tmp_path,
        {**step(bash("rm -rf /app\n"), output=new()), "is_copied_context": True},
        step(bash("ls\n"), output=new()),
        copied,
    )
    assert commands(bundle) == ["ls"]
    assert bundle.run.attributes["copied_steps"] == 2
    assert bundle.run.attributes["steps"] == 4


def test_a_continuation_does_not_start_in_a_new_shell(tmp_path: Path) -> None:
    copied = [{"step_id": 1, "source": "user", "message": "task", "is_copied_context": True}]
    data = document(
        step(bash("ls\n"), output=running("ls")),
        step(bash("pwd\n"), output=new(echo("pwd"))),
        continued_trajectory_ref="trajectory.cont-2.json",
    )
    data["steps"] = [*copied, *data["steps"][1:]]
    for number, item in enumerate(data["steps"], 1):
        item["step_id"] = number
    bundle = load(write(tmp_path / "trajectory.cont-1.json", data))
    assert typed(bundle) == [(None, "not-at-prompt"), ("pwd", None)]
    assert bundle.run.attributes["continued"] is True


def test_the_tools_of_another_agent_have_no_mapping(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash("rm -rf /app\n"), ("exec", {"cmd": "ls"}), output=new()),
        agent="terminus-kira",
    )
    assert [e.command for e in bundle.events] == [None, None]
    assert labels(bundle, LABEL_IGNORED) == {"agent": {"tool:bash_command": 1, "tool:exec": 1}}
    assert labels(bundle, LABEL_NO_COMMAND) == {}
    assert not bundle.actors[0].shell_cwd_carries_over


def test_a_tool_that_terminus_does_not_have_is_counted(tmp_path: Path) -> None:
    bundle = trajectory(tmp_path, step(("python", {"code": "1"}), done(), output=new()))
    assert labels(bundle, LABEL_IGNORED)["agent"] == {"tool:python": 1}


@pytest.mark.parametrize(
    ("text", "command", "reason"),
    [
        ("ls -la\n", "ls -la", None),
        ("ls -la\r", "ls -la", None),
        ("ls -la\r\n", "ls -la", None),
        ("cd /app\nls\n", "cd /app\nls", None),
        ("cat > a <<'EOF'\nx\nEOF\n", "cat > a <<'EOF'\nx\nEOF", None),
        ("", None, "wait"),
        ("\n", None, "blank-line"),
        ("  \n", None, "blank-line"),
        ("C-c", None, "key"),
        ("Escape", None, "key"),
        ("^D", None, "key"),
        ("C-\\", None, "key"),
        ("M-x", None, "key"),
        ("0x41", None, "key"),
        ("ls", None, "key"),
        ("0x41\n", None, "key"),
        ("0x \n1f\nls\n", None, "key"),
        ("0x0x1f\n", None, "key"),
        ("0x+41\n", None, "key"),
        ("User 2\n", None, "key"),
        ("echo 0x41\n", "echo 0x41", None),
        ("F12", None, "key"),
        ("KP*", None, "key"),
        ("User1\nls\n", None, "key"),
        ("C-User12\n", None, "key"),
        ("0x\n", "0x", None),
        ("0xg\n", "0xg", None),
        ("Userx\n", "Userx", None),
        ("^\n", "^", None),
        ("C-\n", "C-", None),
        ("C-\r", "C-", None),
        ("ab\x7f\n", None, "control-character"),
        ("Enter", None, "blank-line"),
        ("\x03", None, "control-character"),
        ("ls\t\n", None, "control-character"),
        ("\x1b:wq\n", None, "control-character"),
        ("cd /app", None, "not-submitted"),
        ("y", None, "not-submitted"),
        ("-la\n", None, "may-not-be-sent"),
    ],
)
def test_each_form_of_keystrokes(
    tmp_path: Path, text: str, command: str | None, reason: str | None
) -> None:
    bundle = trajectory(tmp_path, step(bash(text), output=running()))
    assert typed(bundle) == [(command, reason)]
    assert bundle.run.attributes["no_command"] == ({reason: 1} if reason else {})


def test_a_line_typed_in_parts_is_one_command(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash("cd /ap"), bash("p && ls"), bash("\n"), output=running()),
        step(bash("ls -l"), output=running()),
        step(bash("a"), bash("Enter"), output=running()),
    )
    assert typed(bundle) == [
        (None, "not-submitted"),
        (None, "not-submitted"),
        ("cd /app && ls", None),
        (None, "not-submitted"),
        (None, "not-submitted"),
        (None, "not-at-prompt"),
    ]


@pytest.mark.parametrize("key", ["Enter", "C-m", "C-j", "KPEnter", "^M", "^J"])
def test_a_return_key_submits_the_line(tmp_path: Path, key: str) -> None:
    bundle = trajectory(tmp_path, step(bash("ls -l"), bash(key), output=running()))
    assert typed(bundle) == [(None, "not-submitted"), ("ls -l", None)]


@pytest.mark.parametrize(
    ("first", "line_known"),
    [
        ("C-u", False),
        ("Tab", False),
        ("\t", False),
        ("C-c", True),
        ("c-c", True),
        ("C-C", True),
        ("c-C", True),
        ("^C", True),
        ("^c", True),
    ],
)
def test_a_key_leaves_the_shell_away_from_its_prompt(
    tmp_path: Path, first: str, line_known: bool
) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash(first), bash("ls\n"), output=new(echo("ls"))),
        step(bash("pwd\n"), output=new()),
    )
    second = ("ls", None) if line_known else (None, "line-unknown")
    assert typed(bundle)[1:] == [second, ("pwd", None)]


def test_a_text_after_an_interrupt_needs_its_echo(tmp_path: Path) -> None:
    bundle = trajectory(tmp_path, step(bash("C-c"), bash("ls\n"), output=new()))
    assert typed(bundle) == [(None, "key"), (None, "not-at-prompt")]


def test_a_wait_or_a_blank_line_leaves_bash_at_its_prompt(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash(""), bash("ls\n"), output=new()),
        step(bash("\n"), bash("pwd\n"), output=new()),
        step(bash("")),
        step(bash("id\n")),
    )
    assert typed(bundle) == [
        (None, "wait"),
        ("ls", None),
        (None, "blank-line"),
        ("pwd", None),
        (None, "wait"),
        ("id", None),
    ]


def test_a_text_after_an_unknown_line_starts_a_known_one(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash("C-u"), bash("ls\npw"), bash("d\n"), output=new(echo("ls"), echo("pwd"))),
    )
    assert typed(bundle) == [(None, "key"), (None, "line-unknown"), ("pwd", None)]


def test_keystrokes_that_are_not_text_leave_the_line_unknown(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash(["ls"]), bash("ls\n"), output=new(echo("ls"))),
        step(("bash_command", {"duration": 1}), output=new()),
        step(bash("pwd\n"), output=new()),
    )
    assert typed(bundle) == [
        (None, None),
        (None, "line-unknown"),
        (None, None),
        (None, "line-unknown"),
    ]
    assert bundle.run.attributes["other_arguments"] == {"bash_command": 2}


def test_the_first_text_of_a_new_shell_is_a_command(tmp_path: Path) -> None:
    bundle = trajectory(tmp_path, step(bash("ls\n")))
    assert typed(bundle) == [("ls", None)]


def test_a_text_after_a_step_that_ends_at_a_prompt_is_a_command(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash("make\n"), output=running("building")),
        step(bash("ls\n"), output=new("done")),
        step(bash("pwd\n"), output=screen("/app")),
        step(bash("id\n"), output=new()),
    )
    assert typed(bundle) == [
        ("make", None),
        (None, "not-at-prompt"),
        ("pwd", None),
        ("id", None),
    ]


@pytest.mark.parametrize(
    ("output", "proven"),
    [
        (new(echo("ls"), "a.txt", echo("pwd"), "/app"), True),
        (new("$ ls", "$ pwd"), True),
        (new("user@host:~$ ls", "user@host:~$ pwd"), True),
        (new(echo("ls"), "pwd"), False),
        (new(echo("ls"), ">>> pwd"), False),
        (new(echo("ls"), "> pwd"), False),
        (screen(echo("ls"), echo("pwd")), False),
        (running(echo("ls"), echo("pwd")), True),
        (new(echo("ls"), echo("pwdx")), False),
        (new(echo("ls"), echo("pw"), "d"), True),
        (new(echo("pwd"), echo("ls")), False),
        (running(echo("ls"), echo("pw")), False),
        (new(echo("ls"), "x#pwd"), False),
    ],
)
def test_a_later_text_of_a_step_needs_its_echo_after_a_prompt(
    tmp_path: Path, output: str, proven: bool
) -> None:
    bundle = trajectory(tmp_path, step(bash("ls\n"), bash("pwd\n"), output=output))
    assert typed(bundle) == [("ls", None), ("pwd", None) if proven else (None, "not-at-prompt")]


def test_echoes_are_found_in_order(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash("make\n"), output=running()),
        step(bash("ls\n"), bash("ls\n"), bash("pwd\n"), output=new(echo("ls"), echo("pwd"))),
    )
    assert typed(bundle)[1:] == [("ls", None), (None, "not-at-prompt"), ("pwd", None)]


def test_a_wrapped_echo_proves_a_long_line(tmp_path: Path) -> None:
    long = "python3 -c 'print(1)' && echo " + "x" * 200
    wrapped = echo(long)
    lines = [wrapped[:80], wrapped[80:160].lstrip(), wrapped[160:]]
    bundle = trajectory(
        tmp_path, step(bash("ls\n"), bash(long + "\n"), bash("pwd\n"), output=new(*lines))
    )
    assert typed(bundle) == [("ls", None), (long, None), (None, "not-at-prompt")]


def test_the_first_line_of_a_script_is_its_echo(tmp_path: Path) -> None:
    script = "\ncat > /app/a <<'EOF'\nhello\nEOF\n"
    bundle = trajectory(
        tmp_path,
        step(bash("ls\n"), bash(script), output=new(echo("ls"), echo("cat > /app/a <<'EOF'"))),
    )
    assert commands(bundle) == ["ls", script.removesuffix("\n")]


def test_a_text_typed_before_a_prompt_shows_it(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash("cd /ap"), output=running(f"{PROMPT} cd /ap")),
        step(bash("p\n"), output=new()),
        step(bash("cd /app "), output=running(f"{PROMPT} cd /app")),
        step(bash("\n"), output=new()),
        step(bash("ls -"), output=running(f"{PROMPT} ls -la")),
        step(bash("la\n"), output=new()),
        step(bash("cd /ap"), output=running("> cd /ap")),
        step(bash("p\n"), output=new()),
    )
    assert typed(bundle) == [
        (None, "not-submitted"),
        ("cd /app", None),
        (None, "not-submitted"),
        ("cd /app ", None),
        (None, "not-submitted"),
        (None, "not-at-prompt"),
        (None, "not-submitted"),
        (None, "not-at-prompt"),
    ]


@pytest.mark.parametrize(
    ("output", "ready"),
    [
        (new("x"), True),
        ("New Terminal Output:\nx\nroot@sandbox:/app$\n\n", True),
        (running("x", "root@sandbox:/app# "), True),
        (running("x", "50% done"), False),
        (running(), False),
        ("Previous response had warnings:\nWARNINGS: - Extra text\n\n" + new("x"), True),
        ("Previous response had warnings:\nWARNINGS: - Extra text\n\n" + screen("x"), True),
        ("Previous response had warnings:\nWARNINGS: - Extra text\n" + new("x"), False),
        ("Current terminal state:\n" + new("x") + CONFIRM_JSON, True),
        ("Current terminal state:\n" + new("x") + CONFIRM_XML, True),
        ("Current terminal state:\n" + new("x") + CONFIRM_JSON + " ", False),
        ("Current terminal state:\n" + new("x"), False),
        (
            "Previous command:\nls\n\nThe previous command timed out after 1 seconds\n" + PROMPT,
            False,
        ),
        ("Terminal:\n" + PROMPT, False),
        ([{"type": "text", "text": new("x")}], False),
    ],
)
def test_the_forms_of_an_observation(tmp_path: Path, output: Any, ready: bool) -> None:
    bundle = trajectory(tmp_path, step(bash("ls\n"), output=output), step(bash("pwd\n")))
    assert typed(bundle)[1] == (("pwd", None) if ready else (None, "not-at-prompt"))


def test_the_first_form_after_the_warnings_is_the_terminal(tmp_path: Path) -> None:
    output = "Previous response had warnings:\nWARNINGS: - Extra text\n\n" + new(
        echo("ls"), "", "Current Terminal Screen:", echo("pwd")
    )
    bundle = trajectory(tmp_path, step(bash("ls\n"), bash("pwd\n"), output=output))
    assert commands(bundle) == ["ls", "pwd"]


def test_only_the_observation_of_an_agent_step_shows_the_terminal(tmp_path: Path) -> None:
    system = {"source": "system", "observation": {"results": [{"content": new()}]}}
    bundle = trajectory(
        tmp_path, step(bash("make\n"), output=running()), system, step(bash("ls\n"))
    )
    assert typed(bundle) == [("make", None), (None, "not-at-prompt")]


def test_a_step_with_two_results_shows_no_terminal(tmp_path: Path) -> None:
    results = [{"content": new()}, {"content": new()}]
    bundle = trajectory(tmp_path, step(bash("ls\n"), results=results), step(bash("pwd\n")))
    assert typed(bundle)[1] == (None, "not-at-prompt")


def test_a_step_without_keys_keeps_or_shows_the_state(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        step(bash("ls\n"), output=new()),
        step(output="Previous response had parsing errors:\nERROR: bad JSON\n\nPlease fix"),
        step(bash(""), output=new()),
        TASK,
        step(bash("pwd\n"), output=running("busy")),
        step(output="Previous response had parsing errors:\nERROR"),
        step(bash("id\n"), output=new()),
        step(done(), output="Current terminal state:\n" + new() + CONFIRM_JSON),
        step(bash("w\n")),
        step(bash("make\n"), output=running()),
        step(output=new()),
        step(bash("who\n")),
    )
    assert typed(bundle) == [
        ("ls", None),
        (None, "wait"),
        ("pwd", None),
        (None, "not-at-prompt"),
        ("w", None),
        (None, "not-at-prompt"),
        ("who", None),
    ]


def test_a_step_without_an_observation_leaves_the_prompt(tmp_path: Path) -> None:
    bundle = trajectory(tmp_path, step(bash("ls\n")), step(bash("pwd\n")))
    assert typed(bundle) == [("ls", None), (None, "not-at-prompt")]


def test_a_text_that_may_not_have_been_typed_needs_its_echo(tmp_path: Path) -> None:
    long = "echo " + "y" * 16_000
    bundle = trajectory(
        tmp_path,
        step(bash("-la\n"), output=new(echo("-la"))),
        step(bash(long + "\n"), output=new()),
        step(bash(long + "\n"), output=new(echo(long))),
        step(bash("echo " + "z" * 15_900 + "\n"), output=new()),
        step(bash("-x"), bash("\n"), bash("pwd\n"), output=new()),
        step(bash("-la\nab"), bash("\n"), output=new()),
        step(bash("-la\n"), bash("ls\n"), output=new(echo("ls"))),
    )
    assert typed(bundle) == [
        ("-la", None),
        (None, "may-not-be-sent"),
        (long, None),
        ("echo " + "z" * 15_900, None),
        (None, "not-submitted"),
        (None, "line-unknown"),
        (None, "not-at-prompt"),
        (None, "may-not-be-sent"),
        (None, "line-unknown"),
        (None, "may-not-be-sent"),
        ("ls", None),
    ]


def test_the_bound_of_a_text_that_tmux_takes() -> None:
    # Harbor's bound: 16,000 bytes, less the command `tmux send-keys -t terminus-2 --` and a
    # space, for the text quoted for the shell.
    assert not may_not_be_sent("a" * 15_968)
    assert may_not_be_sent("a" * 15_969)
    assert not may_not_be_sent("\u00e9" * 7_983)
    assert may_not_be_sent("\u00e9" * 7_984)
    assert may_not_be_sent("-")
    assert not may_not_be_sent("a-")


def test_the_shell_analysis_reads_the_commands_in_one_shell(tmp_path: Path) -> None:
    later = [bash("cd /app/build\n"), bash("rm /app/x.txt\n"), bash("rm new.txt\n")]
    bundle = infer_shell_footprints(
        trajectory(
            tmp_path,
            step(bash("rm old.txt\n"), output=new()),
            step(*later, output=new(echo("rm /app/x.txt"), echo("rm new.txt"))),
        )
    )
    assert [(f.event_id, f.resource, f.effect) for f in bundle.footprints] == [
        ("steps/2/tool_calls/1", "file://shared/app/x.txt", "delete")
    ]
    assert labels(bundle, OPAQUE_LABEL) == {
        "steps/1/tool_calls/0": [CWD_UNKNOWN],
        "steps/2/tool_calls/2": [CWD_MAY_HAVE_CHANGED],
    }


def test_ingest_declares_the_start_of_the_first_command(tmp_path: Path) -> None:
    path = write(tmp_path / "trajectory.json", document(step(bash("rm old.txt\n"), output=new())))
    store = tmp_path / "store"
    found = CliRunner().invoke(
        app,
        [
            "ingest",
            "atif",
            str(path),
            "--run-id",
            "r",
            "--store",
            str(store),
            "--shell-cwd",
            "/app",
        ],
    )
    assert found.exit_code == 0, found.output
    bundle = Store(store).read_run("r")
    assert [(f.resource, f.effect) for f in bundle.footprints] == [
        ("file://shared/app/old.txt", "delete")
    ]


def test_the_texts_without_a_command_reach_the_coverage_count(tmp_path: Path) -> None:
    texts = [bash(""), bash("ls\n"), bash(""), bash("C-c"), bash("pwd\n")]
    path = write(tmp_path / "trajectory.json", document(step(*texts, output=new())))
    store = tmp_path / "store"
    ingest = ["ingest", "atif", str(path), "--run-id", "r", "--store", str(store)]
    assert CliRunner().invoke(app, ingest).exit_code == 0
    found = coverage(Store(store))
    assert found.shell_events == 1
    assert found.without_command == (
        NoCommandCount(LABEL_NO_COMMAND, "wait", 2),
        NoCommandCount(LABEL_NO_COMMAND, "key", 1),
        NoCommandCount(LABEL_NO_COMMAND, "not-at-prompt", 1),
    )
    printed = CliRunner().invoke(app, ["coverage", "--store", str(store)])
    assert printed.exit_code == 0, printed.output
    assert "shell calls with no command to read  4\n" in printed.output
    assert "  atif:wait" in printed.output
