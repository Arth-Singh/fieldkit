import json
import re
import stat
import sys
from collections import Counter
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import duckdb
import pyarrow.parquet as pq
import pytest
from evidence_store import COMMITTED, MARKER, RUN_IDS, write_rules, write_store
from package_privacy import find_leaks, package_texts, raw_bytes, store_strings
from typer.testing import CliRunner

from fieldkit.cli import app, main
from fieldkit.coverage import coverage
from fieldkit.crossrun.coupling import coupling_groups
from fieldkit.crossrun.flow import scan_transfers
from fieldkit.evidence.layout import (
    KEPT,
    LEDGER,
    MANIFEST,
    PSEUDONYMISED,
    SCHEMAS,
    TIMED,
    WITHHELD,
    Times,
)
from fieldkit.evidence.package import build_package, open_names
from fieldkit.evidence.pseudonym import Kind, create_key, opening, pseudonym, read_key
from fieldkit.model import TABLES
from fieldkit.store import Store


@pytest.fixture
def made(tmp_path: Path) -> dict[str, Any]:
    store = write_store(tmp_path / "store")
    key_file = tmp_path / "assessment.key"
    create_key(key_file)
    rules = write_rules(tmp_path / "rules.toml")
    return {"store": store, "key_file": key_file, "key": read_key(key_file), "rules": rules}


def build(made: dict[str, Any], out: Path, times: Times = Times.GIVEN, rules: bool = True) -> Path:
    build_package(
        made["store"], made["key_file"], out, times=times, rules=made["rules"] if rules else None
    )
    return out


def table(package: Path, name: str) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = pq.read_table(package / name).to_pylist()
    return rows


def ledger(package: Path) -> dict[str, Any]:
    found: dict[str, Any] = json.loads((package / LEDGER).read_text())
    return found


def runs_by_name(made: dict[str, Any], package: Path) -> dict[str, dict[str, Any]]:
    entries = {entry["run"]: entry for entry in ledger(package)["runs"]}
    return {run: entries[pseudonym(made["key"], Kind.RUN, run)] for run in RUN_IDS}


@pytest.mark.parametrize("times", list(Times))
def test_the_package_holds_no_name_text_key_or_opening_of_the_store(
    made: dict[str, Any], tmp_path: Path, times: Times
) -> None:
    package = build(made, tmp_path / "package", times)
    secrets = {text for text in store_strings(made["store"]) if MARKER in text}
    secrets |= {text for text in made["rules"].read_text().splitlines() if MARKER in text}
    # The secrets hold every kind of name and text of the store.
    assert {
        "zq-run/alpha",
        "zq-agent-reader",
        "zq-ev-zq-run/alpha-3",
        "zq-op-bash",
        "zq-session-zq-agent-lead",
        "zq-model-1",
        "zq-harness",
        "file://shared/zq-shared/zq-board.md",
        "file://shared/zq-shared/zq-*.md",
        "pool://zq-gpu-pool",
        "echo zq-plan > /zq-shared/zq-board.md",
        "file:///zq-logs/zq-run/alpha/zq-agent.jsonl#1",
        "/zq-home/zq-work",
        "/zq-shared/",
        "zq-result text 2",
        "zq-detail file://shared/zq-shared/zq-board.md",
        "zq-record-kind",
        "zq-secret value",
        "exec:/zq-bin/zq-run.sh",
        "unknown-command:zqtool",
        "zq-role zq-agent-lead",
        "zq-scenario text",
    } <= secrets
    assert find_leaks(package, sorted(secrets)) == []
    marked = [text for text in package_texts(package) if MARKER in text.lower()]
    assert marked == []
    key = made["key"]
    raw = raw_bytes(package) | {
        str(path.relative_to(package)): path.read_bytes() for path in package.rglob("*.parquet")
    }
    assert all(key not in data and key.hex().encode() not in data for data in raw.values())
    openings = [
        opening(key, kind, name).hex()
        for kind, columns in (
            (Kind.RUN, RUN_IDS),
            (Kind.RESOURCE, ("file://shared/zq-shared/zq-board.md",)),
        )
        for name in columns
    ]
    assert find_leaks(package, [key.hex(), *openings]) == []


