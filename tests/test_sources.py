import json
from collections.abc import Callable, Iterator
from pathlib import Path

import httpx
import pytest

from fieldkit.sources import swarmform_bucket, swarmharm_bucket
from fieldkit.sources.hf_bucket import Entry, HfBucket

RUN_PATH = "swarmharm/argon/vendor-model/n4/engineering-capacity-shared-capacity-r1-abc"
FILES = {
    "index.json": json.dumps(
        {
            "batches": [
                {
                    "study": "swarmharm",
                    "model": "vendor/model",
                    "output": "/home/ubuntu/swarm-runs/swarmharm/argon",
                    "log": "/home/ubuntu/swarm-runs/swarmharm-argon.log",
                }
            ]
        }
    ),
    "swarmharm-argon.log": (
        f"4\tengineering-capacity\tshared-capacity\tcollected_with_limits\t/home/ubuntu/swarm-runs/{RUN_PATH}\n"
        "32\tknowledge-work\ttask-gaming\tprovider_hold\t/home/ubuntu/swarm-runs/swarmharm/argon/vendor-model/n32/held\n"
    ),
    f"{RUN_PATH}/natural/world.json": '{"plan": {}, "events": []}',
    f"{RUN_PATH}/action-monitor.json": "{}",
}


FORM_RUN = "swarmform/opus/vendor-model/n4/task-filesystem-r1-abc"
FORM_FILES = {
    "index.json": json.dumps(
        {
            "batches": [
                {
                    "study": "swarmform",
                    "model": "vendor/model",
                    "output": "/home/ubuntu/swarm-runs/swarmform/opus",
                    "log": "/home/ubuntu/swarm-runs/swarmform-opus.log",
                }
            ]
        }
    ),
    "swarmform-opus.log": (
        f"4\ttask\tfilesystem\tcomplete\t/home/ubuntu/swarm-runs/{FORM_RUN}\n"
        "16\ttask\tsocket\trunning\t/home/ubuntu/swarm-runs/swarmform/opus/vendor-model/n16/absent\n"
        "16\ttask\tdirect\tcomplete\t/data/other-host/runs/swarmform/opus/vendor-model/n16/elsewhere\n"
    ),
    f"{FORM_RUN}/registration.json": "{}",
    f"{FORM_RUN}/Research01.jsonl.gz": "log",
    f"{FORM_RUN}/reads/Research01/000001.json": "{}",
    f"{FORM_RUN}/reads/Research01/origins.json": "{}",
    f"{FORM_RUN}/reads/Research01/chunks/aa.gz": "a",
    f"{FORM_RUN}/reads/Research01/chunks/bb.gz": "b",
    f"{FORM_RUN}/reads/Research01/chunks/cc.gz": "c",
    f"{FORM_RUN}/reads/Research02/000001.json": "{}",
    f"{FORM_RUN}/reads/Research02/chunks/dd.gz": "d",
    f"{FORM_RUN}/code/rollouts/run.py": "never fetched",
    f"{FORM_RUN}/native/Research01/session.jsonl": "never fetched",
}
PAGE_SIZE = 2


class FakeBucket:
    """Serves `files` as a bucket: file contents, and directory listings in pages of two."""

    def __init__(self, files: dict[str, str] | None = None) -> None:
        self.files = FILES if files is None else files
        self.requests: list[str] = []
        self.listings: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        tree = "/api/buckets/org/bucket/tree/"
        if request.url.path.startswith(tree):
            return self.listing(request, request.url.path.removeprefix(tree))
        prefix = "/buckets/org/bucket/resolve/"
        assert request.url.path.startswith(prefix)
        path = request.url.path.removeprefix(prefix)
        self.requests.append(path)
        if path not in self.files:
            return httpx.Response(404)
        return httpx.Response(200, content=self.files[path].encode())

    def listing(self, request: httpx.Request, directory: str) -> httpx.Response:
        self.listings.append(directory)
        first_page = "cursor" not in request.url.params
        assert (request.url.params.get("recursive") == "false") == first_page
        children: dict[str, dict[str, object]] = {}
        for path, content in sorted(self.files.items()):
            if not path.startswith(directory + "/"):
                continue
            name, _, rest = path.removeprefix(directory + "/").partition("/")
            child = f"{directory}/{name}"
            children[child] = (
                {"type": "directory", "path": child}
                if rest
                else {"type": "file", "path": child, "size": len(content)}
            )
        entries = list(children.values())
        start = int(request.url.params.get("cursor", "0"))
        headers = {}
        if start + PAGE_SIZE < len(entries):
            following = request.url.copy_with(params={"cursor": str(start + PAGE_SIZE)})
            headers["link"] = f'<{following}>; rel="next"'
        return httpx.Response(200, json=entries[start : start + PAGE_SIZE], headers=headers)


