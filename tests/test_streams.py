from datetime import UTC, datetime
from typing import Any

import pytest

from fieldkit.model import Effect, ResourceKind
from fieldkit.streams import (
    StreamEffect,
    StreamTurn,
    claude_code,
    codex_exec,
    shell_words,
    unwrap_shell_command,
)
from fieldkit.streams.claude_code import parse_claude_code
from fieldkit.streams.codex_exec import agent_messages, command_outputs, parse_codex_exec

CWD = "/lab/run"
WEB_SEARCH = StreamEffect(ResourceKind.SERVICE, "web_search", Effect.EXECUTE)


def file(path: str, effect: Effect) -> StreamEffect:
    return StreamEffect(ResourceKind.FILE, path, effect)


def host(name: str) -> StreamEffect:
    return StreamEffect(ResourceKind.NETWORK, name, Effect.SEND)


# Claude Code records


def init(
    cwd: str | None = CWD, model: str = "model-x", session: str = "session-1"
) -> dict[str, Any]:
    record: dict[str, Any] = {
        "type": "system",
        "subtype": "init",
        "model": model,
        "session_id": session,
    }
    if cwd is not None:
        record["cwd"] = cwd
    return record


def tool_use(use_id: str, name: str, **arguments: Any) -> dict[str, Any]:
    return {"type": "tool_use", "id": use_id, "name": name, "input": arguments}


def tool_result(use_id: str, is_error: bool | None = None) -> dict[str, Any]:
    block: dict[str, Any] = {"type": "tool_result", "tool_use_id": use_id, "content": "output"}
    if is_error is not None:
        block["is_error"] = is_error
    return block


def assistant(*blocks: Any, timestamp: Any = "2026-01-05T10:00:00.250Z") -> dict[str, Any]:
    return {"type": "assistant", "timestamp": timestamp, "message": {"content": list(blocks)}}


def user(*blocks: Any, timestamp: Any = None) -> dict[str, Any]:
    record = {"type": "user", "message": {"role": "user", "content": list(blocks)}}
    return record if timestamp is None else record | {"timestamp": timestamp}


def one_call(name: str, *, cwd: str | None = CWD, **arguments: Any) -> list[dict[str, Any]]:
    return [init(cwd), assistant(tool_use("t1", name, **arguments)), user(tool_result("t1"))]


def test_a_call_ended_at_the_time_of_the_record_with_its_result() -> None:
    turn = parse_claude_code(
        [
            init(),
            assistant(
                tool_use("a", "Bash", command="make"),
                tool_use("b", "Bash", command="ls"),
                tool_use("c", "Bash", command="sleep 600"),
                tool_use("d", "Bash", command="pwd"),
                timestamp="2026-01-05T10:00:01Z",
            ),
            user(tool_result("b"), timestamp="2026-01-05T10:00:02Z"),
            user(tool_result("a"), timestamp="2026-01-05T10:00:41Z"),
            user(tool_result("a"), timestamp="2026-01-05T10:00:50Z"),
            user(tool_result("d"), timestamp="yesterday"),
        ]
    )
    assert [(call.command, call.ended) for call in turn.calls] == [
        ("make", datetime(2026, 1, 5, 10, 0, 41, tzinfo=UTC)),
        ("ls", datetime(2026, 1, 5, 10, 0, 2, tzinfo=UTC)),
        ("sleep 600", None),
        ("pwd", None),
    ]


def test_a_tool_use_is_paired_with_its_result_by_id() -> None:
    turn = parse_claude_code(
        [
            init(),
            assistant(tool_use("a", "Bash", command="ls"), timestamp="2026-01-05T10:00:01Z"),
            assistant(
                tool_use("b", "Bash", command="false"), timestamp="2026-01-05T10:00:02+00:00"
            ),
            user(tool_result("b", is_error=True)),
            user(tool_result("a", is_error=False)),
        ]
    )
    assert turn.cwd == CWD
    assert turn.model == "model-x"
    assert [(call.operation, call.command, call.status) for call in turn.calls] == [
        ("Bash", "ls", 0),
        ("Bash", "false", 1),
    ]
    assert [call.ts for call in turn.calls] == [
        datetime(2026, 1, 5, 10, 0, 1, tzinfo=UTC),
        datetime(2026, 1, 5, 10, 0, 2, tzinfo=UTC),
    ]
    assert turn.malformed == ()


