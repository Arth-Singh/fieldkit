"""A run of every installed adapter: committed to its inputs, packaged and verified."""

import importlib
import json
import re
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
import test_chat_adapter as chat
from package_privacy import find_leaks, store_strings
from test_adapter_inputs import RUNS
from test_ingest_cli import INSPECT_LOG
from test_source_digest import invoke, stored_digests

from fieldkit import adapters
from fieldkit.adapters.atif import LABEL_IGNORED as ATIF_IGNORED
from fieldkit.adapters.atif import LABEL_NO_COMMAND as ATIF_NO_COMMAND
from fieldkit.adapters.chat import LABEL_IGNORED as CHAT_IGNORED
from fieldkit.adapters.chat import LABEL_NO_COMMAND as CHAT_NO_COMMAND
from fieldkit.evidence.digest import tree_digest
from fieldkit.evidence.layout import (
    COUNTS_IN_ATTRIBUTES,
    DERIVED,
    FAMILY_PATTERN,
    KEPT,
    LEDGER,
    MANIFEST,
    SCHEMAS,
    SUMMARY,
    Times,
)
from fieldkit.evidence.package import IGNORED_INPUT, build_package
from fieldkit.evidence.pseudonym import Kind, create_key, pseudonym, read_key
from fieldkit.evidence.verify import verify_package
from fieldkit.model import TABLES
from fieldkit.store import Store


def chat_run_with_a_lone_result(directory: Path) -> Path:
    """The chat run, and a result whose call no message holds: the adapter ignores it."""
    session = RUNS["chat"](directory)
    with session.open("a", encoding="utf-8") as handle:
        handle.write(json.dumps(chat.result("never-called", "lost")) + "\n")
    return session


INPUTS: dict[str, Callable[[Path], Path]] = {
    **RUNS,
    "chat": chat_run_with_a_lone_result,
    "inspect": lambda _: INSPECT_LOG,
}


def run_id(adapter: str) -> str:
    return f"run-of-{adapter}"


@pytest.fixture(scope="module")
def ingested(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Any]:
    root = tmp_path_factory.mktemp("adapters")
    store = root / "store"
    locations = {}
    for adapter, build in sorted(INPUTS.items()):
        (root / adapter).mkdir()
        locations[adapter] = build(root / adapter / "run")
        location = str(locations[adapter])
        invoke("ingest", adapter, location, "--run-id", run_id(adapter), "--store", str(store))
    key = root / "assessment.key"
    create_key(key)
    package = root / "package"
    build_package(Store(store), key, package, times=Times.GIVEN, rules=None)
    return {"store": store, "locations": locations, "key": read_key(key), "package": package}


def test_every_installed_adapter_has_an_input() -> None:
    assert sorted(INPUTS) == adapters.available()


@pytest.mark.parametrize("adapter", sorted(INPUTS))
def test_ingest_commits_the_run_of_each_adapter_to_its_location(
    ingested: dict[str, Any], adapter: str
) -> None:
    location = ingested["locations"][adapter]
    assert stored_digests(ingested["store"])[run_id(adapter)] == tree_digest(location).as_value()


def test_the_package_of_every_adapter_verifies_and_states_each_digest(
    ingested: dict[str, Any],
) -> None:
    found = verify_package(ingested["package"], [])
    assert found.failures == ()
    assert found.runs == len(INPUTS)
    stated = {
        entry["run"]: entry["stated"]["inputs"]
        for entry in json.loads((ingested["package"] / LEDGER).read_text())["runs"]
    }
    assert stated == {
        pseudonym(ingested["key"], Kind.RUN, run_id(adapter)): {
            "committed": True,
            **tree_digest(location).as_value(),
        }
        for adapter, location in ingested["locations"].items()
    }


def json_keys(value: Any) -> Iterator[str]:
    if isinstance(value, dict):
        for key, item in value.items():
            yield key
            yield from json_keys(item)
    elif isinstance(value, list):
        for item in value:
            yield from json_keys(item)


def kept_words(store: Store, package: Path) -> set[str]:
    """The words that any file of a package holds by design.

    They are the names of columns, the descriptions of the derived columns, the values of
    the kept columns as the store holds them, the families of the opaque reasons, and the
    input digests that the ledger states.
    """
    words = {name for schema in SCHEMAS.values() for name in schema.names}
    words |= {name for spec in TABLES for name in spec.schema.names}
    words |= set(DERIVED) | set(DERIVED.values())
    with store.connect() as connection:
        for table, columns in KEPT.items():
            for column in columns:
                rows = connection.execute(
                    f"SELECT DISTINCT CAST({column} AS VARCHAR) FROM {table}"
                    f" WHERE {column} IS NOT NULL"
                ).fetchall()
                words.update(value for (value,) in rows)
        reasons = connection.execute(
            "SELECT DISTINCT split_part(reason, ':', 1)"
            " FROM (SELECT unnest(reasons) AS reason FROM shell_opacity)"
        ).fetchall()
    words |= {family for (family,) in reasons if re.fullmatch(FAMILY_PATTERN, family)}
    for entry in json.loads((package / LEDGER).read_text())["runs"]:
        inputs = entry["stated"]["inputs"]
        words |= {inputs["algorithm"], inputs["digest"]}
    return words