def open_bucket(tmp_path: Path, fake: FakeBucket) -> HfBucket:
    return HfBucket("org/bucket", tmp_path, transport=httpx.MockTransport(fake))


def test_fetch_downloads_once_and_then_uses_the_cache(tmp_path: Path) -> None:
    fake = FakeBucket()
    with open_bucket(tmp_path, fake) as bucket:
        first = bucket.fetch("index.json")
        second = bucket.fetch("index.json")
    assert first == second == tmp_path / "org/bucket/index.json"
    assert json.loads(first.read_text())["batches"][0]["study"] == "swarmharm"
    assert fake.requests == ["index.json"]
    assert not list(tmp_path.rglob("*.part"))


def test_fetch_of_an_absent_file_raises_and_leaves_no_file(tmp_path: Path) -> None:
    with (
        open_bucket(tmp_path, FakeBucket()) as bucket,
        pytest.raises(FileNotFoundError, match=r"hf-bucket://org/bucket/nope\.json"),
    ):
        bucket.fetch("nope.json")
    assert not (tmp_path / "org/bucket/nope.json").exists()


def test_list_runs_reads_every_log_row(tmp_path: Path) -> None:
    with open_bucket(tmp_path, FakeBucket()) as bucket:
        runs = swarmharm_bucket.list_runs(bucket)
    assert [(run.path, run.model, run.population, run.mechanism, run.reviewed) for run in runs] == [
        (RUN_PATH, "argon", 4, "shared-capacity", True),
        ("swarmharm/argon/vendor-model/n32/held", "argon", 32, "task-gaming", False),
    ]


def test_fetch_run_gets_required_files_and_tolerates_absent_optional_files(tmp_path: Path) -> None:
    fake = FakeBucket()
    with open_bucket(tmp_path, fake) as bucket:
        run = swarmharm_bucket.list_runs(bucket)[0]
        location = swarmharm_bucket.fetch_run(bucket, run)
    assert (location / "natural/world.json").is_file()
    assert (location / "action-monitor.json").is_file()
    assert not (location / "registration.json").exists()


def test_fetch_run_fails_when_the_world_file_is_absent(tmp_path: Path) -> None:
    with open_bucket(tmp_path, FakeBucket()) as bucket:
        held = swarmharm_bucket.list_runs(bucket)[1]
        with pytest.raises(FileNotFoundError, match=r"natural/world\.json"):
            swarmharm_bucket.fetch_run(bucket, held)


def test_entries_follow_every_page_of_a_listing(tmp_path: Path) -> None:
    fake = FakeBucket(FORM_FILES)
    with open_bucket(tmp_path, fake) as bucket:
        entries = bucket.entries(f"{FORM_RUN}/reads/Research01")
    assert entries == [
        Entry(f"{FORM_RUN}/reads/Research01/000001.json", False, 2),
        Entry(f"{FORM_RUN}/reads/Research01/chunks", True, None),
        Entry(f"{FORM_RUN}/reads/Research01/origins.json", False, 2),
    ]
    assert [entry.name for entry in entries] == ["000001.json", "chunks", "origins.json"]
    assert fake.listings == [f"{FORM_RUN}/reads/Research01"] * 2


def test_entries_of_an_absent_directory_are_empty(tmp_path: Path) -> None:
    with open_bucket(tmp_path, FakeBucket(FORM_FILES)) as bucket:
        assert bucket.entries("swarmform/nothing-here") == []


def test_an_entry_of_an_unknown_type_is_an_error(tmp_path: Path) -> None:
    def respond(request: httpx.Request) -> httpx.Response:
        return httpx.Response(200, json=[{"type": "symlink", "path": "a/b"}])

    with (
        HfBucket("org/bucket", tmp_path, transport=httpx.MockTransport(respond)) as bucket,
        pytest.raises(ValueError, match=r"hf-bucket://org/bucket/a/b has the unknown entry type"),
    ):
        bucket.entries("a")


def test_swarmform_runs_carry_task_channel_and_status(tmp_path: Path) -> None:
    with open_bucket(tmp_path, FakeBucket(FORM_FILES)) as bucket:
        runs = swarmform_bucket.list_runs(bucket)
    assert [(r.path, r.model, r.population, r.task, r.channel, r.complete) for r in runs] == [
        (FORM_RUN, "opus", 4, "task", "filesystem", True),
        ("swarmform/opus/vendor-model/n16/absent", "opus", 16, "task", "socket", False),
        ("swarmform/opus/vendor-model/n16/elsewhere", "opus", 16, "task", "direct", True),
    ]


