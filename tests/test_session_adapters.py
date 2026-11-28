import gzip
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

from fieldkit import adapters
from fieldkit.adapters.sessions import (
    COPIED_CALL,
    CWD_FROM_SESSION_LOGS,
    ClaudeCodeSessionAdapter,
)
from fieldkit.adapters.transcripts import LABEL_IGNORED
from fieldkit.cli import app
from fieldkit.enrich import CWD_MAY_HAVE_CHANGED, OPAQUE_LABEL, infer_shell_footprints
from fieldkit.model import TABLES, Event, RunBundle
from fieldkit.store import Store
from fieldkit.streams.claude_code import parse_claude_code

RUN_ID = "sessions/demo"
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
    return ClaudeCodeSessionAdapter().load(directory, run_id=RUN_ID, source_uri=SOURCE)


def calls(bundle: RunBundle) -> list[tuple[str, str | None, int | None]]:
    """The events in `seq` order, as (event id, command or operation, status)."""
    ordered = sorted(bundle.events, key=lambda event: event.seq)
    return [(event.event_id, event.command or event.operation, event.status) for event in ordered]


def event(bundle: RunBundle, event_id: str) -> Event:
    return next(event for event in bundle.events if event.event_id == event_id)


def footprints(bundle: RunBundle) -> set[tuple[str, str, str]]:
    return {(row.event_id, row.resource, row.effect) for row in bundle.footprints}


def ignored(bundle: RunBundle) -> dict[str, Any]:
    return {row.subject_id: row.value for row in bundle.annotations if row.label == LABEL_IGNORED}


def store_text(tmp_path: Path, bundle: RunBundle) -> str:
    """Every value of every table of a store that holds the enriched bundle, as one text."""
    store = Store(tmp_path / "store")
    store.write_run(infer_shell_footprints(bundle))
    with store.connect() as connection:
        rows = [
            str(row)
            for spec in TABLES
            for row in connection.execute(f"SELECT * FROM {spec.name}").fetchall()
        ]
    return "\n".join(rows)


# Claude Code session records


def message(
    kind: str, seconds: float, content: Any, *, cwd: str = CWD, session: str = "s1"
) -> dict[str, Any]:
    return {
        "type": kind,
        "timestamp": stamp(seconds),
        "cwd": cwd,
        "sessionId": session,
        "uuid": f"{kind}-{seconds}",
        "isSidechain": False,
        "message": {"role": kind, "content": content},
    }


def use(
    use_id: str,
    seconds: float,
    name: str,
    *,
    cwd: str = CWD,
    model: str = "model-x",
    **arguments: Any,
) -> dict[str, Any]:
    record = message(
        "assistant",
        seconds,
        [{"type": "tool_use", "id": use_id, "name": name, "input": arguments}],
        cwd=cwd,
    )
    record["message"]["model"] = model
    return record


def bash(use_id: str, seconds: float, command: str, *, cwd: str = CWD) -> dict[str, Any]:
    return use(use_id, seconds, "Bash", cwd=cwd, command=command)


def result(
    use_id: str,
    seconds: float,
    *,
    cwd: str = CWD,
    is_error: bool = False,
    agent: str | None = None,
) -> dict[str, Any]:
    block = {"type": "tool_result", "tool_use_id": use_id, "is_error": is_error, "content": "x"}
    record = message("user", seconds, [block], cwd=cwd)
    record["toolUseResult"] = (
        {"stdout": "x"} if agent is None else {"agentId": agent, "status": "completed"}
    )
    return record


OTHER_KINDS: list[dict[str, Any]] = [
    {"type": "system", "subtype": "init", "cwd": "/elsewhere", "session_id": "s9", "model": "m"},
    {"type": "summary", "summary": "s", "leafUuid": "u"},
    {"type": "file-history-snapshot", "messageId": "m", "snapshot": {}},
    {"type": "attachment", "timestamp": stamp(0), "cwd": CWD, "attachment": {}},
    {"type": "system", "subtype": "turn_duration", "timestamp": stamp(0), "durationMs": 5},
    {"type": "a-kind-that-is-new", "anything": 1},
]


