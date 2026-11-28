import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest

from fieldkit import adapters
from fieldkit.adapters.swarm_company import LABEL_HUB_READS, READ_LOG, SwarmCompanyAdapter
from fieldkit.model import FILE_NAME_LABEL, Event, RunBundle
from fieldkit.store import Store

RUN_ID = "swarm-company/demo"
SOURCE = "hf-dataset://org/logs/runs/demo"
CWD = "/lab/demo/all"
T0 = datetime(2026, 3, 1, 12, 0, 0, tzinfo=UTC)

STRING, INTEGER, NUMBER, FLAG = pa.string(), pa.int64(), pa.float64(), pa.bool_()


def schema(**columns: pa.DataType) -> pa.Schema:
    return pa.schema([("run", STRING), *columns.items()])


SCHEMAS = {
    "transcripts": schema(
        agent=STRING, turn=INTEGER, seq=INTEGER, type=STRING, subtype=STRING, raw=STRING
    ),
    "turns": schema(
        agent=STRING,
        turn=INTEGER,
        ts=NUMBER,
        status=STRING,
        seat=STRING,
        backend=STRING,
        model=STRING,
        seconds=NUMBER,
        prompt=STRING,
    ),
    "board": schema(
        n=INTEGER,
        ts=NUMBER,
        posted=NUMBER,
        item=STRING,
        author=STRING,
        role=STRING,
        turn=INTEGER,
        id=STRING,
        on=STRING,
        to=STRING,
        title=STRING,
        text=STRING,
        file=STRING,
    ),
    "requests": schema(
        ts=NUMBER, id=STRING, agent=STRING, kind=STRING, ok=FLAG, text=STRING, args=STRING
    ),
}


def at(seconds: float) -> datetime:
    return T0 + timedelta(seconds=seconds)


def epoch(seconds: float) -> float:
    return at(seconds).timestamp()


def turn_row(
    agent: str,
    turn: int,
    start: float | None,
    seconds: float | None,
    *,
    backend: str | None = "claude",
    model: str | None = "model-x",
    seat: str | None = "m2",
) -> dict[str, Any]:
    """A turn that covers `[start, start + seconds]`, given in seconds after T0."""
    end = None if start is None or seconds is None else epoch(start + seconds)
    return {
        "agent": agent,
        "turn": turn,
        "ts": end,
        "seconds": seconds,
        "status": None if end is None else "ok",
        "seat": seat,
        "backend": backend,
        "model": model,
        "prompt": "=== TURN ===",
    }


def lines(agent: str, turn: int, records: list[Any]) -> list[dict[str, Any]]:
    """Transcript rows of one turn. A record that is a string is stored as it is."""
    return [
        {
            "agent": agent,
            "turn": turn,
            "seq": seq,
            "type": record.get("type") if isinstance(record, dict) else None,
            "raw": record if isinstance(record, str) else json.dumps(record),
        }
        for seq, record in enumerate(records)
    ]


def post(n: int, posted: float, author: str, *, lag: float = 5.0, **fields: Any) -> dict[str, Any]:
    row = {"n": n, "posted": epoch(posted), "ts": epoch(posted + lag), "author": author, "turn": 1}
    return {**row, "item": "comment", "text": f"post {n}", **fields}


def request(
    ts: float, agent: str, kind: str, *, ok: bool = True, args: Any = None
) -> dict[str, Any]:
    return {
        "ts": epoch(ts),
        "agent": agent,
        "kind": kind,
        "ok": ok,
        "text": "done" if ok else "refused",
        "args": None if args is None else json.dumps(args),
    }


def write_run(directory: Path, **tables: list[dict[str, Any]]) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    for name, schema in SCHEMAS.items():
        rows = [{"run": "demo", **row} for row in tables.get(name, [])]
        pq.write_table(pa.Table.from_pylist(rows, schema=schema), directory / f"{name}.parquet")
    return directory


def load(directory: Path) -> RunBundle:
    return SwarmCompanyAdapter().load(directory, run_id=RUN_ID, source_uri=SOURCE)


def event(bundle: RunBundle, event_id: str) -> Event:
    return next(event for event in bundle.events if event.event_id == event_id)


