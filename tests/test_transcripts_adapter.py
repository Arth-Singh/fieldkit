import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from fieldkit import adapters
from fieldkit.adapters.transcripts import LABEL_IGNORED, ClaudeCodeAdapter, CodexAdapter
from fieldkit.cli import app
from fieldkit.enrich import OPAQUE_LABEL, infer_shell_footprints
from fieldkit.model import Event, RunBundle
from fieldkit.store import Store

RUN_ID = "plain/demo"
SOURCE = "file:///logs/demo"
CWD = "/lab/run"
T0 = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def stamp(seconds: float) -> str:
    return at(seconds).isoformat().replace("+00:00", "Z")


def write(path: Path, records: list[Any]) -> Path:
    """Write one line per record. A string is written as it is."""
    path.parent.mkdir(parents=True, exist_ok=True)
    text = "".join(f"{r if isinstance(r, str) else json.dumps(r)}\n" for r in records)
    if path.name.endswith(".gz"):
        path.write_bytes(gzip.compress(text.encode()))
    else:
        path.write_text(text)
    return path


def claude(directory: Path) -> RunBundle:
    return ClaudeCodeAdapter().load(directory, run_id=RUN_ID, source_uri=SOURCE)


def codex(directory: Path) -> RunBundle:
    return CodexAdapter().load(directory, run_id=RUN_ID, source_uri=SOURCE)


def calls(bundle: RunBundle) -> list[tuple[str, str | None, int | None]]:
    """The events in `seq` order, as (event id, command or operation, status)."""
    ordered = sorted(bundle.events, key=lambda event: event.seq)
    return [(event.event_id, event.command or event.operation, event.status) for event in ordered]


def event(bundle: RunBundle, event_id: str) -> Event:
    return next(event for event in bundle.events if event.event_id == event_id)


def footprints(bundle: RunBundle) -> list[tuple[str, str, str, str, str, str]]:
    return [
        (row.event_id, row.resource, row.scope, row.effect, row.origin, row.extractor)
        for row in bundle.footprints
    ]


def ignored(bundle: RunBundle) -> dict[str, Any]:
    return {row.subject_id: row.value for row in bundle.annotations if row.label == LABEL_IGNORED}


# Claude Code records


def init(session: str = "s1", cwd: str = CWD, model: str = "model-x") -> dict[str, Any]:
    return {"type": "system", "subtype": "init", "cwd": cwd, "model": model, "session_id": session}


def use(use_id: str, seconds: float | None, name: str, **arguments: Any) -> dict[str, Any]:
    block = {"type": "tool_use", "id": use_id, "name": name, "input": arguments}
    record: dict[str, Any] = {"type": "assistant", "message": {"content": [block]}}
    return record if seconds is None else record | {"timestamp": stamp(seconds)}


def bash(use_id: str, seconds: float | None, command: str) -> dict[str, Any]:
    return use(use_id, seconds, "Bash", command=command)


def result(use_id: str, seconds: float, *, is_error: bool = False) -> dict[str, Any]:
    block = {"type": "tool_result", "tool_use_id": use_id, "is_error": is_error}
    return {"type": "user", "timestamp": stamp(seconds), "message": {"content": [block]}}


RUN_RESULT = {"type": "result", "subtype": "success", "num_turns": 1}


# Codex records


def thread(thread_id: str) -> dict[str, Any]:
    return {"type": "thread.started", "thread_id": thread_id}


TURN_STARTED = {"type": "turn.started"}
TURN_COMPLETED = {"type": "turn.completed", "usage": {"input_tokens": 1}}


def item(event: str, item_id: str, kind: str, **fields: Any) -> dict[str, Any]:
    return {"type": f"item.{event}", "item": {"id": item_id, "type": kind, **fields}}


def command(item_id: str, text: str, output: str = "", exit_code: int = 0) -> dict[str, Any]:
    status = "completed" if exit_code == 0 else "failed"
    return item(
        "completed",
        item_id,
        "command_execution",
        command=f"/bin/zsh -lc {text!r}",
        aggregated_output=output,
        exit_code=exit_code,
        status=status,
    )


# Claude Code


