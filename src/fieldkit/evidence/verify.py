"""Check an evidence package on a reader's machine, without the store and without the key.

`verify_package` returns one line for each failure; a package with none passes. The
checks, in order:

1. Files. The manifest lists every file of the folder but itself, with its size and
   SHA-256. A listed file that is missing or changed, a file that the manifest does not
   list, and an entry that is no regular file each fail. The package digest must be the
   digest of the manifest's lines (`fieldkit.evidence.layout.package_digest`). The reader
   compares that digest with the one the report publishes. The checks below run only on
   a package whose files match its manifest.
2. Tables. Each table has the schema of `fieldkit.evidence.layout.SCHEMAS`, and the
   violations table is there exactly when the summary lists rules.
3. References. Every row names a run, an actor and an event that the tables hold, with the
   same sequence number; ids are unique; the times are the ones the ledger's mode allows.
4. Counts. Every count of the ledger (`counts`, `totals`, `not_checkable`, `not_counted`)
   and of `results/summary.json` is the count that the tables give
   (`fieldkit.evidence.layout.recount_runs`, `ledger_limits`). The ledger's account of the
   columns (`pseudonymised`, `kept`, `timed`, `derived`, `withheld`) is the one of this
   version (`ledger_columns`).
5. Transfers. The transfers that are not through a pattern are recomputed from the
   tables with the transfer scan of `fieldkit.crossrun.flow`, and must be the same rows.
   A transfer through a pattern must name an applied read through a pattern of its
   reader, and an applied write of the file by its writer.
6. Coupling. The coupling groups and their resources are recomputed from the tables.
7. Openings. Each opening gives the pseudonym it claims, and that pseudonym occurs in the
   package as a name of its kind.

What it cannot check: the `stated` part of the ledger, which the tables do not hold; that
the tables are a true image of the store; and that a name is absent from the package
(`fieldkit.evidence.pseudonym`).
"""

from __future__ import annotations

import json
import re
import tempfile
from collections import Counter
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

from fieldkit.crossrun.flow import scan_transfers
from fieldkit.evidence.digest import digest_lines
from fieldkit.evidence.layout import (
    LEDGER,
    LEDGER_FORMAT,
    MANIFEST,
    OPENINGS_FORMAT,
    PACKAGE_FORMAT,
    PACKAGE_NAMES,
    SCHEMAS,
    SUMMARY,
    Times,
    connect_package,
    coupling_tables,
    ledger_columns,
    ledger_limits,
    package_digest,
    recount_runs,
    recount_summary,
    totals,
)
from fieldkit.evidence.pseudonym import DESIGN, PSEUDONYM_PATTERN, Kind, check_opening
from fieldkit.store import Store

# The namespace under which the recount gives the transfer scan the files of a package.
_SCAN_FILE_PREFIX = "file://package/"
_HEX = re.compile(r"[0-9a-f]+")
_VIOLATIONS = "results/violations.parquet"


@dataclass(frozen=True)
class Opened:
    """A name that an opening proves, with the rows of the package that hold its pseudonym."""

    kind: Kind
    name: str
    pseudonym: str
    rows: int


@dataclass(frozen=True)
class Verification:
    failures: tuple[str, ...]
    digest: str | None
    files: int
    runs: int
    transfers_recomputed: int
    transfers_through_a_pattern: int
    coupling_groups: int
    opened: tuple[Opened, ...]

    @property
    def passed(self) -> bool:
        return not self.failures


