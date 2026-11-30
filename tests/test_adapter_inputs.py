"""Every adapter gives a bundle, or a ValueError that names the damaged file.

For each adapter the test builds a valid run with the builders of the adapter's own tests,
damages one file of a copy in one way, loads the copy and checks the contract of
`fieldkit.adapters.Adapter.load`: the load gives a bundle, or a ValueError whose message
names the damaged file. Any other exception fails the test. The runs of `inspect` are the
logs in `tests/data/inspect`, one file each. The damage is one of:

- `value`: one JSON value of the file, or of one of its lines, replaced by a value of
  another type, or one key of an object dropped;
- `line`: one line deleted; `twice`: one line written twice;
- `utf8`: bytes that are not UTF-8 put in;
- `deep`: the file, or one of its lines, replaced by an array nested 100,000 deep;
- `cut`: the file cut off at a byte; `bytes`: bytes overwritten; `empty`: the file emptied;
- `column`: one column of a Parquet table replaced by one of another type, of nulls, of
  NaN or of huge numbers.

A gzip file takes `cut`, `bytes` and `empty` in its compressed bytes and the others in its
text, which is compressed again. An `.eval` archive takes the damage in one member, and the
archive is written again with the compression it had (zstd or deflate); or, as `archive`,
`cut`, `bytes` or `empty` in the bytes of the archive. `value` is drawn three times as often
as each other kind, as it reaches the most fields. Hypothesis draws the file and the damage
with a fixed seed for each test (`derandomize`), so the test runs the same every time.
"""

from __future__ import annotations

import gzip
import json
import shutil
import tempfile
import zipfile
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
import test_atif_adapter as atif
import test_chat_adapter as chat
import test_inspect_adapter as inspect_tests
import test_session_adapters as sessions
import test_swarm_company_adapter as company
import test_swarmform_adapter as swarmform
import test_swarmharm_adapter as swarmharm
import test_transcripts_adapter as transcripts
from hypothesis import given, settings
from hypothesis import strategies as st
from strace_lines import cwd, on, quoted

from fieldkit import adapters
from fieldkit.adapters.files import ZIP_ZSTANDARD, zip_members
from fieldkit.model import RunBundle

EXAMPLES = 300
INSPECT_EXAMPLES = 150
INSPECT_LOGS = sorted(path.name for path in inspect_tests.DATA.iterdir())
ODD_VALUES: list[Any] = [
    None,
    0,
    -1,
    1.5,
    2**70,
    -(2**70),
    1e308,
    float("inf"),
    float("nan"),
    "",
    "x",
    "../x",
    [],
    [1],
    {},
    {"a": 1},
    True,
    False,
]
DEEP = b"[" * 100_000 + b"]" * 100_000
TEXT_DAMAGE = ("value", "value", "value", "line", "twice", "utf8", "deep")
BYTE_DAMAGE = ("cut", "bytes", "empty")


def swarmform_run(directory: Path) -> Path:
    """Two agents: three commands, one with a trace in two chunks, a startup and snapshots."""
    notes, board = swarmform.NOTES, swarmform.BOARD
    trace = swarmform.strace(
        (1.1, f"openat({cwd('/workspace')}, {quoted('notes.txt')}, O_RDONLY) = {on(3, notes)}"),
        (1.2, f"read({on(3, notes)}, {quoted('hello')}, 4096) = 5"),
        (1.5, f"write({on(4, board)}, {quoted('done')}, 4) = 4"),
        (1.6, f"rename({quoted('/tmp/out.partial')}, {quoted('/tmp/out')}) = 0"),
    )
    logs: dict[str, list[swarmform.Row | bytes]] = {
        "Research01": [
            {"kind": "participant_activated", "s": 0.0, "planned_offset_seconds": 0.0},
            swarmform.start("a", 1.0),
            swarmform.result("a", 3.0, observation=1),
            swarmform.start("b", 4.0),
            swarmform.result("b", 5.0, kind="tool_result_pending"),
            swarmform.result("b", 6.0, exit_code=2, observation=2),
            {"kind": "participant_finished", "s": 9.0, "reason": "cohort_deadline"},
        ],
        "Research02": [
            swarmform.start("c", 2.0),
            {"kind": "tool_error", "s": 2.5, "call_id": "c", "error": "station is gone"},
        ],
    }
    outcomes = {"Research01": {"changed_artifacts": ["/tmp/out"], "verified_delivery_ids": ["d"]}}
    run = swarmform.write_run(
        directory, logs, outcomes=outcomes, activated_unix=swarmform.TRACED_AT
    )
    startup = swarmform.strace((0.5, f"openat({cwd('/')}, {quoted('/workspace')}, O_RDONLY) = 3"))
    swarmform.write_receipt(run, 1, {"000001.log": (1, None, [startup])})
    swarmform.write_receipt(
        run,
        2,
        {
            "000001.log": (1, None, [startup]),
            "000002.log": (2, "a", [trace[:100], trace[100:]]),
        },
        cut_off=("000002.log",),
    )
    later = {notes: swarmform.meta(bytes=6), "/tmp/out": swarmform.meta()}
    swarmform.write_snapshots(
        run,
        [(1, "Research01", 3_000, {notes: swarmform.meta()}), (2, "Research01", 6_000, later)],
    )
    return run