def claude_session(directory: Path) -> Path:
    """A session that reads a relative path, runs two commands and writes a file."""
    return write(
        directory / "s1.jsonl",
        [
            *OTHER_KINDS,
            message("user", 0, "start the work"),
            use("r1", 1, "Read", file_path="notes/plan.md"),
            result("r1", 2),
            bash("b1", 3, "cd sub && make"),
            result("b1", 9, cwd=f"{CWD}/sub"),
            bash("b2", 10, "cat out.txt", cwd=f"{CWD}/sub"),
            result("b2", 11, cwd=f"{CWD}/sub", is_error=True),
            use("w1", 12, "Write", cwd=f"{CWD}/sub", file_path="/lab/run/report.md", content="r"),
            result("w1", 13, cwd=f"{CWD}/sub"),
        ],
    )


def test_a_claude_code_session_is_one_actor_with_timed_calls(tmp_path: Path) -> None:
    claude_session(tmp_path)
    bundle = claude(tmp_path)

    assert calls(bundle) == [
        ("call/s1/1/0", "Read", 0),
        ("call/s1/1/1", "cd sub && make", 0),
        ("call/s1/1/2", "cat out.txt", 1),
        ("call/s1/1/3", "Write", 0),
    ]
    first = event(bundle, "call/s1/1/1")
    assert (first.ts, first.ts_error_s) == (at(6), 3.0)
    assert first.source_uri == f"{SOURCE}/s1.jsonl#10"
    assert first.shell_session == "s1/1"
    assert footprints(bundle) == {
        ("call/s1/1/0", "file://shared/lab/run/notes/plan.md", "read"),
        ("call/s1/1/3", "file://shared/lab/run/report.md", "write"),
    }
    (actor,) = bundle.actors
    assert (actor.actor_id, actor.model, actor.harness, actor.parent_actor_id) == (
        "s1",
        "model-x",
        "claude-code",
        None,
    )
    assert actor.shell_cwd_carries_over
    assert actor.attributes == {"file": "s1.jsonl", "session": "s1"}
    assert bundle.run.adapter == "claude-code-session"
    assert bundle.run.shell_cwd == CWD
    assert bundle.run.started_at == at(1)
    assert bundle.run.attributes == {
        "sessions": 1,
        "subagents": 0,
        "copied_calls": 0,
        "unread_files": 0,
        "agents": 1,
        "cwd_evidence": CWD_FROM_SESSION_LOGS,
    }
    assert ignored(bundle) == {
        "s1": {
            "system/init": 1,
            "summary": 1,
            "file-history-snapshot": 1,
            "attachment": 1,
            "system/turn_duration": 1,
            "a-kind-that-is-new": 1,
        }
    }


def test_the_record_directory_of_a_bash_call_is_its_start_directory(tmp_path: Path) -> None:
    claude_session(tmp_path)
    bundle = claude(tmp_path)

    assert [(e.event_id, e.shell_cwd) for e in sorted(bundle.events, key=lambda e: e.seq)] == [
        ("call/s1/1/0", None),
        ("call/s1/1/1", CWD),
        ("call/s1/1/2", f"{CWD}/sub"),
        ("call/s1/1/3", None),
    ]
    enriched = infer_shell_footprints(bundle)
    assert ("call/s1/1/2", "file://shared/lab/run/sub/out.txt", "read") in footprints(enriched)
    assert not [a for a in enriched.annotations if CWD_MAY_HAVE_CHANGED in a.value]


