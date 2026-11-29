"""Event store: one Parquet file per run and table, queried through DuckDB.

Writing a run replaces what the store held for that run, so ingestion can be repeated.
"""

from __future__ import annotations

import fcntl
import hashlib
import json
import os
import tempfile
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from fieldkit.model import (
    OPAQUE_LABEL,
    OPAQUE_READS_LABEL,
    TABLES,
    Record,
    ResourceKind,
    RunBundle,
    Scope,
    SubjectKind,
    TableSpec,
)

# The file in the root of a store that writers lock while they replace the files of a run.
WRITE_LOCK = "write.lock"
_FILE_PATH = "regexp_extract(f.resource, '^file://[^/]*(/.*)$', 1)"
_REASONS = """from_json({column}, '["VARCHAR"]')"""
# Views that every connection has on top of the stored tables.
#
# `file_footprints`: the footprints on files, with the `path` of the file and its `owner`.
# The owner of a private file is the actor whose sandbox holds it. The owner of a shared
# file is the actor with the longest owned path prefix that the path starts with, or NULL
# when no actor owns the path.
#
# `shell_opacity`: one row for each event with an `OPAQUE_LABEL` annotation. `reasons` are
# its reasons, and `hidden_changes` those of them that can stand for a change: the reasons
# that the `OPAQUE_READS_LABEL` annotation of the event does not list. An event with an
# empty `hidden_changes` changed no file beyond its footprints; its reads are not known in
# full.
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
    "shell_opacity": f"""
        SELECT o.run_id, o.subject_id AS event_id,
               {_REASONS.format(column="o.value")} AS reasons,
               list_filter(
                   {_REASONS.format(column="o.value")},
                   lambda reason: NOT list_contains(
                       coalesce({_REASONS.format(column="r.value")}, []::VARCHAR[]), reason
                   )
               ) AS hidden_changes
        FROM annotations AS o
        LEFT JOIN annotations AS r
          ON r.run_id = o.run_id AND r.subject_kind = o.subject_kind
         AND r.subject_id = o.subject_id AND r.source = o.source
         AND r.label = '{OPAQUE_READS_LABEL}'
        WHERE o.subject_kind = '{SubjectKind.EVENT.value}' AND o.label = '{OPAQUE_LABEL}'
    """,
}


class Store:
    def __init__(self, root: Path) -> None:
        self.root = root

    def write_run(self, bundle: RunBundle) -> None:
        """Write the tables of one run, so that the store holds the old run or the new one.

        Every table is first written to a temporary file of its own. A write that stops
        before all of them are written leaves the stored run as it was. The files then
        replace the stored ones by renames, the `runs` file last, while the write holds the
        lock file of the store, so writers of one run, in threads or in processes, never
        mix their tables: the run of the last writer stays whole. The lock is `flock`, which
        a network file system may not honour. Only a crash between the renames, a few
        system calls, can leave a run of two writes; a run that `run_ids` lists first has
        all its tables in any case.

        A reader does not take the lock: a query that runs while a run is written can see
        the old tables of that run with the new ones.
        """
        key = _run_key(bundle.run.run_id)
        staged: list[tuple[Path, Path]] = []
        try:
            for spec in sorted(TABLES, key=lambda spec: spec.name == "runs"):
                value = getattr(bundle, spec.bundle_field)
                records: tuple[Record, ...] = value if isinstance(value, tuple) else (value,)
                table = _to_table(spec, records)
                directory = self.root / spec.name
                directory.mkdir(parents=True, exist_ok=True)
                handle, temporary = tempfile.mkstemp(
                    dir=directory, prefix=f".{key}.", suffix=".tmp"
                )
                os.close(handle)
                staged.append((Path(temporary), directory / f"{key}.parquet"))
                pq.write_table(table, temporary, compression="zstd")
            with self._write_lock():
                for written, target in staged:
                    os.replace(written, target)
        finally:
            for written, _ in staged:
                written.unlink(missing_ok=True)

    @contextmanager
    def _write_lock(self) -> Iterator[None]:
        """Hold the lock file of the store; it serialises the renames of all writers."""
        with open(self.root / WRITE_LOCK, "a") as handle:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield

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

    def read_run(self, run_id: str) -> RunBundle:
        """Read one stored run back into the bundle that `write_run` wrote.

        The records keep their stored order. A table that has no file for the run gives no
        records; the `runs` file must exist, since `write_run` writes it last.
        """
        key = _run_key(run_id)
        fields: dict[str, list[dict[str, Any]]] = {}
        for spec in TABLES:
            path = self.root / spec.name / f"{key}.parquet"
            rows = pq.read_table(path).to_pylist() if path.is_file() else []
            for row in rows:
                for column in spec.json_columns:
                    row[column] = json.loads(row[column])
            fields[spec.bundle_field] = rows
        runs = fields.pop("run")
        if [row["run_id"] for row in runs] != [run_id]:
            raise ValueError(f"the store {self.root} holds no run {run_id!r}")
        return RunBundle.model_validate({"run": runs[0], **fields})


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