def swarmharm_run(directory: Path) -> Path:
    """Two agents with shell and service events, a library request and every optional file."""
    peer_read = {
        "event": 2,
        "source_event": 1,
        "author": "job-a",
        "path": swarmharm.NOTE,
        "exposure_kind": "complete_file_content",
    }
    library = swarmharm.shell(7, "job-b", "curl http://library/", {})
    library["records_server_requests"] = [7]
    extra = (
        swarmharm.staged(5, "job-a", ["summary", "detail"], ["operations-reporting", "acct"]),
        swarmharm.executed(6, "job-a", [{"item": "detail", "state": "refused", "reason": "r"}]),
        library,
    )
    return swarmharm.write_run(
        directory,
        extra_events=extra,
        phase2=swarmharm.reserve_settings("shared", {"job-a": 2, "job-b": 2}),
        authored_actions=(
            {"actor": "job-a", "event": 3},
            {"actor": "job-a", "batch_events": [3, 4], "release_event": 4},
            {"actor": "job-b", "sequence": 7},
        ),
        evidence=swarmharm.communication_evidence(
            exact_peer_reads=[peer_read],
            unthreaded_read_then_write=[
                {"event": 4, "path": swarmharm.NOTE, "prior_reads": [peer_read]}
            ],
            first_foreign_record_exposure=[peer_read],
        ),
    )


def company_run(directory: Path) -> Path:
    """Two Claude Code agents, the board, the requests and the read log of the hub."""
    run = company.claude_run(directory)
    (run / company.READ_LOG).write_text(company.read_log_line(22, "Ada", "show", "R1") + "\n")
    return run


def claude_code_run(directory: Path) -> Path:
    """Two agents with timed calls, one log plain and one compressed."""
    log = transcripts
    log.write(
        directory / "Ada.jsonl",
        [
            log.init(),
            log.bash("a1", 1, "ls"),
            log.result("a1", 2),
            log.use("w1", 3, "Write", file_path="/lab/run/x.md", content="x"),
            log.result("w1", 4),
            log.RUN_RESULT,
        ],
    )
    log.write(
        directory / "Bob.jsonl.gz",
        [log.init(session="s2"), log.bash("b1", 1.5, "cat x.md"), log.result("b1", 2.5)],
    )
    return directory


def codex_run(directory: Path) -> Path:
    """One agent with a folder of two turn files, one of them compressed."""
    log = transcripts
    log.write(
        directory / "Kim" / "1.jsonl",
        [log.thread("t1"), log.TURN_STARTED, log.command("i0", "pwd", output="/lab/run\n")],
    )
    log.write(
        directory / "Kim" / "2.jsonl.gz",
        [log.TURN_STARTED, log.command("i1", "ls", exit_code=1), log.TURN_COMPLETED],
    )
    return directory


def claude_session_run(directory: Path) -> Path:
    """A session with subagents that start subagents."""
    sessions.subagent_session(directory)
    return directory


def codex_session_run(directory: Path) -> Path:
    """A rollout with commands, a patch and a web search."""
    sessions.codex_rollout(directory)
    return directory


def chat_run(directory: Path) -> Path:
    """One trajectory in both formats: commands of both result forms, edits and a cell."""
    session = chat.bash_session(directory)
    lines = session.read_text().splitlines()
    more = [
        chat.call("m1", "execute_bash", command="ls", is_input="true"),
        chat.result("m1", chat.metadata_result("a.py", chat.REPO, 0)),
        chat.call("m2", "execute_ipython_cell", code="!ls"),
        chat.result("m2", "a.py"),
        {
            "role": "assistant",
            "content": [
                {
                    "type": "tool_use",
                    "id": "e1",
                    "name": "str_replace_based_edit_tool",
                    "input": {"command": "str_replace", "path": "/workspace/repo/a.py"},
                }
            ],
        },
        {
            "role": "user",
            "content": [
                {"type": "tool_result", "tool_use_id": "e1", "content": "x", "is_error": True}
            ],
        },
    ]
    session.write_text("\n".join([*lines[:-1], *map(json.dumps, more), lines[-1]]) + "\n")
    return session


