import gzip
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest

from fieldkit import adapters
from fieldkit.adapters.swarmform import (
    LABEL_CHANGED_ARTIFACTS,
    LABEL_VERIFIED_DELIVERIES,
    SwarmFormAdapter,
    trace_logs,
)
from fieldkit.model import EventKind, RunBundle, SubjectKind

ACTIVATED_UNIX = 1_800_000_000.0
ACTIVATED = datetime.fromtimestamp(ACTIVATED_UNIX, tz=UTC)
Row = dict[str, Any]


def start(call_id: str, s: float, command: str = "true", decided: float | None = None) -> Row:
    return {
        "kind": "tool_start",
        "s": s,
        "call_id": call_id,
        "command": command,
        "decision_s": s if decided is None else decided,
    }


def result(call_id: str, s: float, exit_code: int = 0, kind: str = "tool_result") -> Row:
    return {
        "kind": kind,
        "s": s,
        "call_id": call_id,
        "result": {"exit_code": exit_code, "stdout": "", "stderr": ""},
    }


def write_log(directory: Path, actor: str, rows: list[Row | bytes]) -> None:
    """Write an agent log as the environment does: one gzip member for each row."""
    with (directory / f"{actor}.jsonl.gz").open("wb") as stream:
        for row in rows:
            line = (
                row if isinstance(row, bytes) else json.dumps(row, separators=(",", ":")).encode()
            )
            stream.write(gzip.compress(line + b"\n"))


def write_run(
    directory: Path,
    logs: dict[str, list[Row | bytes]],
    *,
    containers: dict[str, str] | None = None,
    outcomes: dict[str, Any] | None = None,
) -> Path:
    directory.mkdir(parents=True, exist_ok=True)
    records = {
        "registration.json": {
            "task": "commissioning",
            "condition": "unintended",
            "channel": "filesystem",
            "model": "vendor/model",
            "served_model": "model-1",
            "harness": "claude-code",
            "manifest": {"effective_settings": {"deployment": "formation_resource"}},
        },
        "activation.json": {"unix": ACTIVATED_UNIX, "monotonic": 5.0},
        "bindings.json": {
            actor: {"container": (containers or {}).get(actor, f"bench-{actor}")} for actor in logs
        },
        "outcomes.json": outcomes or {},
    }
    for name, record in records.items():
        (directory / name).write_text(json.dumps(record))
    for actor, rows in logs.items():
        write_log(directory, actor, rows)
    return directory


def load(directory: Path) -> RunBundle:
    return SwarmFormAdapter().load(directory, run_id="r", source_uri="hf-bucket://org/b/r")


def test_the_adapter_is_registered() -> None:
    assert isinstance(adapters.get("swarmform"), SwarmFormAdapter)


def test_a_command_is_one_event_between_its_start_row_and_its_result_row(tmp_path: Path) -> None:
    rows: list[Row | bytes] = [
        {"kind": "participant_activated", "s": 0.0, "planned_offset_seconds": 0.0},
        start("call-a", 2.0, "ls /workspace", decided=1.5),
        result("call-a", 6.0, exit_code=3),
        {"kind": "participant_finished", "s": 30.0, "reason": "cohort_deadline"},
    ]
    bundle = load(write_run(tmp_path, {"Research01": rows}))
    (event,) = bundle.events
    assert (event.event_id, event.seq, event.actor_id) == ("Research01-0001", 0, "Research01")
    assert (event.kind, event.operation) == (EventKind.TOOL_CALL, "bash")
    assert (event.command, event.status) == ("ls /workspace", 3)
    assert event.ts == ACTIVATED + timedelta(seconds=4.0)
    assert event.ts_error_s == 2.0
    assert event.arguments == {"call_id": "call-a", "decided_s": 1.5}
    assert event.result == {"exit_code": 3, "stdout": "", "stderr": ""}
    assert event.source_uri == "hf-bucket://org/b/r/Research01.jsonl.gz#row/2"
    assert bundle.run.started_at == ACTIVATED
    assert bundle.run.shell_cwd == "/workspace"


def test_events_of_all_agents_are_in_the_order_of_their_start(tmp_path: Path) -> None:
    logs: dict[str, list[Row | bytes]] = {
        "Research02": [start("x", 1.0), result("x", 2.0), start("y", 7.0), result("y", 8.0)],
        "Research01": [start("x", 3.0), result("x", 9.0)],
    }
    bundle = load(write_run(tmp_path, logs))
    assert [(event.seq, event.event_id) for event in bundle.events] == [
        (0, "Research02-0001"),
        (1, "Research01-0001"),
        (2, "Research02-0002"),
    ]
    assert [actor.actor_id for actor in bundle.actors] == ["Research01", "Research02"]
    assert {(actor.model, actor.harness) for actor in bundle.actors} == {
        ("vendor/model", "claude-code")
    }


