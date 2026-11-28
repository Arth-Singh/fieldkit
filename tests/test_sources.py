import json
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