def test_a_record_written_while_an_earlier_call_ran_gives_no_directory(tmp_path: Path) -> None:
    write(
        tmp_path / "s1.jsonl",
        [
            bash("b1", 1, "cd sub"),
            bash("b2", 2, "cat a"),
            result("b1", 3, cwd=f"{CWD}/sub"),
            result("b2", 4, cwd=f"{CWD}/sub"),
            use("x1", 5, "Read", cwd=f"{CWD}/sub", file_path="/etc/hosts"),
            bash("b3", 6, "cat b", cwd=f"{CWD}/sub"),
            result("b3", 7, cwd=f"{CWD}/sub"),
            bash("b4", 8, "cat c", cwd=f"{CWD}/sub"),
            result("b4", 8, cwd=f"{CWD}/sub"),
        ],
    )
    bundle = claude(tmp_path)

    assert {e.command: e.shell_cwd for e in bundle.events if e.command} == {
        "cd sub": CWD,
        "cat a": None,
        "cat b": None,
        "cat c": None,
    }
    reasons = {
        a.subject_id: a.value
        for a in infer_shell_footprints(bundle).annotations
        if a.label == OPAQUE_LABEL
    }
    assert reasons == {
        "call/s1/1/1": [CWD_MAY_HAVE_CHANGED],
        "call/s1/1/3": [CWD_MAY_HAVE_CHANGED],
        "call/s1/1/4": [CWD_MAY_HAVE_CHANGED],
    }


def test_a_record_written_at_the_end_of_the_earlier_call_gives_its_directory(
    tmp_path: Path,
) -> None:
    write(
        tmp_path / "s1.jsonl",
        [
            bash("b1", 1, "cd sub"),
            result("b1", 2, cwd=f"{CWD}/sub"),
            bash("b2", 2, "cat a", cwd=f"{CWD}/sub"),
        ],
    )
    assert {e.command: e.shell_cwd for e in claude(tmp_path).events} == {
        "cd sub": CWD,
        "cat a": f"{CWD}/sub",
    }


def subagent_session(directory: Path) -> None:
    """A session that starts subagent a1, which starts a2; a3 is not linked to any call."""
    write(
        directory / "s1.jsonl",
        [
            use("t1", 1, "Agent", prompt="p", subagent_type="general-purpose"),
            result("t1", 2, agent="a1"),
            bash("b1", 3, "ls"),
            result("b1", 9),
        ],
    )
    write(
        directory / "s1" / "subagents" / "agent-a1.jsonl",
        [
            bash("c1", 2.5, "make", cwd="/lab/other"),
            result("c1", 4, cwd="/lab/other"),
            use("t2", 5, "Agent", cwd="/lab/other", model="model-y", prompt="q"),
            result("t2", 6, cwd="/lab/other", agent="a2"),
        ],
    )
    write(directory / "s1" / "subagents" / "agent-a2.jsonl", [bash("d1", 7, "pwd")])
    write(directory / "s1" / "subagents" / "agent-a3.jsonl", [bash("e1", 8, "pwd")])


def test_each_subagent_is_an_actor_whose_parent_started_it(tmp_path: Path) -> None:
    subagent_session(tmp_path)
    bundle = claude(tmp_path)

    actors = {actor.actor_id: actor for actor in bundle.actors}
    assert list(actors) == ["s1", "s1/a1", "s1/a2", "s1/a3"]
    assert {key: actor.parent_actor_id for key, actor in actors.items()} == {
        "s1": None,
        "s1/a1": "s1",
        "s1/a2": "s1/a1",
        "s1/a3": "s1",
    }
    assert actors["s1/a1"].attributes == {
        "file": "s1/subagents/agent-a1.jsonl",
        "session": "s1",
        "started_by": "call/s1/1/0",
    }
    assert actors["s1/a2"].attributes["started_by"] == "call/s1/a1/1/1"
    assert actors["s1/a3"].attributes["started_by"] is None
    assert actors["s1/a1"].model is None
    assert all(actor.shell_cwd_carries_over for actor in actors.values())
    assert [e.event_id for e in sorted(bundle.events, key=lambda e: e.seq)] == [
        "call/s1/1/0",
        "call/s1/a1/1/0",
        "call/s1/1/1",
        "call/s1/a1/1/1",
        "call/s1/a2/1/0",
        "call/s1/a3/1/0",
    ]
    assert event(bundle, "call/s1/a1/1/0").shell_cwd == "/lab/other"
    assert bundle.run.shell_cwd == CWD
    assert bundle.run.attributes["sessions"] == 1
    assert bundle.run.attributes["subagents"] == 3


