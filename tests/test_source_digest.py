"""Each command that reads raw logs commits the run to them with a `source.digest`."""

import json
from pathlib import Path
from typing import Any

import httpx
import pytest
from test_ingest_cli import INSPECT_LOG, claude_code_run
from test_swarm_company_adapter import write_run as write_company_run
from test_swarmform_pull import RUN as SWARMFORM_RUN
from test_swarmform_pull import Bucket, bucket_files
from test_swarmharm_adapter import write_run as write_swarmharm_run
from typer.testing import CliRunner

from fieldkit import cli
from fieldkit.cli import app
from fieldkit.evidence.digest import DIGEST_SOURCE, SOURCE_DIGEST_LABEL, tree_digest
from fieldkit.sources import swarmform_bucket, swarmharm_bucket
from fieldkit.sources.hf_dataset import COMPANY_TABLES
from fieldkit.store import Store


def stored_digests(store: Path) -> dict[str, Any]:
    with Store(store).connect() as connection:
        rows = connection.execute(
            "SELECT run_id, subject_kind, subject_id, value, source FROM annotations"
            " WHERE label = ?",
            [SOURCE_DIGEST_LABEL],
        ).fetchall()
    assert all(kind == "run" and subject == run for run, kind, subject, _, _ in rows)
    assert all(source == DIGEST_SOURCE for *_, source in rows)
    return {run: json.loads(value) for run, _, _, value, _ in rows}


def invoke(*arguments: str) -> str:
    outcome = CliRunner().invoke(app, list(arguments))
    assert outcome.exit_code == 0, outcome.output
    return outcome.output


@pytest.mark.parametrize("kind", ["folder", "file"])
def test_ingest_commits_the_run_to_its_location(tmp_path: Path, kind: str) -> None:
    store = tmp_path / "store"
    if kind == "folder":
        location = claude_code_run(tmp_path / "run", "/work")
        invoke("ingest", "claude-code", str(location), "--run-id", "r", "--store", str(store))
    else:
        location = INSPECT_LOG
        invoke("ingest", "inspect", str(location), "--run-id", "r", "--store", str(store))
    assert stored_digests(store) == {"r": tree_digest(location).as_value()}


def test_reanalyse_keeps_the_digest_of_the_inputs(tmp_path: Path) -> None:
    store = tmp_path / "store"
    location = claude_code_run(tmp_path / "run", "/work")
    invoke("ingest", "claude-code", str(location), "--run-id", "r", "--store", str(store))
    before = stored_digests(store)
    invoke("reanalyse", "--store", str(store))
    assert stored_digests(store) == before
    assert before["r"]["files"] == 1


@pytest.fixture
def no_token(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HF_TOKEN", raising=False)


@pytest.mark.usefixtures("no_token")
def test_swarmform_pull_commits_each_run_before_it_drops_the_downloads(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake = Bucket(bucket_files(tmp_path))
    real = cli.HfBucket

    def with_fake(bucket: str, cache: Path, *, token: str | None) -> cli.HfBucket:
        return real(bucket, cache, token=token, transport=httpx.MockTransport(fake))

    monkeypatch.setattr(cli, "HfBucket", with_fake)
    digests = []
    for drop in (False, True):
        store, cache = tmp_path / f"store-{drop}", tmp_path / f"cache-{drop}"
        options = ["--drop-downloads"] if drop else []
        invoke("swarmform-pull", "--store", str(store), "--cache", str(cache), *options)
        digests.append(stored_digests(store))
        run_directory = cache / swarmform_bucket.BUCKET / SWARMFORM_RUN
        if not drop:
            assert digests[0][SWARMFORM_RUN] == tree_digest(run_directory).as_value()
        assert run_directory.is_dir() is not drop
    assert digests[0] == digests[1]
    assert len(digests[0]) == 2


SWARMHARM_RUN = "swarmharm/sol/vendor-model/n2/case-mechanism-r1"


@pytest.mark.usefixtures("no_token")
def test_swarmharm_pull_commits_each_run_to_its_downloaded_files(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = write_swarmharm_run(tmp_path / "made")
    files = {
        "index.json": json.dumps(
            {"batches": [{"output": "/runs/swarmharm/sol", "log": "/runs/swarmharm-sol.log"}]}
        ).encode(),
        "swarmharm-sol.log": f"2\tcase\tmechanism\tcollected\t/runs/{SWARMHARM_RUN}\n".encode(),
    }
    for path in made.rglob("*"):
        if path.is_file():
            files[f"{SWARMHARM_RUN}/{path.relative_to(made)}"] = path.read_bytes()
    resolve = f"/buckets/{swarmharm_bucket.BUCKET}/resolve/"

    def bucket(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix(resolve)
        return httpx.Response(200, content=files[path]) if path in files else httpx.Response(404)

    real = cli.HfBucket

    def with_fake(name: str, cache: Path, *, token: str | None) -> cli.HfBucket:
        return real(name, cache, token=token, transport=httpx.MockTransport(bucket))

    monkeypatch.setattr(cli, "HfBucket", with_fake)
    store, cache = tmp_path / "store", tmp_path / "cache"
    invoke("swarmharm-pull", "--store", str(store), "--cache", str(cache))
    run_directory = cache / swarmharm_bucket.BUCKET / SWARMHARM_RUN
    assert stored_digests(store) == {SWARMHARM_RUN: tree_digest(run_directory).as_value()}
    assert tree_digest(run_directory) == tree_digest(made)


@pytest.mark.usefixtures("no_token")
def test_company_pull_commits_each_run_to_its_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    made = write_company_run(tmp_path / "made")
    files = {
        f"data/{table}/demo.parquet": (made / f"{table}.parquet").read_bytes()
        for table in COMPANY_TABLES
    }

    def hub(request: httpx.Request) -> httpx.Response:
        path = request.url.path.removeprefix("/datasets/org/logs/resolve/main/")
        return httpx.Response(200, content=files[path]) if path in files else httpx.Response(404)

    real = cli.HfDataset

    def with_fake(repo: str, cache: Path, *, token: str | None) -> cli.HfDataset:
        return real(repo, cache, token=token, transport=httpx.MockTransport(hub))

    monkeypatch.setattr(cli, "HfDataset", with_fake)
    store, cache = tmp_path / "store", tmp_path / "cache"
    invoke("company-pull", "org/logs", "demo", "--store", str(store), "--cache", str(cache))
    run_directory = cache / "org/logs" / "runs" / "demo"
    assert stored_digests(store) == {"org/logs/demo": tree_digest(run_directory).as_value()}
    assert tree_digest(run_directory).files == len(COMPANY_TABLES)
