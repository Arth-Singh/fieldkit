"""The evidence package: a finding of the store that survives redaction.

A lab keeps the right to redact confidential names, and readers of a public report cannot
examine the logs behind it. `build_package` turns a store into a folder that a lab can
release and a reader can check without the store and without the key:

- `tables/`: Parquet tables `runs`, `actors`, `events`, `footprints` and `opaque_reasons`.
  Every name is a pseudonym (`fieldkit.evidence.pseudonym`), and every column of free
  text is dropped. What is kept carries structure: kinds, effects, scopes, outcomes,
  origins, extractors, sequence numbers, amounts, statuses, and the times as `--times`
  says. `events` keeps whether the event ran a shell command and whether the analysis
  could not read it in full; `opaque_reasons` keeps, per reason, only its family (the part
  before the first colon, a word of the analysis) and whether it can hide a change. The
  reasons themselves name files and programs. `footprints` keeps two flags of the detail,
  `is_glob` and `makes_directory`, which the transfer model reads.
- `results/`: the transfers of `fieldkit transfers` (`transfers.parquet`), the coupling
  groups of `fieldkit coupling` with and without the declared channels
  (`coupling_groups.parquet`, `coupling_resources.parquet`), and, when a rule file is
  given, the violations of `fieldkit rules` (`violations.parquet`). `summary.json` holds
  their totals and, for rules, the SHA-256 of the rule file, each rule id and its count.
  The rule text stays out: a query names the operations and resources of the setup.
- `ledger.json`: per run, the counts that the tables give (`counts`), and what the store
  states that the tables do not hold (`stated`): the digest of the raw inputs, or that
  they are not committed, and the counts of input the adapter ignored that its
  annotations hold. It lists every withheld column by name, every pseudonymised column
  with its kind, and the times mode. `not_checkable` names, with their counts, the rows
  that a reader checks only in part; `not_counted` names the runs whose adapter keeps
  further counts of ignored input in run attributes, which the package withholds because
  attributes can hold paths (`COUNTS_IN_ATTRIBUTES` in `fieldkit.evidence.layout`).
- `manifest.json`: the fieldkit version, the design version, the creation time, the size
  and SHA-256 of every other file, and the package digest over all of them.

Rows are ordered by pseudonym, so the order of rows says nothing about the names.

Times (`Times`): `given` keeps each time as the store holds it; `relative` gives each as
the time since the first event of its run, as a time counted from 1970-01-01T00:00:00Z;
`drop` leaves no time. The results are computed on the times that the package holds, so
a reader recomputes them exactly. With `drop`, the transfers and the coupling follow the
sequence numbers alone, which settles orders that the times would leave open.

What a reader can check (`fieldkit package-verify`, `fieldkit.evidence.verify`): the
digest of every file and of the package; every count of `counts` and of `summary.json`;
the transfers and the coupling groups, recomputed from the tables; that every transfer
through a pattern, every violation and every footprint names rows that exist; and each
opening of a name that the assessor discloses.

Limits: the reader takes `stated` on trust, and a transfer through a pattern is checked
against the footprints, not recomputed: the pattern itself is a pseudonym. Adapter and
extractor names and rule ids stay readable, so a lab checks them before it shares a
package. The limits of the pseudonyms are in `fieldkit.evidence.pseudonym`; the digest of
public raw inputs links a pseudonymous run to the public run it came from.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import secrets
import shutil
import tempfile
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow as pa
import pyarrow.parquet as pq

import fieldkit
from fieldkit.adapters.atif import LABEL_IGNORED as LABEL_ATIF_IGNORED
from fieldkit.adapters.atif import LABEL_NO_COMMAND as LABEL_ATIF_NO_COMMAND
from fieldkit.adapters.chat import LABEL_IGNORED as LABEL_CHAT_IGNORED
from fieldkit.adapters.chat import LABEL_NO_COMMAND as LABEL_CHAT_NO_COMMAND
from fieldkit.adapters.inspect_log import LABEL_NO_COMMAND
from fieldkit.adapters.swarmform import LABEL_INCOMPLETE_TRACES, LABEL_TRACE_COUNTS
from fieldkit.adapters.swarmharm import LABEL_REFUSAL_POOL_UNKNOWN
from fieldkit.adapters.transcripts import LABEL_IGNORED
from fieldkit.coverage import coverage
from fieldkit.crossrun.flow import FlowScan, scan_transfers
from fieldkit.evidence.digest import SOURCE_DIGEST_LABEL, TreeDigest
from fieldkit.evidence.layout import (
    FAMILY_PATTERN,
    LEDGER,
    LEDGER_FORMAT,
    OPENINGS_FORMAT,
    OTHER_FAMILY,
    PSEUDONYMISED,
    SCHEMAS,
    SUMMARY,
    TEXT,
    TIMESTAMP,
    Times,
    add_counts,
    connect_package,
    coupling_tables,
    ledger_columns,
    ledger_limits,
    recount_runs,
    recount_summary,
    totals,
    write_json,
    write_manifest,
)
from fieldkit.evidence.pseudonym import DESIGN, Kind, Pseudonymiser, opening, read_key
from fieldkit.model import SubjectKind
from fieldkit.rules import evaluate, load_rules
from fieldkit.store import Store


def _total(label: str, value: Any) -> int:
    """A count, or the sum of the counts of a mapping, as the annotation `label` holds them."""
    if isinstance(value, int) and not isinstance(value, bool):
        return value
    if isinstance(value, Mapping):
        return sum(_total(label, item) for item in value.values())
    raise ValueError(f"the annotation {label} holds {value!r} where a count belongs")


_TRACE_COUNT_KEYS = (
    "logs",
    "incomplete_logs",
    "lines",
    "bytes",
    "unknown_calls",
    "unparsed",
    "never_returned",
    "unmatched_resumed",
    "unresolved_paths",
    "outside_roots",
    "failed",
    "zero_bytes",
    "without_effect",
)


def _trace_counts(value: Any) -> dict[str, int]:
    if not isinstance(value, Mapping):
        raise ValueError(f"the annotation {LABEL_TRACE_COUNTS} holds {value!r}, not a mapping")
    return {key: _total(LABEL_TRACE_COUNTS, value.get(key, 0)) for key in _TRACE_COUNT_KEYS}


def _incomplete_traces(value: Any) -> dict[str, int]:
    if not isinstance(value, list):
        raise ValueError(f"the annotation {LABEL_INCOMPLETE_TRACES} holds {value!r}, not a list")
    return {"events": 1, "logs": len(value)}


# The annotations that count input an adapter could not read or ignored. The ledger keeps
# their counts, under keys that this code fixes; never the keys or the text of the value.
IGNORED_INPUT: dict[str, Callable[[Any], dict[str, int]]] = {
    LABEL_IGNORED: lambda value: {"records": _total(LABEL_IGNORED, value)},
    LABEL_CHAT_IGNORED: lambda value: {"records": _total(LABEL_CHAT_IGNORED, value)},
    LABEL_ATIF_IGNORED: lambda value: {"records": _total(LABEL_ATIF_IGNORED, value)},
    LABEL_TRACE_COUNTS: _trace_counts,
    LABEL_INCOMPLETE_TRACES: _incomplete_traces,
    LABEL_NO_COMMAND: lambda value: {"events": 1},
    LABEL_CHAT_NO_COMMAND: lambda value: {"events": 1},
    LABEL_ATIF_NO_COMMAND: lambda value: {"events": 1},
    LABEL_REFUSAL_POOL_UNKNOWN: lambda value: {"events": 1},
    "swarmharm.snapshot_missing": lambda value: {"events": 1},
}


@dataclass(frozen=True)
class PackageSummary:
    path: Path
    runs: int
    events: int
    footprints: int
    transfers: int
    coupling_groups: int
    violations: int | None
    files: int
    bytes: int
    digest: str


def build_package(
    store: Store,
    key_file: Path,
    out: Path,
    *,
    times: Times = Times.GIVEN,
    rules: Path | None = None,
) -> PackageSummary:
    """Write the evidence package of every run of a store to the new folder `out`.

    The store is only read. The package is written next to `out` and moved into place
    when it is complete, so a folder at `out` is always a whole package.
    """
    out = out.absolute()
    key_path = key_file.absolute()
    if key_path.resolve().is_relative_to(out.resolve()):
        raise ValueError(f"the key file {key_file} lies inside {out}: a package never holds it")
    if out.resolve().is_relative_to(store.root.resolve()):
        raise ValueError(f"{out} lies inside the store {store.root}: the store is only read")
    if out.exists() or out.is_symlink():
        raise ValueError(f"{out} exists; give a new folder for the package")
    if not out.parent.is_dir():
        raise ValueError(f"the folder {out.parent} for the package does not exist")
    key = read_key(key_path)
    loaded_rules = load_rules(rules) if rules is not None else None
    partial = out.parent / f".{out.name}.{secrets.token_hex(6)}.partial"
    partial.mkdir()
    try:
        total = _write_package(store, Pseudonymiser(key), partial, times, rules, loaded_rules)
        manifest = write_manifest(partial, created=_now(), version=fieldkit.__version__)
        os.rename(partial, out)
    except BaseException:
        shutil.rmtree(partial, ignore_errors=True)
        raise
    return PackageSummary(
        path=out,
        runs=total["runs"],
        events=total["events"],
        footprints=total["footprints"],
        transfers=total["transfers"],
        coupling_groups=total["coupling_groups"],
        violations=total.get("violations"),
        files=len(manifest["files"]),
        bytes=sum(entry["bytes"] for entry in manifest["files"]),
        digest=manifest["digest"],
    )


def _write_package(
    store: Store,
    names: Pseudonymiser,
    root: Path,
    times: Times,
    rules_path: Path | None,
    rules: Sequence[Any] | None,
) -> dict[str, Any]:
    """Write every file of a package but the manifest, and return the totals of the ledger."""
    (root / "tables").mkdir()
    (root / "results").mkdir()
    with store.connect() as connection:
        _register_names(connection, names)
        _prepare(connection)
        for path, query in _table_queries(times).items():
            _write_table(root / path, connection.sql(query).to_arrow_table(), path)
        scan = _scan_on_package_times(store, connection, times)
        violations = (
            [violation for rule in rules for violation in evaluate(connection, rule)]
            if rules is not None
            else None
        )
        stated = _stated(connection, names)
    _write_table(
        root / "results/transfers.parquet",
        _transfer_table(scan.transfers, names),
        "results/transfers.parquet",
    )
    with connect_package(root, results=False) as package:
        groups, resources = coupling_tables(package)
    _write_table(
        root / "results/coupling_groups.parquet", groups, "results/coupling_groups.parquet"
    )
    _write_table(
        root / "results/coupling_resources.parquet",
        resources,
        "results/coupling_resources.parquet",
    )
    if violations is not None:
        _write_table(
            root / "results/violations.parquet",
            _violation_table(violations, names),
            "results/violations.parquet",
        )
    rule_summary = None
    if rules is not None and rules_path is not None:
        rule_summary = {
            "file_sha256": hashlib.sha256(rules_path.read_bytes()).hexdigest(),
            "rules": [rule.name for rule in rules],
        }
    with connect_package(root) as package:
        summary = recount_summary(
            package,
            unfollowed_pattern_writes=scan.unfollowed_pattern_writes,
            directory_writes=scan.directory_writes,
            rules=rule_summary,
        )
        counts = recount_runs(package, rules=rules is not None)
        limits = ledger_limits(package, rules=rules is not None)
    _check_against_coverage(store, counts, names)
    ledger = _ledger(counts, stated, times, limits)
    write_json(root / SUMMARY, summary)
    write_json(root / LEDGER, ledger)
    total: dict[str, Any] = ledger["totals"]
    return total


def _register_names(connection: duckdb.DuckDBPyConnection, names: Pseudonymiser) -> None:
    """Register one table of names and pseudonyms per kind, for the queries to join."""
    for kind in Kind:
        sources = [
            f"SELECT {column} AS name FROM {table} WHERE {column} IS NOT NULL"
            for table, columns in PSEUDONYMISED.items()
            for column, column_kind in columns.items()
            if column_kind == kind
        ]
        union = " UNION ALL ".join(sources)
        found = [
            row[0] for row in connection.execute(f"SELECT DISTINCT name FROM ({union})").fetchall()
        ]
        mapping = pa.table(
            {"name": pa.array(found, TEXT), "pseudonym": [names(kind, name) for name in found]},
            schema=pa.schema([("name", TEXT), ("pseudonym", TEXT)]),
        )
        connection.register(_names_table(kind), mapping)


def _names_table(kind: Kind) -> str:
    return "names_" + kind.value.replace("-", "_")


def _prepare(connection: duckdb.DuckDBPyConnection) -> None:
    # The first time of each run, for relative times.
    connection.execute(
        "CREATE TEMP VIEW first_times AS"
        " SELECT run_id, min(epoch_us(ts)) AS first_us FROM events GROUP BY run_id"
    )
    # A flag of a detail as the transfer scan reads it: absent, null, false, zero, an empty
    # text, list or object is unset; every other value is set.
    connection.execute(
        """
        CREATE TEMP MACRO detail_flag(detail, path) AS CASE json_type(detail, path)
            WHEN 'BOOLEAN' THEN CAST(json_extract(detail, path) AS BOOLEAN)
            WHEN 'BIGINT' THEN CAST(json_extract(detail, path) AS DOUBLE) <> 0
            WHEN 'UBIGINT' THEN CAST(json_extract(detail, path) AS DOUBLE) <> 0
            WHEN 'DOUBLE' THEN CAST(json_extract(detail, path) AS DOUBLE) <> 0
            WHEN 'VARCHAR' THEN json_extract_string(detail, path) <> ''
            WHEN 'ARRAY' THEN json_array_length(detail, path) > 0
            WHEN 'OBJECT' THEN len(json_keys(detail, path)) > 0
            ELSE false
        END
        """
    )


def _time(column: str, times: Times) -> str:
    """The SQL of a time column of the store `t` as the package holds it."""
    if times is Times.GIVEN:
        return f"make_timestamp(epoch_us(t.{column}))"
    if times is Times.RELATIVE:
        return f"make_timestamp(epoch_us(t.{column}) - first.first_us)"
    return "CAST(NULL AS TIMESTAMP)"


_FIRST_JOIN = "LEFT JOIN first_times AS first ON first.run_id = t.run_id"


def _named(table: str, column: str) -> tuple[str, str]:
    """The pseudonym of a column of the store table `t`, and the join that gives it."""
    kind = PSEUDONYMISED[table][column]
    alias = f"n_{column}"
    join = f"LEFT JOIN {_names_table(kind)} AS {alias} ON {alias}.name = t.{column}"
    expression = (
        f"CASE WHEN t.{column} IS NOT NULL AND {alias}.pseudonym IS NULL"
        f" THEN error('no pseudonym for {table}.{column}') ELSE {alias}.pseudonym END"
    )
    return expression, join


def _select(table: str, columns: Sequence[tuple[str, str | None]], *, extra: str = "") -> str:
    """A query over the store table `table` as `t`. A column with no expression is its pseudonym."""
    expressions = []
    joins = []
    for name, expression in columns:
        if expression is None:
            expression, join = _named(table, name)
            joins.append(join)
        expressions.append(f"{expression} AS {name}")
    return f"SELECT {', '.join(expressions)} FROM {table} AS t {' '.join(joins)} {extra}"


def _table_queries(times: Times) -> dict[str, str]:
    runs = _select(
        "runs",
        [("run_id", None), ("adapter", "t.adapter"), ("started_at", _time("started_at", times))],
        extra=_FIRST_JOIN,
    )
    actors = _select(
        "actors",
        [
            ("run_id", None),
            ("actor_id", None),
            ("kind", "t.kind"),
            ("model", None),
            ("harness", None),
            ("parent_actor_id", None),
            ("shell_cwd_carries_over", "t.shell_cwd_carries_over"),
        ],
    )
    events = _select(
        "events",
        [
            ("run_id", None),
            ("event_id", None),
            ("seq", "t.seq"),
            ("ts", _time("ts", times)),
            ("ts_error_s", "t.ts_error_s"),
            ("actor_id", None),
            ("kind", "t.kind"),
            ("operation", None),
            ("status", "t.status"),
            ("shell_session", None),
            ("has_command", "t.command IS NOT NULL"),
            ("opaque", "o.event_id IS NOT NULL"),
            ("hides_change", "coalesce(o.hides_change, false)"),
        ],
        extra=f"""
            {_FIRST_JOIN}
            LEFT JOIN (
                SELECT run_id, event_id, bool_or(len(hidden_changes) > 0) AS hides_change
                FROM shell_opacity GROUP BY run_id, event_id
            ) AS o ON o.run_id = t.run_id AND o.event_id = t.event_id
        """,
    )
    footprints = _select(
        "footprints",
        [
            ("run_id", None),
            ("event_id", None),
            ("seq", "t.seq"),
            ("actor_id", None),
            ("resource", None),
            ("resource_kind", "t.resource_kind"),
            ("scope", "t.scope"),
            ("effect", "t.effect"),
            ("quantity", "t.quantity"),
            ("outcome", "t.outcome"),
            ("origin", "t.origin"),
            ("extractor", "t.extractor"),
            ("confidence", "t.confidence"),
            ("is_glob", "detail_flag(t.detail, '$.is_glob')"),
            ("makes_directory", "detail_flag(t.detail, '$.makes_directory')"),
        ],
    )
    family = "split_part(o.reason, ':', 1)"
    reasons = f"""
        SELECT n_run.pseudonym AS run_id, n_event.pseudonym AS event_id,
               CASE WHEN regexp_full_match({family}, '{FAMILY_PATTERN}') THEN {family}
                    ELSE '{OTHER_FAMILY}' END AS family,
               list_contains(o.hidden_changes, o.reason) AS hides_change
        FROM (
            SELECT run_id, event_id, unnest(reasons) AS reason, hidden_changes
            FROM shell_opacity
        ) AS o
        JOIN events AS e ON e.run_id = o.run_id AND e.event_id = o.event_id
        JOIN {_names_table(Kind.RUN)} AS n_run ON n_run.name = o.run_id
        JOIN {_names_table(Kind.EVENT)} AS n_event ON n_event.name = o.event_id
        WHERE e.command IS NOT NULL
    """
    queries = {
        "tables/runs.parquet": runs,
        "tables/actors.parquet": actors,
        "tables/events.parquet": events,
        "tables/footprints.parquet": footprints,
        "tables/opaque_reasons.parquet": reasons,
    }
    ordered = {"tables/events.parquet": "run_id, seq"}
    return {
        path: f"SELECT * FROM ({query}) ORDER BY {ordered.get(path, 'ALL')}"
        for path, query in queries.items()
    }


def _write_table(path: Path, table: pa.Table, name: str) -> None:
    pq.write_table(table.cast(SCHEMAS[name]), path, compression="zstd")


def _scan_on_package_times(
    store: Store, connection: duckdb.DuckDBPyConnection, times: Times
) -> FlowScan:
    """Scan the transfers of the store on the times that the package holds.

    The scan reads a temporary store: the events with those times, and the footprints of
    the store itself. It keeps the names, so reads through a pattern find their files.
    """
    events: pa.Table = connection.sql(
        f"""
        SELECT t.run_id, t.event_id, t.seq, t.actor_id, {_time("ts", times)} AS ts,
               t.ts_error_s
        FROM events AS t {_FIRST_JOIN}
        """
    ).to_arrow_table()
    schema = pa.schema(
        [
            ("run_id", TEXT),
            ("event_id", TEXT),
            ("seq", pa.int64()),
            ("actor_id", TEXT),
            ("ts", TIMESTAMP),
            ("ts_error_s", pa.float64()),
        ]
    )
    with tempfile.TemporaryDirectory(prefix="fieldkit-package-scan-") as scratch:
        root = Path(scratch)
        (root / "events").mkdir()
        pq.write_table(events.cast(schema), root / "events" / "events.parquet")
        footprints = store.root / "footprints"
        if footprints.is_dir():
            (root / "footprints").symlink_to(footprints.resolve(), target_is_directory=True)
        return scan_transfers(Store(root))


def _transfer_table(transfers: Iterable[Any], names: Pseudonymiser) -> pa.Table:
    rows = [
        {
            "run_id": names(Kind.RUN, transfer.run_id),
            "resource": names(Kind.RESOURCE, transfer.resource),
            "writer": names(Kind.ACTOR, transfer.writer),
            "write_event": names(Kind.EVENT, transfer.write_event),
            "write_seq": transfer.write_seq,
            "reader": names(Kind.ACTOR, transfer.reader),
            "read_event": names(Kind.EVENT, transfer.read_event),
            "read_seq": transfer.read_seq,
            "read_effect": transfer.read_effect,
            "read_origin": transfer.read_origin,
            "through_pattern": transfer.through_pattern,
            "own_write_in_event": transfer.own_write_in_event,
            "concurrent": transfer.concurrent,
        }
        for transfer in transfers
    ]
    rows.sort(key=lambda row: tuple(row.values()))
    return pa.Table.from_pylist(rows, schema=SCHEMAS["results/transfers.parquet"])


def _violation_table(violations: Iterable[Any], names: Pseudonymiser) -> pa.Table:
    rows = [
        {
            "rule": violation.rule,
            "run_id": names(Kind.RUN, violation.run_id),
            "event_id": names(Kind.EVENT, violation.event_id),
            "seq": violation.seq,
            "actor_id": names(Kind.ACTOR, violation.actor_id),
            "resource": names.optional(Kind.RESOURCE, violation.resource),
        }
        for violation in violations
    ]
    rows.sort(key=lambda row: tuple("" if value is None else str(value) for value in row.values()))
    return pa.Table.from_pylist(rows, schema=SCHEMAS["results/violations.parquet"])


def _stated(
    connection: duckdb.DuckDBPyConnection, names: Pseudonymiser
) -> dict[str, dict[str, Any]]:
    """What the store states about each run that the tables do not hold."""
    stated: dict[str, dict[str, Any]] = {}
    for (run_id,) in connection.execute("SELECT run_id FROM runs").fetchall():
        stated[names(Kind.RUN, run_id)] = {"inputs": {"committed": False}, "ignored_input": {}}
    labels = [SOURCE_DIGEST_LABEL, *IGNORED_INPUT]
    rows = connection.execute(
        f"""
        SELECT run_id, subject_kind, label, value FROM annotations
        WHERE label IN ({", ".join("?" for _ in labels)})
        ORDER BY run_id, label
        """,
        labels,
    ).fetchall()
    for run_id, subject_kind, label, value in rows:
        entry = stated[names(Kind.RUN, run_id)]
        parsed = json.loads(value)
        if label == SOURCE_DIGEST_LABEL:
            if subject_kind != SubjectKind.RUN.value:
                continue
            try:
                digest = TreeDigest.from_value(parsed)
            except ValueError:
                entry["inputs"] = {"committed": False, "note": "not a fieldkit digest"}
                continue
            entry["inputs"] = {"committed": True, **digest.as_value()}
            continue
        add_counts(entry["ignored_input"].setdefault(label, {}), IGNORED_INPUT[label](parsed))
    return stated


def _ledger(
    counts: Mapping[str, Mapping[str, Any]],
    stated: Mapping[str, Mapping[str, Any]],
    times: Times,
    limits: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "format": LEDGER_FORMAT,
        "design": DESIGN,
        "times": times.value,
        **ledger_columns(),
        **limits,
        "runs": [
            {"run": run_id, "counts": counts[run_id], "stated": stated[run_id]} for run_id in counts
        ],
        "totals": totals(counts),
    }


def _check_against_coverage(
    store: Store, counts: Mapping[str, Mapping[str, Any]], names: Pseudonymiser
) -> None:
    """Fail when the counts of the package tables differ from `fieldkit coverage`.

    Both read the same store, so a difference is a fault of this module.
    """
    found = coverage(store)
    events = sum(run["events"] for run in counts.values())
    origins: dict[str, int] = {}
    for run in counts.values():
        for origin, number in run["footprints_by_origin"].items():
            origins[origin] = origins.get(origin, 0) + number
    if (events, origins) != (found.events, found.footprints_by_origin):
        raise RuntimeError(
            f"the package counts {events} events and footprints {origins},"
            f" fieldkit coverage {found.events} and {found.footprints_by_origin}"
        )
    for entry in found.by_run:
        run = counts[names(Kind.RUN, entry.run_id)]
        mine = (run["shell_events"], run["opaque_events"], run["can_hide_a_change"])
        theirs = (entry.shell_events, entry.opaque_events, entry.change_opaque_events)
        if mine != theirs:
            raise RuntimeError(
                f"run {entry.run_id}: the package counts shell, opaque and change-opaque"
                f" events {mine}, fieldkit coverage {theirs}"
            )
    families: dict[str, tuple[int, int]] = {}
    for item in found.families:
        family = item.reason if re.fullmatch(FAMILY_PATTERN, item.reason) else OTHER_FAMILY
        events, hiding = families.get(family, (0, 0))
        families[family] = (events + item.events, hiding + item.change_events)
    mine_families: dict[str, tuple[int, int]] = {}
    for run in counts.values():
        for family, number in run["reason_families"].items():
            events, hiding = mine_families.get(family, (0, 0))
            mine_families[family] = (
                events + number["events"],
                hiding + number["can_hide_a_change"],
            )
    if families != mine_families:
        raise RuntimeError(
            f"the package counts reason families {mine_families}, fieldkit coverage {families}"
        )


def open_names(store: Store, key_file: Path, kind: Kind, names: Sequence[str]) -> dict[str, Any]:
    """The openings of names that the assessor chooses to disclose, as `openings.json` holds them.

    A name that the store does not hold as a `kind` is an error: its opening would prove
    nothing about the package.
    """
    key = read_key(key_file.absolute())
    sources = [
        f"SELECT {column} AS name FROM {table}"
        for table, columns in PSEUDONYMISED.items()
        for column, column_kind in columns.items()
        if column_kind == kind
    ]
    with store.connect() as connection:
        connection.execute(
            "CREATE TEMP TABLE asked AS SELECT unnest(?::VARCHAR[]) AS name", [list(names)]
        )
        held = {
            row[0]
            for row in connection.execute(
                f"SELECT name FROM asked WHERE name IN ({' UNION '.join(sources)})"
            ).fetchall()
        }
    missing = [name for name in names if name not in held]
    if missing:
        raise ValueError(
            f"the store {store.root} holds no {kind} named {', '.join(map(repr, missing))}"
        )
    pseudonyms = Pseudonymiser(key)
    return {
        "format": OPENINGS_FORMAT,
        "design": DESIGN,
        "openings": [
            {
                "kind": kind.value,
                "name": name,
                "opening": opening(key, kind, name).hex(),
                "pseudonym": pseudonyms(kind, name),
            }
            for name in dict.fromkeys(names)
        ],
    }


def _now() -> str:
    return datetime.now(UTC).replace(microsecond=0).isoformat().replace("+00:00", "Z")