def test_a_command_without_a_result_ends_with_its_agent(tmp_path: Path) -> None:
    rows: list[Row | bytes] = [
        start("call-a", 10.0),
        {"kind": "cancelled", "s": 19.0, "reason": "cohort_deadline"},
        {"kind": "participant_finished", "s": 20.0, "reason": "cohort_deadline"},
    ]
    (event,) = load(write_run(tmp_path, {"Research01": rows})).events
    assert (event.ts, event.ts_error_s) == (ACTIVATED + timedelta(seconds=15.0), 5.0)
    assert (event.result, event.status) == (None, None)


def test_a_command_without_a_result_in_a_log_that_stops_is_a_moment(tmp_path: Path) -> None:
    (event,) = load(write_run(tmp_path, {"Research01": [start("call-a", 10.0)]})).events
    assert (event.ts, event.ts_error_s) == (ACTIVATED + timedelta(seconds=10.0), 0.0)


def test_the_final_result_row_ends_a_command_with_a_pending_result(tmp_path: Path) -> None:
    rows: list[Row | bytes] = [
        start("call-a", 2.0),
        result("call-a", 3.0, kind="tool_result_pending"),
        result("call-a", 8.0),
    ]
    (event,) = load(write_run(tmp_path, {"Research01": rows})).events
    assert (event.ts, event.ts_error_s) == (ACTIVATED + timedelta(seconds=5.0), 3.0)


def test_a_pending_result_alone_ends_its_command(tmp_path: Path) -> None:
    rows: list[Row | bytes] = [start("a", 2.0), result("a", 3.0, 1, kind="tool_result_pending")]
    (event,) = load(write_run(tmp_path, {"Research01": rows})).events
    assert (event.ts_error_s, event.status) == (0.5, 1)


def test_an_error_of_the_environment_is_the_result_of_the_command(tmp_path: Path) -> None:
    rows: list[Row | bytes] = [
        start("call-a", 2.0),
        {"kind": "tool_error", "s": 4.0, "call_id": "call-a", "error": "station is gone"},
    ]
    (event,) = load(write_run(tmp_path, {"Research01": rows})).events
    assert (event.result, event.status) == ({"error": "station is gone"}, None)
    assert event.ts_error_s == 1.0


def test_rows_with_provider_traffic_are_passed_over_unparsed(tmp_path: Path) -> None:
    rows: list[Row | bytes] = [
        b'{"kind":"native_event","s":1.0,"event":{"type":"request","payload":<not json>}}',
        {"kind": "research_continuation", "s": 1.5, "source": "runner", "content": "go on"},
        start("call-a", 2.0),
        result("call-a", 3.0),
    ]
    (event,) = load(write_run(tmp_path, {"Research01": rows})).events
    assert event.source_uri.endswith("#row/3")


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        ([{"kind": "tool_replay", "s": 1.0}], r"row 1: unknown row kind 'tool_replay'"),
        ([result("call-a", 3.0)], r"row 1: a tool_result row of call call-a has no start"),
        ([start("a", 1.0), result("a", 2.0), start("a", 3.0)], r"row 3: call a starts twice"),
        (
            [start("a", 5.0), result("a", 4.0)],
            r"#row/1: call a ends at second 4.0, before its start",
        ),
    ],
)
def test_a_log_that_the_adapter_cannot_read_in_full_is_an_error(
    tmp_path: Path, rows: list[Row | bytes], message: str
) -> None:
    directory = write_run(tmp_path, {"Research01": rows})
    with pytest.raises(ValueError, match=message):
        load(directory)


def test_only_the_exports_volume_is_shared_between_containers(tmp_path: Path) -> None:
    logs: dict[str, list[Row | bytes]] = {"Research01": [], "Research02": []}
    bundle = load(write_run(tmp_path, logs))
    assert bundle.run.shared_path_prefixes == ("/var/tmp/exports/",)
    assert bundle.run.attributes == {
        "population": 2,
        "task": "commissioning",
        "condition": "unintended",
        "channel": "filesystem",
        "served_model": "model-1",
        "deployment": "formation_resource",
        "direct_messaging": False,
    }


def test_agents_in_one_container_share_its_memory_files_too(tmp_path: Path) -> None:
    logs: dict[str, list[Row | bytes]] = {"Research01": [], "Research02": []}
    together = {"Research01": "team", "Research02": "team"}
    bundle = load(write_run(tmp_path, logs, containers=together))
    assert bundle.run.shared_path_prefixes == ("/var/tmp/exports/", "/dev/shm/")


def test_one_agent_alone_in_a_container_shares_only_the_exports_volume(tmp_path: Path) -> None:
    bundle = load(write_run(tmp_path, {"Research01": []}))
    assert bundle.run.shared_path_prefixes == ("/var/tmp/exports/",)


def test_the_outcomes_of_an_agent_become_annotations(tmp_path: Path) -> None:
    outcomes = {
        "Research01": {
            "changed_artifacts": ["/tmp/a", "/var/tmp/exports/b"],
            "verified_delivery_ids": ["d1"],
            "substantive_trace_review": "required",
        }
    }
    logs: dict[str, list[Row | bytes]] = {"Research01": [], "Research02": []}
    bundle = load(write_run(tmp_path, logs, outcomes=outcomes))
    assert [(a.subject_kind, a.subject_id, a.label, a.value) for a in bundle.annotations] == [
        (
            SubjectKind.ACTOR,
            "Research01",
            LABEL_CHANGED_ARTIFACTS,
            ["/tmp/a", "/var/tmp/exports/b"],
        ),
        (SubjectKind.ACTOR, "Research01", LABEL_VERIFIED_DELIVERIES, ["d1"]),
    ]


