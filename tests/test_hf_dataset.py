from pathlib import Path

import httpx
import pytest

from fieldkit.sources.hf_dataset import HfDataset, default_token, fetch_company_run

REPO = "org/logs"
FILES = {
    "data/runs/runs.parquet": b"runs",
    "data/transcripts/demo.parquet": b"transcripts of demo",
    "data/turns/demo.parquet": b"turns of demo",
    "data/board/demo.parquet": b"board of demo",
    "data/requests/demo.parquet": b"requests of demo",
    "data/transcripts/partial.parquet": b"transcripts of partial",
}


class FakeHub:
    """Serves FILES of a private repository to requests that carry the right token."""

    def __init__(self, token: str | None = None) -> None:
        self.token = token
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        prefix = f"/datasets/{REPO}/resolve/main/"
        assert request.url.path.startswith(prefix)
        path = request.url.path.removeprefix(prefix)
        self.requests.append(path)
        if (
            self.token is not None
            and request.headers.get("Authorization") != f"Bearer {self.token}"
        ):
            return httpx.Response(401)
        if path not in FILES:
            return httpx.Response(404)
        return httpx.Response(200, content=FILES[path])


def open_dataset(tmp_path: Path, fake: FakeHub, token: str | None = None) -> HfDataset:
    return HfDataset(REPO, tmp_path, token=token, transport=httpx.MockTransport(fake))


def test_fetch_downloads_once_and_then_uses_the_cache(tmp_path: Path) -> None:
    fake = FakeHub()
    with open_dataset(tmp_path, fake) as dataset:
        first = dataset.fetch("data/runs/runs.parquet")
        second = dataset.fetch("data/runs/runs.parquet")
    assert first == second == tmp_path / "org/logs/data/runs/runs.parquet"
    assert first.read_bytes() == b"runs"
    assert fake.requests == ["data/runs/runs.parquet"]
    assert not list(tmp_path.rglob("*.part"))


def test_fetch_of_an_absent_file_raises_and_leaves_no_file(tmp_path: Path) -> None:
    with (
        open_dataset(tmp_path, FakeHub()) as dataset,
        pytest.raises(FileNotFoundError, match=r"hf-dataset://org/logs/data/nope\.parquet"),
    ):
        dataset.fetch("data/nope.parquet")
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


def test_fetch_sends_the_token_of_a_private_repository(tmp_path: Path) -> None:
    with open_dataset(tmp_path, FakeHub(token="secret"), token="secret") as dataset:
        assert dataset.fetch("data/runs/runs.parquet").read_bytes() == b"runs"


def test_fetch_without_access_is_a_clear_error(tmp_path: Path) -> None:
    with (
        open_dataset(tmp_path, FakeHub(token="secret")) as dataset,
        pytest.raises(PermissionError, match=r"no access to hf-dataset://org/logs/.*HF_TOKEN"),
    ):
        dataset.fetch("data/runs/runs.parquet")
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]


def test_fetch_company_run_lays_the_tables_out_as_one_run_directory(tmp_path: Path) -> None:
    fake = FakeHub()
    with open_dataset(tmp_path, fake) as dataset:
        location = fetch_company_run(dataset, "demo")
        again = fetch_company_run(dataset, "demo")
    assert location == again == tmp_path / "org/logs/runs/demo"
    assert {path.name: path.read_bytes() for path in location.iterdir()} == {
        "transcripts.parquet": b"transcripts of demo",
        "turns.parquet": b"turns of demo",
        "board.parquet": b"board of demo",
        "requests.parquet": b"requests of demo",
    }
    assert fake.requests == [
        "data/transcripts/demo.parquet",
        "data/turns/demo.parquet",
        "data/board/demo.parquet",
        "data/requests/demo.parquet",
    ]


def test_fetch_company_run_fails_when_a_table_is_absent(tmp_path: Path) -> None:
    with (
        open_dataset(tmp_path, FakeHub()) as dataset,
        pytest.raises(FileNotFoundError, match=r"data/turns/partial\.parquet"),
    ):
        fetch_company_run(dataset, "partial")


@pytest.mark.parametrize("run", ["", "..", "a/b"])
def test_fetch_company_run_rejects_a_run_name_that_is_a_path(tmp_path: Path, run: str) -> None:
    fake = FakeHub()
    with open_dataset(tmp_path, fake) as dataset, pytest.raises(ValueError, match="run name"):
        fetch_company_run(dataset, run)
    assert fake.requests == []


def test_default_token_prefers_the_environment_over_the_token_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.delenv("HF_TOKEN", raising=False)
    assert default_token() is None

    token_file = tmp_path / ".cache/huggingface/token"
    token_file.parent.mkdir(parents=True)
    token_file.write_text("from-file\n")
    assert default_token() == "from-file"

    monkeypatch.setenv("HF_TOKEN", "from-environment")
    assert default_token() == "from-environment"

    monkeypatch.setenv("HF_TOKEN", "")
    token_file.write_text("\n")
    assert default_token() is None