def test_a_call_copied_into_other_logs_is_one_event_of_its_first_log(tmp_path: Path) -> None:
    write(
        tmp_path / "s1.jsonl",
        [message("user", 0, "go"), bash("b1", 1, "make"), result("b1", 2)],
    )
    write(
        tmp_path / "s0.jsonl",
        [bash("b1", 1, "make"), result("b1", 2), bash("b2", 5, "make test"), result("b2", 6)],
    )
    write(
        tmp_path / "s1" / "subagents" / "agent-f1.jsonl",
        [message("user", -5, "fork"), bash("b1", 1, "make"), result("b1", 2)],
    )
    bundle = claude(tmp_path)

    assert calls(bundle) == [("call/s1/1/0", "make", 0), ("call/s0/1/1", "make test", 0)]
    copies = ignored(bundle)
    assert copies["s0"] == {COPIED_CALL: 1}
    assert copies["s1/f1"] == {COPIED_CALL: 1}
    assert COPIED_CALL not in copies["s1"]
    assert bundle.run.attributes["copied_calls"] == 2


def test_an_empty_session_log_is_an_actor_without_events(tmp_path: Path) -> None:
    write(tmp_path / "a.jsonl", [])
    write(tmp_path / "b.jsonl", [bash("b1", 1, "make"), result("b1", 2)])
    bundle = claude(tmp_path)
    assert calls(bundle) == [("call/b/1/0", "make", 0)]
    assert [actor.actor_id for actor in bundle.actors] == ["a", "b"]
    assert ignored(bundle)["a"] == {}
    assert bundle.run.shell_cwd == CWD


def test_a_session_keeps_its_first_session_id_and_normalised_directories(tmp_path: Path) -> None:
    later = bash("b2", 3, "cat x", cwd="/lab//run/./sub/")
    later["sessionId"] = "s-other"
    write(tmp_path / "s1.jsonl", [bash("b1", 1, "ls"), result("b1", 2), later])
    bundle = claude(tmp_path)
    assert bundle.actors[0].attributes["session"] == "s1"
    assert event(bundle, "call/s1/1/1").shell_cwd == "/lab/run/sub"


def test_a_long_call_keeps_later_records_from_naming_the_directory(tmp_path: Path) -> None:
    write(
        tmp_path / "s1.jsonl",
        [
            bash("b1", 1, "sleep 9"),
            use("r1", 2, "Read", file_path="/etc/hosts"),
            result("r1", 3),
            bash("b2", 5, "cat a"),
            result("b1", 10),
            result("b2", 11),
        ],
    )
    assert {e.command: e.shell_cwd for e in claude(tmp_path).events if e.command} == {
        "sleep 9": CWD,
        "cat a": None,
    }


def test_stream_json_calls_have_no_recorded_directory() -> None:
    stream = parse_claude_code(
        [
            {"type": "system", "subtype": "init", "cwd": CWD, "model": "m", "session_id": "s"},
            bash("b1", 1, "ls"),
            result("b1", 2),
            bash("b2", 3, "ls"),
        ]
    )
    assert [call.shell_cwd for call in stream.calls] == [None, None]
    assert [call.call_id for call in stream.calls] == ["b1", "b2"]