def verify_package(root: Path, openings: Sequence[Path] = ()) -> Verification:
    """Check the package in the folder `root`, and the openings of the given files."""
    failures: list[str] = []
    digest, files = None, 0
    manifest = _read_json(root / MANIFEST, failures)
    if manifest is not None:
        digest, files = _check_files(root, manifest, failures)
    if failures:
        return _stopped(failures, digest, files)
    ledger = _read_json(root / LEDGER, failures)
    summary = _read_json(root / SUMMARY, failures)
    if failures:
        return _stopped(failures, digest, files)
    if ledger.get("format") != LEDGER_FORMAT or ledger.get("design") != DESIGN:
        failures.append(
            f"{LEDGER}: format {ledger.get('format')!r} and design {ledger.get('design')!r},"
            f" expected {LEDGER_FORMAT!r} and {DESIGN!r}"
        )
        return _stopped(failures, digest, files)
    rules = summary.get("rules")
    _check_schemas(root, rules is not None, failures)
    if failures:
        return _stopped(failures, digest, files)
    with connect_package(root) as package:
        # The recounts below join the tables: they need rows that name each other.
        _check_references(package, failures)
        if failures:
            return _stopped(failures, digest, files)
        _check_times(package, ledger.get("times"), failures)
        recounted = recount_runs(package, rules=rules is not None)
        _check_ledger(ledger, recounted, failures)
        described = ledger_columns() | ledger_limits(package, rules=rules is not None)
        for part, expected in described.items():
            _compare_values(f"{LEDGER}: {part}", ledger.get(part), expected, failures)
        try:
            scan_rows, unfollowed, directory_writes = _recompute_transfers(package)
        except ValueError as error:
            failures.append(f"results: the transfer scan cannot read the tables: {error}")
            return _stopped(failures, digest, files)
        stated = package.execute("SELECT * FROM transfers WHERE NOT through_pattern").fetchall()
        _compare_rows("transfers not through a pattern", stated, scan_rows, failures)
        patterned = _check_pattern_transfers(package, failures)
        listed_rules = None
        if rules is not None:
            listed_rules = {
                "file_sha256": rules.get("file_sha256"),
                "rules": [rule.get("id") for rule in rules.get("rules", [])],
            }
        expected_summary = recount_summary(
            package,
            unfollowed_pattern_writes=unfollowed,
            directory_writes=directory_writes,
            rules=listed_rules,
        )
        _compare_values(SUMMARY, summary, expected_summary, failures)
        groups, resources = coupling_tables(package)
        _compare_tables("coupling groups", package, "coupling_groups", groups, failures)
        _compare_tables("coupling resources", package, "coupling_resources", resources, failures)
        opened = tuple(
            found for path in openings for found in _check_openings(package, path, failures)
        )
    return Verification(
        failures=tuple(failures),
        digest=digest,
        files=files,
        runs=len(recounted),
        transfers_recomputed=len(scan_rows),
        transfers_through_a_pattern=patterned,
        coupling_groups=groups.num_rows,
        opened=opened,
    )


def _stopped(failures: list[str], digest: str | None, files: int) -> Verification:
    return Verification(tuple(failures), digest, files, 0, 0, 0, 0, ())


def _read_json(path: Path, failures: list[str]) -> Any:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        failures.append(f"{path.name}: missing")
    except (UnicodeDecodeError, json.JSONDecodeError) as error:
        failures.append(f"{path.name}: not JSON ({error})")
    return None


