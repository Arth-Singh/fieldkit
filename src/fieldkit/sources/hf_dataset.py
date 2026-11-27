"""Download files from a Hugging Face dataset repository into a local cache."""

from __future__ import annotations

import os
from pathlib import Path
from types import TracebackType
from urllib.parse import quote

import httpx

BASE_URL = "https://huggingface.co/datasets"
REVISION = "main"
TOKEN_VARIABLE = "HF_TOKEN"
TOKEN_FILE = Path(".cache/huggingface/token")
COMPANY_TABLES = ("transcripts", "turns", "board", "requests")


class HfDataset:
    """A dataset repository such as `org/name`. Files land under `cache / org / name`."""

    def __init__(
        self,
        repo: str,
        cache: Path,
        *,
        token: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.repo = repo
        self.directory = cache / repo
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.Client(
            headers=headers,
            follow_redirects=True,
            timeout=httpx.Timeout(120.0, connect=20.0),
            transport=transport or httpx.HTTPTransport(retries=3),
        )

    def __enter__(self) -> HfDataset:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._client.close()

    def uri(self, path: str) -> str:
        return f"hf-dataset://{self.repo}/{path}"

    def fetch(self, path: str, *, local_path: str | None = None) -> Path:
        """Return the local copy of `path`, downloading it when the cache has none.

        The copy lives at `local_path` under the cache directory of the repository, or at
        `path` when no `local_path` is given. Raises FileNotFoundError when the repository
        has no such file and PermissionError when the token gives no access to it.
        """
        target = self.directory / (local_path or path)
        if target.is_file():
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.part")
        url = f"{BASE_URL}/{self.repo}/resolve/{REVISION}/{quote(path)}"
        with self._client.stream("GET", url) as response:
            if response.status_code == httpx.codes.NOT_FOUND:
                raise FileNotFoundError(f"{self.uri(path)} does not exist")
            if response.status_code in (httpx.codes.UNAUTHORIZED, httpx.codes.FORBIDDEN):
                raise PermissionError(
                    f"no access to {self.uri(path)} (HTTP {response.status_code}): pass a token "
                    f"that can read the repository, for example through {TOKEN_VARIABLE}"
                )
            response.raise_for_status()
            with temporary.open("wb") as handle:
                for chunk in response.iter_bytes():
                    handle.write(chunk)
        os.replace(temporary, target)
        return target


def fetch_company_run(dataset: HfDataset, run: str) -> Path:
    """Download the tables of one swarm company run and return the local run directory.

    The repository keeps one file per table and run, `data/<table>/<run>.parquet`. The run
    directory holds them as `<table>.parquet`, which is the layout the `swarm-company`
    adapter reads.
    """
    if not run or "/" in run or run in (".", ".."):
        raise ValueError(f"run name must be one path component, got {run!r}")
    for table in COMPANY_TABLES:
        dataset.fetch(f"data/{table}/{run}.parquet", local_path=f"runs/{run}/{table}.parquet")
    return dataset.directory / "runs" / run


def default_token() -> str | None:
    """Return the Hugging Face token of this machine, or None when it has none.

    The `HF_TOKEN` environment variable wins over the token file that the Hugging Face
    command line tool writes to `~/.cache/huggingface/token`.
    """
    from_environment = os.environ.get(TOKEN_VARIABLE, "").strip()
    if from_environment:
        return from_environment
    token_file = Path.home() / TOKEN_FILE
    if not token_file.is_file():
        return None
    return token_file.read_text(encoding="utf-8").strip() or None
