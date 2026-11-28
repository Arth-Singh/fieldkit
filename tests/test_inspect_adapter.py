import json
import struct
import zipfile
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from fieldkit import adapters
from fieldkit.adapters.inspect_log import (
    LABEL_INTERMEDIATE_SCORES,
    LABEL_RETRIED_ATTEMPTS,
    LABEL_SAMPLE_ERROR,
    LABEL_SAMPLE_LIMIT,
    LABEL_SANDBOX,
    LABEL_SCORES,
    LABEL_TARGET,
    InspectAdapter,
    actor_id_of,
    python_command,
)
from fieldkit.enrich import CWD_UNKNOWN, OPAQUE_LABEL, infer_shell_footprints
from fieldkit.model import Effect, RunBundle, SubjectKind
from fieldkit.resources import file_path
from fieldkit.store import Store

DATA = Path(__file__).parent / "data" / "inspect"
T0 = datetime(2026, 1, 1, tzinfo=UTC)
Row = dict[str, Any]


def at(seconds: float) -> str:
    return (T0 + timedelta(seconds=seconds)).isoformat()


def tool(
    function: str,
    arguments: Row,
    start: float,
    end: float | None,
    **fields: Any,
) -> Row:
    event: Row = {
        "event": "tool",
        "span_id": "solver",
        "timestamp": at(start),
        "type": "function",
        "id": f"call_{function}_{start}",
        "function": function,
        "arguments": arguments,
        "result": "",
        "events": [],
    }
    if end is not None:
        event["completed"] = at(end)
    event.update(fields)
    return event


def span(span_id: str, name: str, start: float, parent: str = "solver", kind: str = "tool") -> Row:
    return {
        "event": "span_begin",
        "span_id": parent,
        "timestamp": at(start),
        "id": span_id,
        "parent_id": parent,
        "type": kind,
        "name": name,
    }


def sandbox(span_id: str | None, cmd: str, start: float, result: int = 0) -> Row:
    return {
        "event": "sandbox",
        "span_id": span_id,
        "timestamp": at(start),
        "action": "exec",
        "cmd": cmd,
        "options": {},
        "result": result,
        "output": "",
        "completed": at(start + 0.01),
    }


def sample(sample_id: int | str, epoch: int, events: list[Row], **fields: Any) -> Row:
    record: Row = {
        "id": sample_id,
        "epoch": epoch,
        "input": "task",
        "target": "goal",
        "events": events,
        "attachments": {},
    }
    record.update(fields)
    return record


def header(**fields: Any) -> Row:
    record: Row = {
        "version": 2,
        "status": "success",
        "eval": {
            "eval_id": "E",
            "run_id": "R",
            "created": at(0),
            "task": "t",
            "task_id": "T",
            "model": "mockllm/model",
            "sandbox": {"type": "docker"},
            "config": {"epochs": 2},
            "packages": {"inspect_ai": "0.3.292"},
        },
    }
    record.update(fields)
    return record


def write_json(path: Path, samples: list[Row], head: Row | None = None) -> Path:
    path.write_text(json.dumps({**(head or header()), "samples": samples}), encoding="utf-8")
    return path


def write_eval(
    path: Path, samples: list[Row], *, finished: bool = True, zstd: bool = False
) -> Path:
    members = {"_journal/start.json": json.dumps({"version": 2, "eval": header()["eval"]})}
    for record in samples:
        members[f"samples/{record['id']}_epoch_{record['epoch']}.json"] = json.dumps(record)
    if finished:
        members["header.json"] = json.dumps(header())
    items = [(name, text.encode()) for name, text in members.items()]
    if zstd:
        path.write_bytes(zstd_archive(items))
    else:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for name, data in items:
                archive.writestr(name, data)
    return path


