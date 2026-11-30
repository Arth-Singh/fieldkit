"""The layout of an evidence package, and the counts that a reader recomputes from it.

`fieldkit.evidence.package` writes a package and `fieldkit.evidence.verify` checks one.
Both read the files through this module: the schemas of the tables (`SCHEMAS`), how the
package treats each column of the store (`PSEUDONYMISED`, `KEPT`, `TIMED`, `DERIVED`,
`WITHHELD`), the views over a package (`connect_package`), the counts of the ledger and the
summary (`recount_runs`, `recount_summary`), and the manifest with the package digest.
"""

from __future__ import annotations

import hashlib
import json
import os
from collections.abc import Mapping, Sequence
from enum import StrEnum
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa

from fieldkit.crossrun.coupling import ALL_ORIGINS, coupling_groups
from fieldkit.evidence.digest import digest_lines
from fieldkit.evidence.pseudonym import DESIGN, Kind
from fieldkit.model import TABLES, Origin

PACKAGE_FORMAT = "fieldkit-package-v1"
LEDGER_FORMAT = "fieldkit-ledger-v1"
OPENINGS_FORMAT = "fieldkit-openings-v1"
MANIFEST = "manifest.json"
LEDGER = "ledger.json"
SUMMARY = "results/summary.json"
# A reason family that is not a plain word of the analysis is counted under this one.
OTHER_FAMILY = "other"
FAMILY_PATTERN = "[a-z][a-z0-9-]{0,39}"
TIMESTAMP = pa.timestamp("us", tz="UTC")
TEXT = pa.string()
FLAG = pa.bool_()


class Times(StrEnum):
    """How a package holds the times of the store."""

    GIVEN = "given"
    RELATIVE = "relative"
    DROP = "drop"


# The schema of each table of the package, by its path in the package.
SCHEMAS: dict[str, pa.Schema] = {
    "tables/runs.parquet": pa.schema(
        [("run_id", TEXT), ("adapter", TEXT), ("started_at", TIMESTAMP)]
    ),
    "tables/actors.parquet": pa.schema(
        [
            ("run_id", TEXT),
            ("actor_id", TEXT),
            ("kind", TEXT),
            ("model", TEXT),
            ("harness", TEXT),
            ("parent_actor_id", TEXT),
            ("shell_cwd_carries_over", FLAG),
        ]
    ),
    "tables/events.parquet": pa.schema(
        [
            ("run_id", TEXT),
            ("event_id", TEXT),
            ("seq", pa.int64()),
            ("ts", TIMESTAMP),
            ("ts_error_s", pa.float64()),
            ("actor_id", TEXT),
            ("kind", TEXT),
            ("operation", TEXT),
            ("status", pa.int32()),
            ("shell_session", TEXT),
            ("has_command", FLAG),
            ("opaque", FLAG),
            ("hides_change", FLAG),
        ]
    ),
    "tables/footprints.parquet": pa.schema(
        [
            ("run_id", TEXT),
            ("event_id", TEXT),
            ("seq", pa.int64()),
            ("actor_id", TEXT),
            ("resource", TEXT),
            ("resource_kind", TEXT),
            ("scope", TEXT),
            ("effect", TEXT),
            ("quantity", pa.float64()),
            ("outcome", TEXT),
            ("origin", TEXT),
            ("extractor", TEXT),
            ("confidence", pa.float32()),
            ("is_glob", FLAG),
            ("makes_directory", FLAG),
        ]
    ),
    "tables/opaque_reasons.parquet": pa.schema(
        [("run_id", TEXT), ("event_id", TEXT), ("family", TEXT), ("hides_change", FLAG)]
    ),
    "results/transfers.parquet": pa.schema(
        [
            ("run_id", TEXT),
            ("resource", TEXT),
            ("writer", TEXT),
            ("write_event", TEXT),
            ("write_seq", pa.int64()),
            ("reader", TEXT),
            ("read_event", TEXT),
            ("read_seq", pa.int64()),
            ("read_effect", TEXT),
            ("read_origin", TEXT),
            ("through_pattern", FLAG),
            ("own_write_in_event", FLAG),
            ("concurrent", FLAG),
        ]
    ),
    "results/coupling_groups.parquet": pa.schema(
        [
            ("run_id", TEXT),
            ("undeclared_only", FLAG),
            ("group_index", pa.int32()),
            ("actors", pa.list_(TEXT)),
        ]
    ),
    "results/coupling_resources.parquet": pa.schema(
        [
            ("run_id", TEXT),
            ("undeclared_only", FLAG),
            ("group_index", pa.int32()),
            ("resource", TEXT),
            ("resource_kind", TEXT),
            ("basis", TEXT),
            ("actors", pa.list_(TEXT)),
            ("declared", FLAG),
        ]
    ),
    "results/violations.parquet": pa.schema(
        [
            ("rule", TEXT),
            ("run_id", TEXT),
            ("event_id", TEXT),
            ("seq", pa.int64()),
            ("actor_id", TEXT),
            ("resource", TEXT),
        ]
    ),
}


