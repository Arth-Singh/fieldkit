import json
from pathlib import Path

import pytest
from test_store import RUN_ID, make_bundle
from typer.testing import CliRunner

from fieldkit import store as store_module
from fieldkit.cli import app
from fieldkit.enrich import (
    EXTRACTOR,
    OPAQUE_LABEL,
    PROFILE_EXTRACTOR,
    PROFILES_LABEL,
    analysed_profile_names,
    infer_shell_footprints,
    without_shell_analysis,
)
from fieldkit.model import Event, EventKind, RunBundle
from fieldkit.profiles import load_profiles
from fieldkit.store import Store

PROFILE = """
[[program]]
name = "build"
path = "/work/a/build.py"
source = "written for the test"
effects = [{ effect = "write", path = "{dir}/out.bin" }]
"""


def with_program_call(bundle: RunBundle) -> RunBundle:
    """Add an event that runs a program the analysis cannot read without a profile."""
    call = Event(
        run_id=bundle.run.run_id,
        event_id="3",
        seq=3,
        actor_id="a",
        kind=EventKind.TOOL_CALL,
        operation="bash",
        arguments={"command": "/work/a/build.py"},
        command="/work/a/build.py",
        source_uri="memory://case-1#3",
        shell_session="turn-2",
    )
    return bundle.model_copy(update={"events": (*bundle.events, call)})


def reanalyse(store: Path, *options: str) -> tuple[int, str]:
    outcome = CliRunner().invoke(app, ["reanalyse", "--store", str(store), *options])
    return outcome.exit_code, outcome.output


def rows(store: Path, table: str) -> list[tuple[object, ...]]:
    with Store(store).connect() as connection:
        return sorted(connection.execute(f"SELECT * FROM {table}").fetchall(), key=repr)


def test_a_run_reads_back_as_the_bundle_that_was_written(tmp_path: Path) -> None:
    bundle = infer_shell_footprints(make_bundle())
    store = Store(tmp_path)
    store.write_run(bundle)
    assert store.read_run(RUN_ID) == bundle