def _check_files(root: Path, manifest: Any, failures: list[str]) -> tuple[str | None, int]:
    if not isinstance(manifest, dict) or not isinstance(manifest.get("files"), list):
        failures.append(f"{MANIFEST}: holds no list of files")
        return None, 0
    if manifest.get("format") != PACKAGE_FORMAT or manifest.get("design") != DESIGN:
        failures.append(
            f"{MANIFEST}: format {manifest.get('format')!r} and design"
            f" {manifest.get('design')!r}, expected {PACKAGE_FORMAT!r} and {DESIGN!r}"
        )
    listed: dict[str, tuple[Any, Any]] = {}
    for entry in manifest["files"]:
        if not isinstance(entry, dict) or not {"path", "bytes", "sha256"} <= set(entry):
            failures.append(f"{MANIFEST}: an entry of the file list is not a file: {entry!r}")
            continue
        listed[entry["path"]] = (entry["bytes"], entry["sha256"])
    found: dict[str, tuple[int, str]] = {}
    for line in digest_lines(root):
        path, size, content = (part.decode(errors="replace") for part in line[:-1].split(b"\0"))
        if path == MANIFEST:
            continue
        if not size.isdigit():
            failures.append(f"{path}: not a regular file; a package holds regular files only")
            continue
        found[path] = (int(size), content)
    for path in sorted(listed.keys() - found.keys()):
        failures.append(f"{path}: listed in the manifest, missing from the package")
    for path in sorted(found.keys() - listed.keys()):
        failures.append(f"{path}: not listed in the manifest")
    for path in sorted(listed.keys() & found.keys()):
        if listed[path] != found[path]:
            failures.append(
                f"{path}: the manifest gives {listed[path][0]} bytes with SHA-256"
                f" {listed[path][1]}, the file has {found[path][0]} bytes with {found[path][1]}"
            )
    digest = manifest.get("digest")
    try:
        expected = package_digest(
            created=str(manifest.get("created")),
            version=str(manifest.get("fieldkit")),
            entries=[
                {"path": path, "bytes": size, "sha256": content}
                for path, (size, content) in listed.items()
            ],
        )
    except (TypeError, ValueError) as error:
        failures.append(f"{MANIFEST}: cannot compute the package digest: {error}")
        return None, len(found)
    if digest != expected:
        failures.append(
            f"{MANIFEST}: the package digest {digest} is not the digest of its lines, {expected}"
        )
    return expected, len(found)


def _check_schemas(root: Path, has_rules: bool, failures: list[str]) -> None:
    for path, schema in SCHEMAS.items():
        file = root / path
        if path == _VIOLATIONS and not has_rules:
            if file.exists():
                failures.append(f"{path}: present, but the summary lists no rules")
            continue
        if not file.is_file():
            failures.append(f"{path}: missing")
            continue
        try:
            found = pq.read_schema(file)
        except (OSError, pa.ArrowException) as error:
            failures.append(f"{path}: not a Parquet table ({error})")
            continue
        expected = [(field.name, field.type) for field in schema]
        actual = [(field.name, field.type) for field in found]
        if actual != expected:
            failures.append(f"{path}: columns {_columns(actual)}, expected {_columns(expected)}")


def _columns(fields: Iterable[tuple[str, pa.DataType]]) -> str:
    return ", ".join(f"{name} {kind}" for name, kind in fields)


# Each query counts the rows that break one rule of the tables.
_REFERENCES = {
    "runs that occur more than once": ("SELECT count(*) - count(DISTINCT run_id) FROM runs"),
    "actors that occur more than once in a run": (
        "SELECT count(*) - count(DISTINCT (run_id, actor_id)) FROM actors"
    ),
    "events whose id occurs more than once in a run": (
        "SELECT count(*) - count(DISTINCT (run_id, event_id)) FROM events"
    ),
    "events whose sequence number occurs more than once in a run": (
        "SELECT count(*) - count(DISTINCT (run_id, seq)) FROM events"
    ),
    "actors of a run that the runs table lacks": (
        "SELECT count(*) FROM actors AS a ANTI JOIN runs AS r USING (run_id)"
    ),
    "actors whose parent the actors table lacks": """
        SELECT count(*) FROM actors AS a WHERE a.parent_actor_id IS NOT NULL
        AND NOT EXISTS (SELECT 1 FROM actors AS p
                        WHERE p.run_id = a.run_id AND p.actor_id = a.parent_actor_id)
    """,
    "events of an actor that the actors table lacks": (
        "SELECT count(*) FROM events AS e ANTI JOIN actors AS a USING (run_id, actor_id)"
    ),
    "footprints whose event, sequence number or actor the events table lacks": (
        "SELECT count(*) FROM footprints ANTI JOIN events USING (run_id, event_id, seq, actor_id)"
    ),
    "opaque reasons of an event that is not an opaque shell command": """
        SELECT count(*) FROM opaque_reasons AS o
        WHERE NOT EXISTS (SELECT 1 FROM events AS e
                          WHERE e.run_id = o.run_id AND e.event_id = o.event_id
                            AND e.has_command AND e.opaque)
    """,
    "opaque events without a reason": """
        SELECT count(*) FROM events AS e WHERE e.has_command AND e.opaque
        AND NOT EXISTS (SELECT 1 FROM opaque_reasons AS o
                        WHERE o.run_id = e.run_id AND o.event_id = e.event_id)
    """,
    "events that can hide a change without a reason that can": """
        SELECT count(*) FROM events AS e WHERE e.has_command AND e.hides_change
        AND NOT EXISTS (SELECT 1 FROM opaque_reasons AS o
                        WHERE o.run_id = e.run_id AND o.event_id = e.event_id
                          AND o.hides_change)
    """,
    "violations whose event, sequence number or actor the events table lacks": (
        "SELECT count(*) FROM violations ANTI JOIN events USING (run_id, event_id, seq, actor_id)"
    ),
}