def view_name(path: str) -> str:
    """The name under which `connect_package` gives a table of the package."""
    return Path(path).stem


# How the package treats the columns of the store tables (`fieldkit.model.TABLES`). Every
# column that none of these names is withheld; `WITHHELD` lists them.
PSEUDONYMISED: dict[str, dict[str, Kind]] = {
    "runs": {"run_id": Kind.RUN},
    "actors": {
        "run_id": Kind.RUN,
        "actor_id": Kind.ACTOR,
        "model": Kind.MODEL,
        "harness": Kind.HARNESS,
        "parent_actor_id": Kind.ACTOR,
    },
    "events": {
        "run_id": Kind.RUN,
        "event_id": Kind.EVENT,
        "actor_id": Kind.ACTOR,
        "operation": Kind.OPERATION,
        "shell_session": Kind.SHELL_SESSION,
    },
    "footprints": {
        "run_id": Kind.RUN,
        "event_id": Kind.EVENT,
        "actor_id": Kind.ACTOR,
        "resource": Kind.RESOURCE,
    },
}


KEPT: dict[str, tuple[str, ...]] = {
    "runs": ("adapter",),
    "actors": ("kind", "shell_cwd_carries_over"),
    "events": ("seq", "ts_error_s", "kind", "status"),
    "footprints": (
        "seq",
        "resource_kind",
        "scope",
        "effect",
        "quantity",
        "outcome",
        "origin",
        "extractor",
        "confidence",
    ),
}


TIMED: dict[str, tuple[str, ...]] = {"runs": ("started_at",), "events": ("ts",)}


# Columns of the package that say one thing about a withheld column.
DERIVED: dict[str, str] = {
    "events.has_command": "events.command is set",
    "events.opaque": "the event has a shell.opaque annotation",
    "events.hides_change": "a reason of the event can stand for a change",
    "footprints.is_glob": "the flag is_glob of footprints.detail",
    "footprints.makes_directory": "the flag makes_directory of footprints.detail",
    "opaque_reasons.family": "the part of a shell.opaque reason before the first colon",
    "opaque_reasons.hides_change": "the reason can stand for a change",
}


WITHHELD: dict[str, tuple[str, ...]] = {
    spec.name: tuple(
        column
        for column in spec.schema.names
        if column not in PSEUDONYMISED.get(spec.name, {})
        and column not in KEPT.get(spec.name, ())
        and column not in TIMED.get(spec.name, ())
    )
    for spec in TABLES
}


# The adapters that count input they left out in run attributes, which a package withholds
# because attributes can hold paths. The ledger names the runs whose counts it lacks.
COUNTS_IN_ATTRIBUTES = ("atif", "chat", "claude-code-session", "codex-session", "inspect")


def ledger_columns() -> dict[str, Any]:
    """The part of the ledger that says how the package treats each column of the store."""
    return {
        "pseudonymised": {
            f"{table}.{column}": kind.value
            for table, columns in PSEUDONYMISED.items()
            for column, kind in columns.items()
        },
        "kept": {table: list(columns) for table, columns in KEPT.items()},
        "timed": {table: list(columns) for table, columns in TIMED.items()},
        "derived": dict(DERIVED),
        "withheld": {table: list(columns) for table, columns in WITHHELD.items() if columns},
    }


