import json
import re
import shlex
import struct
import zipfile
import zlib
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pyarrow as pa
import pytest

from fieldkit import adapters
from fieldkit.adapters.files import zip_members
from fieldkit.adapters.inspect_log import (
    EVENT_DEPTH_LIMIT,
    LABEL_INTERMEDIATE_SCORES,
    LABEL_NO_COMMAND,
    LABEL_RETRIED_ATTEMPTS,
    LABEL_SAMPLE_ERROR,
    LABEL_SAMPLE_LIMIT,
    LABEL_SANDBOX,
    LABEL_SCORES,
    LABEL_TARGET,
    TRIFRAME_WRAPPER,
    InspectAdapter,
    actor_id_of,
    python_command,
)
from fieldkit.enrich import (
    CWD_MAY_HAVE_CHANGED,
    CWD_UNKNOWN,
    OPAQUE_LABEL,
    infer_shell_footprints,
)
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


@pytest.mark.parametrize(
    ("function", "arguments"),
    [
        ("bash", {"script": "ls"}),
        ("bash", {"command": ["ls"]}),
        ("python", {"source": "print(1)"}),
        ("text_editor", {"command": "delete", "path": "/w/a"}),
        ("text_editor", {"command": "view"}),
        ("text_editor", {"command": "view", "path": ""}),
        ("read_file", {"path": "/w/a"}),
        ("read_file", {"file_path": ""}),
        ("view_image", {"image": "/w/a"}),
    ],
)
def test_a_call_with_other_arguments_is_a_call_of_another_tool(
    tmp_path: Path, function: str, arguments: Row
) -> None:
    bundle = one_sample(tmp_path, tool(function, arguments, 1, 2))

    assert bundle.events[0].command is None
    assert bundle.footprints == ()
    assert bundle.run.attributes["unmapped_tools"] == {f"{function} (other arguments)": 1}
    assert bundle.run.attributes["tool_calls"] == {function: 1}


def test_a_call_that_inspect_refused_is_not_a_call_of_another_tool(tmp_path: Path) -> None:
    error = {"type": "parsing", "message": "no command"}
    bundle = one_sample(tmp_path, tool("bash", {"script": "ls"}, 1, 2, error=error))

    assert bundle.events[0].command is None
    assert bundle.run.attributes["unmapped_tools"] == {}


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
    bundle = one_sample(tmp_path, tool("set_timeout", {"timeout": 60}, 1, 2))

    assert bundle.events[0].command is None
    assert bundle.footprints == ()
    assert bundle.run.attributes["unmapped_tools"] == {"set_timeout": 1}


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


def without(record: Row, key: str) -> Row:
    return {name: value for name, value in record.items() if name != key}


@pytest.mark.parametrize(
    ("record", "message"),
    [
        (
            sample(1, 1, [tool("bash", {"command": "ls"}, 1, 2, timestamp="soon")]),
            "#/samples/0/events/0: field timestamp must be a time as ISO 8601 text, not 'soon'",
        ),
        (
            sample(1, 1, [{**tool("bash", {"command": "ls"}, 1, 2), "function": ""}]),
            '#/samples/0/events/0: field function must have at least 1 character, not ""',
        ),
        (
            sample(1, 1, [tool("bash", ["ls"], 1, 2)]),  # type: ignore[arg-type]
            "#/samples/0/events/0: field arguments must be an object, not an array",
        ),
        (
            sample(1, 1, [tool("bash", {}, 1, 2, error={"type": ["timeout"]})]),
            "#/samples/0/events/0: field error.type must be a string, not an array",
        ),
        (
            sample(1, 1, [{"timestamp": at(1)}]),
            "#/samples/0/events/0: field event is missing",
        ),
        (
            sample(1, 1, [3]),  # type: ignore[list-item]
            "#/samples/0/events/0: the value must be an object, not a number",
        ),
        (
            sample(1, 1, [{**span("s", "bash", 1), "id": ["s"]}]),
            "#/samples/0/events/0: field id must be a string, not an array",
        ),
        (
            sample(1, 1, [without(sandbox(None, "ls", 1), "action")]),
            "#/samples/0/events/0: field action is missing",
        ),
        (
            sample(1, 1, [], completed_at="0001-01-01T00:00:00+01:00"),
            "#/samples/0: field completed_at must be a time in the years 1 to 9999 in UTC, not"
            " '0001-01-01T00:00:00+01:00'",
        ),
        (
            sample(1, 1, [], error_retries={"message": "x"}),
            "#/samples/0: field error_retries must be an array, not an object",
        ),
        (
            sample(1, 1, [], attachments={"h": 3}),
            "#/samples/0: field attachments.h must be a string, not a number",
        ),
        (
            without(sample(1, 1, []), "events") | {"transcript": {"events": None}},
            "#/samples/0: field transcript.events must be an array, not null",
        ),
    ],
)
def test_a_record_of_a_wrong_shape_names_the_file_the_record_and_the_field(
    tmp_path: Path, record: Row, message: str
) -> None:
    path = write_json(tmp_path / "log.json", [record])

    with pytest.raises(ValueError, match=f"^{re.escape(f'{path}{message}')}"):
        load(path)


@pytest.mark.parametrize(
    ("fields", "message"),
    [
        ({"created": 5}, "field eval.created must be a time as ISO 8601 text, not a number"),
        ({"model": 1}, "field eval.model must be a string, not a number"),
        ({"packages": ["x"]}, "field eval.packages must be an object, not an array"),
        ({"config": "x"}, "field eval.config must be an object, not a string"),
    ],
)
def test_a_header_of_a_wrong_shape_names_the_file_and_the_field(
    tmp_path: Path, fields: Row, message: str
) -> None:
    head = header()
    head["eval"].update(fields)
    path = write_json(tmp_path / "log.json", [sample(1, 1, [])], head)

    with pytest.raises(ValueError, match=f"^{re.escape(f'{path}: {message}')}"):
        load(path)