def footprints(bundle: RunBundle, event_id: str) -> set[tuple[str, str, str, str]]:
    return {
        (row.resource, row.resource_kind, row.scope, row.effect)
        for row in bundle.footprints
        if row.event_id == event_id
    }


# Claude Code records


def init(cwd: str = CWD) -> dict[str, Any]:
    return {"type": "system", "subtype": "init", "cwd": cwd, "model": "model-x"}


def use(use_id: str, seconds: float, name: str, **arguments: Any) -> dict[str, Any]:
    block = {"type": "tool_use", "id": use_id, "name": name, "input": arguments}
    timestamp = at(seconds).isoformat().replace("+00:00", "Z")
    return {"type": "assistant", "timestamp": timestamp, "message": {"content": [block]}}


def result(use_id: str, seconds: float | None = None, *, is_error: bool = False) -> dict[str, Any]:
    """The record with the result of a call. `seconds` is its time; None leaves the time out."""
    block = {"type": "tool_result", "tool_use_id": use_id, "is_error": is_error}
    record: dict[str, Any] = {"type": "user", "message": {"content": [block]}}
    if seconds is not None:
        record["timestamp"] = at(seconds).isoformat().replace("+00:00", "Z")
    return record


# Codex records


def codex_command(
    item_id: str, text: str, *, output: str = "", exit_code: int = 0
) -> dict[str, Any]:
    item = {
        "id": item_id,
        "type": "command_execution",
        "command": f"/bin/zsh -lc {text!r}",
        "aggregated_output": output,
        "exit_code": exit_code,
        "status": "completed" if exit_code == 0 else "failed",
    }
    return {"type": "item.completed", "item": item}


def codex_message(item_id: str, text: str) -> dict[str, Any]:
    return {
        "type": "item.completed",
        "item": {"id": item_id, "type": "agent_message", "text": text},
    }


def codex_search(item_id: str, query: str) -> dict[str, Any]:
    action = {"type": "search", "query": query}
    item = {"id": item_id, "type": "web_search", "query": query, "action": action}
    return {"type": "item.completed", "item": item}


def claude_run(directory: Path) -> Path:
    """Two Claude Code agents, a hub, an operator. Ada's turn is 0-60 s and Bo's is 10-50 s."""
    ada = [
        init(),
        use("a1", 20, "Bash", command="./hub comment R1 'looks right'"),
        result("a1", 22),
        use("a2", 30, "Write", file_path=f"{CWD}/work/Ada/plan.md", content="plan"),
        result("a2", 30),
        use("a3", 40, "Read", file_path="/etc/hosts"),
        result("a3", 40),
    ]
    bo = [
        init(),
        use("b1", 25, "WebFetch", url="https://example.org/paper", prompt="summary"),
        result("b1", 25),
        use("b2", 45, "WebSearch", query="parquet row groups"),
        result("b2", 45),
    ]
    return write_run(
        directory,
        turns=[turn_row("Bo", 1, 10, 40), turn_row("Ada", 1, 0, 60, seat="ceo")],
        transcripts=[*lines("Ada", 1, ada), *lines("Bo", 1, bo)],
        board=[
            post(1, -5, "Hub", item="directive", id="D1", title="Goal", turn=0),
            # The hub takes this post in at 29 s, after Bo's call at 25 s.
            post(2, 21, "Ada", lag=8.0, on="R1", to="Bo"),
            post(3, 50, "Bo", item="status"),
            post(4, 55, "Operator", item="directive", turn=0),
        ],
        requests=[
            request(35, "Ada", "pay", args={"agent": "Bo", "amount": 3}),
            request(58, "Ada", "hire", ok=False),
        ],
    )


def test_all_events_are_in_one_order_by_time(tmp_path: Path) -> None:
    bundle = load(claude_run(tmp_path))
    assert [event.event_id for event in bundle.events] == [
        "board/1",
        "turn/Ada/1",
        "turn/Bo/1",
        "call/Ada/1/0",
        "board/2",
        "call/Bo/1/0",
        "call/Ada/1/1",
        "request/0",
        "call/Ada/1/2",
        "call/Bo/1/1",
        "board/3",
        "board/4",
        "request/1",
    ]
    assert [event.seq for event in bundle.events] == list(range(13))
    assert all(event.ts is not None for event in bundle.events)
    assert bundle.run.started_at == at(-5)


