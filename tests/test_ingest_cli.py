import json
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fieldkit.cli import app
from fieldkit.enrich import CWD_UNKNOWN
from fieldkit.model import OPAQUE_LABEL
from fieldkit.store import Store

INSPECT_LOG = Path(__file__).parent / "data" / "inspect" / "clean.eval"


def ingest(store: Path, adapter: str, location: Path, *options: str) -> tuple[int, str]:
    outcome = CliRunner().invoke(
        app,
        ["ingest", adapter, str(location), "--run-id", "r", "--store", str(store), *options],
    )
    return outcome.exit_code, outcome.output


def opaque_reasons(store: Path) -> list[str]:
    with Store(store).connect() as connection:
        rows = connection.execute(
            "SELECT value FROM annotations WHERE label = ?", [OPAQUE_LABEL]
        ).fetchall()
    return [reason for (value,) in rows for reason in json.loads(value)]


def run_record(store: Path) -> tuple[str | None, dict[str, object]]:
    with Store(store).connect() as connection:
        shell_cwd, attributes = connection.execute(
            "SELECT shell_cwd, attributes FROM runs"
        ).fetchone()
    return shell_cwd, json.loads(attributes)


def claude_code_run(directory: Path, cwd: str) -> Path:
    records = [
        {"type": "system", "subtype": "init", "cwd": cwd, "model": "m", "session_id": "s1"},
        {
            "type": "assistant",
            "timestamp": "2026-03-01T12:00:01Z",
            "message": {
                "content": [
                    {"type": "tool_use", "id": "a", "name": "Bash", "input": {"command": "ls"}}
                ]
            },
        },
        {
            "type": "user",
            "timestamp": "2026-03-01T12:00:02Z",
            "message": {"content": [{"type": "tool_result", "tool_use_id": "a"}]},
        },
        {"type": "result", "subtype": "success", "num_turns": 1},
    ]
    directory.mkdir()
    (directory / "Ada.jsonl").write_text("".join(json.dumps(r) + "\n" for r in records))
    return directory


def test_without_a_start_directory_the_relative_paths_of_a_sandbox_are_unknown(
    tmp_path: Path,
) -> None:
    store = tmp_path / "store"
    assert ingest(store, "inspect", INSPECT_LOG)[0] == 0
    reasons = opaque_reasons(store)
    assert reasons
    assert all(reason.startswith(CWD_UNKNOWN) for reason in reasons)
    assert run_record(store)[0] is None


def test_a_declared_start_directory_places_the_relative_paths(tmp_path: Path) -> None:
    store = tmp_path / "store"
    code, output = ingest(store, "inspect", INSPECT_LOG, "--shell-cwd", "//root/")
    assert code == 0, output
    assert opaque_reasons(store) == []
    shell_cwd, attributes = run_record(store)
    assert (shell_cwd, attributes["cwd_evidence"]) == ("/root", "declared")
    with Store(store).connect() as connection:
        written = connection.execute(
            "SELECT count(*) FROM footprints WHERE effect = 'write' AND resource LIKE ?",
            ["%/root/out/%"],
        ).fetchone()[0]
    assert written > 0


def test_a_relative_start_directory_is_refused(tmp_path: Path) -> None:
    code, output = ingest(tmp_path / "store", "inspect", INSPECT_LOG, "--shell-cwd", "root")
    assert code != 0
    assert "'root' is not an absolute path" in " ".join(output.replace("│", " ").split())
    assert not (tmp_path / "store").exists()


@pytest.mark.parametrize("declared", ["/lab/run", "/lab/run/."])
def test_a_declared_directory_that_the_logs_prove_changes_nothing(
    tmp_path: Path, declared: str
) -> None:
    store = tmp_path / "store"
    location = claude_code_run(tmp_path / "logs", "/lab/run")
    code, output = ingest(store, "claude-code", location, "--shell-cwd", declared)
    assert code == 0, output
    shell_cwd, attributes = run_record(store)
    assert (shell_cwd, attributes["cwd_evidence"]) == ("/lab/run", "claude-code init.cwd")


def inspect_run_with_pwd(path: Path, directory: str) -> Path:
    """An Inspect log of a docker sandbox whose `pwd` proves the start directory."""
    command = "pwd"
    sample = {
        "id": 1,
        "epoch": 1,
        "events": [
            {
                "event": "span_begin",
                "timestamp": "2026-03-01T12:00:00+00:00",
                "id": "s",
                "type": "tool",
                "name": "bash",
            },
            {
                "event": "tool",
                "timestamp": "2026-03-01T12:00:00+00:00",
                "completed": "2026-03-01T12:00:01+00:00",
                "function": "bash",
                "arguments": {"command": command},
                "result": f"{directory}\n",
            },
            {
                "event": "sandbox",
                "span_id": "s",
                "timestamp": "2026-03-01T12:00:00.5+00:00",
                "action": "exec",
                "cmd": f"bash --login -c {command}",
                "options": {},
                "result": 0,
            },
        ],
    }
    spec = {"created": "2026-03-01T12:00:00+00:00", "sandbox": {"type": "docker"}}
    path.write_text(json.dumps({"version": 2, "eval": spec, "samples": [sample]}))
    return path


def test_a_directory_that_an_inspect_log_proves_wins_over_a_declared_one(tmp_path: Path) -> None:
    location = inspect_run_with_pwd(tmp_path / "log.json", "/root")
    code, output = ingest(tmp_path / "refused", "inspect", location, "--shell-cwd", "/other")
    assert code != 0
    assert "prove the start directory /root, not /other" in " ".join(
        output.replace("│", " ").split()
    )

    store = tmp_path / "store"
    code, output = ingest(store, "inspect", location, "--shell-cwd", "/root")
    assert code == 0, output
    shell_cwd, attributes = run_record(store)
    assert (shell_cwd, attributes["cwd_evidence"]) == ("/root", "pwd-output")


def test_a_declared_directory_against_the_logs_is_refused(tmp_path: Path) -> None:
    store = tmp_path / "store"
    location = claude_code_run(tmp_path / "logs", "/lab/run")
    code, output = ingest(store, "claude-code", location, "--shell-cwd", "/other")
    assert code != 0
    assert "prove the start directory /lab/run, not /other" in " ".join(
        output.replace("│", " ").split()
    )
    assert not store.exists()