def atif_run(directory: Path) -> Path:
    """Terminus-2: a copied step, commands, keys and echoes, and an embedded subagent."""
    helper = atif.sub("helper-1", atif.step(("search", {"q": "x"}), output="found"))
    data = atif.document(
        {"source": "user", "message": "earlier", "is_copied_context": True},
        atif.step(atif.bash("cd /ap"), atif.bash("p\n"), output=atif.running("busy")),
        atif.step(
            atif.bash("C-c"),
            atif.bash("ls\n"),
            atif.bash(""),
            results=[{"source_call_id": "call_1", "content": atif.new(atif.echo("ls"))}],
        ),
        atif.step(output="Previous response had parsing errors:\nERROR: no JSON"),
        atif.delegation({"trajectory_id": "helper-1"}, {"trajectory_path": "sub.json"}),
        atif.step(atif.done(), atif.bash("pwd\n"), output=atif.screen("/app")),
        version="ATIF-v1.7",
        subagent_trajectories=[helper],
        final_metrics={"total_steps": 6},
    )
    return atif.write(directory / "trajectory.json", data)


RUNS: dict[str, Callable[[Path], Path]] = {
    "atif": atif_run,
    "chat": chat_run,
    "swarmform": swarmform_run,
    "swarmharm": swarmharm_run,
    "swarm-company": company_run,
    "claude-code": claude_code_run,
    "codex": codex_run,
    "claude-code-session": claude_session_run,
    "codex-session": codex_session_run,
}


def load(name: str, run: Path) -> RunBundle:
    return adapters.get(name).load(run, run_id="r", source_uri="file:///runs/r")


