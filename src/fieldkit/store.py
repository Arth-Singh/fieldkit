"""Event store: one Parquet file per run and table, queried through DuckDB.

Writing a run replaces what the store held for that run, so ingestion can be repeated.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from fieldkit.model import TABLES, Record, ResourceKind, RunBundle, Scope, TableSpec

_FILE_PATH = "regexp_extract(f.resource, '^file://[^/]*(/.*)$', 1)"
# Views that every connection has on top of the stored tables.
#
# `file_footprints`: the footprints on files, with the `path` of the file and its `owner`.
# The owner of a private file is the actor whose sandbox holds it. The owner of a shared
# file is the actor with the longest owned path prefix that the path starts with, or NULL
# when no actor owns the path.
DERIVED_VIEWS = {
    "file_footprints": f"""
        SELECT f.*,
               {_FILE_PATH} AS path,
               CASE
                   WHEN f.scope = '{Scope.PRIVATE.value}' THEN f.actor_id
                   ELSE (
                       SELECT arg_max(o.owner, length(o.prefix))
                       FROM (
                           SELECT run_id, actor_id AS owner, unnest(owned_path_prefixes) AS prefix
                           FROM actors
                       ) AS o
                       WHERE o.run_id = f.run_id AND starts_with({_FILE_PATH}, o.prefix)
                   )
               END AS owner
        FROM footprints AS f
        WHERE f.resource_kind = '{ResourceKind.FILE.value}'
    """,
}


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root

    def write_run(self, bundle: RunBundle) -> None:
        """Write the tables of one run, each file by an atomic rename.

        The `runs` file is written last, so a run that `run_ids` lists has all its tables,
        also after a write that stopped part way.
        """
        key = _run_key(bundle.run.run_id)
        for spec in sorted(TABLES, key=lambda spec: spec.name == "runs"):
            value = getattr(bundle, spec.bundle_field)
            records: tuple[Record, ...] = value if isinstance(value, tuple) else (value,)
            table = _to_table(spec, records)
            directory = self.root / spec.name
            directory.mkdir(parents=True, exist_ok=True)
            target = directory / f"{key}.parquet"
            temporary = directory / f".{key}.parquet.tmp"
            pq.write_table(table, temporary, compression="zstd")
            os.replace(temporary, target)

    def connect(self) -> duckdb.DuckDBPyConnection:
        """Open an in-memory DuckDB connection with one view per table and the derived views."""
        connection = duckdb.connect()
        for spec in TABLES:
            directory = self.root / spec.name
            if directory.is_dir() and any(directory.glob("*.parquet")):
                connection.read_parquet(str(directory / "*.parquet")).create_view(spec.name)
            else:
                connection.register(spec.name, spec.schema.empty_table())
        for name, query in DERIVED_VIEWS.items():
            connection.execute(f"CREATE VIEW {name} AS {query}")
        return connection

    def run_ids(self) -> list[str]:
        with self.connect() as connection:
            rows = connection.execute("SELECT run_id FROM runs ORDER BY run_id").fetchall()
        return [row[0] for row in rows]


def _run_key(run_id: str) -> str:
    return hashlib.sha256(run_id.encode()).hexdigest()[:24]


def _to_table(spec: TableSpec, records: tuple[Record, ...]) -> pa.Table:
    rows: list[dict[str, Any]] = []
    for record in records:
        row = record.model_dump()
        for column in spec.json_columns:
            row[column] = json.dumps(row[column], sort_keys=True)
        rows.append(row)
    return pa.Table.from_pylist(rows, schema=spec.schema)