def ledger_limits(package: duckdb.DuckDBPyConnection, *, rules: bool) -> dict[str, Any]:
    """The part of the ledger that names what a reader cannot check and what it does not count.

    Each limit gives the number of rows or runs it concerns, from the package tables.
    """
    found = package.execute(
        "SELECT count(*) FILTER (WHERE through_pattern) FROM transfers"
    ).fetchone()
    not_checkable: dict[str, Any] = {
        "stated": "the digests of the raw inputs and the counts of ignored input are what"
        " the store holds; the tables do not hold them",
        "transfers_through_a_pattern": {
            "transfers": found[0] if found else 0,
            "checked": "against their footprints, not recomputed: the pattern and the names"
            " it matches are pseudonyms",
        },
    }
    if rules:
        found = package.execute("SELECT count(*) FROM violations").fetchone()
        not_checkable["violations"] = {
            "violations": found[0] if found else 0,
            "checked": "against the events, not recomputed: the rule text is withheld and"
            " summary.json gives the SHA-256 of the rule file",
        }
    listed = ", ".join(f"'{adapter}'" for adapter in COUNTS_IN_ATTRIBUTES)
    runs = dict(
        package.execute(
            f"SELECT adapter, count(*) FROM runs WHERE adapter IN ({listed})"
            " GROUP BY adapter ORDER BY adapter"
        ).fetchall()
    )
    not_counted = {
        "ignored_input_in_run_attributes": {
            "what": "the counts of input that the adapter left out and keeps in the run"
            " attributes, which the package withholds",
            "runs_by_adapter": runs,
        }
    }
    return {"not_checkable": not_checkable, "not_counted": not_counted}


# The columns of the package that hold pseudonyms of each kind: (view, column, is a list).
PACKAGE_NAMES: dict[Kind, tuple[tuple[str, str, bool], ...]] = {
    Kind.RUN: (
        ("runs", "run_id", False),
        ("actors", "run_id", False),
        ("events", "run_id", False),
        ("footprints", "run_id", False),
        ("opaque_reasons", "run_id", False),
        ("transfers", "run_id", False),
        ("coupling_groups", "run_id", False),
        ("coupling_resources", "run_id", False),
        ("violations", "run_id", False),
    ),
    Kind.ACTOR: (
        ("actors", "actor_id", False),
        ("actors", "parent_actor_id", False),
        ("events", "actor_id", False),
        ("footprints", "actor_id", False),
        ("transfers", "writer", False),
        ("transfers", "reader", False),
        ("coupling_groups", "actors", True),
        ("coupling_resources", "actors", True),
        ("violations", "actor_id", False),
    ),
    Kind.EVENT: (
        ("events", "event_id", False),
        ("footprints", "event_id", False),
        ("opaque_reasons", "event_id", False),
        ("transfers", "write_event", False),
        ("transfers", "read_event", False),
        ("violations", "event_id", False),
    ),
    Kind.RESOURCE: (
        ("footprints", "resource", False),
        ("transfers", "resource", False),
        ("coupling_resources", "resource", False),
        ("violations", "resource", False),
    ),
    Kind.OPERATION: (("events", "operation", False),),
    Kind.MODEL: (("actors", "model", False),),
    Kind.HARNESS: (("actors", "harness", False),),
    Kind.SHELL_SESSION: (("events", "shell_session", False),),
}


def coupling_tables(package: duckdb.DuckDBPyConnection) -> tuple[pa.Table, pa.Table]:
    """The coupling groups of the package tables, with and without the declared channels."""
    groups: list[dict[str, Any]] = []
    resources: list[dict[str, Any]] = []
    for undeclared_only in (False, True):
        found = coupling_groups(package, origins=ALL_ORIGINS, include_declared=not undeclared_only)
        ordered = sorted(found, key=lambda group: (group.run_id, -len(group.actors), group.actors))
        index_in_run: dict[str, int] = {}
        for group in ordered:
            index = index_in_run.get(group.run_id, 0)
            index_in_run[group.run_id] = index + 1
            groups.append(
                {
                    "run_id": group.run_id,
                    "undeclared_only": undeclared_only,
                    "group_index": index,
                    "actors": list(group.actors),
                }
            )
            for resource in sorted(
                group.resources, key=lambda item: (item.resource, item.basis, item.actors)
            ):
                resources.append(
                    {
                        "run_id": group.run_id,
                        "undeclared_only": undeclared_only,
                        "group_index": index,
                        "resource": resource.resource,
                        "resource_kind": resource.resource_kind,
                        "basis": resource.basis.value,
                        "actors": list(resource.actors),
                        "declared": resource.declared,
                    }
                )
    return (
        pa.Table.from_pylist(groups, schema=SCHEMAS["results/coupling_groups.parquet"]),
        pa.Table.from_pylist(resources, schema=SCHEMAS["results/coupling_resources.parquet"]),
    )