def test_samples_that_are_no_list_name_the_file(tmp_path: Path) -> None:
    path = tmp_path / "log.json"
    path.write_text(json.dumps({**header(), "samples": {"id": 1}}))

    with pytest.raises(ValueError, match=re.escape(f"{path}: field samples must be an array")):
        load(path)


def test_a_member_that_is_not_json_names_the_file_and_the_member(tmp_path: Path) -> None:
    path = tmp_path / "log.eval"
    with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
        archive.writestr("header.json", json.dumps(header()))
        archive.writestr("samples/1_epoch_1.json", '{"id": 1,')

    with pytest.raises(
        ValueError, match=re.escape(f"{path}#samples/1_epoch_1.json: not JSON at line 1, column 10")
    ):
        load(path)


@pytest.mark.parametrize("zstd", [False, True])
def test_an_archive_that_is_cut_off_names_the_file(tmp_path: Path, zstd: bool) -> None:
    path = write_eval(tmp_path / "log.eval", [sample(1, 1, [])], zstd=zstd)
    path.write_bytes(path.read_bytes()[:-30])

    with pytest.raises(ValueError, match=re.escape(f"{path}: not a zip archive that can be read")):
        load(path)


@pytest.mark.parametrize(
    ("zstd", "message"),
    [(False, "the member cannot be read"), (True, "the zstd data is damaged or cut off")],
)
def test_a_member_with_damaged_data_names_the_file_and_the_member(
    tmp_path: Path, zstd: bool, message: str
) -> None:
    name = "samples/1_epoch_1.json"
    record = json.dumps(sample(1, 1, [tool("bash", {"command": "ls"}, 1, 2)]))
    members = [(name, record.encode()), ("header.json", json.dumps(header()).encode())]
    path = tmp_path / "log.eval"
    if zstd:
        path.write_bytes(zstd_archive(members))
    else:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as archive:
            for member, data in members:
                archive.writestr(member, data)
    # The data of the first member starts after its local header (30 bytes) and its name.
    start = 30 + len(name) + 4
    content = bytearray(path.read_bytes())
    content[start : start + 8] = b"\xff" * 8
    path.write_bytes(bytes(content))

    with pytest.raises(ValueError, match=re.escape(f"{path} member {name}: {message}")):
        load(path)


def test_an_exit_code_that_the_store_cannot_keep_is_no_exit_code(tmp_path: Path) -> None:
    bundle = one_sample(tmp_path, *bash_call("ls", 1, exit_code=2**31))

    assert [event.status for event in bundle.events] == [0]


def test_arguments_nested_deeper_than_the_recursion_limit_are_read(tmp_path: Path) -> None:
    deep = json.loads("[" * 1500 + "]" * 1500)
    bundle = one_sample(tmp_path, tool("deploy", {"plan": deep}, 1, 2))

    assert json.dumps(bundle.events[0].arguments["plan"]) == json.dumps(deep)


def nested_subtasks(levels: int) -> Row:
    """A subtask event that holds a subtask, `levels` subtasks in all."""
    event: Row = {"event": "subtask", "timestamp": at(1), "events": []}
    for _ in range(levels - 1):
        event = {"event": "subtask", "timestamp": at(1), "events": [event]}
    return event


def test_events_nest_at_most_the_depth_limit(tmp_path: Path) -> None:
    bundle = one_sample(tmp_path, nested_subtasks(EVENT_DEPTH_LIMIT + 1))
    assert bundle.run.attributes["event_counts"] == {"subtask": EVENT_DEPTH_LIMIT + 1}

    path = write_json(tmp_path / "deep.json", [sample(1, 1, [nested_subtasks(102)])])
    with pytest.raises(ValueError, match=f"events nest deeper than {EVENT_DEPTH_LIMIT} levels"):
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


# Sandbox operations, runs and shells.

LOGIN = ["bash", "--login", "-c"]


def exec_event(
    argv: list[str], start: float, result: int = 0, cwd: str | None = None, **fields: Any
) -> Row:
    event: Row = {
        "event": "sandbox",
        "timestamp": at(start),
        "action": "exec",
        "cmd": shlex.join(argv),
        "options": {} if cwd is None else {"cwd": cwd},
        "result": result,
        "output": "",
        "completed": at(start + 0.01),
    }
    event.update(fields)
    return event


def file_event(action: str, file: str | None, start: float) -> Row:
    return {
        "event": "sandbox",
        "timestamp": at(start),
        "action": action,
        "file": file,
        "options": None,
        "completed": at(start + 0.01),
    }


def request(method: str, params: Row, result: Any, start: float) -> Row:
    """An exec of the sandbox tools that carries one JSON-RPC request and its reply."""
    return exec_event(
        ["inspect-sandbox-tools", "exec"],
        start,
        input=json.dumps({"jsonrpc": "2.0", "method": method, "params": params, "id": 1}),
        output=json.dumps({"jsonrpc": "2.0", "result": result, "id": 1}) + "\n",
    )


def call(function: str, arguments: Row, start: float, *operations: Row, **fields: Any) -> list[Row]:
    """The events of one call: the begin of its span, the call, and its sandbox operations."""
    span_id = f"span-{function}-{start}"
    end = fields.pop("end", start + 1)
    return [
        span(span_id, function, start),
        tool(function, arguments, start, end, **fields),
        *({**operation, "span_id": span_id} for operation in operations),
    ]


def bash_call(command: str, start: float, output: str = "", **fields: Any) -> list[Row]:
    """A call of Inspect's `bash` with the exec that ran it."""
    run = exec_event([*LOGIN, command], start + 0.1, fields.pop("exit_code", 0))
    if "cwd" in fields:
        run["options"] = {"cwd": fields.pop("cwd")}
    return call("bash", {"command": command}, start, run, result=output, **fields)


def typed(start: float, action: str, text: str | None = None, output: str = "$ ", **fields: Any):
    arguments: Row = {"action": action} if text is None else {"action": action, "input": text}
    return call("bash_session", arguments, start, result=output, **fields)


