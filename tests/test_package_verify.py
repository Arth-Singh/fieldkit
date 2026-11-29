import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from evidence_store import write_rules, write_store
from typer.testing import CliRunner

from fieldkit.cli import app
from fieldkit.evidence.layout import LEDGER, MANIFEST, SCHEMAS, SUMMARY, Times, write_manifest
from fieldkit.evidence.package import build_package, open_names
from fieldkit.evidence.pseudonym import Kind, create_key
from fieldkit.evidence.verify import verify_package

BOARD = "file://shared/zq-shared/zq-board.md"


@pytest.fixture(scope="module")
def built(tmp_path_factory: pytest.TempPathFactory) -> dict[str, Path]:
    root = tmp_path_factory.mktemp("built")
    store = write_store(root / "store")
    key = root / "assessment.key"
    create_key(key)
    rules = write_rules(root / "rules.toml")
    packages = {}
    for times in Times:
        packages[times.value] = root / f"package-{times.value}"
        build_package(store, key, packages[times.value], times=times, rules=rules)
    openings = root / "openings.json"
    openings.write_text(json.dumps(open_names(store, key, Kind.RESOURCE, [BOARD])))
    other_key = root / "other.key"
    create_key(other_key)
    elsewhere = root / "elsewhere.json"
    elsewhere.write_text(json.dumps(open_names(store, other_key, Kind.RESOURCE, [BOARD])))
    return {**packages, "openings": openings, "elsewhere": elsewhere, "store": root / "store"}


@pytest.fixture
def package(built: dict[str, Path], tmp_path: Path) -> Path:
    """A copy of the package with given times, to change."""
    copy = tmp_path / "package"
    for path in built["given"].rglob("*"):
        if path.is_file():
            target = copy / path.relative_to(built["given"])
            target.parent.mkdir(parents=True, exist_ok=True)
            target.write_bytes(path.read_bytes())
    return copy


def resign(package: Path) -> None:
    """Write the manifest again for the files as they are, as a forger would."""
    manifest = json.loads((package / MANIFEST).read_text())
    write_manifest(package, created=manifest["created"], version=manifest["fieldkit"])


def edit_json(package: Path, name: str, change: Callable[[Any], None]) -> None:
    document = json.loads((package / name).read_text())
    change(document)
    (package / name).write_text(json.dumps(document))
    resign(package)


def edit_table(
    package: Path,
    name: str,
    change: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    schema: pa.Schema | None = None,
) -> None:
    rows = pq.read_table(package / name).to_pylist()
    pq.write_table(
        pa.Table.from_pylist(change(rows), schema=schema or SCHEMAS[name]), package / name
    )
    resign(package)


def failures(package: Path, *openings: Path) -> list[str]:
    return list(verify_package(package, openings).failures)


@pytest.mark.parametrize("times", [times.value for times in Times])
def test_a_package_as_written_passes(built: dict[str, Path], times: str) -> None:
    found = verify_package(built[times], [built["openings"]])
    assert found.failures == ()
    assert found.digest == json.loads((built[times] / MANIFEST).read_text())["digest"]
    assert (found.files, found.runs, found.transfers_recomputed) == (11, 2, 2)
    assert (found.transfers_through_a_pattern, found.coupling_groups) == (2, 4)
    assert [(opened.kind, opened.name) for opened in found.opened] == [(Kind.RESOURCE, BOARD)]
    assert found.opened[0].rows > 0


def every_file(built: dict[str, Path]) -> list[str]:
    return sorted(
        str(path.relative_to(built["given"]))
        for path in built["given"].rglob("*")
        if path.is_file()
    )