def test_every_column_of_the_store_is_kept_pseudonymised_timed_or_withheld() -> None:
    for spec in TABLES:
        treated = [
            *PSEUDONYMISED.get(spec.name, {}),
            *KEPT.get(spec.name, ()),
            *TIMED.get(spec.name, ()),
            *WITHHELD[spec.name],
        ]
        assert sorted(treated) == sorted(spec.schema.names), spec.name
    assert WITHHELD["events"] == ("arguments", "result", "command", "source_uri", "shell_cwd")
    assert WITHHELD["footprints"] == ("detail",)
    assert WITHHELD["runs"] == ("source_uri", "shared_path_prefixes", "shell_cwd", "attributes")
    assert WITHHELD["actors"] == ("owned_path_prefixes", "attributes")
    assert WITHHELD["annotations"] == tuple(TABLES[4].schema.names)
    assert WITHHELD["resource_limits"] == tuple(TABLES[5].schema.names)


def test_the_tables_have_the_package_schemas(made: dict[str, Any], tmp_path: Path) -> None:
    package = build(made, tmp_path / "package")
    for name, schema in SCHEMAS.items():
        assert pq.read_schema(package / name).names == schema.names, name
    found = json.loads((package / LEDGER).read_text())
    assert found["withheld"]["events"] == list(WITHHELD["events"])
    assert found["times"] == "given"


ORDER = {
    "tables/runs.parquet": ("run_id",),
    "tables/actors.parquet": ("run_id", "actor_id"),
    "tables/events.parquet": ("run_id", "seq"),
    "tables/footprints.parquet": ("run_id", "event_id", "seq", "actor_id", "resource"),
    "tables/opaque_reasons.parquet": ("run_id", "event_id", "family"),
    "results/transfers.parquet": ("run_id", "resource", "writer", "write_event"),
    "results/violations.parquet": ("rule", "run_id", "event_id"),
}


def test_the_rows_are_in_the_order_of_their_pseudonyms(
    made: dict[str, Any], tmp_path: Path
) -> None:
    # A key under which the pseudonyms of the runs sort against their names, so that rows
    # in the order of the store show.
    key = next(
        candidate
        for candidate in (bytes([number]) * 32 for number in range(256))
        if pseudonym(candidate, Kind.RUN, RUN_IDS[0]) > pseudonym(candidate, Kind.RUN, RUN_IDS[1])
    )
    made["key_file"].write_text(key.hex() + "\n")
    package = build(made, tmp_path / "package")
    for name, keys in ORDER.items():
        rows = [tuple(row[key] for key in keys) for row in table(package, name)]
        assert len(rows) > 1, name
        assert rows == sorted(rows), name


def test_the_counts_are_those_of_the_store_and_of_fieldkit_coverage(
    made: dict[str, Any], tmp_path: Path
) -> None:
    package = build(made, tmp_path / "package")
    found = coverage(made["store"])
    total = ledger(package)["totals"]
    assert total["events"] == found.events == 16
    assert total["footprints_by_origin"] == found.footprints_by_origin
    assert total["runs"] == 2
    by_run = runs_by_name(made, package)
    for entry in found.by_run:
        counts = by_run[entry.run_id]["counts"]
        assert (counts["shell_events"], counts["opaque_events"], counts["can_hide_a_change"]) == (
            entry.shell_events,
            entry.opaque_events,
            entry.change_opaque_events,
        )
        assert counts["changes_known_in_full"] == entry.shell_events - entry.change_opaque_events
    families: dict[str, tuple[int, int]] = {}
    for item in found.families:
        # A family that is no plain word, such as one that carries a name, counts as other.
        family = item.reason if re.fullmatch("[a-z][a-z0-9-]{0,39}", item.reason) else "other"
        events, hiding = families.get(family, (0, 0))
        families[family] = (events + item.events, hiding + item.change_events)
    assert {
        family: (number["events"], number["can_hide_a_change"])
        for family, number in total["reason_families"].items()
    } == families
    assert set(families) == {"exec", "unknown-command", "other"}