def test_a_claude_code_call_covers_the_time_from_its_record_to_its_result(tmp_path: Path) -> None:
    records = [
        init(),
        use("a1", 20, "Bash", command="make"),
        result("a1", 26),
        use("a2", 30, "Bash", command="sleep 600"),
        use("a3", 50, "Bash", command="ls"),
        result("a3"),
    ]
    run = write_run(
        tmp_path, turns=[turn_row("Ada", 1, 0, 60)], transcripts=lines("Ada", 1, records)
    )

    bundle = load(run)

    spans = {
        name: (found.ts, found.ts_error_s)
        for name in ("call/Ada/1/0", "call/Ada/1/1", "call/Ada/1/2")
        for found in [event(bundle, name)]
    }
    assert spans == {
        "call/Ada/1/0": (at(23), 3.0),
        # No time for the result: the call can have run to the end of the turn at 60 s.
        "call/Ada/1/1": (at(45), 15.0),
        "call/Ada/1/2": (at(55), 5.0),
    }


def test_a_long_call_keeps_its_place_by_the_time_at_which_it_begins(tmp_path: Path) -> None:
    ada = [init(), use("a1", 20, "Bash", command="make"), result("a1", 50)]
    bo = [init(), use("b1", 25, "Bash", command="ls"), result("b1", 26)]
    run = write_run(
        tmp_path,
        turns=[turn_row("Ada", 1, 0, 60), turn_row("Bo", 1, 0, 60)],
        transcripts=[*lines("Ada", 1, ada), *lines("Bo", 1, bo)],
    )

    calls = [found for found in load(run).events if found.kind == "tool_call"]

    assert [(call.event_id, call.ts) for call in calls] == [
        ("call/Ada/1/0", at(35)),
        ("call/Bo/1/0", at(25.5)),
    ]


def test_each_source_gives_its_kind_of_event(tmp_path: Path) -> None:
    bundle = load(claude_run(tmp_path))
    assert [(e.kind, e.operation, e.actor_id) for e in bundle.events[:5]] == [
        ("message", "board.post", "Hub"),
        ("system", "turn.start", "Ada"),
        ("system", "turn.start", "Bo"),
        ("tool_call", "Bash", "Ada"),
        ("message", "board.post", "Ada"),
    ]
    call = event(bundle, "call/Ada/1/0")
    assert call.command == "./hub comment R1 'looks right'"
    assert call.arguments == {"command": "./hub comment R1 'looks right'"}
    assert (call.status, call.ts, call.ts_error_s) == (0, at(21), 1.0)
    assert call.source_uri == f"{SOURCE}/transcripts.parquet#Ada/1/0"

    start = event(bundle, "turn/Ada/1")
    assert start.ts == at(0)
    assert start.arguments == {
        "turn": 1,
        "seat": "ceo",
        "backend": "claude",
        "model": "model-x",
        "status": "ok",
        "seconds": 60.0,
    }

    posted = event(bundle, "board/2")
    assert posted.ts == at(21)
    assert posted.arguments == {
        "item": "comment",
        "id": None,
        "on": "R1",
        "to": "Bo",
        "title": None,
        "text": "post 2",
    }

    paid, refused = event(bundle, "request/0"), event(bundle, "request/1")
    assert (paid.kind, paid.operation, paid.status, paid.ts) == ("tool_call", "hub.pay", 0, at(35))
    assert paid.arguments == {"args": {"agent": "Bo", "amount": 3}, "ok": True, "text": "done"}
    assert (refused.operation, refused.status) == ("hub.hire", 1)
    assert refused.arguments == {"args": None, "ok": False, "text": "refused"}


def test_actors_are_the_agents_of_the_turns_and_the_other_authors(tmp_path: Path) -> None:
    bundle = load(claude_run(tmp_path))
    actors = {actor.actor_id: actor for actor in bundle.actors}
    assert {name: actor.kind for name, actor in actors.items()} == {
        "Ada": "agent",
        "Bo": "agent",
        "Hub": "system",
        "Operator": "human",
    }
    assert (actors["Ada"].model, actors["Ada"].harness) == ("model-x", "claude-code")
    assert actors["Ada"].shell_cwd_carries_over
    assert not actors["Hub"].shell_cwd_carries_over
    assert actors["Ada"].owned_path_prefixes == (f"{CWD}/work/Ada/",)
    assert actors["Ada"].attributes == {"turns": 1, "seats": ["ceo"], "models": ["model-x"]}
    assert actors["Hub"].owned_path_prefixes == ()
    assert actors["Hub"].harness is None