def test_a_changed_byte_in_any_file_fails(built: dict[str, Path], package: Path) -> None:
    names = every_file(built)
    assert len(names) == 12
    original = {name: (package / name).read_bytes() for name in names}
    for name in names:
        data = bytearray(original[name])
        data[len(data) // 2] ^= 0x01
        (package / name).write_bytes(bytes(data))
        found = failures(package)
        if name == MANIFEST:
            assert found, name
        else:
            assert len(found) == 1 and found[0].startswith(f"{name}: the manifest gives"), found
        (package / name).write_bytes(original[name])
    assert failures(package) == []


def test_a_removed_file_fails(package: Path) -> None:
    (package / "tables/footprints.parquet").unlink()
    assert failures(package) == [
        "tables/footprints.parquet: listed in the manifest, missing from the package"
    ]


def test_a_removed_file_with_a_new_manifest_fails(package: Path) -> None:
    (package / "results/transfers.parquet").unlink()
    resign(package)
    assert failures(package) == ["results/transfers.parquet: missing"]


def test_a_file_the_manifest_does_not_list_fails(package: Path, built: dict[str, Path]) -> None:
    (package / "openings.json").write_bytes(built["openings"].read_bytes())
    assert failures(package) == ["openings.json: not listed in the manifest"]


def test_a_link_in_the_package_fails(package: Path) -> None:
    (package / "tables" / "link").symlink_to("runs.parquet")
    found = failures(package)
    assert found == ["tables/link: not a regular file; a package holds regular files only"]


def test_a_changed_package_digest_fails(package: Path) -> None:
    manifest = json.loads((package / MANIFEST).read_text())
    manifest["digest"] = "0" * 64
    (package / MANIFEST).write_text(json.dumps(manifest))
    assert len(failures(package)) == 1
    assert failures(package)[0].startswith(f"{MANIFEST}: the package digest {'0' * 64} is not")


def test_a_manifest_of_another_format_fails(package: Path) -> None:
    manifest = json.loads((package / MANIFEST).read_text())
    manifest["format"] = "fieldkit-package-v0"
    (package / MANIFEST).write_text(json.dumps(manifest))
    assert failures(package) == [
        f"{MANIFEST}: format 'fieldkit-package-v0' and design 'fieldkit-pseudonym-v1',"
        " expected 'fieldkit-package-v1' and 'fieldkit-pseudonym-v1'"
    ]


def test_a_ledger_of_another_format_fails(package: Path) -> None:
    edit_json(package, LEDGER, lambda ledger: ledger.update(format="fieldkit-ledger-v0"))
    assert failures(package) == [
        f"{LEDGER}: format 'fieldkit-ledger-v0' and design 'fieldkit-pseudonym-v1',"
        " expected 'fieldkit-ledger-v1' and 'fieldkit-pseudonym-v1'"
    ]


def test_a_changed_creation_time_changes_the_digest(package: Path) -> None:
    manifest = json.loads((package / MANIFEST).read_text())
    manifest["created"] = "2020-01-01T00:00:00Z"
    (package / MANIFEST).write_text(json.dumps(manifest))
    assert failures(package)[0].startswith(f"{MANIFEST}: the package digest")


@pytest.mark.parametrize(
    ("key", "value"),
    [("events", 9), ("footprints_by_origin", {"observed": 1}), ("transfers", 3)],
)
def test_a_changed_ledger_count_fails_also_with_a_new_manifest(
    package: Path, key: str, value: Any
) -> None:
    def change(ledger: Any) -> None:
        ledger["runs"][0]["counts"][key] = value

    edit_json(package, LEDGER, change)
    found = failures(package)
    assert found
    assert all(line.startswith(f"{LEDGER}: run ") for line in found), found
    assert f": {key}" in found[0]


def test_a_count_of_another_type_fails(package: Path) -> None:
    def change(ledger: Any) -> None:
        counts = ledger["runs"][0]["counts"]
        counts["events"] = float(counts["events"])

    edit_json(package, LEDGER, change)
    found = failures(package)
    assert len(found) == 1 and found[0].endswith(": events is 8.0, the tables give 8"), found


def test_a_run_twice_in_the_ledger_fails(package: Path) -> None:
    edit_json(package, LEDGER, lambda ledger: ledger["runs"].append(ledger["runs"][0]))
    assert failures(package) == [f"{LEDGER}: a run occurs more than once, or an entry is no run"]


@pytest.mark.parametrize(
    ("part", "change"),
    [
        (
            "not_checkable",
            lambda ledger: ledger["not_checkable"]["transfers_through_a_pattern"].update(
                transfers=3
            ),
        ),
        ("not_checkable", lambda ledger: ledger["not_checkable"].pop("violations")),
        (
            "not_counted",
            lambda ledger: ledger["not_counted"]["ignored_input_in_run_attributes"][
                "runs_by_adapter"
            ].update(inspect=1),
        ),
        ("withheld", lambda ledger: ledger["withheld"]["events"].remove("command")),
        ("pseudonymised", lambda ledger: ledger["pseudonymised"].pop("events.operation")),
    ],
    ids=["pattern count", "violations limit", "attribute runs", "withheld", "pseudonymised"],
)
def test_a_changed_account_of_the_ledger_fails(
    package: Path, part: str, change: Callable[[Any], None]
) -> None:
    edit_json(package, LEDGER, change)
    found = failures(package)
    assert len(found) == 1 and found[0].startswith(f"{LEDGER}: {part}: "), found


def test_a_changed_total_fails(package: Path) -> None:
    edit_json(package, LEDGER, lambda ledger: ledger["totals"].update(events=17))
    assert failures(package) == [f"{LEDGER}: totals: events is 17, the tables give 16"]


def test_a_removed_run_of_the_ledger_fails(package: Path) -> None:
    edit_json(package, LEDGER, lambda ledger: ledger["runs"].pop())
    found = failures(package)
    assert len(found) == 1 and found[0].endswith("of the tables is missing")


def test_a_changed_summary_count_fails(package: Path) -> None:
    edit_json(package, SUMMARY, lambda summary: summary["transfers"].update(directory_writes=0))
    assert failures(package) == [
        "results/summary.json: transfers: directory_writes is 0, the tables give 6"
    ]


def test_a_changed_rule_count_fails(package: Path) -> None:
    edit_json(package, SUMMARY, lambda summary: summary["rules"]["rules"][1].update(violations=1))
    assert failures(package) == [
        "results/summary.json: rules: rules: 1: violations is 1, the tables give 0"
    ]


def test_a_changed_transfer_fails(package: Path) -> None:
    def flip(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        direct = next(row for row in rows if not row["through_pattern"])
        direct["concurrent"] = not direct["concurrent"]
        return rows

    edit_table(package, "results/transfers.parquet", flip)
    found = failures(package)
    assert any("transfers not through a pattern that the tables do not give: 1" in f for f in found)
    assert any(
        "transfers not through a pattern that the tables give, missing: 1" in f for f in found
    )


def test_a_removed_transfer_fails_also_when_the_counts_follow(package: Path) -> None:
    def drop(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        direct = next(row for row in rows if not row["through_pattern"])
        return [row for row in rows if row is not direct]

    edit_table(package, "results/transfers.parquet", drop)
    found = failures(package)
    assert any("that the tables give, missing: 1" in line for line in found), found


def test_a_transfer_through_a_pattern_without_its_pattern_read_fails(package: Path) -> None:
    def move(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        patterned = next(row for row in rows if row["through_pattern"])
        patterned["read_seq"] = 1
        return rows

    edit_table(package, "results/transfers.parquet", move)
    assert any(
        "transfers through a pattern whose reader has no applied read through a pattern in"
        " that event: 1" in line
        for line in failures(package)
    )


def test_a_transfer_through_a_pattern_without_its_write_fails(package: Path) -> None:
    def move(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        patterned = next(row for row in rows if row["through_pattern"])
        patterned["write_event"] = patterned["read_event"]
        return rows

    edit_table(package, "results/transfers.parquet", move)
    assert any(
        "transfers through a pattern whose writer has no applied write of the file in that"
        " event: 1" in line
        for line in failures(package)
    )


def test_a_changed_coupling_group_fails(package: Path) -> None:
    def shrink(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows[0]["actors"] = rows[0]["actors"][:1]
        return rows

    edit_table(package, "results/coupling_groups.parquet", shrink)
    found = failures(package)
    assert any(
        line.startswith("results: coupling groups that the tables do not give: 1") for line in found
    )


def test_a_changed_coupling_resource_fails(package: Path) -> None:
    def flip(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows[0]["declared"] = not rows[0]["declared"]
        return rows

    edit_table(package, "results/coupling_resources.parquet", flip)
    assert any("coupling resources" in line for line in failures(package))


def test_a_footprint_of_an_unknown_event_fails(package: Path) -> None:
    def orphan(rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        rows[0]["event_id"] = "f" * 32
        return rows

    edit_table(package, "tables/footprints.parquet", orphan)
    assert (
        "tables: footprints whose event, sequence number or actor the events table lacks: 1"
        in failures(package)
    )


@pytest.mark.parametrize(
    ("name", "change", "problem"),
    [
        (
            "tables/events.parquet",
            lambda rows: [*rows, dict(rows[0])],
            "tables: events whose id occurs more than once in a run: 1",
        ),
        (
            "tables/actors.parquet",
            lambda rows: [{**rows[0], "parent_actor_id": "e" * 32}, *rows[1:]],
            "tables: actors whose parent the actors table lacks: 1",
        ),
        (
            "tables/opaque_reasons.parquet",
            lambda rows: rows[1:],
            "tables: opaque events without a reason: 1",
        ),
        (
            "results/violations.parquet",
            lambda rows: [{**rows[0], "seq": 99}, *rows[1:]],
            "tables: violations whose event, sequence number or actor the events table lacks: 1",
        ),
        (
            "tables/events.parquet",
            lambda rows: [{**rows[0], "operation": "zq-op-bash"}, *rows[1:]],
            "tables: rows of events whose operation is no operation pseudonym: 1",
        ),
        (
            "results/coupling_groups.parquet",
            lambda rows: [{**rows[0], "actors": [*rows[0]["actors"], "zq-agent"]}, *rows[1:]],
            "tables: rows of coupling_groups whose actors is no actor pseudonym: 1",
        ),
        (
            "tables/runs.parquet",
            lambda rows: [*rows, dict(rows[0])],
            "tables: runs that occur more than once: 1",
        ),
        (
            "tables/actors.parquet",
            lambda rows: [*rows, dict(rows[0])],
            "tables: actors that occur more than once in a run: 1",
        ),
        (
            "tables/events.parquet",
            lambda rows: [{**rows[0], "seq": rows[1]["seq"]}, *rows[1:]],
            "tables: events whose sequence number occurs more than once in a run: 1",
        ),
        (
            "tables/actors.parquet",
            lambda rows: [*rows, {**rows[0], "run_id": "d" * 32}],
            "tables: actors of a run that the runs table lacks: 1",
        ),
        (
            "tables/events.parquet",
            lambda rows: [{**rows[0], "actor_id": "c" * 32}, *rows[1:]],
            "tables: events of an actor that the actors table lacks: 1",
        ),
        (
            "tables/opaque_reasons.parquet",
            lambda rows: [*rows, {**rows[0], "event_id": "b" * 32}],
            "tables: opaque reasons of an event that is not an opaque shell command: 1",
        ),
        (
            "tables/opaque_reasons.parquet",
            lambda rows: [{**row, "hides_change": False} for row in rows],
            "tables: events that can hide a change without a reason that can: 6",
        ),
    ],
    ids=[
        "duplicate event",
        "unknown parent",
        "reason missing",
        "violation",
        "raw name",
        "raw name in a list",
        "duplicate run",
        "duplicate actor",
        "duplicate sequence number",
        "actor of no run",
        "event of no actor",
        "reason of no event",
        "change without reason",
    ],
)
def test_a_broken_reference_fails(
    package: Path,
    name: str,
    change: Callable[[list[dict[str, Any]]], list[dict[str, Any]]],
    problem: str,
) -> None:
    edit_table(package, name, change)
    assert problem in failures(package)


def test_a_violations_table_without_rules_fails(package: Path) -> None:
    edit_json(package, SUMMARY, lambda summary: summary.update(rules=None))
    assert failures(package) == [
        "results/violations.parquet: present, but the summary lists no rules"
    ]


def test_a_run_of_the_ledger_that_the_tables_lack_fails(package: Path) -> None:
    def add(ledger: Any) -> None:
        ledger["runs"].append({**ledger["runs"][0], "run": "a" * 32})

    edit_json(package, LEDGER, add)
    found = failures(package)
    assert f"{LEDGER}: run {'a' * 32} is not in the tables" in found


def test_a_table_with_another_column_fails(package: Path) -> None:
    schema = SCHEMAS["tables/events.parquet"].append(pa.field("command", pa.string()))
    edit_table(
        package,
        "tables/events.parquet",
        lambda rows: [{**row, "command": "zq"} for row in rows],
        schema=schema,
    )
    found = failures(package)
    assert len(found) == 1 and found[0].startswith("tables/events.parquet: columns run_id string")


def test_times_that_the_mode_does_not_allow_fail(package: Path, built: dict[str, Path]) -> None:
    edit_json(package, LEDGER, lambda ledger: ledger.update(times="drop"))
    assert failures(package) == ["tables: times in a package whose times are dropped: 18"]
    edit_json(package, LEDGER, lambda ledger: ledger.update(times="relative"))
    assert failures(package) == [
        "tables: runs whose first event is not at time 0, in a package whose times are relative: 2"
    ]
    edit_json(package, LEDGER, lambda ledger: ledger.update(times="local"))
    assert failures(package) == [f"{LEDGER}: unknown times mode 'local'"]


def opening_file(built: dict[str, Path], tmp_path: Path, change: Callable[[Any], None]) -> Path:
    document = json.loads(built["openings"].read_text())
    change(document["openings"][0])
    path = tmp_path / "openings.json"
    path.write_text(json.dumps(document))
    return path


@pytest.mark.parametrize(
    ("change", "problem"),
    [
        (lambda entry: entry.update(name=entry["name"] + "x"), "does not give the pseudonym"),
        (lambda entry: entry.update(kind="actor"), "does not give the pseudonym"),
        (
            lambda entry: entry.update(
                opening=("0" if entry["opening"][0] != "0" else "1") + entry["opening"][1:]
            ),
            "does not give the pseudonym",
        ),
        (lambda entry: entry.update(pseudonym="0" * 32), "does not give the pseudonym"),
        (lambda entry: entry.update(kind="planet"), "unknown kind 'planet'"),
        (lambda entry: entry.update(opening="ab"), "is not 64 hex characters"),
        (lambda entry: entry.update(pseudonym="0" * 31), "is not 32 hex characters"),
    ],
    ids=[
        "name",
        "kind",
        "opening",
        "pseudonym",
        "unknown kind",
        "short opening",
        "short pseudonym",
    ],
)
def test_a_wrong_opening_fails(
    built: dict[str, Path], tmp_path: Path, change: Callable[[Any], None], problem: str
) -> None:
    found = failures(built["given"], opening_file(built, tmp_path, change))
    assert len(found) == 1 and problem in found[0], found


def test_a_file_of_openings_of_another_format_fails(built: dict[str, Path], tmp_path: Path) -> None:
    document = json.loads(built["openings"].read_text())
    document["format"] = "fieldkit-openings-v0"
    path = tmp_path / "openings.json"
    path.write_text(json.dumps(document))
    assert failures(built["given"], path) == [
        "openings.json: not a file of openings of design fieldkit-pseudonym-v1"
    ]


def test_an_opening_of_a_name_the_package_does_not_hold_fails(built: dict[str, Path]) -> None:
    found = failures(built["given"], built["elsewhere"])
    assert len(found) == 1
    assert "occurs nowhere in the package as a name of that kind" in found[0]


def test_the_verify_command_prints_each_failure_and_exits_1(
    built: dict[str, Path], package: Path
) -> None:
    passed = CliRunner().invoke(
        app, ["package-verify", str(built["given"]), "--openings", str(built["openings"])]
    )
    assert passed.exit_code == 0, passed.output
    digest = json.loads((built["given"] / MANIFEST).read_text())["digest"]
    lines = passed.output.splitlines()
    assert lines[0] == f"package digest {digest}"
    assert lines[1].startswith("ok: 11 files, 2 runs, 2 transfers recomputed")
    assert lines[2].startswith(f"opened resource '{BOARD}' = ")
    (package / "tables/runs.parquet").unlink()
    (package / "extra").write_text("x")
    failed = CliRunner().invoke(app, ["package-verify", str(package)])
    assert failed.exit_code == 1
    assert failed.output.splitlines()[:2] == [
        "tables/runs.parquet: listed in the manifest, missing from the package",
        "extra: not listed in the manifest",
    ]