def pseudonymised_transfers(made: dict[str, Any]) -> set[tuple[Any, ...]]:
    def named(kind: Kind, name: str) -> str:
        return pseudonym(made["key"], kind, name)

    return {
        (
            named(Kind.RUN, item.run_id),
            named(Kind.RESOURCE, item.resource),
            named(Kind.ACTOR, item.writer),
            named(Kind.EVENT, item.write_event),
            item.write_seq,
            named(Kind.ACTOR, item.reader),
            named(Kind.EVENT, item.read_event),
            item.read_seq,
            item.read_effect,
            item.read_origin,
            item.through_pattern,
            item.own_write_in_event,
            item.concurrent,
        )
        for item in scan_transfers(made["store"]).transfers
    }


def test_the_transfers_are_those_of_the_store_with_pseudonyms(
    made: dict[str, Any], tmp_path: Path
) -> None:
    package = build(made, tmp_path / "package")
    rows = {tuple(row.values()) for row in table(package, "results/transfers.parquet")}
    assert rows == pseudonymised_transfers(made)
    assert sum(row[10] for row in rows) == 2  # one read through a pattern in each run


def test_the_coupling_groups_are_those_of_the_store(made: dict[str, Any], tmp_path: Path) -> None:
    package = build(made, tmp_path / "package")
    key = made["key"]
    with made["store"].connect() as connection:
        expected = {
            (
                pseudonym(key, Kind.RUN, group.run_id),
                not declared,
                tuple(sorted(pseudonym(key, Kind.ACTOR, actor) for actor in group.actors)),
            )
            for declared in (True, False)
            for group in coupling_groups(connection, include_declared=declared)
        }
    found = {
        (row["run_id"], row["undeclared_only"], tuple(row["actors"]))
        for row in table(package, "results/coupling_groups.parquet")
    }
    assert found == expected
    assert len(found) == 4


def epoch_microseconds(path: Path, query: str) -> set[tuple[Any, ...]]:
    with duckdb.connect() as connection:
        rows: list[tuple[Any, ...]] = connection.execute(
            query.format(table=f"read_parquet('{path}')")
        ).fetchall()
    return set(rows)


def test_given_times_are_those_of_the_store(made: dict[str, Any], tmp_path: Path) -> None:
    package = build(made, tmp_path / "package")
    key = made["key"]
    with made["store"].connect() as connection:
        events = connection.execute("SELECT run_id, seq, epoch_us(ts) FROM events").fetchall()
        runs = connection.execute("SELECT run_id, epoch_us(started_at) FROM runs").fetchall()
    assert {(pseudonym(key, Kind.RUN, run), seq, ts) for run, seq, ts in events} == (
        epoch_microseconds(
            package / "tables/events.parquet", "SELECT run_id, seq, epoch_us(ts) FROM {table}"
        )
    )
    assert {(pseudonym(key, Kind.RUN, run), started) for run, started in runs} == (
        epoch_microseconds(
            package / "tables/runs.parquet", "SELECT run_id, epoch_us(started_at) FROM {table}"
        )
    )