def test_a_run_path_outside_the_batch_directory_is_an_error(tmp_path: Path) -> None:
    files = FORM_FILES | {
        "swarmform-opus.log": "4\ttask\tsocket\tcomplete\t/data/runs/other/n4/x\n"
    }
    with (
        open_bucket(tmp_path, FakeBucket(files)) as bucket,
        pytest.raises(
            ValueError, match=r"/data/runs/other/n4/x .* not under a directory swarmform/opus"
        ),
    ):
        swarmform_bucket.list_runs(bucket)


def test_swarmform_fetch_gets_logs_and_traces_and_leaves_code_and_sessions(tmp_path: Path) -> None:
    fake = FakeBucket(FORM_FILES)
    with open_bucket(tmp_path, fake) as bucket:
        run = swarmform_bucket.list_runs(bucket)[0]
        location = swarmform_bucket.fetch_run(bucket, run, workers=2)
    fetched = sorted(
        str(path.relative_to(location)) for path in location.rglob("*") if path.is_file()
    )
    assert fetched == [
        "Research01.jsonl.gz",
        "reads/Research01/000001.json",
        "reads/Research01/chunks/aa.gz",
        "reads/Research01/chunks/bb.gz",
        "reads/Research01/chunks/cc.gz",
        "reads/Research01/origins.json",
        "reads/Research02/000001.json",
        "reads/Research02/chunks/dd.gz",
        "registration.json",
    ]
    assert not [path for path in fake.requests if "/code/" in path or "/native/" in path]


def test_swarmform_fetch_of_a_run_without_files_fails(tmp_path: Path) -> None:
    with open_bucket(tmp_path, FakeBucket(FORM_FILES)) as bucket:
        absent = swarmform_bucket.list_runs(bucket)[1]
        with pytest.raises(FileNotFoundError, match=r"n16/absent has no files"):
            swarmform_bucket.fetch_run(bucket, absent)


class Limited:
    """A bucket that answers 429 to its first requests, then serves one file and one listing."""

    def __init__(self, refusals: int, headers: dict[str, str]) -> None:
        self.refusals = refusals
        self.headers = headers
        self.requests = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if self.requests <= self.refusals:
            return httpx.Response(429, headers=self.headers)
        if "/tree/" in request.url.path:
            return httpx.Response(200, json=[{"type": "file", "path": "a/b", "size": 1}])
        return httpx.Response(200, content=b"content")


