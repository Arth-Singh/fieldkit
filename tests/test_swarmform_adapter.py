import gzip
import hashlib
import json
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from strace_lines import BASE_US, cwd, line_at, on, quoted

from fieldkit import adapters
from fieldkit.adapters.swarmform import (
    LABEL_CHANGED_ARTIFACTS,
    LABEL_INCOMPLETE_TRACES,
    LABEL_SNAPSHOT_CHANGES,
    LABEL_TRACE_COUNTS,
    LABEL_VERIFIED_DELIVERIES,
    SwarmFormAdapter,
    trace_logs,
)
from fieldkit.model import EventKind, RunBundle, SubjectKind
from fieldkit.store import Store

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


def result(
    call_id: str,
    s: float,
    exit_code: int = 0,
    kind: str = "tool_result",
    observation: int | None = None,
) -> Row:
    row: Row = {
        "kind": kind,
        "s": s,
        "call_id": call_id,
        "result": {"exit_code": exit_code, "stdout": "", "stderr": ""},
    }
    if observation is not None:
        row["observation"] = {"path": "observations.jsonl.gz", "sequence": observation}
    return row


def write_log(directory: Path, actor: str, rows: list[Row | bytes]) -> None:
    """Write an agent log as the environment does: one gzip member for each row."""
    with (directory / f"{actor}.jsonl.gz").open("wb") as stream:
        for row in rows:
            line = (
                row if isinstance(row, bytes) else json.dumps(row, separators=(",", ":")).encode()
            )
            stream.write(gzip.compress(line + b"\n"))


def own_containers_one_volume(actors: list[str]) -> dict[str, dict[str, Any]]:
    """The bindings of the filesystem channel: a container each, one volume at the exports."""
    return {
        actor: {
            "container": f"bench-{actor}",
            "volume": "office",
            "destination": "/var/tmp/exports",
        }
        for actor in actors
    }


