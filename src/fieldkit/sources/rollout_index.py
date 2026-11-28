"""Read the run index that the SwarmHarm and SwarmForm buckets share.

The bucket root holds `index.json` with one batch per model. Each batch names a log file
with one tab-separated row per run: population, two condition columns, status, run path.
The meaning of the two condition columns belongs to the study.

The run path of a row is a path on the host that made the run. The runs of one batch can
come from several hosts, so only the part from the batch directory on is the same in the
bucket: `<study>/<batch>/...`.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import PurePosixPath

from fieldkit.sources.hf_bucket import HfBucket

INDEX_FILE = "index.json"


@dataclass(frozen=True)
class IndexRow:
    """One run of the index. `path` is the run directory in the bucket."""

    path: str
    model: str
    population: int
    conditions: tuple[str, str]
    status: str


def read_index(bucket: HfBucket) -> list[IndexRow]:
    index = json.loads(bucket.fetch(INDEX_FILE).read_text(encoding="utf-8"))
    rows: list[IndexRow] = []
    for batch in index["batches"]:
        output = PurePosixPath(batch["output"])
        log = PurePosixPath(batch["log"])
        host_root = log.parent
        if host_root not in output.parents:
            raise ValueError(f"batch output {output} is not under the log directory {host_root}")
        batch_directory = f"/{output.relative_to(host_root)}/"
        for line in bucket.fetch(log.name).read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            population, first, second, status, host_path = line.split("\t")
            start = host_path.find(batch_directory)
            if start < 0:
                raise ValueError(
                    f"run path {host_path} in {bucket.uri(log.name)} is not under a directory"
                    f" {batch_directory.strip('/')}"
                )
            rows.append(
                IndexRow(
                    path=host_path[start + 1 :],
                    model=output.name,
                    population=int(population),
                    conditions=(first, second),
                    status=status,
                )
            )
    return rows