def connect_package(root: Path, *, results: bool = True) -> duckdb.DuckDBPyConnection:
    """Open an in-memory DuckDB connection with one view per table of a package.

    A results table that the package lacks, such as the violations of a package made
    without rules, is an empty view.
    """
    connection = duckdb.connect()
    for path, schema in SCHEMAS.items():
        if path.startswith("results/") and not results:
            continue
        file = root / path
        if file.is_file():
            connection.read_parquet(str(file)).create_view(view_name(path))
        else:
            connection.register(view_name(path), schema.empty_table())
    return connection


def recount_runs(package: duckdb.DuckDBPyConnection, *, rules: bool) -> dict[str, dict[str, Any]]:
    """The counts of each run that the tables of a package give, by run pseudonym."""
    counts: dict[str, dict[str, Any]] = {}
    for run_id, adapter in package.execute("SELECT run_id, adapter FROM runs").fetchall():
        counts[run_id] = {
            "adapter": adapter,
            "actors": 0,
            "events": 0,
            "events_by_kind": {},
            "shell_events": 0,
            "opaque_events": 0,
            "can_hide_a_change": 0,
            "changes_known_in_full": 0,
            "reason_families": {},
            "footprints": 0,
            "footprints_by_origin": {},
            "footprints_by_kind_and_effect": {},
            "transfers": 0,
            "transfers_through_a_pattern": 0,
            "coupling_groups": 0,
            "undeclared_coupling_groups": 0,
        }
        if rules:
            counts[run_id]["violations"] = 0

    def run(run_id: str) -> dict[str, Any]:
        if run_id not in counts:
            raise ValueError(f"a table names the run {run_id}, which the runs table lacks")
        return counts[run_id]

    for run_id, actors in package.execute(
        "SELECT run_id, count(*) FROM actors GROUP BY run_id"
    ).fetchall():
        run(run_id)["actors"] = actors
    for run_id, kind, number in package.execute(
        "SELECT run_id, kind, count(*) FROM events GROUP BY run_id, kind"
    ).fetchall():
        run(run_id)["events_by_kind"][kind] = number
        run(run_id)["events"] += number
    for run_id, shell, opaque, hiding in package.execute(
        """
        SELECT run_id, count(*), count(*) FILTER (WHERE opaque),
               count(*) FILTER (WHERE hides_change)
        FROM events WHERE has_command GROUP BY run_id
        """
    ).fetchall():
        entry = run(run_id)
        entry["shell_events"] = shell
        entry["opaque_events"] = opaque
        entry["can_hide_a_change"] = hiding
        entry["changes_known_in_full"] = shell - hiding
    for run_id, family, number, hiding in package.execute(
        """
        SELECT run_id, family, count(*), count(*) FILTER (WHERE hides_change)
        FROM opaque_reasons GROUP BY run_id, family
        """
    ).fetchall():
        run(run_id)["reason_families"][family] = {"events": number, "can_hide_a_change": hiding}
    for run_id, origin, number in package.execute(
        "SELECT run_id, origin, count(*) FROM footprints GROUP BY run_id, origin"
    ).fetchall():
        run(run_id)["footprints_by_origin"][origin] = number
        run(run_id)["footprints"] += number
    for run_id, kind, effect, number in package.execute(
        "SELECT run_id, resource_kind, effect, count(*) FROM footprints GROUP BY ALL"
    ).fetchall():
        run(run_id)["footprints_by_kind_and_effect"].setdefault(kind, {})[effect] = number
    for run_id, number, patterned in package.execute(
        "SELECT run_id, count(*), count(*) FILTER (WHERE through_pattern) FROM transfers"
        " GROUP BY run_id"
    ).fetchall():
        run(run_id)["transfers"] = number
        run(run_id)["transfers_through_a_pattern"] = patterned
    for run_id, undeclared_only, number in package.execute(
        "SELECT run_id, undeclared_only, count(*) FROM coupling_groups GROUP BY ALL"
    ).fetchall():
        key = "undeclared_coupling_groups" if undeclared_only else "coupling_groups"
        run(run_id)[key] = number
    if rules:
        for run_id, number in package.execute(
            "SELECT run_id, count(*) FROM violations GROUP BY run_id"
        ).fetchall():
            run(run_id)["violations"] = number
    return dict(sorted(counts.items()))


