"""List a Hugging Face bucket and download its files into a local cache.

The service limits the number of requests in a time window and answers 429 beyond it,
with the seconds to the next window in its `ratelimit` header. The client then waits for
that window and sends the request again.

A pull of many thousand files meets lost connections, time-outs and server errors: the
file servers answer 408 when a transfer is slow. The client sends such a request again, a
few times and with a growing wait, before it gives up.
"""

from __future__ import annotations

import os
import re
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from functools import partial
from pathlib import Path
from types import TracebackType
from typing import Any, TypeVar
from urllib.parse import quote

import httpx

BASE_URL = "https://huggingface.co/buckets"
API_URL = "https://huggingface.co/api/buckets"
# How many times one request waits for a new window before the client gives up.
RATE_LIMIT_WAITS = 3
# The wait when the answer does not say when the next window begins.
DEFAULT_WAIT_S = 60.0
# Added to the stated wait, so that the request does not arrive at the end of the old window.
WAIT_MARGIN_S = 1.0
# How many times one request is sent again after a lost connection, a time-out or a
# server error, and the wait before the first of them. The wait doubles each time.
RETRIES = 4
FIRST_RETRY_WAIT_S = 2.0
_WINDOW_RESET = re.compile(r"\bt=(\d+)")
_T = TypeVar("_T")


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
        clock: Callable[[], float] = time.monotonic,
        sleep: Callable[[float], None] = time.sleep,
    ) -> None:
        self.bucket = bucket
        self.directory = cache / bucket
        self._clock = clock
        self._sleep = sleep
        self._lock = threading.Lock()
        self._limited_until = clock()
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
            page, url = self._repeated(partial(self._page, url, parameters))
            # The address of the next page carries its own query.
            parameters = None
            for raw in page:
                if raw["type"] not in ("file", "directory"):
                    raise ValueError(
                        f"{self.uri(raw['path'])} has the unknown entry type {raw['type']!r}"
                    )
                is_directory = raw["type"] == "directory"
                found.append(
                    Entry(raw["path"], is_directory, None if is_directory else raw["size"])
                )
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

        def download() -> None:
            with self._response(url) as response:
                if response.status_code == httpx.codes.NOT_FOUND:
                    raise FileNotFoundError(f"{self.uri(path)} does not exist")
                response.raise_for_status()
                with temporary.open("wb") as handle:
                    for chunk in response.iter_bytes():
                        handle.write(chunk)

        try:
            self._repeated(download)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        os.replace(temporary, target)
        return target

    def _page(
        self, url: str, parameters: dict[str, str] | None
    ) -> tuple[list[dict[str, Any]], str | None]:
        """Return one page of a listing and the address of the next page, if there is one."""
        with self._response(url, parameters) as response:
            response.raise_for_status()
            response.read()
            return response.json(), response.links.get("next", {}).get("url")

    def _repeated(self, request: Callable[[], _T]) -> _T:
        """Run a request, and run it again after a failure that can pass.

        Such a failure is a lost connection, a time-out, or an answer of a time-out (408) or
        of a server error.
        The last try gives its failure to the caller.
        """
        wait = FIRST_RETRY_WAIT_S
        for _ in range(RETRIES):
            try:
                return request()
            except httpx.TransportError:
                pass
            except httpx.HTTPStatusError as error:
                if not _can_pass(error.response):
                    raise
            self._sleep(wait)
            wait *= 2
        return request()

    @contextmanager
    def _response(
        self, url: str, parameters: dict[str, str] | None = None
    ) -> Iterator[httpx.Response]:
        """Send a GET request and give the open response, after any wait for the rate limit.

        All threads of the client wait together: a request does not go out before the
        window that the last 429 answer named.
        """
        for _ in range(RATE_LIMIT_WAITS + 1):
            with self._lock:
                delay = self._limited_until - self._clock()
            if delay > 0:
                self._sleep(delay)
            with self._client.stream("GET", url, params=parameters) as response:
                if response.status_code != httpx.codes.TOO_MANY_REQUESTS:
                    yield response
                    return
                wait = _seconds_to_next_window(response) + WAIT_MARGIN_S
            with self._lock:
                self._limited_until = max(self._limited_until, self._clock() + wait)
        raise RuntimeError(
            f"{url}: the service still limits the rate after {RATE_LIMIT_WAITS} waits"
        )


def _can_pass(response: httpx.Response) -> bool:
    """Tell whether a failed answer can pass when the request is sent again."""
    return response.is_server_error or response.status_code == httpx.codes.REQUEST_TIMEOUT


def _seconds_to_next_window(response: httpx.Response) -> float:
    """Read the wait from a 429 answer: `ratelimit: "name";r=0;t=SECONDS` or `retry-after`."""
    stated = _WINDOW_RESET.search(response.headers.get("ratelimit", ""))
    if stated:
        return float(stated[1])
    retry_after = response.headers.get("retry-after", "")
    return float(retry_after) if retry_after.isdigit() else DEFAULT_WAIT_S