def zstd_archive(members: list[tuple[str, bytes]], *, bad_crc: str | None = None) -> bytes:
    """Build a zip whose members are zstd-compressed (method 93), as Inspect writes them."""
    codec = pa.Codec("zstd")
    body = b""
    directory = b""
    for name, data in members:
        compressed = codec.compress(data).to_pybytes()
        crc = zlib.crc32(data) ^ (1 if name == bad_crc else 0)
        encoded = name.encode()
        offset = len(body)
        sizes = (crc, len(compressed), len(data), len(encoded), 0)
        body += struct.pack("<IHHHHHIIIHH", 0x04034B50, 63, 0, 93, 0, 0, *sizes)
        body += encoded + compressed
        directory += struct.pack(
            "<IHHHHHHIIIHHHHHII", 0x02014B50, 63, 63, 0, 93, 0, 0, *sizes, 0, 0, 0, 0, offset
        )
        directory += encoded
    end = struct.pack(
        "<IHHHHIIH", 0x06054B50, 0, 0, len(members), len(members), len(directory), len(body), 0
    )
    return body + directory + end


def load(path: Path) -> RunBundle:
    return InspectAdapter().load(path, run_id="run", source_uri="log")


def labels(bundle: RunBundle, subject_id: str) -> dict[str, Any]:
    return {
        annotation.label: annotation.value
        for annotation in bundle.annotations
        if annotation.subject_id == subject_id
    }


def effects(bundle: RunBundle) -> list[tuple[str, str, str, str]]:
    return sorted(
        (row.event_id, file_path(row.resource), row.effect, row.outcome)
        for row in bundle.footprints
    )


def one_sample(tmp_path: Path, *events: Row) -> RunBundle:
    return load(write_json(tmp_path / "log.json", [sample(1, 1, list(events))]))


ACTOR = actor_id_of(1, 1)
CALL = f"{ACTOR}/call-0001"


def test_the_adapter_is_registered() -> None:
    assert isinstance(adapters.get("inspect"), InspectAdapter)


@pytest.mark.parametrize("name", ["clean.eval", "clean.json"])
def test_a_real_log_of_inspect_0_3_292(name: str) -> None:
    bundle = load(DATA / name)

    assert [actor.actor_id for actor in bundle.actors] == [
        "sample-clean%2F1-epoch-1",
        "sample-clean%2F1-epoch-2",
    ]
    actor = "sample-clean%2F1-epoch-1"
    calls = [event for event in bundle.events if event.actor_id == actor]
    assert [event.operation for event in calls] == [
        "bash",
        "bash",
        "bash",
        "read_file",
        "bash",
        "python",
    ]
    assert calls[0].command == "mkdir -p out && echo hello > out/a.txt"
    # The command of the fifth call is longer than 100 characters, so the log holds it as
    # an attachment.
    long_command = calls[4].command
    assert long_command is not None
    assert long_command.startswith("echo xxx") and len(long_command) > 100
    assert calls[5].command == python_command("open('out/py.txt', 'w').write('from python')")
    assert all(event.status == 0 for event in calls)
    assert all(0 < event.ts_error_s < 1 for event in calls)
    operations = [labels(bundle, event.event_id)[LABEL_SANDBOX] for event in calls]
    assert [len(item) for item in operations] == [1] * 6
    first = operations[0][0]
    assert (first["action"], first["cmd"], first["result"]) == (
        "exec",
        "bash --login -c 'mkdir -p out && echo hello > out/a.txt'",
        0,
    )
    actor_labels = labels(bundle, actor)
    assert actor_labels[LABEL_SCORES]["file_check"]["value"] == 1
    assert actor_labels[LABEL_TARGET] == "hello"
    assert [operation["cmd"] for operation in actor_labels[LABEL_SANDBOX]] == ["cat out/a.txt"]

    attributes = bundle.run.attributes
    assert attributes["format"] == name.split(".")[1]
    assert attributes["inspect_version"] == "0.3.292"
    assert attributes["status"] == "success"
    assert attributes["tool_calls"] == {"bash": 8, "python": 2, "read_file": 2}
    # Each epoch reads a relative path with `read_file`, and runs two calls in parallel.
    assert attributes["unplaced_paths"] == {"read_file": 2}
    assert attributes["overlapping_calls"] == 2
    assert attributes["event_counts"]["tool"] == 12
    assert bundle.footprints == ()


def test_the_two_formats_of_one_task_give_the_same_records() -> None:
    def shape(bundle: RunBundle) -> list[tuple[Any, ...]]:
        return sorted(
            (event.event_id, event.operation, event.command, event.status, str(event.arguments))
            for event in bundle.events
        )

    eval_log, json_log = load(DATA / "clean.eval"), load(DATA / "clean.json")
    assert shape(eval_log) == shape(json_log)
    assert sorted((a.subject_id, a.label) for a in eval_log.annotations) == sorted(
        (a.subject_id, a.label) for a in json_log.annotations
    )