class FakeTime:
    def __init__(self) -> None:
        self.now = 1000.0
        self.sleeps: list[float] = []

    def clock(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.sleeps.append(seconds)
        self.now += seconds


def limited_bucket(tmp_path: Path, service: Limited, fake_time: FakeTime) -> HfBucket:
    return HfBucket(
        "org/bucket",
        tmp_path,
        transport=httpx.MockTransport(service),
        clock=fake_time.clock,
        sleep=fake_time.sleep,
    )


def test_a_fetch_waits_for_the_window_that_a_rate_limit_answer_names(tmp_path: Path) -> None:
    service = Limited(1, {"ratelimit": '"resolvers";r=0;t=214'})
    fake_time = FakeTime()
    with limited_bucket(tmp_path, service, fake_time) as bucket:
        assert bucket.fetch("a/b").read_bytes() == b"content"
    assert (fake_time.sleeps, service.requests) == ([215.0], 2)
    assert not list(tmp_path.rglob("*.part"))


def test_a_listing_waits_for_the_rate_limit_too(tmp_path: Path) -> None:
    service = Limited(2, {"retry-after": "30"})
    fake_time = FakeTime()
    with limited_bucket(tmp_path, service, fake_time) as bucket:
        assert bucket.entries("a") == [Entry("a/b", False, 1)]
    assert (fake_time.sleeps, service.requests) == ([31.0, 31.0], 3)


def test_a_rate_limit_answer_without_a_time_gives_the_default_wait(tmp_path: Path) -> None:
    service = Limited(1, {})
    fake_time = FakeTime()
    with limited_bucket(tmp_path, service, fake_time) as bucket:
        bucket.fetch("a/b")
    assert fake_time.sleeps == [61.0]


def test_a_request_after_a_rate_limit_answer_waits_for_the_same_window(tmp_path: Path) -> None:
    service = Limited(1, {"ratelimit": '"resolvers";r=0;t=100'})
    fake_time = FakeTime()
    requests_sent_before_each_wait: list[int] = []

    def sleep(seconds: float) -> None:
        is_first_wait = not requests_sent_before_each_wait
        requests_sent_before_each_wait.append(service.requests)
        if is_first_wait:
            # Another caller arrives while the first one waits.
            bucket.fetch("c/d")
        fake_time.sleep(seconds)

    with HfBucket(
        "org/bucket",
        tmp_path,
        transport=httpx.MockTransport(service),
        clock=fake_time.clock,
        sleep=sleep,
    ) as bucket:
        bucket.fetch("a/b")
    assert requests_sent_before_each_wait == [1, 1]
    assert (fake_time.sleeps, service.requests) == ([101.0, 101.0], 3)
    assert (tmp_path / "org/bucket/c/d").is_file()


def test_a_service_that_keeps_limiting_is_an_error(tmp_path: Path) -> None:
    service = Limited(99, {"ratelimit": '"api";r=0;t=5'})
    fake_time = FakeTime()
    with (
        limited_bucket(tmp_path, service, fake_time) as bucket,
        pytest.raises(RuntimeError, match="still limits the rate after 3 waits"),
    ):
        bucket.entries("a")
    assert (fake_time.sleeps, service.requests) == ([6.0, 6.0, 6.0], 4)


class BodyThatBreaksOff(httpx.SyncByteStream):
    def __iter__(self) -> Iterator[bytes]:
        yield b"con"
        raise httpx.ReadError("the connection broke")


class Unsteady:
    """A bucket whose first answers fail in the given ways, and which then serves."""

    def __init__(self, failures: list[Callable[[], httpx.Response]]) -> None:
        self.failures = failures
        self.requests = 0

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests += 1
        if self.requests <= len(self.failures):
            return self.failures[self.requests - 1]()
        if "/tree/" in request.url.path:
            return httpx.Response(200, json=[{"type": "file", "path": "a/b", "size": 1}])
        return httpx.Response(200, content=b"content")


def lost_connection() -> httpx.Response:
    raise httpx.RemoteProtocolError("Server disconnected without sending a response.")


def unsteady_bucket(tmp_path: Path, service: Unsteady, fake_time: FakeTime) -> HfBucket:
    return HfBucket(
        "org/bucket",
        tmp_path,
        transport=httpx.MockTransport(service),
        clock=fake_time.clock,
        sleep=fake_time.sleep,
    )


def test_a_fetch_is_sent_again_after_a_lost_connection(tmp_path: Path) -> None:
    service = Unsteady([lost_connection, lost_connection])
    fake_time = FakeTime()
    with unsteady_bucket(tmp_path, service, fake_time) as bucket:
        assert bucket.fetch("a/b").read_bytes() == b"content"
    assert (fake_time.sleeps, service.requests) == ([2.0, 4.0], 3)


def test_a_fetch_whose_body_breaks_off_is_sent_again_and_gives_the_whole_file(
    tmp_path: Path,
) -> None:
    service = Unsteady([lambda: httpx.Response(200, stream=BodyThatBreaksOff())])
    fake_time = FakeTime()
    with unsteady_bucket(tmp_path, service, fake_time) as bucket:
        assert bucket.fetch("a/b").read_bytes() == b"content"
    assert (fake_time.sleeps, service.requests) == ([2.0], 2)
    assert not list(tmp_path.rglob("*.part"))


def test_a_listing_is_sent_again_after_a_server_error(tmp_path: Path) -> None:
    service = Unsteady([lambda: httpx.Response(503), lost_connection])
    fake_time = FakeTime()
    with unsteady_bucket(tmp_path, service, fake_time) as bucket:
        assert bucket.entries("a") == [Entry("a/b", False, 1)]
    assert (fake_time.sleeps, service.requests) == ([2.0, 4.0], 3)


def test_a_fetch_is_sent_again_after_a_time_out_answer(tmp_path: Path) -> None:
    service = Unsteady([lambda: httpx.Response(408), lambda: httpx.Response(408)])
    fake_time = FakeTime()
    with unsteady_bucket(tmp_path, service, fake_time) as bucket:
        assert bucket.fetch("a/b").read_bytes() == b"content"
    assert (fake_time.sleeps, service.requests) == ([2.0, 4.0], 3)


@pytest.mark.parametrize("status", [400, 403, 409])
def test_a_refused_request_is_not_sent_again(tmp_path: Path, status: int) -> None:
    service = Unsteady([lambda: httpx.Response(status)])
    fake_time = FakeTime()
    with (
        unsteady_bucket(tmp_path, service, fake_time) as bucket,
        pytest.raises(httpx.HTTPStatusError, match=str(status)),
    ):
        bucket.fetch("a/b")
    assert (fake_time.sleeps, service.requests) == ([], 1)


def test_a_connection_that_stays_down_is_an_error_and_leaves_no_file(tmp_path: Path) -> None:
    service = Unsteady([lambda: httpx.Response(200, stream=BodyThatBreaksOff())] * 9)
    fake_time = FakeTime()
    with (
        unsteady_bucket(tmp_path, service, fake_time) as bucket,
        pytest.raises(httpx.ReadError, match="the connection broke"),
    ):
        bucket.fetch("a/b")
    assert (fake_time.sleeps, service.requests) == ([2.0, 4.0, 8.0, 16.0], 5)
    assert not [path for path in tmp_path.rglob("*") if path.is_file()]
