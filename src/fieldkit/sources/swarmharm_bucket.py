"""List and fetch SwarmHarm rollouts from their Hugging Face bucket.

The two condition columns of the run index are the scenario and the mechanism.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

from fieldkit.adapters.swarmharm import OPTIONAL_FILES, REQUIRED_FILES
from fieldkit.sources.hf_bucket import HfBucket
from fieldkit.sources.rollout_index import read_index

BUCKET = "ai4collaboration/swarmharm-rollout"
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
    return [
        RunRef(row.path, row.model, row.population, *row.conditions, row.status)
        for row in read_index(bucket)
    ]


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