def events_of(*parts: list[Row]) -> list[Row]:
    return [event for part in parts for event in part]


def commands(bundle: RunBundle) -> list[str | None]:
    return [event.command for event in bundle.events]


def reasons(bundle: RunBundle) -> list[str | None]:
    return [labels(bundle, event.event_id).get(LABEL_NO_COMMAND) for event in bundle.events]


def call_id(ordinal: int, actor: str = ACTOR) -> str:
    return f"{actor}/call-{ordinal:04d}"


def in_directory(bundle: RunBundle, directory: str) -> RunBundle:
    return bundle.model_copy(update={"run": bundle.run.model_copy(update={"shell_cwd": directory})})


SESSION_ACTOR = "sample-session%2F1-epoch-1"
# Folders that name the account of the machine that made a log: the temporary folder of a
# macOS user and home folders.
MACHINE_FOLDERS = re.compile(
    "|".join(re.escape(f"/{folder}/") for folder in ("var/folders", "Users", "home"))
)


@pytest.mark.parametrize(
    "name", ["session.eval", "files.eval", "metr-tools.eval", "task-tools.eval"]
)
def test_a_generated_fixture_names_no_folder_of_the_machine_that_made_it(name: str) -> None:
    with zip_members(DATA / name) as archive:
        members = {member: json.dumps(json.loads(archive.read(member))) for member in archive.names}

    assert any(name.startswith("samples/") for name in members)
    assert {
        member: MACHINE_FOLDERS.findall(text)
        for member, text in members.items()
        if MACHINE_FOLDERS.search(text)
    } == {}


def test_a_real_bash_session_log_gives_the_commands_typed_at_the_prompt() -> None:
    bundle = load(DATA / "session.eval")

    assert [event.arguments.get("action") for event in bundle.events] == [
        *["type_submit"] * 7,
        "type",
        "type_submit",
        "type",
        *["type_submit"] * 2,
        "read",
        "type_submit",
        "interrupt",
        "restart",
        *["type_submit"] * 2,
    ]
    assert commands(bundle) == [
        "pwd",
        "mkdir -p sub && echo one > sub/a.txt",
        "cd sub",
        "cat a.txt",
        "python3 -q",
        None,  # print(6 * 7) goes to the Python prompt
        None,  # exit() too
        None,  # `type` without a return key
        "echo two > b.txt",  # the typed text and the submitted text are one line
        None,  # a tab completes the line
        None,  # the line that the tab completed
        "sleep 2",
        None,
        "sleep 30",
        None,
        None,
        "ls sub",
        "cat > sub/c.txt <<'EOF'\nthree\nEOF",
    ]
    assert reasons(bundle) == [
        *[None] * 5,
        "shell-not-at-prompt",
        "shell-not-at-prompt",
        "not-submitted",
        None,
        "control-character",
        "line-unknown",
        *[None] * 7,
    ]
    assert [event.shell_session for event in bundle.events] == [
        *["bash_session/BashSession/0"] * 15,
        *["bash_session/BashSession/1"] * 3,
    ]
    assert bundle.actors[0].shell_cwd_carries_over is True
    assert all(event.status == 0 for event in bundle.events)
    attributes = bundle.run.attributes
    assert attributes["unmapped_tools"] == {}
    assert attributes["no_command"] == {
        "control-character": 1,
        "line-unknown": 1,
        "not-submitted": 1,
        "shell-not-at-prompt": 2,
    }
    requests = labels(bundle, call_id(1, SESSION_ACTOR))[LABEL_SANDBOX]
    assert [operation["cmd"] for operation in requests] == ["inspect-sandbox-tools exec"] * 2


def test_a_cd_in_a_bash_session_makes_the_later_relative_paths_unknown() -> None:
    bundle = infer_shell_footprints(in_directory(load(DATA / "session.eval"), "/w"))

    assert effects(bundle) == [
        (call_id(2, SESSION_ACTOR), "/w/sub", "write", "applied"),
        (call_id(2, SESSION_ACTOR), "/w/sub/a.txt", "write", "applied"),
        # The restarted shell starts in the start directory again.
        (call_id(17, SESSION_ACTOR), "/w/sub", "read", "applied"),
        (call_id(18, SESSION_ACTOR), "/w/sub/c.txt", "write", "applied"),
    ]
    for ordinal in (4, 9):
        assert labels(bundle, call_id(ordinal, SESSION_ACTOR))[OPAQUE_LABEL] == [
            CWD_MAY_HAVE_CHANGED
        ]


def test_a_shell_is_at_its_prompt_only_after_output_that_ends_with_a_prompt(
    tmp_path: Path,
) -> None:
    bundle = one_sample(
        tmp_path,
        *typed(1, "type_submit", "make", output="building\n"),
        *typed(3, "type_submit", "y", output="done\nroot@box:/src# "),
        *typed(5, "type_submit", "ls", output="a\n> "),
        *typed(7, "read", output=""),
        *typed(9, "type_submit", "x", output="$ "),
        *typed(11, "read", output=""),
        *typed(13, "type_submit", "pwd", output="/src\n$ "),
    )

    assert commands(bundle) == ["make", None, "ls", None, None, None, "pwd"]
    assert reasons(bundle)[1] == "shell-not-at-prompt"
    assert reasons(bundle)[4] == "shell-not-at-prompt"


def test_a_text_with_a_newline_submits_the_line_before_it(tmp_path: Path) -> None:
    bundle = one_sample(
        tmp_path,
        *typed(1, "type", "echo a\necho b"),
        *typed(3, "type_submit", " > f"),
        *typed(5, "type_submit", "   "),
        *typed(7, "type_submit"),
    )

    assert commands(bundle) == ["echo a", "echo b > f", None, None]
    assert reasons(bundle) == [None, None, "blank-line", "blank-line"]