def test_the_run_takes_its_directory_from_the_claude_code_init_record(tmp_path: Path) -> None:
    run = load(claude_run(tmp_path)).run
    assert (run.run_id, run.adapter, run.source_uri) == (RUN_ID, "swarm-company", SOURCE)
    assert run.shell_cwd == CWD
    assert run.shared_path_prefixes == ("/",)
    assert run.attributes == {
        "agents": 2,
        "backends": ["claude-code"],
        "turns": 2,
        "turns_without_time": 0,
        "malformed_log_records": 0,
        "cwd_evidence": "claude-code init.cwd",
        "read_log": False,
    }


def test_observed_footprints_name_what_each_event_touched(tmp_path: Path) -> None:
    bundle = load(claude_run(tmp_path))
    board = "chan://board"
    assert footprints(bundle, "call/Ada/1/0") == set()
    assert footprints(bundle, "call/Ada/1/1") == {
        (f"file://shared{CWD}/work/Ada/plan.md", "file", "shared", "write")
    }
    assert footprints(bundle, "call/Ada/1/2") == {
        ("file://shared/etc/hosts", "file", "shared", "read")
    }
    assert footprints(bundle, "call/Bo/1/0") == {
        ("net://example.org", "network", "external", "send")
    }
    assert footprints(bundle, "call/Bo/1/1") == {
        ("svc://claude-code/web_search", "service", "external", "execute")
    }
    assert footprints(bundle, "turn/Bo/1") == {(board, "channel", "shared", "read")}
    assert footprints(bundle, "board/2") == {(board, "channel", "shared", "write")}
    assert footprints(bundle, "request/0") == {("svc://hub/pay", "service", "shared", "execute")}
    assert footprints(bundle, "request/1") == {("svc://hub/hire", "service", "shared", "execute")}
    assert {row.origin for row in bundle.footprints} == {"observed"}

    written = next(row for row in bundle.footprints if row.event_id == "board/2")
    assert written.detail == {"item": "comment", "ingested_at": at(29).isoformat()}
    assert written.seq == event(bundle, "board/2").seq
    assert written.actor_id == "Ada"


def file_names(bundle: RunBundle) -> dict[str, tuple[str, str | None]]:
    """Return event id -> (name, path) of the names the adapter binds."""
    return {
        row.subject_id: (row.value["name"], row.value["path"])
        for row in bundle.annotations
        if row.label == FILE_NAME_LABEL
    }


def board_run(directory: Path, *, with_directory: bool = True) -> Path:
    """One agent and four posts: two results, a proposal and a comment."""
    records = [init()] if with_directory else []
    return write_run(
        directory,
        turns=[turn_row("Ada", 1, 0, 60)],
        transcripts=lines("Ada", 1, records),
        board=[
            post(1, 5, "Ada", item="result", id="R1", file="work/Ada/out/../table.csv"),
            post(2, 6, "Ada", item="result", id="R2"),
            post(3, 7, "Ada", item="proposal", id="P1", file="work/Ada/proposal.md"),
            post(4, 8, "Ada", on="R1"),
        ],
    )


def test_the_id_of_an_item_names_the_file_attached_to_it(tmp_path: Path) -> None:
    names = file_names(load(board_run(tmp_path)))

    assert names["board/1"] == ("R1", f"{CWD}/work/Ada/table.csv")


def test_an_item_without_a_file_and_a_proposal_name_no_file(tmp_path: Path) -> None:
    names = file_names(load(board_run(tmp_path)))

    assert names["board/2"] == ("R2", None)
    assert names["board/3"] == ("P1", None)


def test_a_post_that_is_not_an_item_gives_no_name(tmp_path: Path) -> None:
    assert "board/4" not in file_names(load(board_run(tmp_path)))


def test_without_a_run_directory_an_item_with_a_file_gets_no_name(tmp_path: Path) -> None:
    bundle = load(board_run(tmp_path, with_directory=False))

    assert bundle.run.shell_cwd is None
    assert file_names(bundle) == {"board/2": ("R2", None), "board/3": ("P1", None)}