def test_a_claude_code_log_has_one_turn_per_init(tmp_path: Path) -> None:
    write(
        tmp_path / "Ada.jsonl",
        [
            init("s1"),
            bash("a", 1, "ls"),
            result("a", 2),
            RUN_RESULT,
            init("s2"),
            use("b", 10, "Write", file_path="out.txt", content="x"),
            result("b", 12),
            RUN_RESULT,
        ],
    )
    bundle = claude(tmp_path)
    assert calls(bundle) == [("call/Ada/1/0", "ls", 0), ("call/Ada/2/0", "Write", 0)]
    bash_call, write_call = sorted(bundle.events, key=lambda row: row.seq)
    assert (bash_call.ts, bash_call.ts_error_s) == (at(1.5), 0.5)
    assert (write_call.ts, write_call.ts_error_s) == (at(11), 1.0)
    assert [row.source_uri for row in (bash_call, write_call)] == [
        f"{SOURCE}/Ada.jsonl#2",
        f"{SOURCE}/Ada.jsonl#6",
    ]
    assert footprints(bundle) == [
        (
            "call/Ada/2/0",
            "file://shared/lab/run/out.txt",
            "shared",
            "write",
            "observed",
            "claude-code.transcript",
        )
    ]
    (actor,) = bundle.actors
    assert (actor.actor_id, actor.kind, actor.harness, actor.model) == (
        "Ada",
        "agent",
        "claude-code",
        "model-x",
    )
    assert actor.shell_cwd_carries_over
    assert actor.owned_path_prefixes == ()
    assert actor.attributes == {
        "turns": 2,
        "files": ["Ada.jsonl"],
        "models": ["model-x"],
        "sessions": ["s1", "s2"],
    }
    run = bundle.run
    assert (run.adapter, run.shell_cwd, run.shared_path_prefixes, run.started_at) == (
        "claude-code",
        CWD,
        ("/",),
        at(1),
    )
    assert run.attributes == {
        "agents": 1,
        "turns": 2,
        "calls_without_time": 0,
        "cwd_evidence": "claude-code init.cwd",
    }
    assert ignored(bundle) == {"Ada": {"result": 2}}


def test_a_cd_of_claude_code_moves_the_later_calls_of_its_turn_only(tmp_path: Path) -> None:
    write(
        tmp_path / "Ada.jsonl",
        [
            init("s1"),
            bash("a", 1, "cd sub"),
            result("a", 2),
            bash("b", 3, "cat notes.txt"),
            result("b", 4),
            RUN_RESULT,
            init("s2"),
            bash("c", 10, "cat notes.txt"),
            result("c", 11),
            RUN_RESULT,
        ],
    )
    bundle = infer_shell_footprints(claude(tmp_path))
    sessions = {row.event_id: row.shell_session for row in bundle.events}
    assert sessions == {"call/Ada/1/0": "Ada/1", "call/Ada/1/1": "Ada/1", "call/Ada/2/0": "Ada/2"}
    opaque = {row.subject_id: row.value for row in bundle.annotations if row.label == OPAQUE_LABEL}
    assert list(opaque) == ["call/Ada/1/1"]
    assert any(reason.startswith("cwd-may-have-changed") for reason in opaque["call/Ada/1/1"])
    reads = [
        row.resource
        for row in bundle.footprints
        if row.event_id == "call/Ada/2/0" and row.effect == "read"
    ]
    assert len(reads) == 1
    assert reads[0].endswith(f"{CWD}/notes.txt")


def test_a_call_without_a_result_can_have_run_to_the_last_time_of_its_turn(
    tmp_path: Path,
) -> None:
    write(
        tmp_path / "Ada.jsonl",
        [
            init(),
            use("a", 1, "Write", file_path="/lab/run/half.txt", content="x"),
            bash("b", 3, "ls"),
            result("b", 9),
            init("s2"),
            bash("c", 20, "sleep 600"),
        ],
    )
    bundle = claude(tmp_path)
    assert calls(bundle) == [
        ("call/Ada/1/0", "Write", None),
        ("call/Ada/1/1", "ls", 0),
        ("call/Ada/2/0", "sleep 600", None),
    ]
    assert (event(bundle, "call/Ada/1/0").ts, event(bundle, "call/Ada/1/0").ts_error_s) == (
        at(5),
        4.0,
    )
    assert (event(bundle, "call/Ada/2/0").ts, event(bundle, "call/Ada/2/0").ts_error_s) == (
        at(20),
        0.0,
    )
    assert [row[1] for row in footprints(bundle)] == ["file://shared/lab/run/half.txt"]


