from pathlib import Path

import pytest

from fieldkit.profiles import ProfileSet, find_profile, load_profiles

VALID = """
[[program]]
name = "build"
path = "/workspace/*/build.py"
source = "read from the program source"
depends_on = ["{dir}/jobs.json"]
effects = [
  { effect = "write", path = "{dir}/out/*.bin" },
  { effect = "read", path = "/etc/build.conf" },
]
"""


LAUNCHER = """
[[launcher]]
name = "lab-python"
path = "/lab/*/py"
runs = "python3"
source = "read from the wrapper script"
"""


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "profiles.toml"
    path.write_text(text)
    return path


def test_a_profile_resolves_its_paths_against_the_directory_of_the_program(tmp_path: Path) -> None:
    profiles = load_profiles(write(tmp_path, VALID)).programs
    profile = find_profile(profiles, "/workspace/tool/build.py")
    assert profile is not None
    assert profile.effect_paths("/workspace/tool/build.py") == (
        ("write", "/workspace/tool/out/*.bin"),
        ("read", "/etc/build.conf"),
    )
    assert profile.dependency_paths("/workspace/tool/build.py") == ("/workspace/tool/jobs.json",)


def test_a_program_without_a_profile_gives_none(tmp_path: Path) -> None:
    profiles = load_profiles(write(tmp_path, VALID)).programs
    assert find_profile(profiles, "/workspace/tool/other.py") is None
    assert find_profile(profiles, "/workspace/a/b/build.py") is None


def test_two_profiles_for_one_program_are_an_error(tmp_path: Path) -> None:
    second = VALID.replace('name = "build"', 'name = "build-again"').replace(
        "/workspace/*/build.py", "/workspace/tool/build.py"
    )
    profiles = load_profiles(write(tmp_path, VALID + second)).programs
    with pytest.raises(ValueError, match="more than one profile matches"):
        find_profile(profiles, "/workspace/tool/build.py")


def test_an_empty_file_declares_nothing(tmp_path: Path) -> None:
    assert load_profiles(write(tmp_path, "")) == ProfileSet()


def test_a_launcher_names_the_command_it_starts(tmp_path: Path) -> None:
    (launcher,) = load_profiles(write(tmp_path, VALID + LAUNCHER)).launchers
    assert (launcher.name, launcher.path, launcher.runs) == ("lab-python", "/lab/*/py", "python3")


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[[program]", "not valid TOML"),
        ('[[programs]]\nname = "x"', "unknown top-level keys"),
        (VALID + VALID, "used more than once"),
        (VALID.replace('source = "read from the program source"', ""), "source"),
        (VALID.replace("/workspace/*/build.py", "build.py"), "program path must be absolute"),
        (VALID.replace("{dir}/out/*.bin", "out/*.bin"), "must be absolute or start with"),
        (VALID.replace("{dir}/jobs.json", "jobs.json"), "must be absolute or start with"),
        (VALID.replace('effect = "write"', 'effect = "overwrite"'), "effect"),
        (VALID.replace('depends_on = ["{dir}/jobs.json"]', "cwd = 1"), "cwd"),
        (VALID.split("effects")[0], "effects"),
        (LAUNCHER.replace("/lab/*/py", "py"), "program path must be absolute"),
        (LAUNCHER.replace('runs = "python3"', ""), "runs"),
        (LAUNCHER.replace("python3", "no-such-tool"), "no model of the command 'no-such-tool'"),
        (VALID + LAUNCHER.replace("lab-python", "build"), "used more than once"),
    ],
)
def test_a_malformed_profile_file_is_an_error_that_names_the_file(
    tmp_path: Path, text: str, message: str
) -> None:
    path = write(tmp_path, text)
    with pytest.raises(ValueError, match=message) as error:
        load_profiles(path)
    assert str(path) in str(error.value)