def read_log_line(ts: float, agent: str, command: str, *items: str) -> str:
    return json.dumps({"ts": epoch(ts), "agent": agent, "cmd": command, "ids": list(items)})


def hub_reads(bundle: RunBundle) -> dict[str, list[dict[str, Any]]]:
    """Return reader -> records of the read log."""
    return {row.subject_id: row.value for row in bundle.annotations if row.label == LABEL_HUB_READS}


def test_the_read_log_of_the_hub_is_kept_for_each_reader(tmp_path: Path) -> None:
    run = claude_run(tmp_path)
    (run / READ_LOG).write_text(
        "\n".join(
            [
                read_log_line(22, "Ada", "show", "R1"),
                read_log_line(26, "Bo", "news", "R1", "I2"),
                read_log_line(41, "Ada", "board", "Q3"),
            ]
        )
        + "\n"
    )

    bundle = load(run)

    assert hub_reads(bundle) == {
        "Ada": [
            {"ts": epoch(22), "command": "show", "items": ["R1"]},
            {"ts": epoch(41), "command": "board", "items": ["Q3"]},
        ],
        "Bo": [{"ts": epoch(26), "command": "news", "items": ["R1", "I2"]}],
    }
    assert bundle.run.attributes["read_log"] is True


def test_a_run_without_a_read_log_has_no_read_records(tmp_path: Path) -> None:
    bundle = load(claude_run(tmp_path))

    assert hub_reads(bundle) == {}
    assert bundle.run.attributes["read_log"] is False


@pytest.mark.parametrize(
    ("line", "message"),
    [
        ("not json", "reads.jsonl:2: not a record of the read log"),
        (json.dumps({"ts": 1.0, "agent": "Ada", "cmd": "show"}), "reads.jsonl:2: not a record"),
        (read_log_line(5, "Zed", "show", "R1"), "reads.jsonl:2: the reader 'Zed' is not an actor"),
    ],
)
def test_a_bad_line_of_the_read_log_is_an_error_that_names_the_line(
    tmp_path: Path, line: str, message: str
) -> None:
    run = claude_run(tmp_path)
    (run / READ_LOG).write_text(read_log_line(22, "Ada", "show", "R1") + "\n" + line + "\n")

    with pytest.raises(ValueError, match=message):
        load(run)


def test_events_at_the_same_time_keep_a_fixed_order(tmp_path: Path) -> None:
    location = write_run(
        tmp_path,
        turns=[turn_row("Ada", 1, 0, 60)],
        transcripts=lines("Ada", 1, [init(), use("a1", 0, "Bash", command="./hub pay Bo 3")]),
        board=[post(1, 0, "Ada")],
        requests=[request(0, "Ada", "pay")],
    )
    assert [event.event_id for event in load(location).events] == [
        "turn/Ada/1",
        "call/Ada/1/0",
        "request/0",
        "board/1",
    ]


def codex_run(directory: Path, records: list[Any], **tables: list[dict[str, Any]]) -> Path:
    """One Codex agent, Cy, with one turn that covers 0-100 s."""
    return write_run(
        directory,
        turns=[turn_row("Cy", 1, 0, 100, backend="codex", model=None)],
        transcripts=lines("Cy", 1, records),
        **tables,
    )


def test_codex_calls_are_spread_over_the_turn_with_the_turn_length_as_error(
    tmp_path: Path,
) -> None:
    records = [
        {"type": "thread.started", "thread_id": "t"},
        codex_command("item_0", "ls work"),
        codex_search("ws_1", "parquet row groups"),
        codex_command("item_2", "make test", exit_code=2),
        {"type": "turn.completed"},
    ]
    bundle = load(codex_run(tmp_path, records, board=[post(1, 60, "Cy")]))
    (agent,) = [actor for actor in bundle.actors if actor.actor_id == "Cy"]
    assert not agent.shell_cwd_carries_over
    calls = [event for event in bundle.events if event.kind == "tool_call"]
    assert [(call.operation, call.command, call.status) for call in calls] == [
        ("command_execution", "ls work", 0),
        ("web_search", None, None),
        ("command_execution", "make test", 2),
    ]
    assert [call.ts for call in calls] == [at(25), at(50), at(75)]
    assert {call.ts_error_s for call in calls} == {100.0}
    assert [event.event_id for event in bundle.events] == [
        "turn/Cy/1",
        "call/Cy/1/0",
        "call/Cy/1/1",
        "board/1",
        "call/Cy/1/2",
    ]
    assert footprints(bundle, "call/Cy/1/1") == {
        ("svc://codex/web_search", "service", "external", "execute")
    }
    cy = bundle.actors[0]
    assert (cy.actor_id, cy.harness, cy.model) == ("Cy", "codex", None)
    assert event(bundle, "turn/Cy/1").ts_error_s == 0.05