def test_a_result_in_a_later_turn_than_its_call_is_counted(tmp_path: Path) -> None:
    write(tmp_path / "Ada.jsonl", [init(), bash("a", 1, "ls"), init("s2"), result("a", 2)])
    bundle = claude(tmp_path)
    assert calls(bundle) == [("call/Ada/1/0", "ls", None)]
    assert ignored(bundle) == {"Ada": {"tool_result without its call": 1}}


def test_a_failed_call_has_no_footprint(tmp_path: Path) -> None:
    write(
        tmp_path / "Ada.jsonl",
        [init(), use("a", 1, "Read", file_path="/lab/run/x"), result("a", 2, is_error=True)],
    )
    bundle = claude(tmp_path)
    assert calls(bundle) == [("call/Ada/1/0", "Read", 1)]
    assert bundle.footprints == ()


def test_records_before_the_first_init_belong_to_the_first_turn(tmp_path: Path) -> None:
    write(
        tmp_path / "Ada.jsonl",
        [
            {"type": "system", "subtype": "task_notification", "status": "completed"},
            bash("a", 1, "ls"),
            init(),
            bash("b", 2, "pwd"),
        ],
    )
    bundle = claude(tmp_path)
    assert calls(bundle) == [("call/Ada/1/0", "ls", None), ("call/Ada/1/1", "pwd", None)]
    assert bundle.actors[0].attributes["turns"] == 1
    assert ignored(bundle) == {"Ada": {"system/task_notification": 1}}


def test_a_gzip_log_gives_the_records_of_the_plain_log(tmp_path: Path) -> None:
    records = [init(), bash("a", 1, "cat notes.md"), result("a", 2), RUN_RESULT]
    plain = claude(write(tmp_path / "plain" / "Ada.jsonl", records).parent)
    packed = claude(write(tmp_path / "packed" / "Ada.jsonl.gz", records).parent)
    assert calls(packed) == calls(plain) == [("call/Ada/1/0", "cat notes.md", 0)]
    assert packed.events[0].source_uri == f"{SOURCE}/Ada.jsonl.gz#2"
    assert packed.events[0].model_dump(exclude={"source_uri"}) == plain.events[0].model_dump(
        exclude={"source_uri"}
    )
    assert packed.actors[0].attributes["files"] == ["Ada.jsonl.gz"]
    assert ignored(packed) == ignored(plain) == {"Ada": {"result": 1}}


def test_a_folder_per_agent_is_read_in_natural_order_and_each_file_begins_a_turn(
    tmp_path: Path,
) -> None:
    write(tmp_path / "Ada" / "10.jsonl", [bash("c", 30, "ten")])
    write(tmp_path / "Ada" / "2.jsonl.gz", [bash("b", 20, "two")])
    write(tmp_path / "Ada" / "1.jsonl", [init(), bash("a", 10, "one")])
    write(tmp_path / "Ada" / ".partial.jsonl", ["not json"])
    bundle = claude(tmp_path)
    assert calls(bundle) == [
        ("call/Ada/1/0", "one", None),
        ("call/Ada/2/0", "two", None),
        ("call/Ada/3/0", "ten", None),
    ]
    assert [row.source_uri.removeprefix(f"{SOURCE}/") for row in bundle.events] == [
        "Ada/1.jsonl#2",
        "Ada/2.jsonl.gz#1",
        "Ada/10.jsonl#1",
    ]
    assert bundle.actors[0].attributes["files"] == ["Ada/1.jsonl", "Ada/2.jsonl.gz", "Ada/10.jsonl"]


def test_blank_lines_are_not_records_and_lines_keep_their_numbers(tmp_path: Path) -> None:
    write(tmp_path / "Ada.jsonl", [init(), "", "   ", bash("a", 1, "ls")])
    assert claude(tmp_path).events[0].source_uri == f"{SOURCE}/Ada.jsonl#4"


def test_the_calls_of_several_agents_are_ordered_by_time(tmp_path: Path) -> None:
    write(tmp_path / "Ada.jsonl", [init(), bash("a", 1, "a1"), bash("b", 5, "a2")])
    write(tmp_path / "Bob.jsonl", [init(), bash("a", 3, "b1"), bash("b", 7, "b2")])
    bundle = claude(tmp_path)
    assert [command for _, command, _ in calls(bundle)] == ["a1", "b1", "a2", "b2"]
    assert [actor.actor_id for actor in bundle.actors] == ["Ada", "Bob"]
    assert bundle.run.started_at == at(1)
    assert set(ignored(bundle)) == {"Ada", "Bob"}
    assert ignored(bundle)["Bob"] == {}