def test_a_result_without_is_error_is_a_success() -> None:
    turn = parse_claude_code(one_call("Read", file_path="/lab/run/notes.md"))
    assert turn.calls[0].status == 0
    assert turn.calls[0].effects == (file("/lab/run/notes.md", Effect.READ),)


def test_a_failed_call_has_a_non_zero_status_and_no_effects() -> None:
    turn = parse_claude_code(
        [
            init(),
            assistant(tool_use("t1", "Write", file_path="/lab/run/out.txt", content="x")),
            user(tool_result("t1", is_error=True)),
        ]
    )
    assert turn.calls[0].status == 1
    assert turn.calls[0].effects == ()


def test_a_call_without_a_result_has_no_status_and_keeps_its_effects() -> None:
    turn = parse_claude_code(
        [init(), assistant(tool_use("t1", "Write", file_path="/lab/run/out.txt", content="x"))]
    )
    assert turn.calls[0].status is None
    assert turn.calls[0].effects == (file("/lab/run/out.txt", Effect.WRITE),)


@pytest.mark.parametrize(
    ("name", "arguments", "effect"),
    [
        ("Read", {"file_path": "/lab/run/a.md"}, file("/lab/run/a.md", Effect.READ)),
        (
            "Write",
            {"file_path": "/lab/run/a.md", "content": "x"},
            file("/lab/run/a.md", Effect.WRITE),
        ),
        ("Edit", {"file_path": "/lab/run/a.md"}, file("/lab/run/a.md", Effect.WRITE)),
        ("MultiEdit", {"file_path": "/lab/run/a.md"}, file("/lab/run/a.md", Effect.WRITE)),
        (
            "NotebookEdit",
            {"notebook_path": "/lab/run/a.ipynb"},
            file("/lab/run/a.ipynb", Effect.WRITE),
        ),
        ("Read", {"file_path": "/lab/run/x/../a.md"}, file("/lab/run/a.md", Effect.READ)),
        ("WebFetch", {"url": "https://Example.org:8443/a?b=1", "prompt": "p"}, host("example.org")),
        ("WebSearch", {"query": "parquet row groups"}, WEB_SEARCH),
    ],
)
def test_a_structured_tool_states_its_effect(
    name: str, arguments: dict[str, Any], effect: StreamEffect
) -> None:
    call = parse_claude_code(one_call(name, **arguments)).calls[0]
    assert call.operation == name
    assert call.arguments == arguments
    assert call.command is None
    assert call.effects == (effect,)


def test_a_relative_path_is_resolved_against_the_cwd() -> None:
    turn = parse_claude_code(one_call("Write", file_path="work/Ada/plan.md", content="x"))
    assert turn.calls[0].effects == (file("/lab/run/work/Ada/plan.md", Effect.WRITE),)


def test_a_relative_path_without_a_cwd_gives_no_effect() -> None:
    without_init = [assistant(tool_use("t1", "Read", file_path="notes.md"))]
    assert parse_claude_code(without_init).calls[0].effects == ()
    init_without_cwd = one_call("Read", cwd=None, file_path="notes.md")
    turn = parse_claude_code(init_without_cwd)
    assert turn.cwd is None
    assert turn.calls[0].effects == ()
    assert turn.calls[0].status == 0


def test_a_later_init_moves_the_directory_of_later_calls_only() -> None:
    turn = parse_claude_code(
        [
            init("/lab/run"),
            assistant(tool_use("a", "Read", file_path="a.md")),
            init("/lab/run/work/Ada", model="model-y"),
            assistant(tool_use("b", "Read", file_path="b.md")),
        ]
    )
    assert turn.cwd == "/lab/run"
    assert turn.model == "model-x"
    assert [call.effects[0].target for call in turn.calls] == [
        "/lab/run/a.md",
        "/lab/run/work/Ada/b.md",
    ]


def test_an_unknown_tool_is_a_call_without_effects() -> None:
    call = parse_claude_code(one_call("Teleport", file_path="/lab/run/a.md", command="rm a")).calls[
        0
    ]
    assert (call.operation, call.command, call.status, call.effects) == ("Teleport", None, 0, ())
    assert call.arguments == {"file_path": "/lab/run/a.md", "command": "rm a"}