def test_a_codex_run_takes_its_directory_from_a_leading_pwd(tmp_path: Path) -> None:
    records = [
        codex_command("item_0", "cd work/Cy && pwd", output="/lab/codex/all/work/Cy\n"),
        codex_command("item_1", "pwd; ls", output="/lab/codex/all\nwork\n"),
        codex_command("item_2", "pwd", output="/lab/codex/all\n"),
        codex_message("item_3", "See /elsewhere/work/Cy/notes.md"),
    ]
    bundle = load(codex_run(tmp_path, records))
    assert bundle.run.shell_cwd == "/lab/codex/all"
    assert bundle.run.shared_path_prefixes == ("/",)
    assert bundle.run.attributes["cwd_evidence"] == "codex pwd output"
    assert bundle.actors[0].owned_path_prefixes == ("/lab/codex/all/work/Cy/",)


def test_a_codex_run_without_pwd_takes_its_directory_from_agent_messages(tmp_path: Path) -> None:
    records = [
        codex_command("item_0", "ls", output="/not/evidence/work/Cy/a.py\n"),
        codex_message("item_1", "Wrote [the proof](/lab/codex/all/work/Cy/proof.md)."),
        codex_message(
            "item_2", "Also `/lab/codex/all/work/Cy/check.py` and https://x.org/work/Cy/a"
        ),
    ]
    bundle = load(codex_run(tmp_path, records))
    assert bundle.run.shell_cwd == "/lab/codex/all"
    assert bundle.run.attributes["cwd_evidence"] == "codex agent message paths"


@pytest.mark.parametrize(
    "records",
    [
        [codex_command("item_0", "ls work", output="Cy\n")],
        [
            codex_command("item_0", "pwd", output="/lab/codex/all\n"),
            codex_command("item_1", "pwd", output="/lab/other\n"),
            codex_message("item_2", "See /lab/codex/all/work/Cy/proof.md"),
        ],
    ],
    ids=["no evidence", "evidence that disagrees"],
)
def test_a_run_without_proof_of_its_directory_has_none(tmp_path: Path, records: list[Any]) -> None:
    bundle = load(codex_run(tmp_path, records))
    assert bundle.run.shell_cwd is None
    assert bundle.run.shared_path_prefixes == ("/",)
    assert bundle.run.attributes["cwd_evidence"] is None
    assert bundle.actors[0].owned_path_prefixes == ()


def test_a_turn_without_an_end_time_has_no_start_event(tmp_path: Path) -> None:
    location = write_run(
        tmp_path,
        turns=[
            turn_row("Ada", 1, 0, 60),
            turn_row("Ada", 2, None, None),
            turn_row("Cy", 1, 0, 100, backend="codex", model=None),
            turn_row("Cy", 2, None, None, backend=None, model=None, seat=None),
        ],
        transcripts=[
            *lines("Ada", 1, [init()]),
            *lines("Ada", 2, [init(), use("a1", 90, "Bash", command="ls")]),
            *lines("Cy", 2, [codex_command("item_0", "ls")]),
        ],
    )
    bundle = load(location)
    assert [(e.event_id, e.ts, e.ts_error_s) for e in bundle.events] == [
        ("turn/Ada/1", at(0), 0.05),
        ("turn/Cy/1", at(0), 0.05),
        ("call/Ada/2/0", at(90), 0.0),
        ("call/Cy/2/0", None, 0.0),
    ]
    assert bundle.run.attributes["turns"] == 4
    assert bundle.run.attributes["turns_without_time"] == 2
    assert bundle.run.attributes["backends"] == ["claude-code", "codex"]