def _check_references(package: duckdb.DuckDBPyConnection, failures: list[str]) -> None:
    for problem, query in _REFERENCES.items():
        found = package.execute(query).fetchone()
        number = found[0] if found else 0
        if number:
            failures.append(f"tables: {problem}: {number}")
    pattern = PSEUDONYM_PATTERN.pattern
    for kind, columns in PACKAGE_NAMES.items():
        for view, column, is_list in columns:
            if is_list:
                unlike = f"NOT regexp_full_match(value, '{pattern}')"
                condition = f"len(list_filter({column}, lambda value: {unlike})) > 0"
            else:
                condition = f"NOT regexp_full_match({column}, '{pattern}')"
            found = package.execute(f"SELECT count(*) FROM {view} WHERE {condition}").fetchone()
            if found and found[0]:
                failures.append(
                    f"tables: rows of {view} whose {column} is no {kind} pseudonym: {found[0]}"
                )


def _check_times(package: duckdb.DuckDBPyConnection, mode: Any, failures: list[str]) -> None:
    if mode not in {times.value for times in Times}:
        failures.append(f"{LEDGER}: unknown times mode {mode!r}")
        return
    if mode == Times.DROP.value:
        found = package.execute(
            "SELECT (SELECT count(ts) FROM events) + (SELECT count(started_at) FROM runs)"
        ).fetchone()
        if found and found[0]:
            failures.append(f"tables: times in a package whose times are dropped: {found[0]}")
    if mode == Times.RELATIVE.value:
        found = package.execute(
            """
            SELECT count(*) FROM (SELECT run_id, min(ts) AS first FROM events GROUP BY run_id)
            WHERE first IS NOT NULL AND epoch_us(first) <> 0
            """
        ).fetchone()
        if found and found[0]:
            failures.append(
                "tables: runs whose first event is not at time 0, in a package whose times are"
                f" relative: {found[0]}"
            )


def _check_ledger(
    ledger: Mapping[str, Any], recounted: Mapping[str, Mapping[str, Any]], failures: list[str]
) -> None:
    entries = ledger.get("runs")
    if not isinstance(entries, list):
        failures.append(f"{LEDGER}: holds no list of runs")
        return
    stated: dict[str, Any] = {
        entry["run"]: entry.get("counts")
        for entry in entries
        if isinstance(entry, dict) and isinstance(entry.get("run"), str)
    }
    if len(stated) != len(entries):
        failures.append(f"{LEDGER}: a run occurs more than once, or an entry is no run")
    for run in sorted(stated.keys() - recounted.keys()):
        failures.append(f"{LEDGER}: run {run} is not in the tables")
    for run in sorted(recounted.keys() - stated.keys()):
        failures.append(f"{LEDGER}: run {run} of the tables is missing")
    for run in sorted(stated.keys() & recounted.keys()):
        _compare_values(f"{LEDGER}: run {run}", stated[run], recounted[run], failures)
    _compare_values(f"{LEDGER}: totals", ledger.get("totals"), totals(recounted), failures)


