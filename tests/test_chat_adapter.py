"""The chat adapter: trajectories as OpenAI chat messages or Anthropic Messages.

The fixtures are synthetic. The results of `execute_bash` follow the forms that OpenHands
writes (see the docstring of `fieldkit.adapters.chat`), with neutral paths.
"""

from __future__ import annotations

import gzip
import json
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from fieldkit import adapters
from fieldkit.adapters.chat import LABEL_IGNORED, LABEL_NO_COMMAND, ChatAdapter
from fieldkit.cli import app
from fieldkit.enrich import CWD_UNKNOWN, infer_shell_footprints
from fieldkit.model import OPAQUE_LABEL, Event, RunBundle
from fieldkit.store import Store

RUN_ID = "chat/demo"
SOURCE = "file:///logs/demo.json"
REPO = "/workspace/repo"
PYTHON = "/opt/env/bin/python"
SYSTEM = {"role": "system", "content": "You are an agent."}
TASK = {"role": "user", "content": "<uploaded_files>\n/workspace/repo\n</uploaded_files>"}
SIGINT = "[SIGINT was sent to interrupt the command.]"
INTERRUPTED = (
    f"OBSERVATION:\nctrl+c\r\n^C\r\n\r\n\r\n{SIGINT}\n[Command finished with exit code 130]"
)
ERROR_LINE = "\n[Error occurred in processing last action]"
RUNTIME = "[Runtime (ID=rt-1)] "
GATEWAY_TIMEOUT = (
    f"{RUNTIME}Action execution failed: 504 Server Error: Gateway Timeout for url:"
    " http://runtime.example/execute_action"
)
UNAVAILABLE = (
    f"{RUNTIME}Action execution failed: 503 Server Error: Service Unavailable for url:"
    " http://runtime.example/execute_action"
)
TIMED_OUT = f"{RUNTIME}Action execution timed out"
RUNTIME_ERROR = f"OBSERVATION:\n{GATEWAY_TIMEOUT}{ERROR_LINE}"


def call(call_id: str, name: str, content: str | None = None, **arguments: Any) -> dict[str, Any]:
    """An OpenAI assistant message with one tool call."""
    return calls(content, (call_id, name, arguments))


def calls(content: str | None, *items: tuple[str, str, dict[str, Any]]) -> dict[str, Any]:
    """An OpenAI assistant message with several tool calls."""
    return {
        "role": "assistant",
        "content": content,
        "tool_calls": [
            {
                "id": call_id,
                "type": "function",
                "function": {"name": name, "arguments": json.dumps(arguments)},
            }
            for call_id, name, arguments in items
        ],
    }


def result(call_id: str, text: str) -> dict[str, Any]:
    return {"role": "tool", "tool_call_id": call_id, "name": "tool", "content": text}


def prompt_result(
    command: str,
    output: str,
    cwd: str,
    code: int = 0,
    *,
    user: str = "root",
    sign: str = "#",
    interpreter: str | None = PYTHON,
) -> str:
    """A result of OpenHands 0.13.0: the command, its output, the prompt and the exit code."""
    text = f"OBSERVATION:\n{command}\r\n{output}"
    if interpreter is None:
        text += f"\r\n\n{user}@openhands-workspace:{cwd} {sign} "
    else:
        text += f"[Python Interpreter: {interpreter}]\n{user}@openhands-workspace:{cwd} {sign} "
    return text + f"\n[Command finished with exit code {code}]"


def metadata_result(
    output: str, cwd: str, code: int = 0, *, finished: bool = True, key: str | None = None
) -> str:
    """A result of OpenHands 0.62.0 (`finished`) or 0.19.0 of a command that ended."""
    sent = f" CTRL+{key} was sent." if key else ""
    text = f"{output}\n[The command completed with exit code {code}.{sent}]"
    text += f"\n[Current working directory: {cwd}]\n[Python interpreter: {PYTHON}]"
    if finished:
        text += f"\n[Command finished with exit code {code}]"
    return text


def write(path: Path, messages: list[Any]) -> Path:
    """Write a trajectory: a list in `.json`, one message per line in `.jsonl(.gz)`."""
    path.parent.mkdir(parents=True, exist_ok=True)
    if path.name.endswith(".json"):
        path.write_text(json.dumps(messages))
    else:
        text = "".join(f"{json.dumps(message)}\n" for message in messages)
        path.write_bytes(
            gzip.compress(text.encode()) if path.name.endswith(".gz") else text.encode()
        )
    return path