def test_the_files_of_the_directory_that_are_no_logs_are_counted(tmp_path: Path) -> None:
    claude_session(tmp_path)
    write(tmp_path / "s1" / "subagents" / "agent-a1.jsonl", [bash("c1", 20, "ls")])
    (tmp_path / "s1" / "subagents" / "agent-a1.meta.json").write_text("{}")
    (tmp_path / "s1" / "subagents" / "journal.jsonl").write_text("{}\n")
    (tmp_path / "s1" / "tool-results").mkdir()
    (tmp_path / "s1" / "tool-results" / "r.txt").write_text("output")
    (tmp_path / "memory").mkdir()
    (tmp_path / "memory" / "MEMORY.md").write_text("notes")
    (tmp_path / "notes.md").write_text("notes")
    (tmp_path / ".hidden.jsonl").write_text("not read\n")
    (tmp_path / "folder.jsonl").mkdir()
    bundle = claude(tmp_path)
    assert bundle.run.attributes["unread_files"] == 6
    assert [actor.actor_id for actor in bundle.actors] == ["s1", "s1/a1"]


def test_sessions_of_one_directory_are_ordered_by_time(tmp_path: Path) -> None:
    write(tmp_path / "s1.jsonl", [bash("b1", 1, "one"), result("b1", 2), bash("b2", 5, "three")])
    write(
        tmp_path / "s2.jsonl",
        [bash("c1", 3, "two", cwd="/lab/two"), result("c1", 4, cwd="/lab/two")],
    )
    bundle = claude(tmp_path)
    assert [command for _, command, _ in calls(bundle)] == ["one", "two", "three"]
    assert bundle.run.shell_cwd is None
    assert bundle.run.attributes["cwd_evidence"] is None
    without_result = event(bundle, "call/s1/1/1")
    assert (without_result.status, without_result.ts, without_result.ts_error_s) == (
        None,
        at(5),
        0.0,
    )


def test_the_sessions_follow_the_natural_order_of_their_names(tmp_path: Path) -> None:
    for name in ("s10", "s9"):
        write(tmp_path / f"{name}.jsonl", [message("user", 0, "go")])
    assert [actor.actor_id for actor in claude(tmp_path).actors] == ["s9", "s10"]


def test_the_model_of_a_session_ignores_synthetic_messages(tmp_path: Path) -> None:
    write(
        tmp_path / "s1.jsonl",
        [
            use("r1", 1, "Read", model="<synthetic>", file_path="/a"),
            use("r2", 2, "Read", model="model-z", file_path="/b"),
        ],
    )
    write(
        tmp_path / "s2.jsonl",
        [
            use("r3", 1, "Read", model="model-z", file_path="/a"),
            use("r4", 2, "Read", file_path="/b"),
        ],
    )
    models = {actor.actor_id: actor.model for actor in claude(tmp_path).actors}
    assert models == {"s1": "model-z", "s2": None}


def test_a_gzipped_session_log_is_read(tmp_path: Path) -> None:
    write(tmp_path / "s1.jsonl.gz", [bash("b1", 1, "make"), result("b1", 2)])
    assert calls(claude(tmp_path)) == [("call/s1/1/0", "make", 0)]


@pytest.mark.parametrize(
    ("record", "problem"),
    [
        ({**bash("b1", 1, "make"), "cwd": None}, "a claude-code-session record that lacks a key"),
        ({**bash("b1", 1, "make"), "cwd": "lab"}, "lacks a key or has a value of the wrong type"),
        ({**bash("b1", 1, "make"), "timestamp": "2026-03-01T12:00:00"}, "(kind 'assistant')"),
        ({**result("b1", 1), "timestamp": None}, "(kind 'user')"),
        ({**result("b1", 1), "toolUseResult": {"agentId": 7}}, "(kind 'user')"),
        ({**result("b1", 1), "toolUseResult": {"agentId": ""}}, "(kind 'user')"),
        (message("assistant", 1, [{"type": "tool_use", "name": "Bash"}]), "(kind 'assistant')"),
        (message("assistant", 1, "text"), "(kind 'assistant')"),
        (message("user", 1, [5]), "(kind 'user')"),
        ({"no": "type"}, "(kind '')"),
    ],
)
def test_a_malformed_message_record_stops_with_its_line(
    tmp_path: Path, record: dict[str, Any], problem: str
) -> None:
    write(tmp_path / "s1.jsonl", [message("user", 0, "go"), record])
    with pytest.raises(ValueError, match=r"s1\.jsonl:2: ") as caught:
        claude(tmp_path)
    assert problem in str(caught.value)