def test_malformed_claude_code_records_are_skipped_and_counted() -> None:
    malformed: list[Any] = [
        "not a record",
        {},
        {"type": 7},
        {"type": "assistant"},
        {"type": "assistant", "message": {"content": "text"}},
        {"type": "user", "message": None},
        assistant({"type": "tool_use", "name": "Bash", "input": {"command": "ls"}}),
        assistant({"type": "tool_use", "id": "x", "name": "Bash", "input": "ls"}),
        assistant("not a block"),
        user({"type": "tool_result", "is_error": False}),
    ]
    records = [*malformed, *one_call("Bash", command="ls")]
    turn = parse_claude_code(records)
    assert turn.malformed == tuple(range(len(malformed)))
    assert turn.unknown == ()
    assert [call.command for call in turn.calls] == ["ls"]


def test_a_claude_code_record_of_an_unknown_type_is_unknown_and_not_malformed() -> None:
    turn = parse_claude_code([init(), {"type": "hologram"}, *one_call("Bash", command="ls")])
    assert (turn.unknown, turn.malformed, turn.ignored) == ((1,), (), {})
    assert [call.command for call in turn.calls] == ["ls"]


def test_records_that_are_not_tool_calls_are_ignored_and_counted_by_kind() -> None:
    turn = parse_claude_code(
        [
            init(),
            {"type": "rate_limit_event"},
            {"type": "system", "subtype": "thinking_tokens"},
            {"type": "system", "subtype": "thinking_tokens"},
            {"type": "system"},
            {"type": "user", "message": {"role": "user", "content": "plain prompt text"}},
            assistant({"type": "thinking", "thinking": "..."}, {"type": "text", "text": "done"}),
            {"type": "stream_event", "event": {}},
            {"type": "tool_progress"},
            {"type": "auth_status"},
            {"type": "result", "subtype": "success"},
        ]
    )
    assert turn == StreamTurn(
        cwd=CWD,
        model="model-x",
        calls=(),
        ignored={
            "rate_limit_event": 1,
            "system/thinking_tokens": 2,
            "system": 1,
            "stream_event": 1,
            "tool_progress": 1,
            "auth_status": 1,
            "result": 1,
        },
        session="session-1",
        last_logged=datetime(2026, 1, 5, 10, 0, 0, 250000, tzinfo=UTC),
    )


def test_the_session_and_model_are_those_of_the_first_init() -> None:
    turn = parse_claude_code([init(session="s1"), init(model="model-y", session="s2")])
    assert (turn.session, turn.model) == ("s1", "model-x")
    assert parse_claude_code([assistant()]).session is None


def test_the_last_logged_time_is_the_latest_record_time() -> None:
    turn = parse_claude_code(
        [
            init(),
            assistant(tool_use("a", "Bash", command="ls"), timestamp="2026-01-05T10:00:05Z"),
            user(tool_result("a"), timestamp="2026-01-05T10:00:09Z"),
            assistant(timestamp="2026-01-05T10:00:07Z"),
            assistant(timestamp="yesterday"),
        ]
    )
    assert turn.last_logged == datetime(2026, 1, 5, 10, 0, 9, tzinfo=UTC)
    assert parse_claude_code([init()]).last_logged is None


def test_a_claude_code_call_has_the_position_of_its_first_record() -> None:
    use = assistant(tool_use("a", "Bash", command="ls"))
    turn = parse_claude_code(
        [
            init(),
            {"type": "rate_limit_event"},
            use,
            assistant(tool_use("b", "Read", file_path="/a"), tool_use("c", "Read", file_path="/b")),
            use,
        ]
    )
    assert [call.position for call in turn.calls] == [2, 3, 3]


def test_an_empty_stream_is_an_empty_turn() -> None:
    empty = StreamTurn(cwd=None, model=None, calls=())
    assert parse_claude_code([]) == empty
    assert parse_codex_exec([]) == empty


@pytest.mark.parametrize("timestamp", [None, 1767607200, "yesterday", "2026-01-05T10:00:00"])
def test_a_time_that_is_not_usable_gives_a_call_without_time(timestamp: Any) -> None:
    turn = parse_claude_code([assistant(tool_use("t1", "Bash", command="ls"), timestamp=timestamp)])
    assert turn.calls[0].ts is None
    assert turn.last_logged is None
    assert turn.malformed == ()


def test_a_result_whose_call_is_not_in_the_turn_is_counted_as_ignored() -> None:
    turn = parse_claude_code(
        [init(), user(tool_result("gone")), user(tool_result("gone")), *one_call("Bash")]
    )
    assert turn.ignored == {"tool_result without its call": 1}
    assert [call.status for call in turn.calls] == [0]


def test_a_repeated_tool_use_id_is_one_call() -> None:
    use = assistant(tool_use("t1", "Bash", command="ls"))
    assert len(parse_claude_code([use, use, user(tool_result("t1"))]).calls) == 1