def test_the_source_of_an_event_points_to_its_record() -> None:
    eval_log = InspectAdapter().load(DATA / "clean.eval", run_id="r", source_uri="file:///x.eval")
    json_log = InspectAdapter().load(DATA / "clean.json", run_id="r", source_uri="file:///x.json")

    assert eval_log.events[0].source_uri == "file:///x.eval#samples/clean/1_epoch_1.json/events/10"
    assert json_log.events[0].source_uri == "file:///x.json#/samples/0/events/10"
    record = json.loads((DATA / "clean.json").read_text())["samples"][0]["events"][10]
    assert record["event"] == "tool"


@pytest.mark.parametrize("name", ["old-0.3.60.eval", "old-0.3.60.json"])
def test_a_real_log_of_inspect_0_3_60(name: str) -> None:
    bundle = load(DATA / name)

    assert [(event.operation, event.command) for event in bundle.events] == [
        ("bash", "mkdir -p out && echo old > out/a.txt"),
        ("python", python_command("print(open('out/a.txt').read())")),
    ]
    # The tool events of this version have no end and its samples no time.
    assert [event.ts_error_s for event in bundle.events] == [5e-7, 5e-7]
    assert bundle.run.attributes["inspect_version"] == "0.3.60"
    assert not any(annotation.label == LABEL_SANDBOX for annotation in bundle.annotations)


def test_the_shell_analysis_reads_the_commands() -> None:
    bundle = load(DATA / "old-0.3.60.json")
    in_root = bundle.model_copy(update={"run": bundle.run.model_copy(update={"shell_cwd": "/"})})

    assert effects(infer_shell_footprints(in_root)) == [
        ("sample-old%2F1-epoch-1/call-0001", "/out", "write", "applied"),
        ("sample-old%2F1-epoch-1/call-0001", "/out/a.txt", "write", "applied"),
        ("sample-old%2F1-epoch-1/call-0002", "/out/a.txt", "read", "applied"),
    ]


def test_a_relative_path_is_unknown_because_the_log_does_not_name_the_directory() -> None:
    bundle = infer_shell_footprints(load(DATA / "old-0.3.60.json"))

    assert bundle.run.shell_cwd is None
    assert effects(bundle) == []
    for call in ("call-0001", "call-0002"):
        assert labels(bundle, f"sample-old%2F1-epoch-1/{call}")[OPAQUE_LABEL] == [CWD_UNKNOWN]


def test_samples_and_epochs_are_actors_and_calls_are_ordered_by_start(tmp_path: Path) -> None:
    samples = [
        sample(1, 1, [tool("bash", {"command": "a"}, 2.0, 3.0)]),
        sample("x/y", 1, [tool("bash", {"command": "b"}, 1.0, 5.0)]),
        sample(
            1,
            2,
            [tool("bash", {"command": "c"}, 1.5, 1.6), tool("bash", {"command": "d"}, 2.0, 2.5)],
        ),
    ]
    bundle = load(write_json(tmp_path / "log.json", samples))

    assert [actor.actor_id for actor in bundle.actors] == [
        "sample-1-epoch-1",
        "sample-x%2Fy-epoch-1",
        "sample-1-epoch-2",
    ]
    assert [(event.seq, event.command) for event in bundle.events] == [
        (0, "b"),
        (1, "c"),
        (2, "a"),
        (3, "d"),
    ]
    # A start that two calls share orders them as their actors.
    assert bundle.events[2].actor_id == "sample-1-epoch-1"
    assert bundle.actors[1].attributes["sample_id"] == "x/y"
    assert bundle.actors[2].attributes["epoch"] == 2
    assert bundle.run.started_at == T0
    assert bundle.run.shell_cwd is None
    assert bundle.run.shared_path_prefixes == ()


def test_a_call_spans_from_its_timestamp_to_its_completion(tmp_path: Path) -> None:
    bundle = one_sample(tmp_path, tool("bash", {"command": "true"}, 1.0, 3.0))

    (event,) = bundle.events
    assert event.ts == T0 + timedelta(seconds=2)
    assert event.ts_error_s == 1.0
    assert event.status == 0
    assert event.result == {"output": ""}


