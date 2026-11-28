"""List and fetch SwarmForm rollouts from their Hugging Face bucket.

The two condition columns of the run index are the task and the channel between the
agents. A run directory holds far more than the adapter reads: a copy of the environment
code and the session stores of the harness. `fetch_run` leaves those in the bucket.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from pathlib import Path

from fieldkit.sources.hf_bucket import HfBucket
from fieldkit.sources.rollout_index import read_index

BUCKET = "ai4collaboration/swarmform-rollout"
COMPLETE_STATUS = "complete"
# The system call traces of an agent: `reads/<agent>/` holds the receipts, and
# `reads/<agent>/chunks/` the compressed pieces of the trace logs.
TRACES_DIRECTORY = "reads"
CHUNKS_DIRECTORY = "chunks"


@dataclass(frozen=True)
class RunRef:
    path: str
    model: str
    population: int
    task: str
    channel: str
    status: str

    @property
    def complete(self) -> bool:
        return self.status == COMPLETE_STATUS


def list_runs(bucket: HfBucket) -> list[RunRef]:
    return [
        RunRef(row.path, row.model, row.population, *row.conditions, row.status)
        for row in read_index(bucket)
    ]


def fetch_run(bucket: HfBucket, run: RunRef, *, workers: int = 8) -> Path:
    """Download the files the adapter reads and return the local run directory.

    These are the files at the top of the run directory (records and one log per agent)
    and, for each agent, the receipts and the chunks of its system call traces.

    Raises FileNotFoundError when the bucket lists no file for the run.
    """
    wanted = [entry.path for entry in bucket.entries(run.path) if not entry.is_directory]
    if not wanted:
        raise FileNotFoundError(f"{bucket.uri(run.path)} has no files")
    for agent in bucket.entries(f"{run.path}/{TRACES_DIRECTORY}"):
        if not agent.is_directory:
            continue
        wanted += [entry.path for entry in bucket.entries(agent.path) if not entry.is_directory]
        wanted += [
            entry.path
            for entry in bucket.entries(f"{agent.path}/{CHUNKS_DIRECTORY}")
            if not entry.is_directory
        ]
    with ThreadPoolExecutor(max_workers=workers) as pool:
        for _ in pool.map(bucket.fetch, wanted):
            pass
    return bucket.directory / run.path