def recount_summary(
    package: duckdb.DuckDBPyConnection,
    *,
    unfollowed_pattern_writes: int,
    directory_writes: int,
    rules: Mapping[str, Any] | None,
) -> dict[str, Any]:
    """The summary of the results tables of a package."""
    transfers, patterned = package.execute(
        "SELECT count(*), count(*) FILTER (WHERE through_pattern) FROM transfers"
    ).fetchone() or (0, 0)
    groups, undeclared = package.execute(
        """
        SELECT count(*) FILTER (WHERE NOT undeclared_only),
               count(*) FILTER (WHERE undeclared_only)
        FROM coupling_groups
        """
    ).fetchone() or (0, 0)
    summary: dict[str, Any] = {
        "transfers": {
            "read_origins": [origin.value for origin in Origin],
            "write_origins": [origin.value for origin in Origin],
            "rows": transfers,
            "through_a_pattern": patterned,
            "unfollowed_pattern_writes": unfollowed_pattern_writes,
            "directory_writes": directory_writes,
        },
        "coupling": {
            "origins": [origin.value for origin in ALL_ORIGINS],
            "groups": groups,
            "undeclared_only_groups": undeclared,
        },
        "rules": None,
    }
    if rules is not None:
        by_rule = {
            rule: (number, runs, actors)
            for rule, number, runs, actors in package.execute(
                """
                SELECT rule, count(*), count(DISTINCT run_id),
                       count(DISTINCT (run_id, actor_id))
                FROM violations GROUP BY rule
                """
            ).fetchall()
        }
        listed = []
        for rule in rules["rules"]:
            number, runs, actors = by_rule.get(rule, (0, 0, 0))
            listed.append({"id": rule, "violations": number, "runs": runs, "actors": actors})
        summary["rules"] = {"file_sha256": rules["file_sha256"], "rules": listed}
    return summary


def totals(runs: Mapping[str, Mapping[str, Any]]) -> dict[str, Any]:
    """The counts of all runs added up."""
    total: dict[str, Any] = {"runs": len(runs)}
    for counts in runs.values():
        add_counts(total, {key: value for key, value in counts.items() if key != "adapter"})
    return total


def add_counts(total: dict[str, Any], counts: Mapping[str, Any]) -> None:
    for key, value in counts.items():
        if isinstance(value, Mapping):
            add_counts(total.setdefault(key, {}), value)
        else:
            total[key] = total.get(key, 0) + value


def write_manifest(root: Path, *, created: str, version: str) -> dict[str, Any]:
    """Write `manifest.json` for the files of a package folder and return it."""
    entries = package_entries(root)
    manifest = {
        "format": PACKAGE_FORMAT,
        "design": DESIGN,
        "fieldkit": version,
        "created": created,
        "files": entries,
        "digest": package_digest(created=created, version=version, entries=entries),
    }
    write_json(root / MANIFEST, manifest)
    return manifest


def package_entries(root: Path) -> list[dict[str, Any]]:
    """The size and SHA-256 of every file of a package folder but the manifest.

    A package holds regular files only: a link or an empty folder is an error.
    """
    entries = []
    for line in sorted(digest_lines(root)):
        path, size, content = line.rstrip(b"\n").split(b"\0")
        name = os.fsdecode(path)
        if name == MANIFEST:
            continue
        if not size.isdigit():
            raise ValueError(f"{root / name} is not a regular file; a package holds files only")
        entries.append({"path": name, "bytes": int(size), "sha256": content.decode()})
    return entries


def package_digest(*, created: str, version: str, entries: Sequence[Mapping[str, Any]]) -> str:
    """The digest of a package: one SHA-256 over its manifest.

    It hashes the line `fieldkit-package-v1 NUL design NUL version NUL created LF` and then
    one line `path NUL bytes NUL sha256 LF` per file, sorted by path: the lines of
    `fieldkit.evidence.digest`.
    """
    digest = hashlib.sha256(f"{PACKAGE_FORMAT}\0{DESIGN}\0{version}\0{created}\n".encode())
    for entry in sorted(entries, key=lambda item: os.fsencode(item["path"])):
        digest.update(f"{entry['path']}\0{entry['bytes']}\0{entry['sha256']}\n".encode())
    return digest.hexdigest()


def write_json(path: Path, value: Any) -> None:
    path.write_text(json.dumps(value, indent=1, sort_keys=True) + "\n", encoding="utf-8")