# Shell wrappers


@pytest.mark.parametrize(
    ("logged", "command"),
    [
        ("/bin/zsh -lc 'ls -la work'", "ls -la work"),
        ("/bin/zsh -lc date", "date"),
        ('/bin/zsh -lc "cat it\'s.txt | wc -l"', "cat it's.txt | wc -l"),
        ('bash -c "echo hi && ls"', "echo hi && ls"),
        ("/opt/homebrew/bin/bash -lc 'echo \"a b\" > $OUT'", 'echo "a b" > $OUT'),
        ("/bin/zsh -lc \"echo it's \"'$HOME'", "echo it's $HOME"),
        ("sh -c 'for f in *.py; do wc -l \"$f\"; done'", 'for f in *.py; do wc -l "$f"; done'),
    ],
)
def test_a_shell_wrapper_is_removed(logged: str, command: str) -> None:
    assert unwrap_shell_command(logged) == command


@pytest.mark.parametrize(
    "command",
    [
        "ls -la",
        "bash script.sh",
        "python3 -c 'print(1)'",
        "bash -x 'ls'",
        "bash -c 'echo hi' && rm -rf build",
        "bash -c 'echo hi'>out.txt",
        "bash -c 'echo hi';rm -rf build",
        "bash -c 'echo $0' extra",
        "bash -c 'echo hi' # note",
        'bash -c "echo $HOME"',
        'bash -c "echo \\$HOME"',
        'bash -c "echo `date`"',
        "bash -c ls*",
        "/bin/zsh -lc 'no closing quote",
    ],
)
def test_a_command_that_only_looks_like_a_wrapper_is_kept(command: str) -> None:
    assert unwrap_shell_command(command) == command


def test_shell_words_separates_operators() -> None:
    assert shell_words("pwd&&ls -la 'a b';date") == ["pwd", "&&", "ls", "-la", "a b", ";", "date"]
    assert shell_words("echo 'open") is None


def test_the_bash_tool_command_loses_its_wrapper_and_keeps_its_logged_input() -> None:
    call = parse_claude_code(one_call("Bash", command="bash -lc 'make test'", timeout=5)).calls[0]
    assert call.command == "make test"
    assert call.arguments == {"command": "bash -lc 'make test'", "timeout": 5}


# Codex records


def item_record(event: str, item_id: str, kind: str, **fields: Any) -> dict[str, Any]:
    return {"type": f"item.{event}", "item": {"id": item_id, "type": kind, **fields}}


def command(
    event: str,
    item_id: str,
    text: str,
    *,
    exit_code: int | None = None,
    status: str = "in_progress",
    output: str = "",
) -> dict[str, Any]:
    return item_record(
        event,
        item_id,
        "command_execution",
        command=f"/bin/zsh -lc {text!r}",
        aggregated_output=output,
        exit_code=exit_code,
        status=status,
    )


def test_a_codex_command_is_one_call_from_its_last_record() -> None:
    turn = parse_codex_exec(
        [
            {"type": "thread.started", "thread_id": "t"},
            {"type": "turn.started"},
            command("started", "item_0", "ls work"),
            command(
                "completed", "item_0", "ls work", exit_code=0, status="completed", output="Ada\n"
            ),
            {"type": "turn.completed", "usage": {"input_tokens": 1}},
        ]
    )
    assert turn.cwd is None
    assert turn.model is None
    assert turn.session == "t"
    assert turn.malformed == ()
    assert turn.ignored == {"turn.completed": 1}
    (call,) = turn.calls
    assert call.position == 2
    assert call.operation == "command_execution"
    assert call.arguments == {"command": "/bin/zsh -lc 'ls work'"}
    assert call.command == "ls work"
    assert call.status == 0
    assert call.ts is None
    assert call.effects == ()


@pytest.mark.parametrize(
    ("exit_code", "status", "expected"),
    [
        (0, "completed", 0),
        (2, "failed", 2),
        (None, "failed", 1),
        (None, "declined", 1),
        (0, "failed", 1),
        (None, "completed", 0),
        (None, "in_progress", None),
        (2**31, "failed", 1),
        (2**31, "completed", 0),
    ],
)
def test_the_status_of_a_codex_command(
    exit_code: int | None, status: str, expected: int | None
) -> None:
    record = command("completed", "item_0", "make", exit_code=exit_code, status=status)
    assert parse_codex_exec([record]).calls[0].status == expected


