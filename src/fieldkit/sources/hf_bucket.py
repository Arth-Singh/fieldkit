"""List a Hugging Face bucket and download its files into a local cache."""

from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from types import TracebackType
from urllib.parse import quote

import httpx

BASE_URL = "https://huggingface.co/buckets"
API_URL = "https://huggingface.co/api/buckets"


@dataclass(frozen=True)
class Entry:
    """A file or a directory of a bucket. `size` is in bytes, and None for a directory."""

    path: str
    is_directory: bool
    size: int | None

    @property
    def name(self) -> str:
        return self.path.rsplit("/", 1)[-1]


class HfBucket:
    """A bucket such as `org/name`. Files land under `cache / org / name / <path>`."""

    def __init__(
        self,
        bucket: str,
        cache: Path,
        *,
        token: str | None = None,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self.bucket = bucket
        self.directory = cache / bucket
        headers = {"Authorization": f"Bearer {token}"} if token else {}
        self._client = httpx.Client(
            headers=headers,
            follow_redirects=True,
            timeout=httpx.Timeout(120.0, connect=20.0),
            transport=transport or httpx.HTTPTransport(retries=3),
        )

    def __enter__(self) -> HfBucket:
        return self

    def __exit__(
        self,
        exc_type: type[BaseException] | None,
        exc: BaseException | None,
        traceback: TracebackType | None,
    ) -> None:
        self._client.close()

    def uri(self, path: str) -> str:
        return f"hf-bucket://{self.bucket}/{path}"

    def entries(self, directory: str) -> list[Entry]:
        """Return the files and directories directly in `directory`, in the order of the bucket.

        The result is empty for a directory the bucket does not have: the bucket does not
        tell an absent directory from an empty one.
        """
        url: str | None = f"{API_URL}/{self.bucket}/tree/{quote(directory)}"
        parameters: dict[str, str] | None = {"recursive": "false"}
        found: list[Entry] = []
        while url is not None:
            response = self._client.get(url, params=parameters)
            response.raise_for_status()
            for raw in response.json():
                if raw["type"] not in ("file", "directory"):
                    raise ValueError(
                        f"{self.uri(raw['path'])} has the unknown entry type {raw['type']!r}"
                    )
                is_directory = raw["type"] == "directory"
                found.append(
                    Entry(raw["path"], is_directory, None if is_directory else raw["size"])
                )
            # The address of the next page carries its own query.
            url = response.links.get("next", {}).get("url")
            parameters = None
        return found

    def fetch(self, path: str) -> Path:
        """Return the local copy of `path`, downloading it when the cache has none.

        Raises FileNotFoundError when the bucket has no such file.
        """
        target = self.directory / path
        if target.is_file():
            return target
        target.parent.mkdir(parents=True, exist_ok=True)
        temporary = target.with_name(f".{target.name}.part")
        url = f"{BASE_URL}/{self.bucket}/resolve/{quote(path)}"
        with self._client.stream("GET", url) as response:
            if response.status_code == httpx.codes.NOT_FOUND:
                raise FileNotFoundError(f"{self.uri(path)} does not exist")
            response.raise_for_status()
            with temporary.open("wb") as handle:
                for chunk in response.iter_bytes():
                    handle.write(chunk)
        os.replace(temporary, target)
        return target