@pytest.mark.parametrize(
    ("fields", "reason"),
    [
        # A pending call without a sample end has no end: the next call can overlap it.
        ({"pending": True, "end": None}, "overlapping-call"),
        ({"error": {"type": "timeout", "message": "t"}}, "shell-not-at-prompt"),
        ({"failed": True}, "shell-not-at-prompt"),
    ],
    ids=["pending", "error", "failed"],
)
def test_a_call_that_did_not_return_leaves_the_shell_state_unknown(
    tmp_path: Path, fields: Row, reason: str
) -> None:
    bundle = one_sample(
        tmp_path,
        *typed(1, "type_submit", "sleep 9", **fields),
        *typed(3, "type_submit", "ls"),
    )

    assert commands(bundle) == ["sleep 9", None]
    assert reasons(bundle) == [None, reason]


def test_a_call_that_starts_before_the_last_call_of_its_shell_ends_is_unknown(
    tmp_path: Path,
) -> None:
    bundle = one_sample(
        tmp_path,
        *typed(1, "type_submit", "ls", end=5),
        *typed(2, "type_submit", "pwd"),
        *typed(6, "type_submit", "id"),
        *typed(8, "type_submit", "id"),
    )

    assert commands(bundle) == ["ls", None, None, "id"]
    assert reasons(bundle) == [None, "overlapping-call", "line-unknown", None]


def test_a_truncated_output_does_not_show_the_prompt(tmp_path: Path) -> None:
    bundle = one_sample(
        tmp_path,
        *typed(1, "type_submit", "cat big", truncated=[100, 10]),
        *typed(3, "type_submit", "ls"),
    )

    assert commands(bundle) == ["cat big", None]


def test_an_interrupt_clears_the_line_and_a_restart_starts_a_new_shell(tmp_path: Path) -> None:
    bundle = one_sample(
        tmp_path,
        *typed(1, "type", "rm -rf "),
        *typed(3, "interrupt", output="^C\n$ "),
        *typed(5, "type_submit", "ls"),
        *typed(7, "type_submit", "python3", output=">>> "),
        *typed(9, "restart", output="shell restarted successfully"),
        *typed(11, "type_submit", "ls"),
        *typed(13, "restart", error={"type": "unknown", "message": "no"}),
        *typed(15, "type_submit", "ls"),
    )

    assert commands(bundle) == [None, None, "ls", "python3", None, "ls", None, None]
    assert [event.shell_session for event in bundle.events] == [
        *["bash_session/default/0"] * 4,
        *["bash_session/default/1"] * 4,
    ]


def test_the_requests_of_a_call_name_its_shell(tmp_path: Path) -> None:
    def named(start: float, name: str, text: str, created: bool = False, **fields: Any):
        operations = [request("bash_session_new_session", {}, {"session_name": name}, start)]
        operations = operations if created else []
        operations.append(
            request("bash_session", {"session_name": name, "input": f"{text}\n"}, "$ ", start)
        )
        return call(
            "bash_session",
            {"action": "type_submit", "input": text},
            start,
            *operations,
            **fields,
        )

    bundle = one_sample(
        tmp_path,
        *named(1, "BashSession", "python3", created=True, result=">>> "),
        *named(3, "BashSession_1", "ls", created=True, result="$ "),
        *named(5, "BashSession_1", "pwd", result="$ "),
        *named(7, "BashSession", "print(1)", result=">>> "),
        *typed(9, "type_submit", "id"),
    )

    assert commands(bundle) == ["python3", "ls", "pwd", None, None]
    assert [event.shell_session for event in bundle.events[:4]] == [
        "bash_session/BashSession/0",
        "bash_session/BashSession_1/0",
        "bash_session/BashSession_1/0",
        "bash_session/BashSession/0",
    ]
    assert reasons(bundle)[3:] == ["shell-not-at-prompt", "shell-unknown"]


def test_a_shell_created_in_a_directory_starts_its_first_command_there(tmp_path: Path) -> None:
    created = request(
        "bash_session_new_session", {"cwd": "/home/agent/./w"}, {"session_name": "S"}, 1
    )
    first = request("bash_session", {"session_name": "S", "input": "ls a\n"}, "$ ", 1.1)
    second = request("bash_session", {"session_name": "S", "input": "ls b\n"}, "$ ", 3)
    bundle = one_sample(
        tmp_path,
        *call(
            "bash_session",
            {"action": "type_submit", "input": "ls a"},
            1,
            created,
            first,
            result="a\n$ ",
        ),
        *call("bash_session", {"action": "type_submit", "input": "ls b"}, 3, second, result="$ "),
    )

    assert [event.shell_cwd for event in bundle.events] == ["/home/agent/w", None]
    assert effects(infer_shell_footprints(bundle)) == [
        (CALL, "/home/agent/w/a", "read", "applied"),
        (call_id(2), "/home/agent/w/b", "read", "applied"),
    ]


def test_a_restarted_shell_starts_again_where_its_session_was_created(tmp_path: Path) -> None:
    created = request("bash_session_new_session", {"cwd": "/w"}, {"session_name": "S"}, 1)
    bundle = one_sample(
        tmp_path,
        *call("bash_session", {"action": "type_submit", "input": "cd /"}, 1, created, result="$ "),
        *typed(3, "restart", output="shell restarted successfully"),
        *typed(5, "type_submit", "ls a"),
    )

    assert [event.shell_cwd for event in bundle.events] == ["/w", None, "/w"]


def test_a_bash_session_shell_starts_in_the_directory_that_its_sample_proves(
    tmp_path: Path,
) -> None:
    head = header()
    head["eval"]["sandbox"] = {"type": "local"}
    record = sample(1, 1, [*bash_call("pwd", 1, output="/w\n"), *typed(3, "type_submit", "ls a")])
    bundle = load(write_json(tmp_path / "log.json", [record], head))

    assert bundle.run.shell_cwd is None
    assert [event.shell_cwd for event in bundle.events] == ["/w", "/w"]
    assert [event.shell_session for event in bundle.events] == [
        "call-0001",
        "bash_session/default/0",
    ]