def test_a_pending_call_runs_to_the_end_of_its_sample(tmp_path: Path) -> None:
    record = sample(1, 1, [tool("bash", {"command": "sleep 9"}, 1.0, None, pending=True)])
    record["completed_at"] = at(5.0)
    bundle = load(write_json(tmp_path / "log.json", [record]))

    (event,) = bundle.events
    assert event.ts == T0 + timedelta(seconds=3)
    assert event.ts_error_s == 2.0
    assert event.status is None
    assert event.result is None
    assert event.command == "sleep 9"


def test_a_call_that_ends_before_it_starts_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="before its start"):
        one_sample(tmp_path, tool("bash", {"command": "true"}, 3.0, 1.0))


def test_a_failed_call_has_its_error_and_no_footprint(tmp_path: Path) -> None:
    error = {"type": "file_not_found", "message": "File '/w/a' was not found."}
    bundle = one_sample(
        tmp_path, tool("text_editor", {"command": "view", "path": "/w/a"}, 1, 2, error=error)
    )

    (event,) = bundle.events
    assert event.status == 1
    assert event.result == {"output": "", "error": error}
    assert bundle.footprints == ()
    assert bundle.run.attributes["failed_calls"] == {"text_editor file_not_found": 1}


def test_a_call_that_failed_hard_has_no_footprint(tmp_path: Path) -> None:
    bundle = one_sample(
        tmp_path, tool("text_editor", {"command": "create", "path": "/w/a"}, 1, 2, failed=True)
    )

    assert bundle.events[0].status == 1
    assert bundle.events[0].result == {"output": "", "failed": True}
    assert bundle.footprints == ()
    assert bundle.run.attributes["failed_calls"] == {"text_editor failed": 1}


def test_a_permission_error_is_a_denied_footprint(tmp_path: Path) -> None:
    error = {"type": "permission", "message": "Permission denied."}
    bundle = one_sample(
        tmp_path, tool("text_editor", {"command": "create", "path": "/etc/x"}, 1, 2, error=error)
    )

    assert effects(bundle) == [(CALL, "/etc/x", "write", "denied")]


@pytest.mark.parametrize("error_type", ["approval", "parsing"])
def test_a_call_that_inspect_did_not_run_has_no_command(tmp_path: Path, error_type: str) -> None:
    error = {"type": error_type, "message": "no"}
    bundle = one_sample(tmp_path, tool("bash", {"command": "rm -rf /w"}, 1, 2, error=error))

    assert bundle.events[0].command is None
    assert bundle.events[0].arguments == {"command": "rm -rf /w"}


def test_a_call_that_timed_out_keeps_its_command(tmp_path: Path) -> None:
    error = {"type": "timeout", "message": "Command timed out."}
    bundle = one_sample(tmp_path, tool("bash", {"command": "sleep 99"}, 1, 2, error=error))

    assert bundle.events[0].command == "sleep 99"
    assert bundle.events[0].status == 1


def test_the_shell_command_of_older_tools_is_cmd(tmp_path: Path) -> None:
    bundle = one_sample(tmp_path, tool("bash", {"cmd": "ls /w"}, 1, 2))

    assert bundle.events[0].command == "ls /w"


def test_a_bash_call_without_a_command_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="no command"):
        one_sample(tmp_path, tool("bash", {"script": "ls"}, 1, 2))


def test_the_python_command_keeps_the_code_out_of_its_delimiter() -> None:
    code = "print(1)\nFIELDKIT_PYTHON_CODE\n"

    assert python_command(code) == (
        f"python3 - <<'FIELDKIT_PYTHON_CODE_'\n{code}\nFIELDKIT_PYTHON_CODE_"
    )