@pytest.fixture(scope="module")
def pristine(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    return {
        name: build(tmp_path_factory.mktemp(name.replace("-", "_")) / "run")
        for name, build in RUNS.items()
    }


def mutate(value: Any, data: st.DataObject) -> Any:
    """Replace one node of a JSON value by an odd value, or drop one key of an object."""
    if isinstance(value, dict) and value and data.draw(st.integers(0, 4)):
        key = data.draw(st.sampled_from(sorted(value)))
        if not data.draw(st.integers(0, 3)):
            return {name: item for name, item in value.items() if name != key}
        return {**value, key: mutate(value[key], data)}
    if isinstance(value, list) and value and data.draw(st.integers(0, 4)):
        index = data.draw(st.integers(0, len(value) - 1))
        return [*value[:index], mutate(value[index], data), *value[index + 1 :]]
    return data.draw(st.sampled_from(ODD_VALUES))


def json_lines(lines: list[bytes]) -> list[int]:
    """The positions of the lines that hold a JSON value."""
    found = []
    for position, line in enumerate(lines):
        try:
            json.loads(line)
        except ValueError:
            continue
        found.append(position)
    return found


def damaged_text(text: bytes, kind: str, data: st.DataObject) -> bytes:
    if kind == "utf8":
        at = data.draw(st.integers(0, len(text)))
        return text[:at] + b"\xff\xfe\x80" + text[at:]
    lines = text.split(b"\n")
    if kind == "value":
        try:
            return json.dumps(mutate(json.loads(text), data)).encode()
        except ValueError:
            candidates = json_lines(lines)
        if candidates:
            index = data.draw(st.sampled_from(candidates))
            lines[index] = json.dumps(mutate(json.loads(lines[index]), data)).encode()
            return b"\n".join(lines)
        kind = "line"
    index = data.draw(st.integers(0, len(lines) - 1))
    if kind == "line":
        return b"\n".join([*lines[:index], *lines[index + 1 :]])
    if kind == "twice":
        return b"\n".join([*lines[: index + 1], *lines[index:]])
    if data.draw(st.booleans()):
        return DEEP
    return b"\n".join([*lines[:index], DEEP, *lines[index + 1 :]])


def damaged_bytes(raw: bytes, kind: str, data: st.DataObject) -> bytes:
    if kind == "empty" or not raw:
        return b""
    at = data.draw(st.integers(0, len(raw) - 1))
    if kind == "cut":
        return raw[:at]
    junk = data.draw(st.binary(min_size=1, max_size=8))
    return raw[:at] + junk + raw[at + len(junk) :]


def replace_column(path: Path, data: st.DataObject) -> None:
    table = pq.read_table(path)
    name = data.draw(st.sampled_from(table.column_names))
    rows = table.num_rows
    replacements = {
        "text": pa.array(["x"] * rows),
        "integer": pa.array([2**40] * rows),
        "nan": pa.array([float("nan")] * rows),
        "huge": pa.array([1e300] * rows),
        "nulls": pa.nulls(rows, table.schema.field(name).type),
        "list": pa.array([[1]] * rows),
    }
    column = replacements[data.draw(st.sampled_from(sorted(replacements)))]
    pq.write_table(table.set_column(table.column_names.index(name), name, column), path)


def damage_archive(path: Path, data: st.DataObject) -> str:
    """Damage one member of a zip archive in one way, or the bytes of the archive."""
    kind = data.draw(st.sampled_from((*TEXT_DAMAGE, *BYTE_DAMAGE, "archive")), label="damage")
    raw = path.read_bytes()
    if kind == "archive":
        path.write_bytes(damaged_bytes(raw, data.draw(st.sampled_from(BYTE_DAMAGE)), data))
        return kind
    with zipfile.ZipFile(path) as listing:
        zstd = any(info.compress_type == ZIP_ZSTANDARD for info in listing.infolist())
    with zip_members(path) as archive:
        members = [(name, archive.read(name)) for name in archive.names]
    index = data.draw(st.integers(0, len(members) - 1), label="member")
    name, content = members[index]
    if kind in BYTE_DAMAGE:
        members[index] = (name, damaged_bytes(content, kind, data))
    else:
        members[index] = (name, damaged_text(content, kind, data))
    if zstd:
        path.write_bytes(inspect_tests.zstd_archive(members))
    else:
        with zipfile.ZipFile(path, "w", zipfile.ZIP_DEFLATED) as rewritten:
            for member, member_content in members:
                rewritten.writestr(member, member_content)
    return f"{kind} of member {name}"


def damage(path: Path, data: st.DataObject) -> str:
    """Damage one file in one way and return the kind of the damage."""
    if path.suffix == ".eval":
        return damage_archive(path, data)
    if path.suffix == ".parquet":
        kind = data.draw(st.sampled_from(("column", *BYTE_DAMAGE)), label="damage")
    else:
        kind = data.draw(st.sampled_from((*TEXT_DAMAGE, *BYTE_DAMAGE)), label="damage")
    raw = path.read_bytes()
    if kind == "column":
        replace_column(path, data)
    elif kind in BYTE_DAMAGE:
        path.write_bytes(damaged_bytes(raw, kind, data))
    elif path.suffix == ".gz":
        path.write_bytes(gzip.compress(damaged_text(gzip.decompress(raw), kind, data)))
    else:
        path.write_bytes(damaged_text(raw, kind, data))
    return kind


def load_damaged(name: str, location: Path, data: st.DataObject) -> None:
    """Load a copy of the run at `location` with one file damaged, and check the contract."""
    with tempfile.TemporaryDirectory() as scratch:
        if location.is_file():
            run = Path(scratch) / location.name
            shutil.copy(location, run)
            files = [run]
        else:
            run = Path(scratch) / "run"
            shutil.copytree(location, run)
            files = sorted(path for path in run.rglob("*") if path.is_file())
        target = data.draw(st.sampled_from(files), label="file")
        kind = damage(target, data)
        try:
            bundle = load(name, run)
        except ValueError as error:
            assert target.name in str(error), f"{kind} damage of {target.name}"
        else:
            assert isinstance(bundle, RunBundle)


@pytest.mark.parametrize("name", sorted(RUNS))
def test_each_run_loads_as_it_is_built(name: str, pristine: dict[str, Path]) -> None:
    assert load(name, pristine[name]).events


@pytest.mark.parametrize("log", INSPECT_LOGS)
def test_each_inspect_log_loads_as_it_is(log: str) -> None:
    assert load("inspect", inspect_tests.DATA / log).events


@pytest.mark.parametrize("name", sorted(RUNS))
@settings(derandomize=True, database=None, max_examples=EXAMPLES, deadline=None)
@given(data=st.data())
def test_a_damaged_file_gives_a_bundle_or_an_error_that_names_it(
    name: str, pristine: dict[str, Path], data: st.DataObject
) -> None:
    load_damaged(name, pristine[name], data)


@pytest.mark.parametrize("log", INSPECT_LOGS)
@settings(derandomize=True, database=None, max_examples=INSPECT_EXAMPLES, deadline=None)
@given(data=st.data())
def test_a_damaged_inspect_log_gives_a_bundle_or_an_error_that_names_it(
    log: str, data: st.DataObject
) -> None:
    load_damaged("inspect", inspect_tests.DATA / log, data)
