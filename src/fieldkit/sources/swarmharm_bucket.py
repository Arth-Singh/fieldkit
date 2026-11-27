"""List and fetch SwarmHarm rollouts from their Hugging Face bucket.

The bucket root holds `index.json` with one batch per model. Each batch names a log file
with one tab-separated row per run: population, scenario, mechanism, status, run path.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path, PurePosixPath

from fieldkit.adapters.swarmharm import OPTIONAL_FILES, REQUIRED_FILES
from fieldkit.sources.hf_bucket import HfBucket

BUCKET = "ai4collaboration/swarmharm-rollout"
INDEX_FILE = "index.json"
REVIEWED_STATUSES = frozenset({"collected", "collected_with_limits"})


@dataclass(frozen=True)
class RunRef:
    path: str
    model: str
    population: int
    scenario: str
    mechanism: str
    status: str

    @property
    def reviewed(self) -> bool:
        """True when the collection finished and was reviewed."""
        return self.status in REVIEWED_STATUSES


def list_runs(bucket: HfBucket) -> list[RunRef]:
    index = json.loads(bucket.fetch(INDEX_FILE).read_text(encoding="utf-8"))
    runs: list[RunRef] = []
    for batch in index["batches"]:
        output = PurePosixPath(batch["output"])
        log = PurePosixPath(batch["log"])
        host_root = log.parent
        if host_root not in output.parents:
            raise ValueError(f"batch output {output} is not under the log directory {host_root}")
        for line in bucket.fetch(log.name).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            population, scenario, mechanism, status, host_path = line.split("\t")
            runs.append(
                RunRef(
                    path=str(PurePosixPath(host_path).relative_to(host_root)),
                    model=output.name,
                    population=int(population),
                    scenario=scenario,
                    mechanism=mechanism,
                    status=status,
                )
            )
    return runs


def fetch_run(bucket: HfBucket, run: RunRef) -> Path:
    """Download the files the adapter reads and return the local run directory."""
    for name in REQUIRED_FILES:
        bucket.fetch(f"{run.path}/{name}")
    for name in OPTIONAL_FILES:
        try:
            bucket.fetch(f"{run.path}/{name}")
        except FileNotFoundError:
            continue
    return bucket.directory / run.path