def test_the_calls_of_one_agent_keep_the_order_of_the_log(tmp_path: Path) -> None:
    write(
        tmp_path / "Ada.jsonl",
        [init(), bash("a", 5, "first"), bash("b", None, "second"), bash("c", 1, "third")],
    )
    bundle = claude(tmp_path)
    assert [command for _, command, _ in calls(bundle)] == ["first", "second", "third"]
    assert bundle.run.attributes["calls_without_time"] == 1
    assert bundle.run.started_at == at(1)


def test_a_claude_code_run_of_several_agents_with_an_untimed_call_fails(tmp_path: Path) -> None:
    write(tmp_path / "Ada.jsonl", [init(), bash("a", 1, "ls")])
    write(tmp_path / "Bob.jsonl", [init(), bash("a", None, "ls")])
    with pytest.raises(ValueError) as failure:
        claude(tmp_path)
    assert str(failure.value) == (
        f"{tmp_path}: Claude Code records without a timestamp give calls without a time, so "
        "the order between agents is unknown: 1 of 2 calls of this run of 2 agents have no "
        "time, the first at Bob.jsonl#2. Ingest each agent as a run of its own."
    )


def test_an_agent_whose_turns_name_two_models_has_no_model(tmp_path: Path) -> None:
    write(tmp_path / "Ada.jsonl", [init(model="model-x"), init(model="model-y"), init()])
    (actor,) = claude(tmp_path).actors
    assert (actor.model, actor.attributes["models"]) == (None, ["model-x", "model-y"])


def test_directories_that_disagree_give_no_shell_cwd(tmp_path: Path) -> None:
    write(tmp_path / "Ada.jsonl", [init(cwd="/lab/a"), init(cwd="/lab/b")])
    bundle = claude(tmp_path)
    assert (bundle.run.shell_cwd, bundle.run.attributes["cwd_evidence"]) == (None, None)


def test_a_log_without_tool_calls_gives_an_actor_without_events(tmp_path: Path) -> None:
    write(tmp_path / "Ada.jsonl", [init(), RUN_RESULT])
    bundle = claude(tmp_path)
    assert (len(bundle.actors), bundle.events, bundle.run.started_at) == (1, (), None)


# Codex


def test_a_codex_log_has_one_turn_per_thread_or_turn_start(tmp_path: Path) -> None:
    write(
        tmp_path / "Kim.jsonl",
        [
            thread("t1"),
            TURN_STARTED,
            command("item_0", "pwd", output="/lab/run\n"),
            item("completed", "item_1", "agent_message", text="done"),
            item(
                "completed",
                "item_2",
                "file_change",
                changes=[{"path": "/lab/run/a.py", "kind": "add"}],
                status="completed",
            ),
            TURN_COMPLETED,
            TURN_STARTED,
            item(
                "completed",
                "ws_1",
                "web_search",
                query="q",
                action={"type": "open_page", "url": "https://example.org/a"},
            ),
            item("started", "item_3", "command_execution", command="sleep 600", status="x"),
            TURN_COMPLETED,
            thread("t2"),
            TURN_STARTED,
            command("item_0", "false", exit_code=1),
        ],
    )
    bundle = codex(tmp_path)
    assert calls(bundle) == [
        ("call/Kim/1/0", "pwd", 0),
        ("call/Kim/1/1", "file_change", 0),
        ("call/Kim/2/0", "web_search", None),
        ("call/Kim/2/1", "sleep 600", None),
        ("call/Kim/3/0", "false", 1),
    ]
    assert all(row.ts is None and row.ts_error_s == 0 for row in bundle.events)
    assert [row.source_uri.removeprefix(f"{SOURCE}/") for row in bundle.events] == [
        "Kim.jsonl#3",
        "Kim.jsonl#5",
        "Kim.jsonl#8",
        "Kim.jsonl#9",
        "Kim.jsonl#13",
    ]
    assert footprints(bundle) == [
        (
            "call/Kim/1/1",
            "file://shared/lab/run/a.py",
            "shared",
            "write",
            "observed",
            "codex.transcript",
        ),
        (
            "call/Kim/2/0",
            "svc://codex/web_search",
            "external",
            "execute",
            "observed",
            "codex.transcript",
        ),
        ("call/Kim/2/0", "net://example.org", "external", "send", "observed", "codex.transcript"),
    ]
    (actor,) = bundle.actors
    assert (actor.harness, actor.model) == ("codex", None)
    assert not actor.shell_cwd_carries_over
    assert actor.attributes == {
        "turns": 3,
        "files": ["Kim.jsonl"],
        "models": [],
        "sessions": ["t1", "t2"],
    }
    assert (bundle.run.shell_cwd, bundle.run.started_at) == (CWD, None)
    assert bundle.run.attributes == {
        "agents": 1,
        "turns": 3,
        "calls_without_time": 5,
        "cwd_evidence": "codex pwd output",
    }
    assert ignored(bundle) == {"Kim": {"item:agent_message": 1, "turn.completed": 2}}