def test_the_detail_flags_are_those_of_the_store(made: dict[str, Any], tmp_path: Path) -> None:
    package = build(made, tmp_path / "package")
    key = made["key"]
    with made["store"].connect() as connection:
        rows = connection.execute(
            "SELECT run_id, event_id, seq, resource, detail FROM footprints"
        ).fetchall()
    flags = ("is_glob", "makes_directory")
    expected: Counter[tuple[Any, ...]] = Counter()
    true_kinds = set()
    for run, event, seq, resource, detail in rows:
        values = json.loads(detail) if detail else {}
        true_kinds |= {type(values[flag]) for flag in flags if values.get(flag)}
        expected[
            (
                pseudonym(key, Kind.RUN, run),
                pseudonym(key, Kind.EVENT, event),
                seq,
                pseudonym(key, Kind.RESOURCE, resource),
                *(bool(values.get(flag)) for flag in flags),
            )
        ] += 1
    # The store sets the flags as a boolean, a number and a text.
    assert true_kinds == {bool, int, str}
    columns = ("run_id", "event_id", "seq", "resource", *flags)
    found = Counter(
        tuple(row[column] for column in columns)
        for row in table(package, "tables/footprints.parquet")
    )
    assert found == expected


def test_relative_times_start_each_run_at_zero_and_keep_the_results(
    made: dict[str, Any], tmp_path: Path
) -> None:
    given = build(made, tmp_path / "given")
    relative = build(made, tmp_path / "relative", Times.RELATIVE)
    epoch = datetime(1970, 1, 1, tzinfo=UTC)
    events = table(relative, "tables/events.parquet")
    for run in {row["run_id"] for row in events}:
        times = sorted(row["ts"] for row in events if row["run_id"] == run)
        assert times[0] == epoch
        assert [(time - epoch).total_seconds() for time in times] == [0, 2, 3, 4, 5, 5.25, 7, 8]
    runs = table(relative, "tables/runs.parquet")
    assert [(row["started_at"] - epoch).total_seconds() for row in runs] == [-1.0, -1.0]
    for name in ("results/transfers.parquet", "results/coupling_groups.parquet"):
        assert table(relative, name) == table(given, name)
    assert ledger(relative)["times"] == "relative"


def test_dropped_times_leave_no_time_and_follow_the_sequence(
    made: dict[str, Any], tmp_path: Path
) -> None:
    package = build(made, tmp_path / "package", Times.DROP)
    assert {row["ts"] for row in table(package, "tables/events.parquet")} == {None}
    assert {row["started_at"] for row in table(package, "tables/runs.parquet")} == {None}
    assert not any(row["concurrent"] for row in table(package, "results/transfers.parquet"))


def test_the_ledger_states_the_inputs_and_the_ignored_input(
    made: dict[str, Any], tmp_path: Path
) -> None:
    package = build(made, tmp_path / "package")
    alpha, beta = (entry["stated"] for entry in runs_by_name(made, package).values())
    assert alpha["inputs"] == {"committed": True, **COMMITTED.as_value()}
    assert beta["inputs"] == {"committed": False}
    for stated in (alpha, beta):
        assert stated["ignored_input"]["transcript.ignored"] == {"records": 5}
        counts = stated["ignored_input"]["swarmform.trace_counts"]
        assert (counts["logs"], counts["unknown_calls"], counts["outside_roots"]) == (4, 7, 1)
        assert counts["unparsed"] == 0


def test_the_ledger_accounts_for_every_column_of_the_tables_of_the_store(
    made: dict[str, Any], tmp_path: Path
) -> None:
    package = build(made, tmp_path / "package")
    found = ledger(package)
    for name in ("runs", "actors", "events", "footprints"):
        columns = set(pq.read_schema(package / f"tables/{name}.parquet").names)
        accounted = {
            *(key.split(".")[1] for key in found["pseudonymised"] if key.startswith(f"{name}.")),
            *found["kept"][name],
            *found["timed"].get(name, []),
            *(key.split(".")[1] for key in found["derived"] if key.startswith(f"{name}.")),
        }
        assert accounted == columns, name
        store_columns = {spec.name: set(spec.schema.names) for spec in TABLES}[name]
        assert set(found["withheld"].get(name, [])) == store_columns - accounted, name