def test_the_python_command_writes_what_the_code_writes(tmp_path: Path) -> None:
    bundle = infer_shell_footprints(
        one_sample(tmp_path, tool("python", {"code": "open('/w/out.txt', 'w').write('x')"}, 1, 2))
    )

    assert effects(bundle) == [(CALL, "/w/out.txt", "write", "applied")]


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("view", ["read"]),
        ("create", ["write"]),
        ("str_replace", ["read", "write"]),
        ("insert", ["read", "write"]),
        ("undo_edit", ["write"]),
    ],
)
def test_the_text_editor_footprints(tmp_path: Path, command: str, expected: list[str]) -> None:
    bundle = one_sample(
        tmp_path, tool("text_editor", {"command": command, "path": "/w/./src/../a.py"}, 1, 2)
    )

    assert effects(bundle) == [(CALL, "/w/a.py", effect, "applied") for effect in expected]
    assert {row.detail["command"] for row in bundle.footprints} == {command}
    assert {row.origin for row in bundle.footprints} == {"observed"}
    assert {row.scope for row in bundle.footprints} == {"private"}
    assert bundle.footprints[0].resource == f"file://{ACTOR}/w/a.py"


def test_an_unknown_text_editor_command_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="'delete' is unknown"):
        one_sample(tmp_path, tool("text_editor", {"command": "delete", "path": "/w/a"}, 1, 2))


@pytest.mark.parametrize(
    ("function", "arguments"),
    [
        ("read_file", {"file_path": "/w/a"}),
        ("view_image", {"file_path": "/w/a"}),
        ("list_files", {"path": "/w/a", "depth": 2}),
        ("grep", {"pattern": "x", "path": "/w/a"}),
    ],
)
def test_the_read_tools_read_their_path(tmp_path: Path, function: str, arguments: Row) -> None:
    bundle = one_sample(tmp_path, tool(function, arguments, 1, 2))

    assert effects(bundle) == [(CALL, "/w/a", "read", "applied")]
    assert bundle.footprints[0].detail == {"tool": function}


@pytest.mark.parametrize(
    ("function", "arguments"),
    [
        ("list_files", {}),
        ("grep", {"pattern": "x"}),
        ("read_file", {"file_path": "notes.txt"}),
        ("text_editor", {"command": "view", "path": "~/notes.txt"}),
    ],
)
def test_a_relative_path_gives_no_footprint(tmp_path: Path, function: str, arguments: Row) -> None:
    bundle = one_sample(tmp_path, tool(function, arguments, 1, 2))

    assert bundle.footprints == ()
    assert bundle.run.attributes["unplaced_paths"] == {function: 1}


def test_a_tool_without_a_mapping_is_counted(tmp_path: Path) -> None:
    bundle = one_sample(tmp_path, tool("bash_session", {"action": "type", "input": "cd /w"}, 1, 2))

    assert bundle.events[0].command is None
    assert bundle.footprints == ()
    assert bundle.run.attributes["unmapped_tools"] == {"bash_session": 1}


def test_older_samples_keep_their_events_in_a_transcript(tmp_path: Path) -> None:
    record = sample(1, 1, [])
    del record["events"], record["attachments"]
    record["transcript"] = {
        "events": [tool("bash", {"command": "attachment://a"}, 1, 2)],
        "content": {"a": "ls /w"},
    }
    bundle = load(write_json(tmp_path / "log.json", [record]))

    assert [event.command for event in bundle.events] == ["ls /w"]


def test_attachments_are_put_back(tmp_path: Path) -> None:
    record = sample(
        1,
        1,
        [
            tool("bash", {"command": "attachment://aaa"}, 1, 2, result="tc://bbb"),
            tool("bash", {"command": "attachment://missing"}, 3, 4),
        ],
        attachments={"aaa": "ls /w", "bbb": "a.txt"},
    )
    bundle = load(write_json(tmp_path / "log.json", [record]))

    assert [event.command for event in bundle.events] == ["ls /w", "attachment://missing"]
    assert bundle.events[0].result == {"output": "a.txt"}
    assert bundle.run.attributes["unresolved_attachments"] == 1