def test_reading_a_run_the_store_does_not_hold_is_an_error(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(make_bundle())
    with pytest.raises(ValueError, match="holds no run 'other'"):
        store.read_run("other")


def test_without_shell_analysis_gives_back_the_bundle_of_the_adapter(tmp_path: Path) -> None:
    adapter_bundle = with_program_call(make_bundle())
    profile = tmp_path / "profiles.toml"
    profile.write_text(PROFILE)
    profiles = load_profiles(profile)
    analysed = infer_shell_footprints(adapter_bundle, profiles)
    extractors = {footprint.extractor for footprint in analysed.footprints}
    assert {EXTRACTOR, PROFILE_EXTRACTOR} <= extractors
    assert without_shell_analysis(analysed) == adapter_bundle


def test_reanalysing_with_the_same_code_changes_nothing(tmp_path: Path) -> None:
    Store(tmp_path).write_run(infer_shell_footprints(make_bundle()))
    before = {table: rows(tmp_path, table) for table in ("footprints", "annotations", "events")}
    code, output = reanalyse(tmp_path)
    assert code == 0, output
    assert {table: rows(tmp_path, table) for table in before} == before


def test_reanalysing_with_a_profile_explains_a_program(tmp_path: Path) -> None:
    store = tmp_path / "store"
    Store(store).write_run(infer_shell_footprints(with_program_call(make_bundle())))
    opaque = [json.loads(row[4]) for row in rows(store, "annotations") if row[3] == OPAQUE_LABEL]
    assert opaque == [["exec:/work/a/build.py"]]

    profile = tmp_path / "profiles.toml"
    profile.write_text(PROFILE)
    code, output = reanalyse(store, "--profiles", str(profile))
    assert code == 0, output
    assert [row for row in rows(store, "annotations") if row[3] == OPAQUE_LABEL] == []
    declared = [row for row in rows(store, "footprints") if row[11] == PROFILE_EXTRACTOR]
    assert [(row[4], row[7]) for row in declared] == [("file://a/work/a/out.bin", "write")]


def test_reanalysing_an_empty_store_is_an_error(tmp_path: Path) -> None:
    code, output = reanalyse(tmp_path)
    assert code != 0
    assert "holds no fieldkit store" in " ".join(output.replace("│", " ").split())


def test_a_runs_file_of_another_run_is_an_error(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(make_bundle())
    stored = next((tmp_path / "runs").glob("*.parquet"))
    misplaced = tmp_path / "runs" / f"{store_module._run_key('other')}.parquet"
    stored.rename(misplaced)
    with pytest.raises(ValueError, match="holds no run 'other'"):
        store.read_run("other")


def analysed_with_profile(tmp_path: Path) -> Path:
    store = tmp_path / "store"
    profile = tmp_path / "profiles.toml"
    profile.write_text(PROFILE)
    bundle = with_program_call(make_bundle())
    Store(store).write_run(infer_shell_footprints(bundle, load_profiles(profile)))
    return store


def test_the_analysis_names_the_profiles_it_was_given(tmp_path: Path) -> None:
    store = analysed_with_profile(tmp_path)
    labelled = [row for row in rows(store, "annotations") if row[3] == PROFILES_LABEL]
    assert [(row[1], json.loads(row[4])) for row in labelled] == [("run", ["build"])]
    assert analysed_profile_names(Store(store).read_run(RUN_ID)) == {"build"}
    Store(tmp_path / "plain").write_run(infer_shell_footprints(make_bundle()))
    assert [
        row for row in rows(tmp_path / "plain", "annotations") if row[3] == PROFILES_LABEL
    ] == []


def test_a_run_analysed_before_profiles_were_named_gives_them_by_its_footprints(
    tmp_path: Path,
) -> None:
    store = analysed_with_profile(tmp_path)
    bundle = Store(store).read_run(RUN_ID)
    older = bundle.model_copy(
        update={"annotations": tuple(a for a in bundle.annotations if a.label != PROFILES_LABEL)}
    )
    assert analysed_profile_names(older) == {"build"}


def test_reanalysing_without_the_profiles_of_a_run_stops_before_writing(tmp_path: Path) -> None:
    store = analysed_with_profile(tmp_path)
    before = {table: rows(store, table) for table in ("footprints", "annotations")}
    code, output = reanalyse(store)
    assert code != 0
    assert f"{RUN_ID} was analysed with build" in " ".join(output.replace("│", " ").split())
    assert {table: rows(store, table) for table in before} == before


def test_forget_profiles_analyses_the_run_without_them(tmp_path: Path) -> None:
    store = analysed_with_profile(tmp_path)
    code, output = reanalyse(store, "--forget-profiles")
    assert code == 0, output
    assert [row for row in rows(store, "footprints") if row[11] == PROFILE_EXTRACTOR] == []
    opaque = [json.loads(row[4]) for row in rows(store, "annotations") if row[3] == OPAQUE_LABEL]
    assert opaque == [["exec:/work/a/build.py"]]


def test_a_profile_that_explained_nothing_is_kept_by_its_name(tmp_path: Path) -> None:
    unused = (
        '\n[[program]]\nname = "unused"\npath = "/work/a/other.py"\nsource = "test"\n'
        'effects = [{ effect = "read", path = "{dir}/in.txt" }]\n'
    )
    both = tmp_path / "both.toml"
    both.write_text(PROFILE + unused)
    store = tmp_path / "store"
    bundle = infer_shell_footprints(with_program_call(make_bundle()), load_profiles(both))
    Store(store).write_run(bundle)
    assert analysed_profile_names(Store(store).read_run(RUN_ID)) == {"build", "unused"}
    only_build = tmp_path / "build.toml"
    only_build.write_text(PROFILE)
    code, output = reanalyse(store, "--profiles", str(only_build))
    assert code != 0
    assert "was analysed with unused," in " ".join(output.replace("│", " ").split())