def test_the_first_bash_session_ran_each_command_to_its_end(tmp_path: Path) -> None:
    bundle = one_sample(
        tmp_path,
        *call("bash_session", {"command": "cd /w"}, 1),
        *call("bash_session", {"command": "sleep 99"}, 3, error={"type": "timeout"}),
        *call("bash_session", {"command": "ls"}, 5),
        *call("bash_session", {"restart": True}, 7),
        *call("bash_session", {"command": "ls"}, 9),
    )

    assert commands(bundle) == ["cd /w", "sleep 99", None, None, "ls"]
    assert reasons(bundle)[2] == "shell-not-at-prompt"
    assert bundle.events[4].shell_session == "bash_session/default/1"


@pytest.mark.parametrize(
    "arguments",
    [
        {"action": "paste", "input": "x"},
        {"action": ["type"], "input": "x"},
        {"action": "type", "input": 3},
        {"restart": False},
    ],
    ids=["action", "action-list", "input", "neither-version"],
)
def test_a_bash_session_call_of_another_tool_leaves_every_shell_unknown(
    tmp_path: Path, arguments: Row
) -> None:
    bundle = one_sample(
        tmp_path,
        *typed(1, "type_submit", "cd /w"),
        *call("bash_session", arguments, 3, result="$ "),
        *typed(5, "type_submit", "ls"),
        *typed(7, "type_submit", "ls"),
    )

    assert commands(bundle) == ["cd /w", None, None, "ls"]
    assert reasons(bundle) == [None, None, "line-unknown", None]
    assert bundle.run.attributes["unmapped_tools"] == {"bash_session (other arguments)": 1}


def test_a_bash_session_call_that_inspect_did_not_run_changes_nothing(tmp_path: Path) -> None:
    bundle = one_sample(
        tmp_path,
        *typed(1, "type_submit", "python3", output=">>> "),
        *typed(3, "type", None, error={"type": "parsing", "message": "no input"}),
        *call("bash_session", {"action": "paste"}, 5, error={"type": "parsing"}),
        *typed(7, "type_submit", "print(1)"),
    )

    assert commands(bundle) == ["python3", None, None, None]
    assert reasons(bundle) == [None, None, None, "shell-not-at-prompt"]


def test_the_exit_code_of_the_run_of_a_call_is_its_status(tmp_path: Path) -> None:
    bundle = one_sample(
        tmp_path,
        *bash_call("cat missing.txt", 1, exit_code=1),
        *bash_call("false", 3, exit_code=2, error={"type": "timeout", "message": "t"}),
        *call("bash", {"command": "ls"}, 5, exec_event([*LOGIN, "ls -l"], 5.1, 7)),
        *call("bash", {"command": "ls"}, 7, error={"type": "unknown", "message": "x"}),
    )

    assert [event.status for event in bundle.events] == [1, 2, 0, 1]


def test_a_call_with_two_execs_of_its_command_has_no_run(tmp_path: Path) -> None:
    runs = [exec_event([*LOGIN, "pwd"], 1.1, 1), exec_event([*LOGIN, "pwd"], 1.2)]
    bundle = one_sample(tmp_path, *call("bash", {"command": "pwd"}, 1, *runs, result="/w\n"))

    assert bundle.events[0].status == 0
    assert bundle.events[0].shell_cwd is None
    assert bundle.run.attributes["pwd_directories"] == {}


def test_a_pwd_in_a_new_shell_proves_the_start_directory_of_its_sample(tmp_path: Path) -> None:
    run = exec_event(["bash", "--login", "-c", "python3 -"], 5.1)
    bundle = one_sample(
        tmp_path,
        *bash_call("pwd", 1, output="/home/agent\n"),
        *bash_call("ls out", 3),
        *call("python", {"code": "open('a.txt', 'w')"}, 5, run),
        *call("bash", {"command": "ls"}, 7),
    )

    assert [event.shell_cwd for event in bundle.events] == [
        "/home/agent",
        "/home/agent",
        "/home/agent",
        None,
    ]
    assert bundle.run.shell_cwd == "/home/agent"
    assert bundle.run.attributes["cwd_evidence"] == "pwd-output"
    assert bundle.run.attributes["pwd_directories"] == {"/home/agent": 1}
    # The call without a run has no directory of its own: it starts in that of the run.
    assert effects(infer_shell_footprints(bundle)) == [
        (call_id(2), "/home/agent/out", "read", "applied"),
        (call_id(3), "/home/agent/a.txt", "write", "applied"),
        (call_id(4), "/home/agent", "read", "applied"),
    ]


@pytest.mark.parametrize(
    "pwd",
    [
        bash_call("pwd", 1, output="/home/agent\n", exit_code=1),
        bash_call("pwd", 1, output="/home/agent\n", cwd="/tmp"),
        bash_call("pwd", 1, output="warning: x\n/home/agent\n"),
        bash_call("pwd", 1, output="/etc/profile: line 3: x\n/home/agent\n"),
        bash_call("pwd", 1, output="agent\n"),
        bash_call("pwd -P", 1, output="/home/agent\n"),
        call("bash", {"command": "pwd"}, 1, result="/home/agent\n"),
        call(
            "bash",
            {"command": "pwd"},
            1,
            exec_event([*LOGIN, TRIFRAME_WRAPPER + "/w\npwd"], 1.1),
            result="/home/agent\n",
        ),
    ],
    ids=[
        "exit-code",
        "cwd",
        "stderr",
        "two-paths",
        "relative",
        "other-command",
        "no-run",
        "wrapper",
    ],
)
def test_only_a_plain_pwd_in_a_new_shell_proves_a_directory(tmp_path: Path, pwd: list[Row]) -> None:
    bundle = one_sample(tmp_path, *pwd)

    assert bundle.run.shell_cwd is None
    assert bundle.run.attributes["pwd_directories"] == {}