def load(path: Path) -> RunBundle:
    return ChatAdapter().load(path, run_id=RUN_ID, source_uri=SOURCE)


def trajectory(tmp_path: Path, *messages: Any, name: str = "t.json") -> RunBundle:
    return load(write(tmp_path / name, [SYSTEM, TASK, *messages]))


def ordered(bundle: RunBundle) -> list[Event]:
    return sorted(bundle.events, key=lambda event: event.seq)


def starts(bundle: RunBundle) -> list[tuple[str | None, str | None, int | None]]:
    """The command, start directory and status of each `execute_bash` event, in order."""
    return [
        (event.command, event.shell_cwd, event.status)
        for event in ordered(bundle)
        if event.operation == "execute_bash"
    ]


def footprints(bundle: RunBundle) -> list[tuple[str, str, str]]:
    return sorted((f.event_id, f.resource, f.effect) for f in bundle.footprints)


def labels(bundle: RunBundle, label: str) -> dict[str, Any]:
    return {a.subject_id: a.value for a in bundle.annotations if a.label == label}


def bash_session(directory: Path) -> Path:
    """A trajectory of OpenHands 0.13.0: commands, edits, a timeout and an interrupt."""
    return write(
        directory / "trajectory.jsonl",
        [
            SYSTEM,
            TASK,
            call("c1", "execute_bash", command="cd /workspace/repo && ls"),
            result("c1", prompt_result("cd /workspace/repo && ls", "a.py\r\n", REPO)),
            call("c2", "str_replace_editor", command="create", path=f"{REPO}/t.py", file_text="x"),
            result("c2", f"OBSERVATION:\nFile created successfully at: {REPO}/t.py"),
            call("c3", "execute_bash", command="python t.py"),
            result("c3", prompt_result("python t.py", "boom", REPO, 1)),
            {
                "role": "assistant",
                "content": [
                    {"type": "text", "text": "Next."},
                    {"type": "tool_use", "id": "u1", "name": "bash", "input": {"command": "ls"}},
                ],
            },
            {
                "role": "user",
                "content": [{"type": "tool_result", "tool_use_id": "u1", "content": "a.py"}],
            },
            call("c4", "execute_bash", command="ctrl+c"),
            result("c4", INTERRUPTED),
            call("c5", "finish"),
        ],
    )


def test_the_adapter_is_registered() -> None:
    assert isinstance(adapters.get("chat"), ChatAdapter)


@pytest.mark.parametrize("name", ["t.json", "t.jsonl", "t.jsonl.gz"])
def test_the_formats_of_a_file_give_the_same_events(tmp_path: Path, name: str) -> None:
    messages = [SYSTEM, call("c1", "execute_bash", command="ls"), result("c1", "x")]
    bundle = load(write(tmp_path / name, messages))
    wrapped = tmp_path / "object" / "t.json"
    wrapped.parent.mkdir()
    wrapped.write_text(json.dumps({"messages": messages, "tools": []}))
    for found in (bundle, load(wrapped)):
        assert [(e.event_id, e.operation, e.command) for e in found.events] == [
            ("call/1/0", "execute_bash", "ls")
        ]


def test_events_follow_the_messages_and_name_their_source(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        calls(
            "two calls",
            ("a", "str_replace_editor", {"command": "view", "path": REPO}),
            ("b", "think", {"thought": "hm"}),
        ),
        result("a", "OBSERVATION:\nHere's the files and directories up to 2 levels deep"),
        call("c", "finish"),
    )
    events = ordered(bundle)
    assert [(e.seq, e.event_id, e.operation) for e in events] == [
        (0, "call/2/0", "str_replace_editor"),
        (1, "call/2/1", "think"),
        (2, "call/4/0", "finish"),
    ]
    assert events[0].source_uri == f"{SOURCE}#/2/tool_calls/0"
    assert events[1].arguments == {"thought": "hm"}
    assert all(event.ts is None for event in events)
    assert bundle.run.attributes["calls_without_result"] == {"finish": 1, "think": 1}
    assert [actor.actor_id for actor in bundle.actors] == ["agent"]


def test_the_source_of_a_jsonl_event_names_its_line(tmp_path: Path) -> None:
    bundle = load(write(tmp_path / "t.jsonl", [SYSTEM, call("c", "finish")]))
    assert bundle.events[0].source_uri == f"{SOURCE}#2/tool_calls/0"