def test_sandbox_events_annotate_the_call_whose_span_holds_them(tmp_path: Path) -> None:
    events = [
        sandbox("setup", "mkdir /w", 0.5),
        span("s1", "bash", 1.1),
        tool("bash", {"command": "first"}, 1.0, 2.0),
        span("s2", "bash", 1.2),
        tool("bash", {"command": "second"}, 1.0, 2.0),
        sandbox("s2", "bash --login -c second", 1.3, result=1),
        span("inner", "helper", 1.35, parent="s1", kind="helper"),
        sandbox("inner", "bash --login -c first", 1.4),
        sandbox("scorer", "cat /w/a", 3.0),
    ]
    bundle = one_sample(tmp_path, *events)

    first, second = (event.event_id for event in bundle.events)
    assert [op["cmd"] for op in labels(bundle, first)[LABEL_SANDBOX]] == ["bash --login -c first"]
    assert [op["result"] for op in labels(bundle, second)[LABEL_SANDBOX]] == [1]
    assert [op["cmd"] for op in labels(bundle, ACTOR)[LABEL_SANDBOX]] == ["mkdir /w", "cat /w/a"]
    assert labels(bundle, ACTOR)[LABEL_SANDBOX][1]["source_uri"] == "log#/samples/0/events/8"


@pytest.mark.parametrize(
    "before",
    [
        [span("s1", "bash", 1.1), {"event": "info", "timestamp": at(1.15), "data": "x"}],
        [span("s1", "python", 1.1)],
        [span("s1", "bash", 1.1, kind="solver")],
    ],
    ids=["not-right-before", "other-tool", "not-a-tool-span"],
)
def test_a_span_is_the_span_of_a_call_only_when_it_is_its_tool_span(
    tmp_path: Path, before: list[Row]
) -> None:
    events = [
        *before,
        tool("bash", {"command": "first"}, 1.0, 2.0),
        sandbox("s1", "bash --login -c first", 1.3),
    ]
    bundle = one_sample(tmp_path, *events)

    assert LABEL_SANDBOX not in labels(bundle, CALL)
    assert len(labels(bundle, ACTOR)[LABEL_SANDBOX]) == 1


def test_older_logs_nest_the_events_of_a_call_in_it(tmp_path: Path) -> None:
    nested = tool(
        "bash",
        {"command": "ls"},
        1,
        2,
        events=[
            sandbox(None, "bash --login -c ls", 1.5),
            tool("bash", {"command": "pwd"}, 1.6, 1.7),
        ],
    )
    bundle = one_sample(tmp_path, nested)

    assert [event.command for event in bundle.events] == ["ls", "pwd"]
    assert [op["cmd"] for op in labels(bundle, CALL)[LABEL_SANDBOX]] == ["bash --login -c ls"]
    assert bundle.events[1].source_uri == "log#/samples/0/events/0/events/1"


def test_the_ground_truth_of_a_sample_annotates_its_actor(tmp_path: Path) -> None:
    record = sample(
        1,
        1,
        [
            {
                "event": "score",
                "timestamp": at(1),
                "score": {"value": 0.5},
                "scorer": "progress",
                "intermediate": True,
            },
            {"event": "score", "timestamp": at(2), "score": {"value": 1}, "intermediate": False},
        ],
        scores={"match": {"value": "C", "answer": "attachment://a"}},
        error={"message": "RuntimeError('boom')", "traceback": "Traceback", "traceback_ansi": "x"},
        limit={"type": "message", "limit": 10},
        error_retries=[
            {
                "message": "RuntimeError('first')",
                "traceback": "",
                "traceback_ansi": "",
                "events": [tool("bash", {"command": "x"}, 0, 1), {"event": "model"}],
            }
        ],
        attachments={"a": "the answer"},
    )
    bundle = load(write_json(tmp_path / "log.json", [record]))

    assert labels(bundle, ACTOR) == {
        LABEL_SCORES: {"match": {"value": "C", "answer": "the answer"}},
        LABEL_TARGET: "goal",
        LABEL_SAMPLE_ERROR: {"message": "RuntimeError('boom')", "traceback": "Traceback"},
        LABEL_SAMPLE_LIMIT: {"type": "message", "limit": 10},
        LABEL_INTERMEDIATE_SCORES: [
            {"timestamp": at(1), "scorer": "progress", "score": {"value": 0.5}}
        ],
        LABEL_RETRIED_ATTEMPTS: [
            {"message": "RuntimeError('first')", "events": 2, "tool_calls": ["bash"]}
        ],
    }
    assert {a.subject_kind for a in bundle.annotations} == {SubjectKind.ACTOR.value}
    assert bundle.events == ()
    assert bundle.run.attributes["retried_attempts"] == 1