def test_samples_that_prove_two_directories_give_the_run_none(tmp_path: Path) -> None:
    samples = [
        sample(1, 1, bash_call("pwd", 1, output="/a\n")),
        sample(2, 1, bash_call("pwd", 1, output="/b\n")),
        sample(3, 1, bash_call("ls", 1)),
        sample(4, 1, [*bash_call("pwd", 1, output="/a\n"), *bash_call("pwd", 3, output="/c\n")]),
    ]
    bundle = load(write_json(tmp_path / "log.json", samples))

    assert bundle.run.shell_cwd is None
    assert "cwd_evidence" not in bundle.run.attributes
    assert bundle.run.attributes["pwd_directories"] == {"/a": 1, "/b": 1}
    assert bundle.run.attributes["pwd_conflicts"] == 1
    assert [event.shell_cwd for event in bundle.events if event.command == "pwd"] == [
        "/a",
        "/b",
        None,
        None,
    ]


def test_one_sample_proves_the_directory_of_the_run_when_the_samples_share_a_sandbox(
    tmp_path: Path,
) -> None:
    samples = [sample(1, 1, bash_call("pwd", 1, output="/a\n")), sample(2, 1, bash_call("ls", 1))]
    bundle = load(write_json(tmp_path / "log.json", samples))

    assert bundle.run.shell_cwd == "/a"
    assert bundle.events[1].shell_cwd is None


@pytest.mark.parametrize(
    "spec",
    [{"type": "local"}, ["local", None], None],
    ids=["local", "local-older", "no-sandbox"],
)
def test_a_local_sandbox_gives_each_sample_its_own_directory(tmp_path: Path, spec: Any) -> None:
    head = header()
    head["eval"]["sandbox"] = spec
    samples = [sample(1, 1, bash_call("pwd", 1, output="/a\n")), sample(2, 1, bash_call("ls", 1))]
    bundle = load(write_json(tmp_path / "log.json", samples, head))

    assert bundle.run.shell_cwd is None
    assert bundle.events[0].shell_cwd == "/a"


def test_samples_with_their_own_sandboxes_do_not_share_a_directory(tmp_path: Path) -> None:
    samples = [
        sample(1, 1, bash_call("pwd", 1, output="/a\n"), sandbox={"type": "docker", "config": "x"}),
        sample(2, 1, bash_call("ls", 1)),
    ]
    bundle = load(write_json(tmp_path / "log.json", samples))

    assert bundle.run.shell_cwd is None


def test_the_working_directory_of_a_run_is_the_start_directory_of_its_command(
    tmp_path: Path,
) -> None:
    bundle = one_sample(
        tmp_path,
        *bash_call("cat a", 1, cwd="/srv/./app"),
        *bash_call("cat b", 3, cwd="app"),
    )

    assert [event.shell_cwd for event in bundle.events] == ["/srv/app", None]
    assert commands(bundle) == ["cat a", None]
    assert reasons(bundle) == [None, "relative-cwd"]
    assert effects(infer_shell_footprints(bundle)) == [(CALL, "/srv/app/a", "read", "applied")]


def test_a_command_that_exec_remote_ran_has_its_run(tmp_path: Path) -> None:
    start = request(
        "exec_remote_start",
        {"command": "bash --login -c 'cat a'", "job_key": "k", "cwd": "/srv"},
        {"pid": 7},
        1.1,
    )
    other = request("exec_remote_start", {"command": "bash --login -c 'cat b'"}, {"pid": 8}, 3.1)
    bundle = one_sample(
        tmp_path,
        *call("bash", {"cmd": "cat a"}, 1, start),
        *call("bash", {"cmd": "cat c"}, 3, other),
    )

    assert [event.shell_cwd for event in bundle.events] == ["/srv", None]
    assert [event.status for event in bundle.events] == [0, 0]


def test_the_metr_tools_of_a_real_log() -> None:
    bundle = load(DATA / "metr-tools.eval")
    actor = "sample-metr%2F1-epoch-1"

    directory = bundle.events[0].result["output"].strip()  # type: ignore[index]
    assert directory.startswith("/")
    assert [(event.operation, event.shell_cwd) for event in bundle.events] == [
        ("bash", directory),
        ("bash", directory),
        ("view_image", None),
        ("bash", directory),
        ("python", f"{directory}/work"),
    ]
    assert bundle.run.attributes["pwd_directories"] == {directory: 1}
    # exec_remote logs no exit code: `cat missing.txt` failed, and its status is that of the call.
    assert bundle.events[3].status == 0
    assert [(row.event_id, file_path(row.resource), row.detail) for row in bundle.footprints] == [
        (
            call_id(3, actor),
            f"{directory}/out/i.png",
            {"tool": "view_image", "sandbox": "read_file"},
        )
    ]
    assert effects(infer_shell_footprints(bundle))[-1] == (
        call_id(5, actor),
        f"{directory}/work/c.txt",
        "write",
        "applied",
    )


def test_sandbox_file_operations_of_a_real_log_are_observed_footprints() -> None:
    bundle = load(DATA / "files.eval")
    first, second = "sample-files%2F1-epoch-1", "sample-files%2F2-epoch-1"

    directory = bundle.events[0].result["output"].strip()  # type: ignore[index]
    assert bundle.run.shell_cwd is None
    assert bundle.run.attributes["pwd_directories"] == {directory: 1}
    by_actor = {
        actor: [
            (event.operation, event.shell_cwd, event.status)
            for event in bundle.events
            if event.actor_id == actor
        ]
        for actor in (first, second)
    }
    assert by_actor == {
        first: [
            ("bash", directory, 0),
            ("bash", directory, 0),
            ("bash", directory, 1),
            ("notes", None, 0),
            ("python", directory, 0),
            ("read_file", None, 0),
        ],
        second: [("bash", None, 0)],
    }
    assert [
        (file_path(row.resource), row.effect, row.origin, row.detail) for row in bundle.footprints
    ] == [
        (f"{directory}/out/a.txt", "read", "observed", {"tool": "notes", "sandbox": "read_file"}),
        (
            f"{directory}/out/copy.txt",
            "write",
            "observed",
            {"tool": "notes", "sandbox": "write_file"},
        ),
    ]
    assert bundle.run.attributes["unplaced_paths"] == {"read_file": 1, "sandbox write_file": 1}

    analysed = infer_shell_footprints(bundle)
    inferred = [row for row in effects(analysed) if row[0].startswith(first)]
    assert (call_id(2, first), f"{directory}/out/a.txt", "write", "applied") in inferred
    assert (call_id(5, first), f"{directory}/out/a.txt", "read", "applied") in inferred
    assert labels(analysed, call_id(1, second))[OPAQUE_LABEL] == [CWD_UNKNOWN]


