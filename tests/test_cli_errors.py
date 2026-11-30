import sys
from pathlib import Path

import pytest
from typer.testing import CliRunner

from fieldkit.cli import DEBUG_VARIABLE, app, main

INSPECT_LOG = Path(__file__).parent / "data" / "inspect" / "clean.eval"


def invoke(*arguments: str) -> tuple[int, str]:
    outcome = CliRunner().invoke(app, list(arguments))
    return outcome.exit_code, " ".join(outcome.output.replace("│", " ").split())


def run_main(monkeypatch: pytest.MonkeyPatch, *arguments: str) -> int:
    monkeypatch.setattr(sys, "argv", ["fieldkit", *arguments])
    with pytest.raises(SystemExit) as stopped:
        main()
    code = stopped.value.code
    return code if isinstance(code, int) else 1


@pytest.mark.parametrize(
    "command",
    [
        ["coverage"],
        ["sql", "SELECT 1"],
        ["check-extraction"],
        ["transfers"],
        ["reanalyse"],
        ["check-coupling"],
    ],
)
def test_a_command_that_reads_a_store_refuses_a_folder_without_one(
    tmp_path: Path, command: list[str]
) -> None:
    code, output = invoke(*command, "--store", str(tmp_path / "typo"))
    assert code == 2
    assert "holds no fieldkit store" in output


@pytest.mark.parametrize(
    "command",
    [
        ["coverage"],
        ["transfers"],
        ["reanalyse"],
        ["trace", "--from", "0"],
        ["trace", "--to", "0"],
    ],
)
def test_a_command_refuses_a_run_that_the_store_does_not_hold(
    tmp_path: Path, command: list[str]
) -> None:
    store = tmp_path / "store"
    ingested, _ = invoke(
        "ingest", "inspect", str(INSPECT_LOG), "--run-id", "r1", "--store", str(store)
    )
    assert ingested == 0
    code, output = invoke(*command, "--run", "r2", "--store", str(store))
    assert code == 2
    assert "holds no run 'r2'" in output


def test_an_unknown_adapter_is_a_usage_error(tmp_path: Path) -> None:
    code, output = invoke("ingest", "nosuch", str(tmp_path), "--run-id", "r", "--store", "s")
    assert code == 2
    assert "no adapter named 'nosuch'; installed: atif, chat, claude-code" in output


def test_a_missing_input_is_a_usage_error(tmp_path: Path) -> None:
    missing = tmp_path / "missing"
    code, output = invoke("ingest", "claude-code", str(missing), "--run-id", "r", "--store", "s")
    assert code == 2
    assert "does not exist" in output
    assert not (tmp_path / "s").exists()


def test_main_prints_an_input_error_as_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(DEBUG_VARIABLE, raising=False)
    (tmp_path / "empty").mkdir()
    store = str(tmp_path / "store")
    code = run_main(
        monkeypatch,
        "ingest",
        "claude-code",
        str(tmp_path / "empty"),
        "--run-id",
        "r",
        "--store",
        store,
    )
    error = capsys.readouterr().err
    assert code == 1
    assert error.startswith("error: ")
    assert "holds no agent logs" in error
    assert "Traceback" not in error


def test_main_prints_a_query_error_as_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(DEBUG_VARIABLE, raising=False)
    store = str(tmp_path / "store")
    assert (
        run_main(
            monkeypatch, "ingest", "inspect", str(INSPECT_LOG), "--run-id", "r", "--store", store
        )
        == 0
    )
    capsys.readouterr()
    assert run_main(monkeypatch, "sql", "SELECT * FROM nosuch", "--store", store) == 1
    error = capsys.readouterr().err
    assert error.startswith("error: Catalog Error")


def test_main_keeps_the_traceback_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv(DEBUG_VARIABLE, "1")
    (tmp_path / "empty").mkdir()
    monkeypatch.setattr(
        sys,
        "argv",
        [
            "fieldkit",
            "ingest",
            "claude-code",
            str(tmp_path / "empty"),
            "--run-id",
            "r",
            "--store",
            str(tmp_path / "s"),
        ],
    )
    with pytest.raises(ValueError, match="holds no agent logs"):
        main()


def test_main_keeps_the_traceback_of_a_fault(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv(DEBUG_VARIABLE, raising=False)

    def broken() -> None:
        raise RuntimeError("a fault of fieldkit")

    monkeypatch.setattr("fieldkit.cli.app", broken)
    with pytest.raises(RuntimeError, match="a fault of fieldkit"):
        main()


def test_main_prints_a_missing_file_of_a_run_as_one_line(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.delenv(DEBUG_VARIABLE, raising=False)
    run = tmp_path / "run"
    run.mkdir()
    store = str(tmp_path / "store")
    assert (
        run_main(monkeypatch, "ingest", "swarmform", str(run), "--run-id", "r", "--store", store)
        == 1
    )
    error = capsys.readouterr().err
    assert error.startswith("error: ")
    assert "registration.json" in error
    assert "Traceback" not in error