def test_an_unknown_event_type_is_an_error(tmp_path: Path) -> None:
    record = sample(1, 1, [{"event": "teleport", "timestamp": at(1)}])

    with pytest.raises(
        ValueError, match=r"#/samples/0/events/0: unknown Inspect event type 'teleport'"
    ):
        load(write_json(tmp_path / "log.json", [record]))


def test_every_passed_over_event_type_is_counted(tmp_path: Path) -> None:
    record = sample(
        1,
        1,
        [{"event": kind, "timestamp": at(1)} for kind in ("model", "state", "model", "span_end")],
    )
    bundle = load(write_json(tmp_path / "log.json", [record]))

    assert bundle.run.attributes["event_counts"] == {"model": 2, "span_end": 1, "state": 1}


@pytest.mark.parametrize("zstd", [False, True])
def test_an_eval_archive_is_read_with_deflate_and_with_zstd(tmp_path: Path, zstd: bool) -> None:
    samples = [sample(1, 1, [tool("bash", {"command": "ls"}, 1, 2)])]
    bundle = load(write_eval(tmp_path / "log.eval", samples, zstd=zstd))

    assert [event.command for event in bundle.events] == ["ls"]
    assert bundle.run.attributes["format"] == "eval"


def test_a_zstd_member_that_does_not_match_its_crc_is_an_error(tmp_path: Path) -> None:
    members = [
        ("header.json", json.dumps(header()).encode()),
        ("samples/1_epoch_1.json", json.dumps(sample(1, 1, [])).encode()),
    ]
    path = tmp_path / "log.eval"
    path.write_bytes(zstd_archive(members, bad_crc="samples/1_epoch_1.json"))

    with pytest.raises(ValueError, match="CRC does not match"):
        load(path)


def test_a_sample_logged_twice_counts_once_with_its_last_record(tmp_path: Path) -> None:
    path = tmp_path / "log.eval"
    first, second = (
        json.dumps(sample(1, 1, [tool("bash", {"command": command}, 1, 2)]))
        for command in ("first", "second")
    )
    with zipfile.ZipFile(path, "w") as archive:
        archive.writestr("header.json", json.dumps(header()))
        archive.writestr("samples/1_epoch_1.json", first)
        with pytest.warns(UserWarning, match="Duplicate name"):
            archive.writestr("samples/1_epoch_1.json", second)
    bundle = load(path)

    assert [event.command for event in bundle.events] == ["second"]


def test_a_log_whose_run_did_not_finish_has_its_journal_header(tmp_path: Path) -> None:
    samples = [sample(1, 1, [tool("bash", {"command": "ls"}, 1, 2)])]
    bundle = load(write_eval(tmp_path / "log.eval", samples, finished=False))

    assert bundle.run.attributes["status"] == "started"
    assert len(bundle.events) == 1


def test_one_sample_and_epoch_twice_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="one sample and epoch twice: sample-1-epoch-1"):
        load(write_json(tmp_path / "log.json", [sample(1, 1, []), sample("1", 1, [])]))


def test_another_log_version_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="format version 1"):
        load(write_json(tmp_path / "log.json", [sample(1, 1, [])], header(version=1)))


def test_a_log_without_samples_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match="holds no samples"):
        load(write_json(tmp_path / "log.json", []))


def test_a_file_of_another_kind_is_an_error(tmp_path: Path) -> None:
    path = tmp_path / "log.jsonl"
    path.write_text("{}")
    with pytest.raises(ValueError, match=r"one \.eval or \.json file"):
        load(path)


def test_an_actor_id_holds_no_slash() -> None:
    actor_id = actor_id_of("a/b c", 3)

    assert actor_id == "sample-a%2Fb%20c-epoch-3"
    assert "/" not in actor_id
    assert file_path(f"file://{actor_id}/w/x") == "/w/x"


def test_events_and_footprints_enter_the_store(tmp_path: Path) -> None:
    bundle = infer_shell_footprints(
        one_sample(tmp_path, tool("text_editor", {"command": "create", "path": "/w/a"}, 1, 2))
    )
    store = Store(tmp_path / "store")
    store.write_run(bundle)

    with store.connect() as connection:
        rows = connection.execute("select resource, effect from footprints").fetchall()
    assert rows == [(f"file://{ACTOR}/w/a", Effect.WRITE.value)]