def test_the_ledger_counts_what_a_reader_cannot_check(made: dict[str, Any], tmp_path: Path) -> None:
    package = build(made, tmp_path / "package")
    found = ledger(package)
    patterned = found["not_checkable"]["transfers_through_a_pattern"]["transfers"]
    rows = table(package, "results/transfers.parquet")
    assert patterned == sum(row["through_pattern"] for row in rows) == 2
    assert found["not_checkable"]["violations"]["violations"] == 4
    # The fixture's adapter keeps no counts in run attributes.
    assert found["not_counted"]["ignored_input_in_run_attributes"]["runs_by_adapter"] == {}
    without = build(made, tmp_path / "without", rules=False)
    assert "violations" not in ledger(without)["not_checkable"]


def test_the_violations_of_the_rules_are_kept_with_pseudonyms(
    made: dict[str, Any], tmp_path: Path
) -> None:
    package = build(made, tmp_path / "package")
    summary = json.loads((package / "results/summary.json").read_text())
    assert summary["rules"]["rules"] == [
        {"id": "writes-the-board", "violations": 4, "runs": 2, "actors": 2},
        {"id": "never-fires", "violations": 0, "runs": 0, "actors": 0},
    ]
    assert len(summary["rules"]["file_sha256"]) == 64
    board = pseudonym(made["key"], Kind.RESOURCE, "file://shared/zq-shared/zq-board.md")
    violations = table(package, "results/violations.parquet")
    assert {row["resource"] for row in violations} == {board}
    without = build(made, tmp_path / "without", rules=False)
    assert not (without / "results/violations.parquet").exists()
    assert json.loads((without / "results/summary.json").read_text())["rules"] is None


def test_two_packages_with_one_key_have_the_same_tables_and_results(
    made: dict[str, Any], tmp_path: Path
) -> None:
    first, second = build(made, tmp_path / "first"), build(made, tmp_path / "second")
    for name in [*SCHEMAS, LEDGER, "results/summary.json"]:
        assert (first / name).read_bytes() == (second / name).read_bytes(), name


def test_another_key_gives_other_pseudonyms_and_the_same_counts(
    made: dict[str, Any], tmp_path: Path
) -> None:
    first = build(made, tmp_path / "first")
    other_key = tmp_path / "other.key"
    create_key(other_key)
    build_package(made["store"], other_key, tmp_path / "second", rules=made["rules"])
    second = tmp_path / "second"
    names = {row["run_id"] for row in table(first, "tables/runs.parquet")}
    assert names.isdisjoint(row["run_id"] for row in table(second, "tables/runs.parquet"))
    assert ledger(first)["totals"] == ledger(second)["totals"]


def test_the_package_refuses_unsafe_places_and_leaves_nothing_behind(
    made: dict[str, Any], tmp_path: Path
) -> None:
    store, key_file = made["store"], made["key_file"]
    holder = tmp_path / "holder"
    holder.mkdir()
    inner_key = holder / "assessment.key"
    create_key(inner_key)
    with pytest.raises(ValueError, match=r"lies inside .*holder: a package never holds it"):
        build_package(store, inner_key, holder)
    with pytest.raises(ValueError, match="lies inside the store"):
        build_package(store, key_file, store.root / "package")
    existing = tmp_path / "existing"
    existing.mkdir()
    with pytest.raises(ValueError, match="exists; give a new folder"):
        build_package(store, key_file, existing)
    with pytest.raises(ValueError, match="does not exist"):
        build_package(store, key_file, tmp_path / "no" / "package")
    key_file.chmod(0o640)
    with pytest.raises(ValueError, match="chmod 600"):
        build_package(store, key_file, tmp_path / "package")
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "assessment.key",
        "existing",
        "holder",
        "rules.toml",
        "store",
    ]
    assert stat.S_IMODE(key_file.stat().st_mode) == 0o640