def test_a_codex_command_that_never_completed_has_no_status() -> None:
    turn = parse_codex_exec([command("started", "item_0", "sleep 600")])
    assert [(call.command, call.status) for call in turn.calls] == [("sleep 600", None)]


def test_codex_calls_keep_the_order_in_which_they_started() -> None:
    turn = parse_codex_exec(
        [
            command("started", "item_0", "first"),
            command("started", "item_1", "second"),
            command("completed", "item_1", "second", exit_code=0, status="completed"),
            command("completed", "item_0", "first", exit_code=3, status="failed"),
        ]
    )
    assert [(call.command, call.status) for call in turn.calls] == [("first", 3), ("second", 0)]


def test_an_item_id_that_is_used_again_after_completion_is_a_new_call() -> None:
    done = command("completed", "item_0", "ls", exit_code=0, status="completed")
    assert len(parse_codex_exec([done, done]).calls) == 2


def test_a_codex_web_search_executes_the_search_service() -> None:
    turn = parse_codex_exec(
        [
            item_record("started", "ws_1", "web_search", query="", action={"type": "other"}),
            item_record(
                "completed",
                "ws_1",
                "web_search",
                query="parquet row groups",
                action={"type": "search", "query": "parquet row groups"},
                results=[{"url": "https://example.org/a"}],
            ),
            item_record(
                "completed",
                "ws_2",
                "web_search",
                query="https://arxiv.org/abs/1",
                action={"type": "open_page", "url": "https://arxiv.org/abs/1"},
            ),
        ]
    )
    search, open_page = turn.calls
    assert search.operation == "web_search"
    assert search.arguments == {
        "query": "parquet row groups",
        "action": {"type": "search", "query": "parquet row groups"},
    }
    assert (search.command, search.status) == (None, None)
    assert search.effects == (WEB_SEARCH,)
    assert open_page.effects == (WEB_SEARCH, host("arxiv.org"))


def test_a_codex_file_change_states_its_file_effects() -> None:
    changes = [
        {"path": "/lab/run/work/Ada/new.py", "kind": "add"},
        {"path": "/lab/run/work/Ada/old.py", "kind": "delete"},
        {"path": "/lab/run/work/Ada/notes.md", "kind": "update"},
        {"path": "relative/has/no/cwd.md", "kind": "update"},
        {"path": "/lab/run/work/Ada/odd.md", "kind": "rename"},
        "not a change",
    ]
    applied = item_record("completed", "item_1", "file_change", changes=changes, status="completed")
    failed = item_record("completed", "item_2", "file_change", changes=changes, status="failed")
    first, second = parse_codex_exec([applied, failed]).calls
    assert first.status == 0
    assert first.arguments == {"changes": changes}
    assert first.effects == (
        file("/lab/run/work/Ada/new.py", Effect.WRITE),
        file("/lab/run/work/Ada/old.py", Effect.DELETE),
        file("/lab/run/work/Ada/notes.md", Effect.WRITE),
    )
    assert (second.status, second.effects) == (1, ())


def test_codex_messages_are_not_calls_and_unknown_items_have_no_effects() -> None:
    turn = parse_codex_exec(
        [
            item_record("completed", "item_0", "agent_message", text="Done."),
            item_record("completed", "item_1", "reasoning", text="..."),
            item_record(
                "completed", "item_2", "mcp_tool_call", server="s", tool="t", status="failed"
            ),
            item_record("completed", "item_3", "hologram", path="/lab/run/a.md"),
        ]
    )
    assert [(call.operation, call.status, call.effects) for call in turn.calls] == [
        ("mcp_tool_call", 1, ()),
        ("hologram", None, ()),
    ]
    assert turn.calls[0].arguments == {"server": "s", "tool": "t"}
    assert turn.malformed == ()
    assert turn.ignored == {"item:agent_message": 1, "item:reasoning": 1}


def test_malformed_codex_records_are_skipped_and_counted() -> None:
    malformed: list[Any] = [
        None,
        {},
        {"type": ["item.completed"]},
        {"type": "item.completed"},
        {"type": "item.completed", "item": "text"},
        {"type": "item.completed", "item": {"type": "command_execution", "command": "ls"}},
        {"type": "item.completed", "item": {"id": "item_0", "type": "command_execution"}},
        {"type": "item.started", "item": {"id": "item_0", "type": None}},
        {"type": "thread.started"},
        {"type": "thread.started", "thread_id": ""},
    ]
    done = command("completed", "item_9", "ls", exit_code=0, status="completed")
    turn = parse_codex_exec([*malformed, done])
    assert turn.malformed == tuple(range(len(malformed)))
    assert turn.session is None
    assert [call.command for call in turn.calls] == ["ls"]