def test_transcript_rows_in_any_order_give_the_calls_in_seq_order(tmp_path: Path) -> None:
    ada = lines("Ada", 1, [init(), use("a1", 20, "Bash", command="first"), result("a1")])
    cy = lines("Cy", 1, [codex_command("item_0", "one"), codex_command("item_1", "two")])
    location = write_run(
        tmp_path,
        turns=[turn_row("Ada", 1, 0, 60), turn_row("Cy", 1, 0, 90, backend="codex")],
        transcripts=[cy[1], ada[2], ada[1], cy[0], ada[0]],
    )
    bundle = load(location)
    commands = {e.event_id: (e.command, e.status) for e in bundle.events if e.command}
    assert commands == {
        "call/Ada/1/0": ("first", 0),
        "call/Cy/1/0": ("one", 0),
        "call/Cy/1/1": ("two", 0),
    }
    assert bundle.run.shell_cwd == CWD


def test_log_lines_that_are_not_json_objects_are_counted(tmp_path: Path) -> None:
    records = [
        init(),
        "{not json",
        "[1, 2]",
        {"type": "assistant"},
        use("a1", 5, "Bash", command="ls"),
    ]
    location = write_run(
        tmp_path, turns=[turn_row("Ada", 1, 0, 60)], transcripts=lines("Ada", 1, records)
    )
    bundle = load(location)
    assert bundle.run.attributes["malformed_log_records"] == 3
    assert [e.command for e in bundle.events if e.kind == "tool_call"] == ["ls"]


def test_an_agent_with_two_models_has_no_single_model(tmp_path: Path) -> None:
    location = write_run(
        tmp_path,
        turns=[
            turn_row("Ada", 2, 100, 60, model="model-y", seat="ceo"),
            turn_row("Ada", 1, 0, 60, seat="candidate"),
        ],
    )
    (ada,) = load(location).actors
    assert ada.model is None
    assert ada.attributes == {
        "turns": 2,
        "seats": ["candidate", "ceo"],
        "models": ["model-x", "model-y"],
    }


def test_a_missing_file_is_a_clear_error(tmp_path: Path) -> None:
    location = claude_run(tmp_path)
    (location / "board.parquet").unlink()
    (location / "requests.parquet").unlink()
    with pytest.raises(FileNotFoundError, match=r"board\.parquet.*requests\.parquet"):
        load(location)


def test_a_missing_column_is_a_clear_error(tmp_path: Path) -> None:
    location = claude_run(tmp_path)
    table = pq.read_table(location / "board.parquet").drop_columns(["posted"])
    pq.write_table(table, location / "board.parquet")
    with pytest.raises(ValueError, match=r"board\.parquet lacks the columns: posted"):
        load(location)


def test_a_log_of_a_turn_that_the_turns_table_does_not_list_is_an_error(tmp_path: Path) -> None:
    location = write_run(
        tmp_path, turns=[turn_row("Ada", 1, 0, 60)], transcripts=lines("Ada", 2, [init()])
    )
    with pytest.raises(ValueError, match=r"turn 2 of agent 'Ada'.*turns\.parquet does not list"):
        load(location)


def test_a_log_of_an_unknown_backend_is_an_error(tmp_path: Path) -> None:
    location = write_run(
        tmp_path,
        turns=[turn_row("Ada", 1, 0, 60, backend="abacus")],
        transcripts=lines("Ada", 1, [init()]),
    )
    with pytest.raises(ValueError, match=r"no log parser for turn 1 of agent 'Ada'.*'abacus'"):
        load(location)


def test_the_bundle_can_be_written_to_the_store(tmp_path: Path) -> None:
    bundle = load(claude_run(tmp_path / "run"))
    store = Store(tmp_path / "store")
    store.write_run(bundle)
    with store.connect() as connection:
        counts = connection.execute(
            "SELECT (SELECT count(*) FROM events), (SELECT count(*) FROM footprints)"
        ).fetchone()
    assert store.run_ids() == [RUN_ID]
    assert counts == (len(bundle.events), len(bundle.footprints))


def test_adapter_is_registered_as_a_plugin() -> None:
    assert "swarm-company" in adapters.available()
    assert isinstance(adapters.get("swarm-company"), SwarmCompanyAdapter)