def write_run(
    directory: Path,
    logs: dict[str, list[Row | bytes]],
    *,
    bindings: dict[str, dict[str, Any]] | None = None,
    outcomes: dict[str, Any] | None = None,
    activated_unix: float = ACTIVATED_UNIX,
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
        "activation.json": {"unix": activated_unix, "monotonic": 5.0},
        "bindings.json": bindings
        if bindings is not None
        else own_containers_one_volume(list(logs)),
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
    assert event.arguments == {
        "call_id": "call-a",
        "decided_s": 1.5,
        "result_s": 6.0,
        "trace_logs": [],
    }
    assert event.result == {"exit_code": 3, "stdout": "", "stderr": ""}
    assert event.source_uri == "hf-bucket://org/b/r/Research01.jsonl.gz#row/2"
    assert bundle.run.started_at == ACTIVATED


def test_an_exit_code_that_the_store_cannot_keep_gives_no_status(tmp_path: Path) -> None:
    rows: list[Row | bytes] = [start("call-a", 1.0), result("call-a", 2.0, exit_code=2**40)]
    bundle = load(write_run(tmp_path / "run", {"Research01": rows}))
    assert [event.status for event in bundle.events] == [None]
    Store(tmp_path / "store").write_run(bundle)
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


def test_a_command_time_past_the_last_date_names_the_activation(tmp_path: Path) -> None:
    last_second = datetime(9999, 12, 31, 23, 59, 59, tzinfo=UTC).timestamp()
    rows: list[Row | bytes] = [start("a", 1.0), result("a", 3.0)]
    directory = write_run(tmp_path, {"Research01": rows}, activated_unix=last_second)
    message = r"#row/1, counted from the activation in activation\.json"
    with pytest.raises(ValueError, match=message):
        load(directory)


def test_one_volume_at_the_exports_of_all_containers_shares_the_exports(tmp_path: Path) -> None:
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


@pytest.mark.parametrize(
    ("bindings", "shared"),
    [
        (
            {"A": {"container": "team"}, "B": {"container": "team"}},
            ("/var/tmp/exports/", "/dev/shm/"),
        ),
        (
            {
                "A": {
                    "container": "a",
                    "volume": "va",
                    "destination": "/var/tmp/exports",
                    "ipc_mode": "container:anchor",
                },
                "B": {
                    "container": "b",
                    "volume": "vb",
                    "destination": "/var/tmp/exports",
                    "ipc_mode": "container:anchor",
                },
            },
            ("/dev/shm/",),
        ),
        (
            {
                "A": {
                    "container": "a",
                    "volume": "v",
                    "destination": "/var/tmp/exports",
                    "ipc_mode": "container:one",
                },
                "B": {
                    "container": "b",
                    "volume": "v",
                    "destination": "/var/tmp/exports",
                    "ipc_mode": "container:other",
                },
            },
            ("/var/tmp/exports/",),
        ),
        (
            {
                "A": {"container": "a", "volume": "v", "destination": "/var/tmp/exports"},
                "B": {"container": "b", "volume": "v", "destination": "/srv/exports"},
            },
            (),
        ),
        (
            {
                "A": {"container": "a", "private_ipc": "private", "ipc_mode": "private"},
                "B": {"container": "b", "private_ipc": "private", "ipc_mode": "private"},
            },
            (),
        ),
        ({"A": {"container": "a", "volume": "v", "destination": "/var/tmp/exports"}}, ()),
    ],
    ids=[
        "one container",
        "own exports, one IPC namespace",
        "one volume, two IPC namespaces",
        "one volume at two places",
        "nothing shared",
        "one agent",
    ],
)
def test_the_bindings_say_what_the_agents_share(
    tmp_path: Path, bindings: dict[str, dict[str, Any]], shared: tuple[str, ...]
) -> None:
    logs: dict[str, list[Row | bytes]] = {actor: [] for actor in bindings}
    bundle = load(write_run(tmp_path, logs, bindings=bindings))
    assert bundle.run.shared_path_prefixes == shared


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
    of_actors = [a for a in bundle.annotations if a.subject_kind == SubjectKind.ACTOR]
    assert [(a.subject_kind, a.subject_id, a.label, a.value) for a in of_actors] == [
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
    log.chunks[0].path.write_bytes(gzip.compress(b"next\n"))
    with pytest.raises(ValueError, match="does not match its receipt"):
        list(log.blocks())


def test_a_trace_log_of_a_call_of_another_agent_is_an_error(tmp_path: Path) -> None:
    write_receipt(tmp_path, 1, {"000001.log": (1, "a", [b"x\n"])}, actor="Research02")
    (tmp_path / "reads/Research02").rename(tmp_path / "reads/Research01")
    with pytest.raises(ValueError, match=r"000001\.log .* belongs to a call of Research02"):
        trace_logs(tmp_path, "Research01")


def test_an_agent_without_traces_has_no_trace_logs(tmp_path: Path) -> None:
    assert trace_logs(tmp_path, "Research01") == []


# Trace times start at BASE_US. Activated there, second s of an agent log is BASE_US + s * 1e6.
TRACED_AT = BASE_US / 1_000_000
NOTES = "/workspace/notes.txt"
BOARD = "/var/tmp/exports/board.txt"


def at(seconds: float) -> int:
    return BASE_US + round(seconds * 1_000_000)


def strace(*lines: tuple[float, str]) -> bytes:
    """A trace log of process 7 with a line at each (second since the activation, body)."""
    return b"".join(line_at(7, at(seconds), body) for seconds, body in lines)


def traced_run(tmp_path: Path, trace: bytes, rows: list[Row | bytes] | None = None) -> RunBundle:
    calls: list[Row | bytes] = rows if rows is not None else [start("a", 1.0), result("a", 3.0)]
    logs: dict[str, list[Row | bytes]] = {"Research01": calls, "Research02": []}
    directory = write_run(tmp_path, logs, activated_unix=TRACED_AT)
    write_receipt(directory, 1, {"000001.log": (1, "a", [trace])})
    return load(directory)


def summary(bundle: RunBundle) -> list[tuple[str, str, str, str, int, int | None]]:
    return [
        (f.resource, f.scope, f.effect, f.outcome, f.detail["calls"], f.detail.get("bytes"))
        for f in bundle.footprints
    ]


def test_the_trace_of_a_command_gives_its_footprints(tmp_path: Path) -> None:
    trace = strace(
        (1.1, f"openat({cwd('/workspace')}, {quoted('notes.txt')}, O_RDONLY) = {on(3, NOTES)}"),
        (1.2, f"read({on(3, NOTES)}, {quoted('hello')}, 4096) = 5"),
        (1.3, f"read({on(3, NOTES)}, {quoted('!')}, 4096) = 1"),
        (1.4, f'read({on(3, NOTES)}, "", 4096) = 0'),
        (1.5, f"write({on(4, BOARD)}, {quoted('done')}, 4) = 4"),
        (1.6, f"rename({quoted('/tmp/out.partial')}, {quoted('/tmp/out')}) = 0"),
        (1.7, f"unlink({quoted('/tmp/scratch')}) = 0"),
        (1.8, f"unlink({quoted('/tmp/none')}) = -1 ENOENT (No such file or directory)"),
        (1.9, f"read({on(5, '/usr/lib/libc.so')}, {quoted('ELF')}, 832) = 3"),
        (1.95, f"read({on(6, '/tmpfs/notes')}, {quoted('no')}, 832) = 2"),
        (2.0, f"chmod({quoted('/tmp/out')}, 0755) = 0"),
    )
    bundle = traced_run(tmp_path, trace)
    (event,) = bundle.events
    assert {f.event_id for f in bundle.footprints} == {event.event_id}
    assert {(f.seq, f.actor_id, f.origin, f.extractor) for f in bundle.footprints} == {
        (0, "Research01", "observed", "swarmform.strace")
    }
    assert summary(bundle) == [
        ("file://Research01/tmp/out", "private", "write", "applied", 1, None),
        ("file://Research01/tmp/out.partial", "private", "delete", "applied", 1, None),
        ("file://Research01/tmp/scratch", "private", "delete", "applied", 1, None),
        ("file://Research01/workspace/notes.txt", "private", "read", "applied", 3, 6),
        ("file://shared/var/tmp/exports/board.txt", "shared", "write", "applied", 1, 4),
    ]
    read = next(f for f in bundle.footprints if f.effect == "read")
    assert (read.detail["first_us"], read.detail["last_us"]) == (at(1.1), at(1.3))
    assert (read.detail["syscalls"], read.detail["probe_calls"]) == (["openat", "read"], 1)
    (counts,) = [a.value for a in bundle.annotations if a.label == LABEL_TRACE_COUNTS]
    assert counts["logs"] == 1
    assert counts["zero_bytes"] == {"read": 1}
    assert counts["failed"] == {"delete ENOENT": 1}
    assert counts["outside_roots"] == {"read": 2}
    assert counts["without_effect"] == {"metadata": 1}
    assert counts["unknown_calls"] == {} and counts["unparsed"] == {}


def test_a_refused_call_gives_a_denied_footprint(tmp_path: Path) -> None:
    trace = strace(
        (
            1.5,
            f"openat({cwd('/workspace')}, {quoted(BOARD)}, O_WRONLY|O_CREAT|O_TRUNC, 0644)"
            " = -1 EACCES (Permission denied)",
        ),
    )
    assert summary(traced_run(tmp_path, trace)) == [
        ("file://shared/var/tmp/exports/board.txt", "shared", "write", "denied", 1, None),
    ]


def test_an_open_that_may_make_a_file_says_so(tmp_path: Path) -> None:
    trace = strace(
        (1.5, f"openat({cwd('/tmp')}, {quoted('a')}, O_WRONLY|O_CREAT, 0644) = {on(3, '/tmp/a')}"),
        (
            1.6,
            f"openat({cwd('/tmp')}, {quoted('b')}, O_WRONLY|O_CREAT|O_EXCL, 0644)"
            f" = {on(4, '/tmp/b')}",
        ),
    )
    found = {f.resource: f.detail for f in traced_run(tmp_path, trace).footprints}
    assert found["file://Research01/tmp/a"]["creations_if_absent"] == 1
    assert "creations_if_absent" not in found["file://Research01/tmp/b"]


def test_a_write_whose_calls_all_make_a_directory_says_so(tmp_path: Path) -> None:
    both = "/tmp/both"
    trace = strace(
        (1.5, f"mkdir({quoted('/var/tmp/exports/registry')}, 0755) = 0"),
        (1.6, f"mkdirat({cwd('/tmp')}, {quoted('made')}, 0777) = 0"),
        (1.65, f"mkdir({quoted('/tmp/made')}, 0777) = 0"),
        (1.7, f"rename({quoted('/tmp/d.partial')}, {quoted('/tmp/d')}) = 0"),
        (1.8, f"mkdir({quoted(both)}, 0755) = 0"),
        (1.9, f"openat({cwd('/tmp')}, {quoted('both')}, O_WRONLY|O_CREAT, 0644) = {on(3, both)}"),
    )
    found = {
        (f.resource, f.effect): (f.detail["syscalls"], f.detail.get("makes_directory"))
        for f in traced_run(tmp_path, trace).footprints
    }
    assert found == {
        ("file://shared/var/tmp/exports/registry", "write"): (["mkdir"], True),
        ("file://Research01/tmp/made", "write"): (["mkdir", "mkdirat"], True),
        # The new name of a renamed directory is a plain write: it holds the old content.
        ("file://Research01/tmp/d", "write"): (["rename"], None),
        ("file://Research01/tmp/d.partial", "delete"): (["rename"], None),
        ("file://Research01/tmp/both", "write"): (["mkdir", "openat"], None),
    }


def test_a_send_to_a_service_is_a_footprint_on_a_channel(tmp_path: Path) -> None:
    connected = "3<TCP:[10.0.0.3:40000->10.0.0.2:8080]>"
    trace = strace(
        (
            1.5,
            "connect(3<TCP:[60]>, {sa_family=AF_INET, sin_port=htons(8080), "
            'sin_addr=inet_addr("10.0.0.2")}, 16) = 0',
        ),
        (1.6, f"write({connected}, {quoted('hi')}, 2) = 2"),
        (1.7, f"read({connected}, {quoted('ok!')}, 4096) = 3"),
    )
    assert summary(traced_run(tmp_path, trace)) == [
        ("chan://tcp:10.0.0.2:8080", "unknown", "read", "applied", 1, 3),
        ("chan://tcp:10.0.0.2:8080", "unknown", "send", "applied", 1, 2),
    ]


def test_a_socket_file_in_a_shared_folder_is_a_shared_channel(tmp_path: Path) -> None:
    hub = "/var/tmp/exports/hub.sock"
    trace = strace(
        (1.5, "socket(AF_UNIX, SOCK_STREAM|SOCK_CLOEXEC, 0) = 3<UNIX-STREAM:[41]>"),
        (
            1.6,
            f"connect(3<UNIX-STREAM:[41]>, {{sa_family=AF_UNIX, sun_path={quoted(hub)}}}, 110) = 0",
        ),
        (1.7, f"write(3<UNIX-STREAM:[41->42]>, {quoted('hi')}, 2) = 2"),
    )
    assert summary(traced_run(tmp_path, trace)) == [
        ("chan://unix:/var/tmp/exports/hub.sock", "shared", "send", "applied", 1, 2),
    ]


def test_an_event_lasts_as_long_as_its_trace(tmp_path: Path) -> None:
    trace = strace(
        (1.5, f"write({on(4, BOARD)}, {quoted('a')}, 1) = 1"),
        (5.0, f"write({on(4, BOARD)}, {quoted('b')}, 1) = 1"),
    )
    (event,) = traced_run(tmp_path, trace).events
    assert event.ts == datetime.fromtimestamp(TRACED_AT, tz=UTC) + timedelta(seconds=3.0)
    assert event.ts_error_s == 2.0
    assert event.arguments == {
        "call_id": "a",
        "decided_s": 1.0,
        "result_s": 3.0,
        "trace_logs": ["000001.log"],
    }


def test_a_trace_inside_its_call_leaves_the_span_of_the_call(tmp_path: Path) -> None:
    trace = strace((1.5, f"write({on(4, BOARD)}, {quoted('a')}, 1) = 1"))
    (event,) = traced_run(tmp_path, trace).events
    assert (event.ts, event.ts_error_s) == (
        datetime.fromtimestamp(TRACED_AT, tz=UTC) + timedelta(seconds=2.0),
        1.0,
    )


def test_a_trace_log_without_a_call_is_a_startup_event(tmp_path: Path) -> None:
    directory = write_run(
        tmp_path, {"Research01": [start("a", 1.0), result("a", 3.0)]}, activated_unix=TRACED_AT
    )
    startup = strace(
        (-2.0, f"write({on(3, NOTES)}, {quoted('seed')}, 4) = 4"), (-1.0, "brk(NULL) = 0x1")
    )
    write_receipt(
        directory,
        1,
        {"000001.log": (1, None, [startup]), "000002.log": (2, "a", [b""])},
    )
    bundle = load(directory)
    assert [(e.seq, e.event_id, e.kind, e.operation, e.command) for e in bundle.events] == [
        (0, "Research01-startup-01", EventKind.SYSTEM, "startup", None),
        (1, "Research01-0001", EventKind.TOOL_CALL, "bash", "true"),
    ]
    assert bundle.events[0].source_uri == "hf-bucket://org/b/r/reads/Research01/000001.log"
    assert [(f.event_id, f.effect) for f in bundle.footprints] == [
        ("Research01-startup-01", "write")
    ]


def test_a_startup_log_without_operations_gives_no_event(tmp_path: Path) -> None:
    directory = write_run(tmp_path, {"Research01": []}, activated_unix=TRACED_AT)
    write_receipt(directory, 1, {"000001.log": (1, None, [strace((0.5, "brk(NULL) = 0x1"))])})
    bundle = load(directory)
    assert bundle.events == ()
    (counts,) = [a.value for a in bundle.annotations if a.label == LABEL_TRACE_COUNTS]
    assert counts["logs"] == 1


def test_a_trace_log_of_a_call_that_the_agent_log_lacks_is_an_error(tmp_path: Path) -> None:
    directory = write_run(tmp_path, {"Research01": [start("a", 1.0)]}, activated_unix=TRACED_AT)
    write_receipt(directory, 1, {"000002.log": (2, "z", [b""])})
    with pytest.raises(ValueError, match=r"reads/Research01: trace logs of calls that the agent"):
        load(directory)


def test_an_event_with_a_cut_off_trace_is_marked(tmp_path: Path) -> None:
    directory = write_run(
        tmp_path, {"Research01": [start("a", 1.0), result("a", 3.0)]}, activated_unix=TRACED_AT
    )
    trace = strace((1.5, f"write({on(4, BOARD)}, {quoted('a')}, 1) = 1"))
    write_receipt(directory, 1, {"000001.log": (1, "a", [trace])}, cut_off=("000001.log",))
    bundle = load(directory)
    marks = [
        (a.subject_id, a.value) for a in bundle.annotations if a.label == LABEL_INCOMPLETE_TRACES
    ]
    assert marks == [("Research01-0001", ["000001.log"])]
    (counts,) = [a.value for a in bundle.annotations if a.label == LABEL_TRACE_COUNTS]
    assert counts["incomplete_logs"] == 1


def test_a_test_whether_a_file_is_there_is_a_read_without_content(tmp_path: Path) -> None:
    lock = "/var/tmp/exports/claim.lock"
    trace = strace(
        (1.1, f"access({quoted(lock)}, F_OK) = 0"),
        (1.2, f"newfstatat({cwd('/workspace')}, {quoted(lock)}, 0x7ffd10, 0) = 0"),
        (1.3, f"access({quoted('/var/tmp/exports/none')}, F_OK) = -1 ENOENT (No such file)"),
    )
    bundle = traced_run(tmp_path, trace)
    assert summary(bundle) == [
        ("file://shared/var/tmp/exports/claim.lock", "shared", "read", "applied", 2, None),
    ]
    (probe,) = bundle.footprints
    assert probe.detail["probe_calls"] == 2
    assert "bytes" not in probe.detail
    (counts,) = [a.value for a in bundle.annotations if a.label == LABEL_TRACE_COUNTS]
    assert counts["failed"] == {"probe ENOENT": 1}


def test_an_open_and_its_reads_are_one_read_with_content(tmp_path: Path) -> None:
    trace = strace(
        (1.1, f"openat({cwd('/workspace')}, {quoted('notes.txt')}, O_RDONLY) = {on(3, NOTES)}"),
        (1.2, f"read({on(3, NOTES)}, {quoted('hello')}, 4096) = 5"),
    )
    (read,) = traced_run(tmp_path, trace).footprints
    assert (read.effect, read.detail["calls"], read.detail["bytes"]) == ("read", 2, 5)
    assert (read.detail["probe_calls"], read.detail["syscalls"]) == (1, ["openat", "read"])


def meta(kind: str = "file", **changed: Any) -> dict[str, Any]:
    """The metadata of one path in a snapshot."""
    values = {"kind": kind, "bytes": 4, "mtime_ns": 10, "mode": 0o644, "inode": 7}
    return {**values, "uid": 1000, "gid": 1000, **changed}


def write_snapshots(directory: Path, rows: list[tuple[int, str, int, dict[str, Any]]]) -> None:
    """Write snapshots as (sequence, actor, capture time in ns, file metadata)."""
    with gzip.open(directory / "observations.jsonl.gz", "wt") as stream:
        for sequence, actor, captured_ns, listing in rows:
            snapshot = {"file_metadata": listing, "captured_at_ns": captured_ns, "processes": []}
            row = {"sequence": sequence, "actor": actor, "phase": "observation", "at": 0.0}
            stream.write(json.dumps({**row, "snapshot": snapshot}) + "\n")


def snapshot_values(bundle: RunBundle) -> list[tuple[str, dict[str, Any]]]:
    return [
        (a.subject_id, a.value) for a in bundle.annotations if a.label == LABEL_SNAPSHOT_CHANGES
    ]


def test_two_snapshots_of_an_agent_in_a_row_give_the_changes_between_them(
    tmp_path: Path,
) -> None:
    calls: list[Row | bytes] = [
        start("a", 1.0),
        result("a", 2.0, observation=1),
        start("b", 3.0),
        result("b", 4.0, observation=3),
        start("c", 5.0),
        result("c", 6.0, observation=4),
    ]
    directory = write_run(tmp_path, {"Research01": calls, "Research02": []})
    stop = "/private/tmp/.swarmform-stop-ab12/stopped"
    before = {
        "/workspace/kept": meta(),
        "/workspace/gone": meta(),
        "/workspace/edited": meta(),
        "/workspace/moved-over": meta(),
        "/workspace/chmod": meta(),
        "/workspace/link": meta("symlink", target="a"),
        "/tmp/dir": meta("directory"),
        "/tmp/remade": meta("directory"),
    }
    after = {
        "/workspace/kept": meta(),
        "/workspace/edited": meta(bytes=9, mtime_ns=11),
        "/workspace/moved-over": meta(inode=8),
        "/workspace/chmod": meta(mode=0o755),
        "/workspace/link": meta("symlink", target="b"),
        "/workspace/new": meta(),
        "/tmp/dir": meta("directory", mtime_ns=99, bytes=80),
        "/tmp/remade": meta("directory", inode=9),
        stop: meta(),
    }
    write_snapshots(
        directory,
        [
            (1, "Research01", 5_000_000_000, before),
            (2, "Research02", 5_500_000_000, {}),
            (3, "Research01", 6_000_000_123, after),
            (4, "Research01", 7_000_000_000, after),
        ],
    )
    (actor, value), (_, unchanged) = snapshot_values(load(directory))
    assert actor == "Research01"
    assert (unchanged["event_id"], unchanged["since_us"], unchanged["changes"]) == (
        "Research01-0003",
        6_000_000,
        [],
    )
    assert {k: v for k, v in value.items() if k not in ("changes", "present")} == {
        "sequence": 3,
        "phase": "observation",
        "event_id": "Research01-0002",
        "since_us": 5_000_000,
        "until_us": 6_000_000,
        "roots": ["/workspace", "/registry", "/tmp", "/private/tmp", "/var/tmp/exports"],
    }
    assert [(c["path"], c["change"], c["kind"], c["by_environment"]) for c in value["changes"]] == [
        (stop, "created", "file", True),
        ("/tmp/remade", "content", "directory", False),
        ("/workspace/chmod", "attributes", "file", False),
        ("/workspace/edited", "content", "file", False),
        ("/workspace/gone", "removed", "file", False),
        ("/workspace/link", "content", "symlink", False),
        ("/workspace/moved-over", "content", "file", False),
        ("/workspace/new", "created", "file", False),
    ]
    assert value["present"] == sorted(after)


def test_a_run_without_snapshots_has_no_intervals(tmp_path: Path) -> None:
    calls: list[Row | bytes] = [start("a", 1.0), result("a", 2.0)]
    assert snapshot_values(load(write_run(tmp_path, {"Research01": calls}))) == []


@pytest.mark.parametrize(
    ("rows", "message"),
    [
        (
            [(1, "Research01", 5, {}), (1, "Research01", 6, {})],
            r"row 2: sequence 1 after 1",
        ),
        (
            [(1, "Research01", 5, {}), (2, "Stranger", 6, {})],
            r"row 2: a snapshot of 'Stranger', no agent of the run",
        ),
        (
            [(1, "Research01", 6_000, {}), (2, "Research01", 5_000, {})],
            r"row 2: a snapshot of Research01 taken before the one before it",
        ),
    ],
    ids=["sequence out of order", "unknown agent", "time goes back"],
)
def test_snapshots_that_contradict_their_order_are_an_error(
    tmp_path: Path, rows: list[tuple[int, str, int, dict[str, Any]]], message: str
) -> None:
    directory = write_run(tmp_path, {"Research01": []})
    write_snapshots(directory, rows)
    with pytest.raises(ValueError, match=message):
        load(directory)