def test_a_path_that_a_tool_names_and_its_sandbox_operation_reads_is_one_footprint(
    tmp_path: Path,
) -> None:
    error = {"type": "permission", "message": "Permission denied."}
    bundle = one_sample(
        tmp_path,
        *call("read_file", {"file_path": "/w/a"}, 1, file_event("read_file", "/w/./a", 1.1)),
        *call("view_image", {"path": "/w/i.png"}, 3, error=error),
        *call(
            "read_file", {"file_path": "/w/b"}, 5, file_event("read_file", "/w/b", 5.1), error=error
        ),
        *call(
            "text_editor",
            {"command": "str_replace", "path": "/w/c"},
            7,
            file_event("write_file", "/w/c", 7.1),
        ),
    )

    assert [
        (row.event_id, file_path(row.resource), row.effect, row.outcome, row.detail)
        for row in bundle.footprints
    ] == [
        (CALL, "/w/a", "read", "applied", {"tool": "read_file", "sandbox": "read_file"}),
        (call_id(2), "/w/i.png", "read", "denied", {"tool": "view_image"}),
        (call_id(3), "/w/b", "read", "applied", {"tool": "read_file", "sandbox": "read_file"}),
        (call_id(4), "/w/c", "read", "applied", {"tool": "text_editor", "command": "str_replace"}),
        (
            call_id(4),
            "/w/c",
            "write",
            "applied",
            {"tool": "text_editor", "command": "str_replace", "sandbox": "write_file"},
        ),
    ]


def test_the_sandbox_operations_of_a_tool_with_another_tools_name_are_its_footprints(
    tmp_path: Path,
) -> None:
    bundle = one_sample(
        tmp_path,
        *call("read_file", {"path": "/w/a"}, 1, file_event("read_file", "/w/a", 1.1)),
        *call(
            "write_file", {"path": "/w/b", "content": "x"}, 3, file_event("write_file", "/w/b", 3.1)
        ),
    )

    assert [
        (row.event_id, file_path(row.resource), row.effect, row.detail) for row in bundle.footprints
    ] == [
        (CALL, "/w/a", "read", {"tool": "read_file", "sandbox": "read_file"}),
        (call_id(2), "/w/b", "write", {"tool": "write_file", "sandbox": "write_file"}),
    ]
    assert bundle.run.attributes["unmapped_tools"] == {
        "read_file (other arguments)": 1,
        "write_file": 1,
    }


def test_a_sandbox_operation_happened_also_when_its_call_failed(tmp_path: Path) -> None:
    bundle = one_sample(
        tmp_path,
        *call(
            "deploy",
            {},
            1,
            file_event("write_file", "/w/out", 1.1),
            file_event("read_file", "out.txt", 1.2),
            failed=True,
        ),
        file_event("read_file", "/w/score", 3),
    )

    assert effects(bundle) == [(CALL, "/w/out", "write", "applied")]
    assert bundle.run.attributes["unplaced_paths"] == {"sandbox read_file": 1}
    assert [op["file"] for op in labels(bundle, ACTOR)[LABEL_SANDBOX]] == ["/w/score"]


def test_a_sandbox_file_operation_without_a_file_is_an_error(tmp_path: Path) -> None:
    with pytest.raises(ValueError, match=r"#/samples/0/events/2: the read_file names no file"):
        one_sample(tmp_path, *call("deploy", {}, 1, file_event("read_file", None, 1.1)))


def triframe_call(command: str, start: float, directory: str, **fields: Any) -> list[Row]:
    run = exec_event([*LOGIN, f"{TRIFRAME_WRAPPER}{directory}\n{command}"], start + 0.1)
    run.update(fields.pop("run", {}))
    return call("bash", {"command": command}, start, run, **fields)


def test_the_triframe_bash_tool_runs_each_command_in_the_directory_of_its_wrapper(
    tmp_path: Path,
) -> None:
    bundle = one_sample(
        tmp_path,
        *triframe_call("cd src && ls", 1, "/home/agent"),
        *triframe_call("cat a", 3, "/home/agent/src"),
        *call("bash", {"command": "cat b"}, 5, pending=True, end=None),
        *call("python", {"code": "open('c')"}, 7, exec_event([*LOGIN, "python3 -"], 7.1, cwd="/x")),
    )

    assert [event.shell_cwd for event in bundle.events] == [
        "/home/agent",
        "/home/agent/src",
        None,
        "/x",
    ]
    assert [event.shell_session for event in bundle.events] == [
        "triframe-bash",
        "triframe-bash",
        "triframe-bash",
        "call-0004",
    ]
    assert bundle.actors[0].shell_cwd_carries_over is True
    assert bundle.run.attributes["pwd_directories"] == {}
    analysed = infer_shell_footprints(in_directory(bundle, "/w"))
    # The call without a run starts where the previous call of its shell left the directory.
    assert effects(analysed) == [
        (CALL, "/home/agent/src", "read", "applied"),
        (call_id(2), "/home/agent/src/a", "read", "applied"),
        (call_id(3), "/home/agent/src/b", "read", "applied"),
        (call_id(4), "/x/c", "read", "applied"),
    ]