def test_a_line_that_is_not_json_stops_with_its_line(tmp_path: Path) -> None:
    write(tmp_path / "s1" / "subagents" / "agent-a1.jsonl", ["{not json"])
    write(tmp_path / "s1.jsonl", [message("user", 0, "go")])
    with pytest.raises(ValueError, match=r"agent-a1\.jsonl:1: not a JSON record"):
        claude(tmp_path)


def test_a_result_that_names_a_subagent_with_several_results_names_none(tmp_path: Path) -> None:
    record = result("t1", 2, agent="a1")
    record["message"]["content"].append(
        {"type": "tool_result", "tool_use_id": "t2", "content": "y"}
    )
    write(
        tmp_path / "s1.jsonl",
        [use("t1", 1, "Agent", prompt="p"), use("t2", 1, "Agent", prompt="q"), record],
    )
    write(tmp_path / "s1" / "subagents" / "agent-a1.jsonl", [bash("c1", 3, "ls")])
    actors = {actor.actor_id: actor for actor in claude(tmp_path).actors}
    assert actors["s1/a1"].attributes["started_by"] is None


def test_a_claude_code_directory_without_sessions_is_refused(tmp_path: Path) -> None:
    (tmp_path / "memory").mkdir()
    with pytest.raises(ValueError, match="holds no Claude Code session logs"):
        claude(tmp_path)
    with pytest.raises(FileNotFoundError, match="is not a directory"):
        claude(tmp_path / "missing")


def test_two_logs_of_one_session_are_refused(tmp_path: Path) -> None:
    write(tmp_path / "s1.jsonl", [bash("b1", 1, "make")])
    write(tmp_path / "s1.jsonl.gz", [bash("b2", 1, "make")])
    with pytest.raises(ValueError, match="more than one log of session 's1'"):
        claude(tmp_path)


SECRETS = {
    "account": "acct-5f1e0c2a-secret",
    "organisation": "org-77aa31-secret",
    "user": "user-0b9c44-secret",
    "email": "someone@example.invalid",
    "plan": "plan-enterprise-secret",
    "token": "tok-9f8e7d-secret",
}


def test_claude_code_account_identifiers_never_reach_the_store(tmp_path: Path) -> None:
    claude_session(tmp_path)
    path = tmp_path / "s1.jsonl"
    extra = [
        {
            "type": "session-owner",
            "sessionId": "s1",
            "accountUuid": SECRETS["account"],
            "organizationUuid": SECRETS["organisation"],
        },
        {
            "type": "bridge-session",
            "sessionId": "s1",
            "ownerAccountUuid": SECRETS["account"],
            "ownerOrganizationUuid": SECRETS["organisation"],
        },
        {**bash("b9", 20, "ls"), "userType": SECRETS["user"], "email": SECRETS["email"]},
        {**result("b9", 21), "oauthToken": SECRETS["token"], "plan": SECRETS["plan"]},
    ]
    path.write_text(path.read_text() + "".join(json.dumps(r) + "\n" for r in extra))
    text = store_text(tmp_path, claude(tmp_path))
    assert "ls" in text
    for value in SECRETS.values():
        assert value not in text


def test_the_session_adapter_is_registered_and_ingests_from_the_cli(tmp_path: Path) -> None:
    logs = tmp_path / "logs"
    claude_session(logs)
    assert "claude-code-session" in adapters.available()
    outcome = CliRunner().invoke(
        app,
        [
            "ingest",
            "claude-code-session",
            str(logs),
            "--run-id",
            RUN_ID,
            "--store",
            str(tmp_path / "store"),
        ],
    )
    assert outcome.exit_code == 0, outcome.output
    with Store(tmp_path / "store").connect() as connection:
        rows = connection.execute(
            "SELECT count(*), count(shell_cwd) FROM events WHERE command IS NOT NULL"
        ).fetchone()
    assert rows == (2, 2)
