from pathlib import Path

import httpx
import pytest
from strace_lines import on, quoted
from test_swarmform_adapter import TRACED_AT, result, start, strace, write_receipt, write_run
from typer.testing import CliRunner

from fieldkit import cli
from fieldkit.cli import app
from fieldkit.sources import swarmform_bucket
from fieldkit.store import Store

RUN = "swarmform/opus/vendor-model/n4/task-filesystem-r1-abc"
OTHER = "swarmform/opus/vendor-model/n16/task-socket-r1-def"
INDEX = {
    "index.json": b'{"batches": [{"study": "swarmform", "model": "vendor/model",'
    b' "output": "/runs/swarmform/opus", "log": "/runs/swarmform-opus.log"}]}',
    "swarmform-opus.log": (
        f"4\ttask\tfilesystem\tcomplete\t/runs/{RUN}\n"
        f"16\ttask\tsocket\tcomplete\t/runs/{OTHER}\n"
        "4\ttask\tdirect\trunning\t/runs/swarmform/opus/vendor-model/n4/task-direct-r1-x\n"
    ).encode(),
}


def bucket_files(tmp_path: Path) -> dict[str, bytes]:
    """A bucket with one complete run of two agents written by the adapter tests' helpers."""
    directory = write_run(
        tmp_path / "made",
        {"Research01": [start("a", 1.0, "echo x > /tmp/out"), result("a", 3.0)], "Research02": []},
        activated_unix=TRACED_AT,
    )
    trace = strace((1.5, f"write({on(4, '/var/tmp/exports/board.txt')}, {quoted('x')}, 1) = 1"))
    write_receipt(directory, 1, {"000001.log": (1, "a", [trace])})
    files = dict(INDEX)
    for run in (RUN, OTHER):
        for path in directory.rglob("*"):
            if path.is_file():
                files[f"{run}/{path.relative_to(directory)}"] = path.read_bytes()
    return files


class Bucket:
    def __init__(self, files: dict[str, bytes]) -> None:
        self.files = files

    def __call__(self, request: httpx.Request) -> httpx.Response:
        tree = "/api/buckets/ai4collaboration/swarmform-rollout/tree/"
        resolve = "/buckets/ai4collaboration/swarmform-rollout/resolve/"
        if request.url.path.startswith(tree):
            directory = request.url.path.removeprefix(tree)
            children: dict[str, dict[str, object]] = {}
            for path, content in self.files.items():
                if path.startswith(directory + "/"):
                    name, _, rest = path.removeprefix(directory + "/").partition("/")
                    child = f"{directory}/{name}"
                    children[child] = (
                        {"type": "directory", "path": child}
                        if rest
                        else {"type": "file", "path": child, "size": len(content)}
                    )
            return httpx.Response(200, json=list(children.values()))
        path = request.url.path.removeprefix(resolve)
        if path not in self.files:
            return httpx.Response(404)
        return httpx.Response(200, content=self.files[path])