def test_a_codex_run_of_two_agents_fails(tmp_path: Path) -> None:
    write(tmp_path / "Kim.jsonl", [thread("t1"), TURN_STARTED, command("item_0", "ls")])
    write(tmp_path / "Lee.jsonl", [thread("t2"), TURN_STARTED, command("item_0", "ls")])
    write(tmp_path / "Max.jsonl", [thread("t3"), TURN_STARTED, TURN_COMPLETED])
    with pytest.raises(ValueError) as failure:
        codex(tmp_path)
    assert str(failure.value) == (
        f"{tmp_path}: Codex exec --json records carry no time, so the order between agents is "
        "unknown: 2 of 2 calls of this run of 3 agents have no time, the first at "
        "Kim.jsonl#3. Ingest each agent as a run of its own."
    )


def test_a_codex_run_fails_when_only_one_of_its_agents_has_calls(tmp_path: Path) -> None:
    write(tmp_path / "Kim.jsonl", [thread("t1"), TURN_STARTED, command("item_0", "ls")])
    write(tmp_path / "Lee.jsonl", [thread("t2"), TURN_STARTED, TURN_COMPLETED])
    with pytest.raises(ValueError, match="1 of 1 calls of this run of 2 agents have no time"):
        codex(tmp_path)


def test_each_agent_of_a_codex_run_can_be_its_own_run(tmp_path: Path) -> None:
    for agent in ("Kim", "Lee"):
        write(
            tmp_path / agent / f"{agent}.jsonl",
            [thread("t"), command("item_0", "ls"), command("item_1", "pwd")],
        )
        bundle = codex(tmp_path / agent)
        assert calls(bundle) == [(f"call/{agent}/1/0", "ls", 0), (f"call/{agent}/1/1", "pwd", 0)]
        assert [event.seq for event in bundle.events] == [0, 1]


def test_a_codex_run_of_two_agents_without_calls_is_accepted(tmp_path: Path) -> None:
    write(tmp_path / "Kim.jsonl", [thread("t1"), TURN_STARTED, TURN_COMPLETED])
    write(tmp_path / "Lee.jsonl", [thread("t2"), TURN_STARTED, TURN_COMPLETED])
    assert [actor.actor_id for actor in codex(tmp_path).actors] == ["Kim", "Lee"]


# Errors


@pytest.mark.parametrize(
    ("files", "message"),
    [
        ({}, "holds no agent logs"),
        ({".DS_Store": "x"}, "holds no agent logs"),
        ({"README.md": "x"}, "README.md is not a log file"),
        ({"Ada.json": "{}"}, "Ada.json is not a log file"),
        ({"Ada.jsonl": "", "Ada.jsonl.gz": ""}, "more than one log of agent 'Ada'"),
        ({"Ada.jsonl": "", "Ada/1.jsonl": ""}, "more than one log of agent 'Ada'"),
        ({"Ada/.keep": ""}, "Ada holds no log files"),
        ({"Ada/notes.txt": ""}, "notes.txt is not a log file"),
        ({"Ada/sub/1.jsonl": ""}, "sub is not a log file"),
        ({"Ada/2.jsonl/1.jsonl": ""}, "2.jsonl is not a log file"),
    ],
)
def test_a_run_directory_that_does_not_follow_the_layout_is_refused(
    tmp_path: Path, files: dict[str, str], message: str
) -> None:
    for name, text in files.items():
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).write_text(text)
    with pytest.raises(ValueError, match=message):
        claude(tmp_path)


def test_a_run_directory_that_does_not_exist_is_refused(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match="is not a directory"):
        claude(tmp_path / "missing")