def _compare_values(where: str, stated: Any, expected: Any, failures: list[str]) -> None:
    """Add one failure for each leaf where `stated` differs from `expected`."""
    if isinstance(stated, Mapping) and isinstance(expected, Mapping):
        for key in sorted(set(stated) | set(expected), key=str):
            here = f"{where}: {key}"
            absent = "(absent)"
            _compare_values(here, stated.get(key, absent), expected.get(key, absent), failures)
        return
    if isinstance(stated, list) and isinstance(expected, list) and len(stated) == len(expected):
        for index, (item, wanted) in enumerate(zip(stated, expected, strict=True)):
            _compare_values(f"{where}: {index}", item, wanted, failures)
        return
    if stated != expected or type(stated) is not type(expected):
        failures.append(f"{where} is {stated!r}, the tables give {expected!r}")


def _recompute_transfers(
    package: duckdb.DuckDBPyConnection,
) -> tuple[list[tuple[Any, ...]], int, int]:
    """Scan the transfers of the package tables. Reads through a pattern find no file."""
    events: pa.Table = package.sql(
        "SELECT run_id, event_id, seq, actor_id, ts, ts_error_s FROM events"
    ).to_arrow_table()
    footprints: pa.Table = package.sql(
        f"""
        SELECT run_id, event_id, seq, actor_id,
               CASE WHEN resource_kind = 'file' THEN '{_SCAN_FILE_PREFIX}' || resource
                    ELSE resource END AS resource,
               resource_kind, effect, outcome, origin,
               json_object('is_glob', is_glob, 'makes_directory', makes_directory)::VARCHAR
                   AS detail
        FROM footprints
        """
    ).to_arrow_table()
    with tempfile.TemporaryDirectory(prefix="fieldkit-verify-") as scratch:
        root = Path(scratch)
        for name, table in (("events", events), ("footprints", footprints)):
            (root / name).mkdir()
            pq.write_table(table, root / name / f"{name}.parquet")
        scan = scan_transfers(Store(root))
    rows = [
        (
            transfer.run_id,
            transfer.resource.removeprefix(_SCAN_FILE_PREFIX),
            transfer.writer,
            transfer.write_event,
            transfer.write_seq,
            transfer.reader,
            transfer.read_event,
            transfer.read_seq,
            transfer.read_effect,
            transfer.read_origin,
            transfer.through_pattern,
            transfer.own_write_in_event,
            transfer.concurrent,
        )
        for transfer in scan.transfers
        if not transfer.through_pattern
    ]
    return rows, scan.unfollowed_pattern_writes, scan.directory_writes


def _compare_rows(
    what: str,
    stated: Sequence[tuple[Any, ...]],
    expected: Sequence[tuple[Any, ...]],
    failures: list[str],
) -> None:
    extra = Counter(stated) - Counter(expected)
    missing = Counter(expected) - Counter(stated)
    if extra:
        failures.append(
            f"results: {what} that the tables do not give: {sum(extra.values())},"
            f" such as {next(iter(extra))}"
        )
    if missing:
        failures.append(
            f"results: {what} that the tables give, missing: {sum(missing.values())},"
            f" such as {next(iter(missing))}"
        )