@pytest.mark.parametrize(
    ("options", "runs"),
    [
        (["--channel", "filesystem"], [RUN]),
        (["--population", "16"], [OTHER]),
        (["--task", "task", "--model", "opus"], [RUN, OTHER]),
        (["--model", "sol"], []),
        (["--task", "other"], []),
        (["--limit", "1"], [RUN]),
        ([], [RUN, OTHER]),
    ],
    ids=["channel", "population", "task and model", "other model", "other task", "limit", "all"],
)
def test_swarmform_pull_writes_the_selected_complete_runs_to_the_store(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, options: list[str], runs: list[str]
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HF_TOKEN", raising=False)
    fake = Bucket(bucket_files(tmp_path))
    real = cli.HfBucket

    def with_fake(bucket: str, cache: Path, *, token: str | None) -> cli.HfBucket:
        return real(bucket, cache, token=token, transport=httpx.MockTransport(fake))

    monkeypatch.setattr(cli, "HfBucket", with_fake)
    store = tmp_path / "store"
    arguments = ["swarmform-pull", "--store", str(store), "--cache", str(tmp_path / "cache")]
    outcome = CliRunner().invoke(app, [*arguments, *options])
    assert outcome.exit_code == 0, outcome.output
    assert outcome.output == "".join(
        f"[{number}/{len(runs)}] {run}: 1 events, 2 footprints\n"
        for number, run in enumerate(runs, 1)
    )
    if not runs:
        return
    with Store(store).connect() as connection:
        rows = connection.execute(
            "SELECT run_id, resource, origin FROM footprints ORDER BY run_id, origin"
        ).fetchall()
    assert rows == [
        row
        for run in sorted(runs)
        for row in (
            (run, "file://Research01/tmp/out", "inferred"),
            (run, "file://shared/var/tmp/exports/board.txt", "observed"),
        )
    ]


@pytest.mark.parametrize(
    ("variable", "token_file", "sent"),
    [
        ("from-variable", "from-file", "Bearer from-variable"),
        (None, "from-file\n", "Bearer from-file"),
        (None, None, None),
    ],
    ids=["variable wins", "token file", "no token"],
)
def test_swarmform_pull_sends_the_token_of_this_machine(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    variable: str | None,
    token_file: str | None,
    sent: str | None,
) -> None:
    home = tmp_path / "home"
    monkeypatch.setenv("HOME", str(home))
    if variable is None:
        monkeypatch.delenv("HF_TOKEN", raising=False)
    else:
        monkeypatch.setenv("HF_TOKEN", variable)
    if token_file is not None:
        (home / ".cache" / "huggingface").mkdir(parents=True)
        (home / ".cache" / "huggingface" / "token").write_text(token_file)
    fake = Bucket(bucket_files(tmp_path))
    seen: list[str | None] = []

    def recording(request: httpx.Request) -> httpx.Response:
        seen.append(request.headers.get("Authorization"))
        return fake(request)

    real = cli.HfBucket

    def with_fake(bucket: str, cache: Path, *, token: str | None) -> cli.HfBucket:
        return real(bucket, cache, token=token, transport=httpx.MockTransport(recording))

    monkeypatch.setattr(cli, "HfBucket", with_fake)
    arguments = ["swarmform-pull", "--store", str(tmp_path / "store")]
    outcome = CliRunner().invoke(app, [*arguments, "--cache", str(tmp_path / "cache")])
    assert outcome.exit_code == 0, outcome.output
    assert seen
    assert set(seen) == {sent}


@pytest.mark.parametrize("drop", [True, False], ids=["drop downloads", "keep downloads"])
def test_swarmform_pull_drops_the_downloads_of_each_run_only_when_asked(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, drop: bool
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HF_TOKEN", raising=False)
    fake = Bucket(bucket_files(tmp_path))
    real = cli.HfBucket

    def with_fake(bucket: str, cache: Path, *, token: str | None) -> cli.HfBucket:
        return real(bucket, cache, token=token, transport=httpx.MockTransport(fake))

    monkeypatch.setattr(cli, "HfBucket", with_fake)
    cache = tmp_path / "cache"
    store = tmp_path / "store"
    arguments = ["swarmform-pull", "--store", str(store), "--cache", str(cache)]
    outcome = CliRunner().invoke(app, [*arguments, *(["--drop-downloads"] if drop else [])])
    assert outcome.exit_code == 0, outcome.output
    run_directories = [cache / swarmform_bucket.BUCKET / run for run in (RUN, OTHER)]
    assert [directory.is_dir() for directory in run_directories] == [not drop, not drop]
    with Store(store).connect() as connection:
        runs = connection.execute("SELECT run_id FROM runs ORDER BY run_id").fetchall()
    assert runs == sorted([(RUN,), (OTHER,)])


def test_swarmform_pull_with_skip_stored_downloads_only_the_runs_the_store_lacks(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("HOME", str(tmp_path / "home"))
    monkeypatch.delenv("HF_TOKEN", raising=False)
    fake = Bucket(bucket_files(tmp_path))
    fetched: list[str] = []

    def recording(request: httpx.Request) -> httpx.Response:
        if "/resolve/" in request.url.path:
            fetched.append(request.url.path)
        return fake(request)

    real = cli.HfBucket

    def with_fake(bucket: str, cache: Path, *, token: str | None) -> cli.HfBucket:
        return real(bucket, cache, token=token, transport=httpx.MockTransport(recording))

    monkeypatch.setattr(cli, "HfBucket", with_fake)
    store = tmp_path / "store"
    arguments = ["swarmform-pull", "--store", str(store), "--cache", str(tmp_path / "cache")]
    first = CliRunner().invoke(app, [*arguments, "--channel", "filesystem", "--drop-downloads"])
    assert first.exit_code == 0, first.output
    fetched.clear()
    second = CliRunner().invoke(app, [*arguments, "--skip-stored", "--limit", "1"])
    assert second.exit_code == 0, second.output
    assert second.output == f"[1/1] {OTHER}: 1 events, 2 footprints\n"
    assert fetched
    assert all(RUN not in path for path in fetched if "index" not in path)
    assert Store(store).run_ids() == sorted([RUN, OTHER])
    again = CliRunner().invoke(app, [*arguments, "--limit", "1"])
    assert again.exit_code == 0, again.output
    assert again.output == f"[1/1] {RUN}: 1 events, 2 footprints\n"
