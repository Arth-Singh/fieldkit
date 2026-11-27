"""Download files from a Hugging Face bucket into a local cache."""

from __future__ import annotations

import os
from pathlib import Path
from types import TracebackType
from urllib.parse import quote

import httpx

BASE_URL = "https://huggingface.co/buckets"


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