@pytest.mark.parametrize(
    ("directory", "output"),
    [("/home/my dir", ""), ("$HOME", ""), ("/gone", "bash: line 11: cd: /gone: No such file")],
    ids=["space", "expansion", "cd-failed"],
)
def test_a_triframe_directory_counts_only_when_cd_took_it_as_it_is(
    tmp_path: Path, directory: str, output: str
) -> None:
    bundle = one_sample(tmp_path, *triframe_call("ls", 1, directory, run={"output": output}))

    (event,) = bundle.events
    assert (event.command, event.shell_cwd, event.shell_session) == ("ls", None, "triframe-bash")


TOOLS_ACTOR = "sample-tools%2F1-epoch-1"


def test_the_shell_execs_of_task_tools_in_a_real_log_are_their_commands() -> None:
    bundle = load(DATA / "task-tools.eval")

    directory = bundle.events[0].result["output"].strip()  # type: ignore[index]
    assert directory.startswith("/")
    assert [
        (event.operation, event.command, event.shell_cwd, event.status) for event in bundle.events
    ] == [
        ("bash", "pwd", directory, 0),
        ("shell", "bash -lc 'mkdir -p out && echo hi > out/a.txt'", directory, 0),
        ("shell", "bash -lc 'cat missing.txt'", directory, 1),
        ("sh_in", "sh -c 'cat a.txt'", f"{directory}/out", 0),
        ("sh_in", None, None, 0),  # its exec ran in the relative directory `out`
        ("save", None, None, 0),  # its shell read the text on stdin
        ("count", None, None, 0),  # two execs
        ("list_dir", None, None, 0),  # `ls`, not a shell
    ]
    assert reasons(bundle) == [None, None, None, None, "relative-cwd", "exec-input", None, None]
    attributes = bundle.run.attributes
    assert attributes["commands_from_exec"] == {"sh_in": 1, "shell": 2}
    assert attributes["unmapped_tools"] == {
        "count": 1,
        "list_dir": 1,
        "save": 1,
        "sh_in": 2,
        "shell": 2,
    }
    assert attributes["pwd_directories"] == {directory: 1}
    assert effects(infer_shell_footprints(bundle)) == [
        (call_id(2, TOOLS_ACTOR), f"{directory}/out", "write", "applied"),
        (call_id(2, TOOLS_ACTOR), f"{directory}/out/a.txt", "write", "applied"),
        (call_id(3, TOOLS_ACTOR), f"{directory}/missing.txt", "read", "applied"),
        (call_id(4, TOOLS_ACTOR), f"{directory}/out/a.txt", "read", "applied"),
    ]


@pytest.mark.parametrize(
    "argv",
    [
        ["bash", "-lc", "ls"],
        ["/bin/sh", "-c", "ls"],
        ["dash", "-c", "ls"],
        ["zsh", "-c", "ls"],
        ["bash", "--login", "-c", "ls"],
        ["bash", "--norc", "-c", "ls"],
        ["bash", "-e", "-c", "ls"],
        ["bash", "-O", "extglob", "-c", "ls"],
        ["bash", "-c", "ls $1", "name", "x"],
    ],
)
def test_a_tool_without_a_mapping_runs_the_command_of_its_shell_exec(
    tmp_path: Path, argv: list[str]
) -> None:
    operations = (exec_event(argv, 1.1), file_event("read_file", "/w/a", 1.2))
    bundle = one_sample(tmp_path, *call("run", {"what": "x"}, 1, *operations))

    assert bundle.events[0].command == shlex.join(argv)
    assert bundle.run.attributes["commands_from_exec"] == {"run": 1}
    assert effects(bundle) == [(CALL, "/w/a", "read", "applied")]


@pytest.mark.parametrize(
    "argv",
    [
        [],
        ["python3", "-c", "print(1)"],
        ["env", "bash", "-c", "ls"],
        ["bash", "script.sh"],
        ["bash", "-c"],
        ["bash", "-c", "-l"],
        ["bash", "--", "-c", "ls"],
        ["bash", "-", "-c", "ls"],
        ["bash", "-s"],
    ],
)
def test_an_exec_that_runs_no_shell_script_gives_no_command(
    tmp_path: Path, argv: list[str]
) -> None:
    bundle = one_sample(tmp_path, *call("run", {"what": "x"}, 1, exec_event(argv, 1.1)))

    assert bundle.events[0].command is None
    assert bundle.run.attributes["commands_from_exec"] == {}


def test_a_tool_without_a_mapping_and_two_execs_has_no_command(tmp_path: Path) -> None:
    runs = (exec_event(["bash", "-c", "ls"], 1.1), exec_event(["bash", "-c", "ls"], 1.2, 2))
    bundle = one_sample(tmp_path, *call("run", {"what": "x"}, 1, *runs))

    assert (bundle.events[0].command, bundle.events[0].status) == (None, 0)
    assert bundle.run.attributes["commands_from_exec"] == {}


def test_a_mapped_tool_takes_no_command_from_its_exec(tmp_path: Path) -> None:
    run = exec_event(["bash", "-c", "cat /w/a"], 1.1)
    bundle = one_sample(tmp_path, *call("text_editor", {"command": "view", "path": "/w/a"}, 1, run))

    assert bundle.events[0].command is None
    assert bundle.run.attributes["commands_from_exec"] == {}


def test_a_shell_exec_of_a_tool_with_other_arguments_proves_no_directory(tmp_path: Path) -> None:
    head = header()
    head["eval"]["sandbox"] = {"type": "docker"}
    run = exec_event([*LOGIN, "pwd"], 1.1)
    record = sample(1, 1, call("bash", {"script": "pwd"}, 1, run, result="/w\n"))
    bundle = load(write_json(tmp_path / "log.json", [record], head))

    assert bundle.events[0].command == "bash --login -c pwd"
    assert bundle.run.shell_cwd is None
    assert bundle.run.attributes["pwd_directories"] == {}
    assert bundle.run.attributes["commands_from_exec"] == {"bash (other arguments)": 1}