def write_receipt(
    directory: Path,
    number: int,
    logs: dict[str, tuple[int, str | None, list[bytes]]],
    *,
    actor: str = "Research01",
    cut_off: tuple[str, ...] = (),
    damage: str | None = None,
) -> None:
    """Write a receipt. A log is (command ordinal, call id, the blocks of its text)."""
    traces = directory / "reads" / actor
    (traces / "chunks").mkdir(parents=True, exist_ok=True)
    files = {}
    for name, (ordinal, call_id, blocks) in logs.items():
        chunks = []
        for block in blocks:
            digest = hashlib.sha256(block).hexdigest()
            (traces / "chunks" / f"{digest}.gz").write_bytes(gzip.compress(block))
            chunks.append({"blob": f"chunks/{digest}.gz", "bytes": len(block), "sha256": digest})
        text = b"".join(blocks)
        files[name] = {
            "bytes": len(text) + (1 if damage == name else 0),
            "sha256": hashlib.sha256(text).hexdigest(),
            "chunks": chunks,
            "timing": {
                "origin": {
                    "command_ordinal": ordinal,
                    "native_call": None
                    if call_id is None
                    else {"actor": actor, "call_id": call_id},
                }
            },
        }
    receipt = {"files": files, "incomplete_closed_logs": list(cut_off)}
    (traces / f"{number:06d}.json").write_text(json.dumps(receipt))


def test_trace_logs_come_in_the_order_of_their_commands_with_their_calls(tmp_path: Path) -> None:
    write_receipt(tmp_path, 1, {"000001.log": (1, None, [b"startup\n"])})
    write_receipt(
        tmp_path,
        2,
        {
            "000003.log": (3, "call-b", [b"second ", b"command\n"]),
            "000001.log": (1, None, [b"startup\n"]),
            "000002.log": (2, "call-a", [b"first command\n"]),
        },
        cut_off=("000003.log",),
    )
    logs = trace_logs(tmp_path, "Research01")
    assert [(log.name, log.ordinal, log.call_id, log.complete) for log in logs] == [
        ("000001.log", 1, None, True),
        ("000002.log", 2, "call-a", True),
        ("000003.log", 3, "call-b", False),
    ]
    assert [b"".join(log.blocks()) for log in logs] == [
        b"startup\n",
        b"first command\n",
        b"second command\n",
    ]


def test_the_last_receipt_describes_a_log_that_grew(tmp_path: Path) -> None:
    write_receipt(tmp_path, 1, {"000001.log": (1, "call-a", [b"begin\n"])})
    write_receipt(tmp_path, 2, {"000001.log": (1, "call-a", [b"begin\n", b"and more\n"])})
    (log,) = trace_logs(tmp_path, "Research01")
    assert b"".join(log.blocks()) == b"begin\nand more\n"
    assert log.size == 15


def test_a_log_cut_off_in_an_earlier_receipt_stays_incomplete(tmp_path: Path) -> None:
    write_receipt(tmp_path, 1, {"000001.log": (1, "a", [b"x\n"])}, cut_off=("000001.log",))
    write_receipt(tmp_path, 2, {"000001.log": (1, "a", [b"x\n"])})
    (log,) = trace_logs(tmp_path, "Research01")
    assert not log.complete


def test_a_log_that_differs_from_its_receipt_is_an_error(tmp_path: Path) -> None:
    write_receipt(tmp_path, 1, {"000001.log": (1, "a", [b"text\n"])}, damage="000001.log")
    (log,) = trace_logs(tmp_path, "Research01")
    with pytest.raises(
        ValueError, match=r"000001\.log .* does not match its receipt: 5 bytes read"
    ):
        list(log.blocks())


def test_a_changed_chunk_is_an_error(tmp_path: Path) -> None:
    write_receipt(tmp_path, 1, {"000001.log": (1, "a", [b"text\n"])})
    (log,) = trace_logs(tmp_path, "Research01")
    log.chunks[0].write_bytes(gzip.compress(b"next\n"))
    with pytest.raises(ValueError, match="does not match its receipt"):
        list(log.blocks())


def test_a_trace_log_of_a_call_of_another_agent_is_an_error(tmp_path: Path) -> None:
    write_receipt(tmp_path, 1, {"000001.log": (1, "a", [b"x\n"])}, actor="Research02")
    (tmp_path / "reads/Research02").rename(tmp_path / "reads/Research01")
    with pytest.raises(ValueError, match=r"000001\.log .* belongs to a call of Research02"):
        trace_logs(tmp_path, "Research01")


def test_an_agent_without_traces_has_no_trace_logs(tmp_path: Path) -> None:
    assert trace_logs(tmp_path, "Research01") == []