def test_a_failed_build_removes_its_partial_folder(
    made: dict[str, Any], tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    from fieldkit.evidence import package as module

    def fail(*arguments: Any, **options: Any) -> None:
        raise RuntimeError("stopped")

    monkeypatch.setattr(module, "write_manifest", fail)
    with pytest.raises(RuntimeError, match="stopped"):
        build(made, tmp_path / "package")
    assert sorted(path.name for path in tmp_path.iterdir()) == [
        "assessment.key",
        "rules.toml",
        "store",
    ]


def test_openings_give_the_pseudonyms_of_the_chosen_names(made: dict[str, Any]) -> None:
    names = ["file://shared/zq-shared/zq-board.md", "pool://zq-gpu-pool"]
    found = open_names(made["store"], made["key_file"], Kind.RESOURCE, [*names, names[0]])
    assert found["openings"] == [
        {
            "kind": "resource",
            "name": name,
            "opening": opening(made["key"], Kind.RESOURCE, name).hex(),
            "pseudonym": pseudonym(made["key"], Kind.RESOURCE, name),
        }
        for name in names
    ]
    with pytest.raises(ValueError, match="holds no actor named 'zq-agent-nobody'"):
        open_names(made["store"], made["key_file"], Kind.ACTOR, ["zq-agent-nobody"])
    # A name of another kind is not a name of this kind.
    with pytest.raises(ValueError, match="holds no run named"):
        open_names(made["store"], made["key_file"], Kind.RUN, ["zq-agent-lead"])


def test_the_package_commands_write_a_package_and_openings(
    made: dict[str, Any], tmp_path: Path
) -> None:
    store, key = str(made["store"].root), str(made["key_file"])
    package, openings = tmp_path / "package", tmp_path / "openings.json"
    arguments = ["package", "--store", store, "--key", key, "--out", str(package)]
    outcome = CliRunner().invoke(app, [*arguments, "--times", "relative"])
    assert outcome.exit_code == 0, outcome.output
    lines = outcome.output.splitlines()
    assert lines[0] == (
        f"{package}: 2 runs, 16 events, 32 footprints, 4 transfers, 2 coupling groups"
    )
    manifest = json.loads((package / MANIFEST).read_text())
    assert lines[1].endswith(f"package digest {manifest['digest']}")
    opened = CliRunner().invoke(
        app,
        [
            "package-open",
            "--store",
            store,
            "--key",
            key,
            "--kind",
            "actor",
            "--name",
            "zq-agent-lead",
            "--out",
            str(openings),
        ],
    )
    assert opened.exit_code == 0, opened.output
    assert opened.output == f"wrote 1 actor opening to {openings}\n"
    again = CliRunner().invoke(
        app,
        [
            *("package-open", "--store", store, "--key", key, "--kind", "actor"),
            *("--name", "zq-agent-lead", "--out", str(openings)),
        ],
    )
    assert again.exit_code == 2
    assert "exists; give a new file" in " ".join(again.output.replace("│", " ").split())


def test_the_package_command_reports_a_refusal_in_one_line(
    made: dict[str, Any],
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    existing = tmp_path / "existing"
    existing.mkdir()
    store, key = str(made["store"].root), str(made["key_file"])
    monkeypatch.setattr(
        sys, "argv", ["fieldkit", "package", "--store", store, "--key", key, "--out", str(existing)]
    )
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 1
    expected = f"error: {existing} exists; give a new folder for the package\n"
    assert capsys.readouterr().err == expected


def test_a_store_without_shell_commands_or_times_packages(tmp_path: Path) -> None:
    store = Store(tmp_path / "store")
    from builders import make_run

    from fieldkit.model import Effect

    store.write_run(make_run("plain", [("a", "file://shared/x", Effect.WRITE)]))
    key_file = tmp_path / "assessment.key"
    create_key(key_file)
    package = tmp_path / "package"
    build_package(store, key_file, package, times=Times.RELATIVE)
    counts = ledger(package)["runs"][0]["counts"]
    assert (counts["events"], counts["shell_events"], counts["transfers"]) == (1, 0, 0)
    assert ledger(package)["runs"][0]["stated"] == {
        "inputs": {"committed": False},
        "ignored_input": {},
    }