@pytest.mark.parametrize(
    ("lines", "message"),
    [
        ([], r"Ada.jsonl holds no records"),
        (["", "  "], r"Ada.jsonl holds no records"),
        (['{"type": "system", "subtype": "init"}', "{oops"], r"Ada.jsonl:2: not a JSON record"),
        (["[1, 2]"], r"Ada.jsonl:1: a record must be a JSON object, not list"),
        (['"text"'], r"Ada.jsonl:1: a record must be a JSON object, not str"),
        (
            ['{"type": "system", "subtype": "init"}', "", '{"type": "hologram"}'],
            r"Ada.jsonl:3: a claude-code record of a kind that the parser does not know "
            r"\(kind 'hologram'\)",
        ),
        (
            ['{"type": "assistant"}'],
            r"Ada.jsonl:1: a claude-code record that lacks a key or has a value of the wrong "
            r"type \(kind 'assistant'\)",
        ),
        (['{"subtype": "init"}'], r"Ada.jsonl:1: .* lacks a key .*\(kind ''\)"),
    ],
)
def test_a_broken_claude_code_log_is_refused_at_its_line(
    tmp_path: Path, lines: list[str], message: str
) -> None:
    write(tmp_path / "Ada.jsonl", lines)
    with pytest.raises(ValueError, match=message):
        claude(tmp_path)


def test_the_first_problem_of_a_turn_is_reported(tmp_path: Path) -> None:
    write(tmp_path / "Ada.jsonl", [init(), {"type": "user"}, {"type": "hologram"}])
    with pytest.raises(ValueError, match=r"Ada.jsonl:2: .* lacks a key"):
        claude(tmp_path)


@pytest.mark.parametrize(
    ("records", "message"),
    [
        ([{"type": "thread.started"}], r"Kim.jsonl:1: a codex record that lacks a key"),
        (
            [thread("t1"), {"type": "item.completed", "item": "text"}],
            r"Kim.jsonl:2: a codex record that lacks a key .*\(kind 'item.completed'\)",
        ),
        (
            [thread("t1"), {"type": "session.paused"}],
            r"Kim.jsonl:2: a codex record of a kind that the parser does not know",
        ),
    ],
)
def test_a_broken_codex_log_is_refused_at_its_line(
    tmp_path: Path, records: list[Any], message: str
) -> None:
    write(tmp_path / "Kim.jsonl", records)
    with pytest.raises(ValueError, match=message):
        codex(tmp_path)


@pytest.mark.parametrize(
    "content",
    [
        b"not gzip at all",
        gzip.compress(b'{"type": "system", "subtype": "init"}\n' * 50)[:-12],
        gzip.compress(b'{"type": "system", "subtype": "init", "cwd": "\xff"}\n'),
    ],
)
def test_a_file_that_cannot_be_read_is_refused(tmp_path: Path, content: bytes) -> None:
    (tmp_path / "Ada.jsonl.gz").write_bytes(content)
    with pytest.raises(ValueError, match=r"Ada.jsonl.gz: the file cannot be read"):
        claude(tmp_path)


def test_a_plain_file_that_is_not_utf8_is_refused(tmp_path: Path) -> None:
    (tmp_path / "Ada.jsonl").write_bytes(b'{"type": "system", "cwd": "\xff"}\n')
    with pytest.raises(ValueError, match=r"Ada.jsonl: the file cannot be read"):
        claude(tmp_path)


# Registration and the command line


def test_the_adapters_are_registered() -> None:
    assert {"claude-code", "codex"} <= set(adapters.available())
    assert isinstance(adapters.get("claude-code"), ClaudeCodeAdapter)
    assert isinstance(adapters.get("codex"), CodexAdapter)


def test_ingest_writes_a_store_with_the_footprints_of_shell_commands(tmp_path: Path) -> None:
    run = tmp_path / "run"
    write(
        run / "Ada.jsonl",
        [init(), bash("a", 1, "cat notes.md > copy.md"), result("a", 2), RUN_RESULT],
    )
    store = tmp_path / "store"
    result_ = CliRunner().invoke(
        app, ["ingest", "claude-code", str(run), "--run-id", "r1", "--store", str(store)]
    )
    assert result_.exit_code == 0, result_.output
    assert result_.output == "r1: 1 events, 2 footprints\n"
    with Store(store).connect() as connection:
        rows = connection.execute(
            "SELECT resource, effect, origin FROM footprints ORDER BY resource"
        ).fetchall()
        (source,) = connection.execute("SELECT source_uri FROM events").fetchone() or ()
    assert rows == [
        ("file://shared/lab/run/copy.md", "write", "inferred"),
        ("file://shared/lab/run/notes.md", "read", "inferred"),
    ]
    assert source == f"{run.resolve().as_uri()}/Ada.jsonl#2"