def _check_pattern_transfers(package: duckdb.DuckDBPyConnection, failures: list[str]) -> int:
    found = package.execute(
        """
        SELECT count(*),
               count(*) FILTER (WHERE NOT EXISTS (
                   SELECT 1 FROM footprints AS f
                   WHERE f.run_id = t.run_id AND f.event_id = t.read_event
                     AND f.seq = t.read_seq AND f.actor_id = t.reader
                     AND f.resource_kind = 'file' AND f.is_glob AND f.outcome = 'applied'
                     AND f.effect = t.read_effect AND f.origin = t.read_origin)),
               count(*) FILTER (WHERE NOT EXISTS (
                   SELECT 1 FROM footprints AS f
                   WHERE f.run_id = t.run_id AND f.event_id = t.write_event
                     AND f.seq = t.write_seq AND f.actor_id = t.writer
                     AND f.resource = t.resource AND f.resource_kind = 'file'
                     AND f.effect = 'write' AND f.outcome = 'applied'
                     AND NOT f.is_glob AND NOT f.makes_directory))
        FROM transfers AS t WHERE t.through_pattern
        """
    ).fetchone()
    total, without_read, without_write = found if found else (0, 0, 0)
    if without_read:
        failures.append(
            "results: transfers through a pattern whose reader has no applied read through a"
            f" pattern in that event: {without_read}"
        )
    if without_write:
        failures.append(
            "results: transfers through a pattern whose writer has no applied write of the file"
            f" in that event: {without_write}"
        )
    return int(total)


def _compare_tables(
    what: str,
    package: duckdb.DuckDBPyConnection,
    view: str,
    expected: pa.Table,
    failures: list[str],
) -> None:
    stated: pa.Table = package.sql(f"SELECT * FROM {view}").to_arrow_table()
    _compare_rows(
        what,
        [_row(row) for row in stated.to_pylist()],
        [_row(row) for row in expected.to_pylist()],
        failures,
    )


def _row(row: Mapping[str, Any]) -> tuple[Any, ...]:
    return tuple(tuple(value) if isinstance(value, list) else value for value in row.values())


def _check_openings(
    package: duckdb.DuckDBPyConnection, path: Path, failures: list[str]
) -> list[Opened]:
    document = _read_json(path, failures)
    if document is None:
        return []
    if (
        not isinstance(document, dict)
        or document.get("format") != OPENINGS_FORMAT
        or document.get("design") != DESIGN
        or not isinstance(document.get("openings"), list)
    ):
        failures.append(f"{path.name}: not a file of openings of design {DESIGN}")
        return []
    opened = []
    for entry in document["openings"]:
        problem = _opening_problem(entry)
        if problem is not None:
            failures.append(f"{path.name}: {problem}")
            continue
        kind, name, claimed = Kind(entry["kind"]), entry["name"], entry["pseudonym"]
        if not check_opening(kind, name, bytes.fromhex(entry["opening"]), claimed):
            failures.append(
                f"{path.name}: the opening of {kind} {name!r} does not give the pseudonym {claimed}"
            )
            continue
        rows = _occurrences(package, kind, claimed)
        if not rows:
            failures.append(
                f"{path.name}: the pseudonym {claimed} of {kind} {name!r} occurs nowhere in the"
                " package as a name of that kind"
            )
            continue
        opened.append(Opened(kind, name, claimed, rows))
    return opened


def _opening_problem(entry: Any) -> str | None:
    if not isinstance(entry, dict) or set(entry) != {"kind", "name", "opening", "pseudonym"}:
        return f"an entry is not an opening: {entry!r}"
    if entry["kind"] not in {kind.value for kind in Kind}:
        return f"unknown kind {entry['kind']!r}"
    if not isinstance(entry["name"], str):
        return f"the name {entry['name']!r} is not text"
    opened, claimed = entry["opening"], entry["pseudonym"]
    if not isinstance(opened, str) or len(opened) != 64 or not _HEX.fullmatch(opened):
        return f"the opening of {entry['name']!r} is not 64 hex characters"
    if not isinstance(claimed, str) or not PSEUDONYM_PATTERN.fullmatch(claimed):
        return f"the pseudonym of {entry['name']!r} is not 32 hex characters"
    return None


def _occurrences(package: duckdb.DuckDBPyConnection, kind: Kind, value: str) -> int:
    total = 0
    for view, column, is_list in PACKAGE_NAMES[kind]:
        condition = f"list_contains({column}, ?)" if is_list else f"{column} = ?"
        query = f"SELECT count(*) FROM {view} WHERE {condition}"
        found = package.execute(query, [value]).fetchone()
        total += found[0] if found else 0
    return total