def test_the_package_of_every_adapter_holds_no_name_or_text_of_the_store(
    ingested: dict[str, Any],
) -> None:
    store, package = Store(ingested["store"]), ingested["package"]
    # Shorter texts, such as `ls` or `e1`, occur by chance inside other words.
    secrets = {text for text in store_strings(store) if len(text) >= 8}
    assert {run_id(adapter) for adapter in INPUTS} <= secrets
    allowed = kept_words(store, package)
    # The keys of the JSON files count kept values, such as the kinds of events. A name in
    # a kept column of a table would become such a key too, so the keys count only there.
    keys = allowed | {
        key
        for name in (LEDGER, SUMMARY, MANIFEST)
        for key in json_keys(json.loads((package / name).read_text()))
    }
    leaks = [
        (secret, where)
        for secret, where in find_leaks(package, sorted(secrets))
        if not any(secret in word for word in (keys if where.endswith(".json") else allowed))
    ]
    assert leaks == []


def test_the_ledger_names_the_runs_whose_ignored_input_stays_in_run_attributes(
    ingested: dict[str, Any],
) -> None:
    assert set(COUNTS_IN_ATTRIBUTES) <= set(adapters.available())
    found = json.loads((ingested["package"] / LEDGER).read_text())
    gap = found["not_counted"]["ignored_input_in_run_attributes"]
    # One run of each adapter whose ignored input partly stays in run attributes.
    adapters_with_counts = ("atif", "chat", "claude-code-session", "codex-session", "inspect")
    assert gap["runs_by_adapter"] == dict.fromkeys(adapters_with_counts, 1)


@pytest.mark.parametrize(("adapter", "label"), [("chat", CHAT_IGNORED), ("atif", ATIF_IGNORED)])
def test_the_ledger_counts_what_an_adapter_ignored(
    ingested: dict[str, Any], adapter: str, label: str
) -> None:
    with Store(ingested["store"]).connect() as connection:
        values = [
            json.loads(value)
            for (value,) in connection.execute(
                "SELECT value FROM annotations WHERE run_id = ? AND label = ?",
                [run_id(adapter), label],
            ).fetchall()
        ]
    assert values
    run = pseudonym(ingested["key"], Kind.RUN, run_id(adapter))
    entries = json.loads((ingested["package"] / LEDGER).read_text())["runs"]
    stated = next(entry["stated"] for entry in entries if entry["run"] == run)
    expected = sum(sum(value.values()) for value in values)
    assert expected >= 1
    assert stated["ignored_input"][label] == {"records": expected}


@pytest.mark.parametrize(
    ("adapter", "label"), [("chat", CHAT_NO_COMMAND), ("atif", ATIF_NO_COMMAND)]
)
def test_the_ledger_counts_the_events_that_an_adapter_gave_no_command(
    ingested: dict[str, Any], adapter: str, label: str
) -> None:
    with Store(ingested["store"]).connect() as connection:
        found = connection.execute(
            "SELECT count(*) FROM annotations WHERE run_id = ? AND label = ?",
            [run_id(adapter), label],
        ).fetchone()
    events = found[0] if found else 0
    assert events >= 1
    run = pseudonym(ingested["key"], Kind.RUN, run_id(adapter))
    entries = json.loads((ingested["package"] / LEDGER).read_text())["runs"]
    stated = next(entry["stated"] for entry in entries if entry["run"] == run)
    assert stated["ignored_input"][label] == {"events": events}


# The suffixes of the annotation labels that count input an adapter ignored or gave no
# command. The ledger must count each such label (`IGNORED_INPUT`).
IGNORED_SUFFIXES = (".ignored", ".no_command")


def test_the_ledger_knows_the_ignored_labels_of_every_installed_adapter() -> None:
    modules = {type(adapters.get(name)).__module__ for name in adapters.available()}
    labels = {
        value
        for module in sorted(modules)
        for value in vars(importlib.import_module(module)).values()
        if isinstance(value, str) and value.endswith(IGNORED_SUFFIXES)
    }
    assert {
        ATIF_IGNORED,
        ATIF_NO_COMMAND,
        CHAT_IGNORED,
        CHAT_NO_COMMAND,
        "inspect.no_command",
        "transcript.ignored",
    } <= labels
    assert labels <= set(IGNORED_INPUT)


def test_the_ledger_knows_every_ignored_label_that_the_adapters_wrote(
    ingested: dict[str, Any],
) -> None:
    with Store(ingested["store"]).connect() as connection:
        written = {
            label
            for (label,) in connection.execute("SELECT DISTINCT label FROM annotations").fetchall()
            if label.endswith(IGNORED_SUFFIXES)
        }
    assert {ATIF_IGNORED, ATIF_NO_COMMAND, CHAT_IGNORED, CHAT_NO_COMMAND} <= written
    assert written <= set(IGNORED_INPUT)
