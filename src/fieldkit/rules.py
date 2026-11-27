"""Policy rules: named queries over the store that report violations.

A rule is one SQL `SELECT` over the store tables and derived views. Each row it returns
is one violation. The row must name the run, the event and the actor (`run_id`,
`event_id`, `actor_id`) and can add `resource` and `detail`. Each violation is reported
with the source location of its event, so a reader can go back to the raw log.

An assessor writes the rules for the setup at hand and keeps them in a TOML file with one
`[[rule]]` table per rule. A rule runs with the file access of the person who runs it, so
a rule file from an unknown author needs the same care as code.
"""

from __future__ import annotations

import tomllib
from dataclasses import dataclass
from pathlib import Path

import duckdb
from pydantic import Field, ValidationError

from fieldkit.model import Record

RULE_TABLE = "rule"
REQUIRED_COLUMNS = ("run_id", "event_id", "actor_id")
OPTIONAL_COLUMNS = ("resource", "detail")


class Rule(Record):
    name: str = Field(min_length=1)
    description: str = Field(min_length=1)
    query: str = Field(min_length=1)


@dataclass(frozen=True)
class Violation:
    rule: str
    run_id: str
    event_id: str
    seq: int
    actor_id: str
    resource: str | None
    detail: str | None
    source_uri: str


def load_rules(path: Path) -> tuple[Rule, ...]:
    """Read a TOML file with one `[[rule]]` table per rule."""
    try:
        document = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{path}: not valid TOML: {error}") from error
    unknown = sorted(set(document) - {RULE_TABLE})
    if unknown:
        raise ValueError(f"{path}: unknown top-level keys {unknown}; expected [[{RULE_TABLE}]]")
    try:
        rules = tuple(Rule.model_validate(row) for row in document.get(RULE_TABLE, []))
    except ValidationError as error:
        raise ValueError(f"{path}: {error}") from error
    names = [rule.name for rule in rules]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ValueError(f"{path}: rule names used more than once: {repeated}")
    return rules


def evaluate(connection: duckdb.DuckDBPyConnection, rule: Rule) -> list[Violation]:
    """Run one rule and return its violations, ordered by run and event."""
    query = rule.query.strip().rstrip(";")
    try:
        description = connection.execute(f"SELECT * FROM ({query}) AS v LIMIT 0").description
    except duckdb.Error as error:
        raise ValueError(f"rule {rule.name!r}: the query failed: {error}") from error
    columns = [column[0] for column in description]
    missing = [column for column in REQUIRED_COLUMNS if column not in columns]
    extra = [column for column in columns if column not in REQUIRED_COLUMNS + OPTIONAL_COLUMNS]
    if missing or extra:
        raise ValueError(
            f"rule {rule.name!r}: the query must return {', '.join(REQUIRED_COLUMNS)} and can "
            f"add {', '.join(OPTIONAL_COLUMNS)}; missing {missing}, not allowed {extra}"
        )
    optional = ", ".join(
        f"CAST(v.{column} AS VARCHAR)" if column in columns else "NULL"
        for column in OPTIONAL_COLUMNS
    )
    rows = connection.execute(
        f"""
        SELECT v.run_id, v.event_id, e.seq, v.actor_id, {optional}, e.source_uri
        FROM ({query}) AS v
        LEFT JOIN events AS e ON e.run_id = v.run_id AND e.event_id = v.event_id
        ORDER BY v.run_id, e.seq, v.actor_id, 5, 6
        """
    ).fetchall()
    violations: list[Violation] = []
    for run_id, event_id, seq, actor_id, resource, detail, source_uri in rows:
        if source_uri is None:
            raise ValueError(
                f"rule {rule.name!r}: a row names event {event_id!r} of run {run_id!r}, "
                "which the store does not hold"
            )
        violations.append(
            Violation(rule.name, run_id, event_id, seq, actor_id, resource, detail, source_uri)
        )
    return violations