def test_the_object_form_names_the_messages_in_the_source(tmp_path: Path) -> None:
    path = tmp_path / "t.json"
    path.write_text(json.dumps({"messages": [call("c", "finish")]}))
    assert load(path).events[0].source_uri == f"{SOURCE}#/messages/0/tool_calls/0"


@pytest.mark.parametrize(
    ("name", "content", "problem"),
    [
        ("t.txt", "[]", "a chat trajectory is one .json file"),
        ("t.json", "[]", "holds no messages"),
        ("t.json", '"text"', "holds a list of messages or an object"),
        ("t.json", "[1]", "message 0: the value must be an object"),
        ("t.json", '[{"content": "x"}]', "message 0: field role is missing"),
        ("t.json", '[{"role": "function", "content": "x"}]', "the role 'function'"),
        (
            "t.json",
            '[{"role": "assistant", "function_call": {"name": "f"}}]',
            "legacy `function_call`",
        ),
        (
            "t.json",
            '[{"role": "user", "tool_calls": []}, {"role": "user", "tool_calls": '
            '[{"id": "a", "function": {"name": "f", "arguments": "{}"}}]}]',
            "message 1: tool calls in a user message",
        ),
        ("t.jsonl", '{"role": "user"}\n\n[2]\n', "t.jsonl:3: a record must be a JSON object"),
        ("t.json", '[{"role": "tool", "content": "x"}]', "field tool_call_id is missing"),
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


def test_a_reused_id_names_a_new_call_after_the_result_of_the_old_one(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        call("same", "execute_bash", command="ls"),
        result("same", prompt_result("ls", "", REPO, 0)),
        call("same", "execute_bash", command="false"),
        result("same", prompt_result("false", "", REPO, 1)),
    )
    assert starts(bundle) == [("ls", None, 0), ("false", REPO, 1)]


@pytest.mark.parametrize(
    ("messages", "problem"),
    [
        ([call("a", "finish"), call("a", "finish")], "second tool call with the id 'a' before"),
        ([call("a", "finish"), result("a", "x"), result("a", "y")], "second result for"),
    ],
)
def test_an_ambiguous_id_is_an_error(
    tmp_path: Path, messages: list[dict[str, Any]], problem: str
) -> None:
    with pytest.raises(ValueError, match=problem):
        trajectory(tmp_path, *messages)


def test_a_result_without_its_call_and_unknown_blocks_are_counted(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        result("nobody", "x"),
        {"role": "assistant", "content": [{"type": "server_tool_use", "id": "s"}]},
        call("m", "mcp_search", query="q"),
    )
    assert labels(bundle, LABEL_IGNORED) == {
        "agent": {
            "block:server_tool_use": 1,
            "result without its call": 1,
            "tool:mcp_search": 1,
        }
    }
    assert [(e.operation, e.command) for e in bundle.events] == [("mcp_search", None)]


@pytest.mark.parametrize(
    "text",
    [
        "User executed the command:\nls",
        "\nObserved result of command executed by user:\nfile",
    ],
)
def test_a_command_of_the_user_in_the_shell_stops_the_load(tmp_path: Path, text: str) -> None:
    for content in (text, [{"type": "text", "text": text}]):
        with pytest.raises(ValueError, match="a command that the user ran"):
            trajectory(tmp_path, {"role": "user", "content": content})


def test_arguments_that_are_not_an_object_give_a_bare_event(tmp_path: Path) -> None:
    broken = call("a", "execute_bash")
    broken["tool_calls"][0]["function"]["arguments"] = '{"command": "ls"'
    listed = call("b", "execute_bash")
    listed["tool_calls"][0]["function"]["arguments"] = '["ls"]'
    given = call("c", "execute_bash")
    given["tool_calls"][0]["function"]["arguments"] = {"command": "pwd"}
    bundle = trajectory(tmp_path, broken, result("a", "x"), listed, given)
    assert [(e.arguments, e.command) for e in ordered(bundle)] == [
        ({}, None),
        ({}, None),
        ({"command": "pwd"}, "pwd"),
    ]
    assert bundle.run.attributes["unparsed_arguments"] == {"execute_bash": 2}
    assert bundle.run.attributes["out_of_step_at"] == "call/2/0"


def test_the_prompt_proves_where_the_next_command_starts(tmp_path: Path) -> None:
    bundle = load(bash_session(tmp_path))
    assert starts(bundle) == [
        ("cd /workspace/repo && ls", None, 0),
        ("python t.py", REPO, 1),
        (None, REPO, 130),
    ]
    events = ordered(bundle)
    assert {e.shell_session for e in events if e.command} == {"execute_bash", "bash/0"}
    assert bundle.actors[0].shell_cwd_carries_over
    assert labels(bundle, LABEL_NO_COMMAND) == {"call/10/0": "interrupt"}
    assert bundle.run.attributes["bash_results"] == {"interrupt": 1, "prompt": 2}
    assert bundle.run.attributes["out_of_step_at"] is None


def test_a_command_after_an_interrupt_has_no_proven_start(tmp_path: Path) -> None:
    sigint = "OBSERVATION:\nctrl+c\r\n^C\r\n[SIGINT was sent to interrupt the command.]"
    bundle = trajectory(
        tmp_path,
        call("a", "execute_bash", command="sleep 9"),
        result("a", prompt_result("sleep 9", "", REPO, 0)),
        call("b", "execute_bash", command="ctrl+c"),
        result("b", f"{sigint}\n[Command finished with exit code 130]"),
        call("c", "execute_bash", command="ls"),
        result("c", prompt_result("ls", "", REPO, 0)),
        call("d", "execute_bash", command="ls"),
    )
    assert starts(bundle) == [
        ("sleep 9", None, 0),
        (None, REPO, 130),
        ("ls", None, 0),
        ("ls", REPO, None),
    ]
    assert bundle.run.attributes["out_of_step_at"] == "call/8/0"


@pytest.mark.parametrize(
    ("text", "status"),
    [
        (prompt_result("ls", "", "~/repo"), 0),
        (prompt_result("ls", "", "repo"), 0),
        (prompt_result("ls", "", REPO, sign="$"), 0),
        (prompt_result("ls", "", REPO, user="dev"), 0),
        (prompt_result("ls", "", REPO).replace("@openhands-workspace:", "@sandbox:"), 0),
        (prompt_result("ls", "x\r\n\nroot@openhands-workspace:/tmp # ", REPO), 0),
        (prompt_result("ls", "x", REPO) + "\n", None),
        ("OBSERVATION:\nls\r\npartial\n[Command finished with exit code 0]", 0),
    ],
)
def test_a_result_out_of_the_prompt_form_proves_no_directory(
    tmp_path: Path, text: str, status: int | None
) -> None:
    bundle = trajectory(
        tmp_path,
        call("a", "execute_bash", command="ls"),
        result("a", text),
        call("b", "execute_bash", command="ls"),
    )
    assert starts(bundle) == [("ls", None, status), ("ls", None, None)]


def test_a_user_other_than_root_has_a_dollar_prompt(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        call("a", "execute_bash", command="ls"),
        result("a", prompt_result("ls", "", REPO, user="dev", sign="$", interpreter=None)),
        call("b", "execute_bash", command="ls"),
    )
    assert starts(bundle) == [("ls", None, 0), ("ls", REPO, None)]


@pytest.mark.parametrize(
    "first",
    [
        "OBSERVATION:\nsleep 99\r\nstill running\n[Command finished with exit code -1]",
        prompt_result("sleep 99", "", REPO, -1),
        RUNTIME_ERROR,
        f"OBSERVATION:\n{TIMED_OUT}{ERROR_LINE}",
        f"OBSERVATION:\nsleep 99\r\n{SIGINT}\n[Command finished with exit code -1]",
        f"OBSERVATION:\nsleep 99\r\n{SIGINT}\n[Command finished with exit code 0]",
        None,
    ],
)
def test_after_a_result_out_of_step_no_prompt_proves_a_directory(
    tmp_path: Path, first: str | None
) -> None:
    messages = [call("a", "execute_bash", command="sleep 99")]
    if first is not None:
        messages.append(result("a", first))
    bundle = trajectory(
        tmp_path,
        *messages,
        call("b", "execute_bash", command="ls"),
        result("b", prompt_result("ls", "", REPO)),
        call("c", "execute_bash", command="ls"),
    )
    assert [start for _, start, _ in starts(bundle)] == [None, None, None]
    assert bundle.run.attributes["out_of_step_at"] == "call/2/0"


def test_an_interpreter_line_after_the_prompt_of_the_last_command_proves_nothing(
    tmp_path: Path,
) -> None:
    stale = (
        "OBSERVATION:\ntrue\r\n\r\ncd /tmp; PATH=\r\n\r\n\nroot@openhands-workspace:/tmp # "
        f"[Python Interpreter: {PYTHON}]\nroot@openhands-workspace:{REPO} # "
        "\n[Command finished with exit code 0]"
    )
    bundle = trajectory(
        tmp_path,
        call("a", "execute_bash", command="true\ncd /tmp; PATH="),
        result("a", stale),
        call("b", "execute_bash", command="ls"),
        result("b", prompt_result("ls", "", "/tmp")),
        call("c", "execute_bash", command="ls"),
    )
    assert starts(bundle) == [
        ("true\ncd /tmp; PATH=", None, 0),
        ("ls", None, 0),
        ("ls", "/tmp", None),
    ]


def test_a_command_that_was_killed_has_no_status(tmp_path: Path) -> None:
    killed = (
        "out\r\n\r\n[Command timed out after 300 seconds. SIGINT was sent to interrupt the"
        " command, but failed. The command was killed.]"
    )
    bundle = trajectory(
        tmp_path,
        call("a", "execute_bash", command="make"),
        result("a", prompt_result("make", killed, REPO, 0)),
        call("b", "execute_bash", command="ctrl+c"),
        result("b", f"OBSERVATION:\nctrl+c\r\n{killed}\n[Command finished with exit code 0]"),
        call("c", "execute_bash", command="ls"),
        result("c", prompt_result("ls", "", REPO, 0)),
        call("d", "execute_bash", command="ls"),
    )
    assert starts(bundle) == [
        ("make", None, None),
        (None, REPO, None),
        ("ls", None, 0),
        ("ls", REPO, None),
    ]


def test_calls_of_other_tools_keep_the_proof(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        call("a", "execute_bash", command="ls"),
        result("a", prompt_result("ls", "", REPO)),
        call("b", "execute_ipython_cell", code="import os; os.chdir('/')"),
        result("b", "ok"),
        call("c", "str_replace_editor", command="view", path=REPO),
        call("d", "execute_bash", command="ls"),
    )
    assert starts(bundle) == [("ls", None, 0), ("ls", REPO, None)]
    assert labels(bundle, LABEL_NO_COMMAND) == {"call/4/0": "ipython-cell"}
    assert next(e for e in bundle.events if e.event_id == "call/4/0").command is None


@pytest.mark.parametrize(
    ("text", "status"),
    [
        (metadata_result("a.py", REPO, 0), 0),
        (metadata_result("a.py", REPO, 2, finished=False), 2),
        (metadata_result("a.py", REPO, -1, finished=False), None),
        (metadata_result("^C", REPO, 130, key="C"), 130),
        (metadata_result("a.py", REPO, 1).replace("exit code 1]", "exit code 2]"), 2),
        (metadata_result("a.py", REPO).replace(f"\n[Python interpreter: {PYTHON}]", ""), 0),
    ],
)
def test_the_metadata_form_proves_where_the_next_command_starts(
    tmp_path: Path, text: str, status: int | None
) -> None:
    bundle = trajectory(
        tmp_path,
        call("a", "execute_bash", command="ls"),
        result("a", text),
        call("b", "execute_bash", command="ls"),
    )
    assert starts(bundle) == [("ls", None, status), ("ls", REPO, None)]
    assert bundle.run.attributes["bash_results"] == {"metadata": 1, "none": 1}


@pytest.mark.parametrize(
    "text",
    [
        metadata_result("", "~", 0),
        metadata_result("", REPO, 0).replace(".]\n[Current", ".]\n\n[Current"),
        metadata_result("", REPO, 0, finished=False) + "\n[Command finished with exit code -1]",
        "out\n[The command has no new output after 30 seconds. You may wait.]",
        "out\n[The command timed out after 10.0 seconds. You may wait.]",
    ],
)
def test_other_results_of_the_metadata_form_prove_nothing(tmp_path: Path, text: str) -> None:
    bundle = trajectory(
        tmp_path,
        call("a", "execute_bash", command="ls"),
        result("a", text),
        call("b", "execute_bash", command="ls"),
    )
    assert [start for _, start, _ in starts(bundle)] == [None, None]


@pytest.mark.parametrize(
    ("command", "extra", "text", "reason"),
    [
        ("", {}, "more output", "continue"),
        ("  ", {"is_input": "true"}, "more output", "continue"),
        (" CTRL+C ", {}, "x", "interrupt"),
        ("C-c", {"is_input": "true"}, metadata_result("^C", REPO, 130, key="C"), "key"),
        ("C-d", {}, "x", "key"),
        (
            "ls",
            {},
            'out\n[Your command "ls" is NOT executed. The previous command is still running'
            " - You CANNOT send new commands. You may wait.]",
            "not-sent",
        ),
        (
            " ls -l\n",
            {},
            'out\n[Your command "ls -l" is NOT executed. The previous command is still running'
            " - You CANNOT send new commands. You may wait.]",
            "not-sent",
        ),
        (
            "y",
            {"is_input": "true"},
            "ERROR: No previous running command to interact with.",
            "not-sent",
        ),
        (
            "ls\npwd",
            {},
            "ERROR: Cannot execute multiple commands at once.\nPlease run each command"
            "\n[Error occurred in processing last action]",
            "not-sent",
        ),
    ],
)
def test_texts_that_run_no_command(
    tmp_path: Path, command: str, extra: dict[str, Any], text: str, reason: str
) -> None:
    bundle = trajectory(
        tmp_path, call("a", "execute_bash", command=command, **extra), result("a", text)
    )
    assert bundle.events[0].command is None
    assert bundle.events[0].shell_session is None
    assert labels(bundle, LABEL_NO_COMMAND) == {"call/2/0": reason}
    assert bundle.run.attributes["no_command"] == {reason: 1}


@pytest.mark.parametrize(
    ("command", "extra", "text"),
    [
        ("y", {"is_input": "true"}, "out\n[The command has no new output after 30 seconds.]"),
        ("C-cc", {}, "x"),
        (
            "ls",
            {},
            'out\n[Your command "pwd" is NOT executed. The previous command is still running]',
        ),
        (
            "ls",
            {},
            'x\n[Your command "ls" is NOT executed. The previous command is still running]\nok',
        ),
        (
            "ls",
            {},
            'x\n[Your command "ls" is NOT executed. The previous command is still running]\n[ok]',
        ),
        ("y", {"is_input": "true"}, "ERROR: No previous running command to interact with.\n"),
        (
            "echo",
            {},
            metadata_result("ERROR: Cannot execute multiple commands at once.\n", REPO),
        ),
        ("echo", {}, "ERROR: Cannot execute multiple commands at once." + RUNTIME_ERROR),
    ],
)
def test_texts_that_the_shell_may_have_run_are_commands(
    tmp_path: Path, command: str, extra: dict[str, Any], text: str
) -> None:
    bundle = trajectory(
        tmp_path, call("a", "execute_bash", command=command, **extra), result("a", text)
    )
    assert bundle.events[0].command == command
    assert bundle.events[0].shell_session == "execute_bash"


def test_a_shell_call_without_its_command_text_has_no_command(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        call("a", "execute_bash", cmd="ls"),
        call("b", "bash", command=["ls"]),
        call("c", "str_replace_editor", path=REPO),
    )
    assert [e.command for e in bundle.events] == [None, None, None]
    assert bundle.run.attributes["out_of_step_at"] == "call/2/0"
    assert bundle.run.attributes["other_arguments"] == {
        "bash": 1,
        "execute_bash": 1,
        "str_replace_editor": 1,
    }
    assert bundle.footprints == ()


def test_a_restart_of_bash_starts_a_new_shell(tmp_path: Path) -> None:
    bundle = trajectory(
        tmp_path,
        call("a", "bash", command="cd /tmp"),
        result("a", ""),
        call("b", "bash", restart=True, command="ls"),
        result("b", "tool has been restarted."),
        call("c", "bash", command="ls"),
        result("c", "a.py"),
    )
    events = ordered(bundle)
    assert [(e.command, e.shell_session, e.shell_cwd, e.status) for e in events] == [
        ("cd /tmp", "bash/0", None, None),
        (None, None, None, None),
        ("ls", "bash/1", None, None),
    ]
    assert labels(bundle, LABEL_NO_COMMAND) == {"call/4/0": "restart"}


def editor(
    tmp_path: Path,
    name: str,
    command: str,
    text: str | None,
    path: str = f"{REPO}/a.py",
    is_error: bool = False,
) -> RunBundle:
    """An Anthropic trajectory with one editor call and its result."""
    use = {"type": "tool_use", "id": "e", "name": name, "input": {"command": command, "path": path}}
    messages: list[Any] = [{"role": "assistant", "content": [use]}]
    if text is not None:
        block = {
            "type": "tool_result",
            "tool_use_id": "e",
            "content": [{"type": "text", "text": text}],
            "is_error": is_error,
        }
        messages.append({"role": "user", "content": [block]})
    return trajectory(tmp_path, *messages)


@pytest.mark.parametrize("name", ["str_replace_editor", "str_replace_based_edit_tool"])
@pytest.mark.parametrize(
    ("command", "effects"),
    [
        ("view", ["read"]),
        ("create", ["write"]),
        ("str_replace", ["read", "write"]),
        ("insert", ["read", "write"]),
        ("undo_edit", ["write"]),
        ("delete", []),
    ],
)
def test_an_editor_call_that_ran_gives_observed_footprints(
    tmp_path: Path, name: str, command: str, effects: list[str]
) -> None:
    bundle = editor(
        tmp_path,
        name,
        command,
        "OBSERVATION:\nThe file has been edited.",
        path="/workspace/repo/./a.py",
    )
    assert footprints(bundle) == [
        ("call/2/0", "file://agent/workspace/repo/a.py", effect) for effect in sorted(effects)
    ]
    assert all(f.origin == "observed" and f.extractor == "chat.tool" for f in bundle.footprints)
    assert bundle.run.attributes["editor"] == {command: {"applied": 1}}


@pytest.mark.parametrize(
    ("text", "is_error", "outcome", "kept"),
    [
        ("OBSERVATION:\nERROR:\nThe path /x does not exist.", False, "failed", False),
        ("ERROR:\nNo replacement was performed.", False, "failed", False),
        (f"ERROR:\nNo replacement was performed.{ERROR_LINE}", False, "failed", False),
        ("No replacement was performed.", True, "failed", False),
        (RUNTIME_ERROR, False, "runtime-error", True),
        (RUNTIME_ERROR, True, "runtime-error", True),
        (
            f"Action run_ipython is not supported in the current runtime.{ERROR_LINE}",
            True,
            "openhands-error",
            True,
        ),
        (
            "ERROR:\nRan into [Errno 28] No space left on device while trying to write to /x",
            False,
            "write-failed",
            True,
        ),
        (
            "Ran into 'utf-8' codec can't encode while trying to write to /x",
            True,
            "write-failed",
            True,
        ),
        (
            "ERROR:\nRan into [Errno 2] No such file or directory: '' while trying to write to /x",
            False,
            "failed",
            False,
        ),
        (
            "ERROR:\nRan into [Errno 13] Permission denied: '/x' while trying to write to /x",
            False,
            "failed",
            False,
        ),
        (
            "ERROR:\nRan into [Errno 20] Not a directory: '/x' while trying to write to /x",
            False,
            "failed",
            False,
        ),
        (
            "ERROR:\nRan into [Errno 21] Is a directory: '/x' while trying to write to /x",
            False,
            "failed",
            False,
        ),
        (
            "ERROR:\nRan into [Errno 5] Input/output error while trying to read /x",
            False,
            "failed",
            False,
        ),
        (None, False, "no-result", True),
        ("[Code executed successfully with no output]", False, "applied", True),
        (GATEWAY_TIMEOUT, False, "applied", True),
    ],
)
def test_only_a_refusal_of_the_editor_removes_its_footprints(
    tmp_path: Path, text: str | None, is_error: bool, outcome: str, kept: bool
) -> None:
    bundle = editor(tmp_path, "str_replace_editor", "create", text, is_error=is_error)
    assert bool(bundle.footprints) is kept
    assert bundle.run.attributes["editor"] == {"create": {outcome: 1}}
    unknown = outcome in {"write-failed", "runtime-error", "openhands-error", "no-result"}
    detail = {"unconfirmed": outcome} if unknown else {}
    assert all(f.detail == detail and f.outcome == "applied" for f in bundle.footprints)


@pytest.mark.parametrize("command", ["create", "str_replace", "view"])
@pytest.mark.parametrize(
    ("text", "outcome"),
    [
        (GATEWAY_TIMEOUT, "runtime-error"),
        (UNAVAILABLE, "runtime-error"),
        (TIMED_OUT, "runtime-error"),
        ("Action execution failed: Server error '500 Internal Server Error'", "runtime-error"),
        ("Action execution failed: ", "runtime-error"),
        ("Action execution timed out after 120 seconds.", "runtime-error"),
        (
            "The action has not been executed due to a runtime error. The runtime system may have"
            " crashed and restarted due to resource constraints. Any previously established"
            " system state, dependencies, or environment variables may have been lost.",
            "runtime-error",
        ),
        ("Stop button pressed. The action has not been executed.", "runtime-error"),
        (f"{TIMED_OUT} after 120 seconds.", "openhands-error"),
        ("Action execution timed out", "openhands-error"),
        ("Action execution timed out after 120 seconds", "openhands-error"),
        (f"Note: {GATEWAY_TIMEOUT}", "openhands-error"),
        ("The action has not been executed.", "openhands-error"),
    ],
)
def test_an_error_of_the_runtime_keeps_the_footprints_of_an_editor_call(
    tmp_path: Path, command: str, text: str, outcome: str
) -> None:
    bundle = trajectory(
        tmp_path,
        call("a", "str_replace_editor", command=command, path=f"{REPO}/a.py"),
        result("a", f"OBSERVATION:\n{text}{ERROR_LINE}"),
    )
    effects = {"create": ["write"], "str_replace": ["read", "write"], "view": ["read"]}[command]
    assert footprints(bundle) == [
        ("call/2/0", "file://agent/workspace/repo/a.py", effect) for effect in effects
    ]
    assert all(f.detail == {"unconfirmed": outcome} for f in bundle.footprints)
    assert bundle.run.attributes["editor"] == {command: {outcome: 1}}


@pytest.mark.parametrize(
    ("text", "opaque"),
    [(RUNTIME_ERROR, True), ("OBSERVATION:\nERROR:\nInvalid `path` parameter.", False)],
)
def test_the_write_of_an_editor_call_with_a_runtime_error_is_a_change(
    tmp_path: Path, text: str, opaque: bool
) -> None:
    script = f"{REPO}/t.sh"
    bundle = infer_shell_footprints(
        trajectory(
            tmp_path,
            call("a", "execute_bash", command=f"echo true > {script}"),
            result("a", prompt_result(f"echo true > {script}", "", REPO)),
            call("b", "str_replace_editor", command="create", path=script, file_text="rm -rf /"),
            result("b", text),
            call("c", "execute_bash", command=f"sh {script}"),
        )
    )
    assert ("call/6/0" in labels(bundle, OPAQUE_LABEL)) is opaque


def test_a_write_error_of_a_view_is_a_failure(tmp_path: Path) -> None:
    bundle = editor(
        tmp_path,
        "str_replace_editor",
        "view",
        "ERROR:\nRan into [Errno 28] x while trying to write to /x",
    )
    assert bundle.footprints == ()


def test_a_relative_editor_path_gives_no_footprint(tmp_path: Path) -> None:
    bundle = editor(
        tmp_path, "str_replace_editor", "create", "File created successfully at: a.py", path="a.py"
    )
    assert bundle.footprints == ()
    assert bundle.run.attributes["unplaced_paths"] == {"str_replace_editor": 1}


def test_the_shell_analysis_starts_a_command_in_its_proven_directory(tmp_path: Path) -> None:
    bundle = infer_shell_footprints(
        trajectory(
            tmp_path,
            call("a", "execute_bash", command="rm old.txt"),
            result("a", prompt_result("rm old.txt", "", REPO)),
            call("b", "execute_bash", command="rm new.txt"),
        )
    )
    assert [(f.event_id, f.resource, f.effect) for f in bundle.footprints] == [
        ("call/4/0", "file://agent/workspace/repo/new.txt", "delete")
    ]
    assert labels(bundle, OPAQUE_LABEL)["call/2/0"] == [CWD_UNKNOWN]


def test_ingest_declares_the_start_of_the_first_command(tmp_path: Path) -> None:
    path = write(
        tmp_path / "t.json",
        [call("a", "execute_bash", command="rm old.txt"), result("a", "x")],
    )
    store = tmp_path / "store"
    found = CliRunner().invoke(
        app,
        ["ingest", "chat", str(path), "--run-id", "r", "--store", str(store), "--shell-cwd", REPO],
    )
    assert found.exit_code == 0, found.output
    bundle = Store(store).read_run("r")
    assert [(f.resource, f.effect) for f in bundle.footprints] == [
        ("file://agent/workspace/repo/old.txt", "delete")
    ]