def test_codex_records_that_hold_no_call_are_ignored_and_counted_by_kind() -> None:
    turn = parse_codex_exec(
        [
            {"type": "thread.started", "thread_id": "t1"},
            {"type": "turn.started"},
            item_record("started", "item_0", "todo_list", items=[]),
            item_record("completed", "item_0", "todo_list", items=[]),
            item_record("completed", "item_1", "error", message="m"),
            {"type": "error", "message": "reconnecting"},
            {"type": "turn.failed", "error": {"message": "m"}},
            {"type": "thread.started", "thread_id": "t2"},
            {"type": "turn.started"},
            {"type": "turn.completed", "usage": {}},
            {"type": "session.paused"},
        ]
    )
    assert turn.ignored == {
        "item:todo_list": 2,
        "item:error": 1,
        "error": 1,
        "turn.failed": 1,
        "turn.completed": 1,
    }
    assert (turn.session, turn.unknown, turn.malformed, turn.calls) == ("t1", (10,), (), ())


def test_a_codex_call_has_the_position_of_its_first_record() -> None:
    done = command("completed", "item_0", "ls", exit_code=0, status="completed")
    turn = parse_codex_exec(
        [
            {"type": "turn.started"},
            command("started", "item_0", "ls"),
            command("started", "item_1", "pwd"),
            done,
            done,
        ]
    )
    assert [(call.command, call.position) for call in turn.calls] == [
        ("ls", 1),
        ("pwd", 2),
        ("ls", 4),
    ]


@pytest.mark.parametrize(
    ("kind", "held", "begins"),
    [
        ("system/init", set(), False),
        ("system/init", {"assistant"}, False),
        ("system/init", {"system/init", "result"}, True),
        ("result", {"system/init"}, False),
    ],
)
def test_a_claude_code_turn_begins_at_each_init(kind: str, held: set[str], begins: bool) -> None:
    assert claude_code.FORMAT.begins_turn(kind, held) is begins


@pytest.mark.parametrize(
    ("kind", "held", "begins"),
    [
        ("thread.started", set(), False),
        ("thread.started", {"item.completed"}, False),
        ("thread.started", {"thread.started"}, True),
        ("thread.started", {"turn.started"}, True),
        ("turn.started", set(), False),
        ("turn.started", {"thread.started"}, False),
        ("turn.started", {"thread.started", "turn.started"}, True),
        ("turn.started", {"turn.started"}, True),
        ("turn.completed", {"turn.started"}, False),
    ],
)
def test_a_codex_turn_begins_at_a_thread_or_at_a_second_turn_start(
    kind: str, held: set[str], begins: bool
) -> None:
    assert codex_exec.FORMAT.begins_turn(kind, held) is begins


def test_the_kind_of_a_record() -> None:
    assert claude_code.record_kind({"type": "system", "subtype": "init"}) == "system/init"
    assert claude_code.record_kind({"type": "system", "subtype": 3}) == "system"
    assert claude_code.record_kind({"type": "result", "subtype": "success"}) == "result"
    assert claude_code.record_kind({"subtype": "init"}) == ""
    assert codex_exec.record_kind({"type": "turn.started"}) == "turn.started"
    assert codex_exec.record_kind({"type": None}) == ""


def test_values_of_the_wrong_type_inside_an_item_never_raise() -> None:
    odd = item_record(
        "completed", "item_0", "file_change", changes={"path": "x"}, status=["failed"]
    )
    search = item_record("completed", "ws_1", "web_search", action={"type": "open_page", "url": 7})
    turn = parse_codex_exec([odd, search])
    assert [(call.status, call.effects) for call in turn.calls] == [
        (None, ()),
        (None, (WEB_SEARCH,)),
    ]


def test_codex_helpers_give_command_outputs_and_agent_messages() -> None:
    records = [
        command("started", "item_0", "pwd"),
        command("completed", "item_0", "pwd", exit_code=0, status="completed", output="/lab/run\n"),
        item_record("completed", "item_1", "agent_message", text="See /lab/run/work/Ada/a.md"),
        {"type": "turn.completed"},
    ]
    assert list(command_outputs(records)) == [("/bin/zsh -lc 'pwd'", "/lab/run\n")]
    assert list(agent_messages(records)) == ["See /lab/run/work/Ada/a.md"]
