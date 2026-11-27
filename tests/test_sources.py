import json
from pathlib import Path

import httpx
import pytest

from fieldkit.sources import swarmharm_bucket
from fieldkit.sources.hf_bucket import HfBucket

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


class FakeBucket:
    def __init__(self) -> None:
        self.requests: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        prefix = "/buckets/org/bucket/resolve/"
        assert request.url.path.startswith(prefix)
        path = request.url.path.removeprefix(prefix)
        self.requests.append(path)
        if path not in FILES:
            return httpx.Response(404)
        return httpx.Response(200, content=FILES[path].encode())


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
