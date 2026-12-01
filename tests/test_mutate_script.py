"""scripts/mutate.py: a mutation counts as caught only when its tests fail on it."""

from __future__ import annotations

import json
import os
import py_compile
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

SCRIPT = Path(__file__).resolve().parent.parent / "scripts" / "mutate.py"

MODULE = """\
def positive(number):
    return number > 0


def doubled(number):
    return number * 2
"""

TESTS = """\
from pkg import positive


def test_positive():
    assert positive(1)
    assert not positive(0)
"""


# The environment of the script and of git, without what would decide a result for them: a
# bytecode prefix that a caller sets (a mutation run of this file sets one) and the git
# variables of a hook that runs these tests.
ENVIRONMENT = {
    name: value
    for name, value in os.environ.items()
    if name != "PYTHONPYCACHEPREFIX" and not name.startswith("GIT_")
}


def git(root: Path, *arguments: str) -> str:
    identity = ["-c", "user.name=test", "-c", "user.email=test@example.invalid"]
    return subprocess.run(
        ["git", *identity, *arguments],
        cwd=root,
        env=ENVIRONMENT,
        check=True,
        capture_output=True,
        text=True,
    ).stdout.strip()


def commit(root: Path) -> str:
    git(root, "add", ".")
    git(root, "commit", "-q", "-m", "change")
    return git(root, "rev-parse", "--short", "HEAD")


@pytest.fixture
def project(tmp_path: Path) -> Path:
    root = tmp_path / "project"
    root.mkdir()
    (root / "pkg.py").write_text(MODULE)
    (root / "test_pkg.py").write_text(TESTS)
    git(root, "init", "-q")
    commit(root)
    return root


def mutate(root: Path, *mutations: dict[str, Any]) -> subprocess.CompletedProcess[str]:
    spec = root.parent / "spec.json"
    entries = [{"file": "pkg.py", "tests": ["test_pkg.py"], **mutation} for mutation in mutations]
    spec.write_text(json.dumps(entries))
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root), str(spec)],
        env=ENVIRONMENT,
        capture_output=True,
        text=True,
    )


BOUNDARY = {"name": "boundary", "old": "number > 0", "new": "number >= 0"}


def test_a_mutation_that_a_test_sees_is_caught_and_the_file_is_written_back(
    project: Path,
) -> None:
    head = git(project, "rev-parse", "--short", "HEAD")
    done = mutate(project, BOUNDARY)
    assert done.returncode == 0, done.stderr
    assert done.stdout.splitlines() == [
        "caught spec.json: boundary",
        f"1 of 1 caught at {head}; 0 survived, 0 spec errors",
    ]
    assert (project / "pkg.py").read_text() == MODULE


def test_a_mutation_that_no_test_sees_survives(project: Path) -> None:
    done = mutate(project, BOUNDARY, {"name": "factor", "old": "* 2", "new": "* 3"})
    assert done.returncode == 1
    assert "SURVIVED spec.json: factor" in done.stdout.splitlines()
    assert done.stdout.splitlines()[-1].startswith("1 of 2 caught at ")


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ("number < 0", "number <= 0", "old occurs 0 times in pkg.py"),
        ("number", "count", "old occurs 4 times in pkg.py"),
        ("number > 0", "number >", "the mutated file does not compile"),
    ],
)
def test_a_mutation_that_cannot_run_as_written_is_an_error_and_not_a_catch(
    project: Path, old: str, new: str, error: str
) -> None:
    done = mutate(project, {"name": "wrong", "old": old, "new": new})
    assert done.returncode == 1
    assert done.stdout.splitlines()[0].startswith(f"SPEC-ERROR spec.json: wrong: {error}")
    assert done.stdout.splitlines()[-1].endswith("0 survived, 1 spec errors")
    assert (project / "pkg.py").read_text() == MODULE


def test_a_mutation_that_stops_the_tests_before_they_run_is_an_error_and_not_a_catch(
    project: Path,
) -> None:
    broken = {"name": "import", "old": "def doubled", "new": "raise ImportError\ndef doubled"}
    done = mutate(project, broken)
    assert done.returncode == 1
    assert done.stdout.splitlines()[0] == "SPEC-ERROR spec.json: import: pytest exited 2"


def test_stale_bytecode_of_the_file_as_it_was_cannot_hide_a_mutation(project: Path) -> None:
    # Bytecode of the unmutated module that Python loads without a look at the source.
    cached = project / "__pycache__" / f"pkg.{sys.implementation.cache_tag}.pyc"
    py_compile.compile(
        str(project / "pkg.py"),
        cfile=str(cached),
        invalidation_mode=py_compile.PycInvalidationMode.UNCHECKED_HASH,
    )
    done = mutate(project, BOUNDARY)
    assert done.returncode == 0, done.stdout
    assert done.stdout.splitlines()[0] == "caught spec.json: boundary"


def test_the_check_does_not_start_when_a_test_fails_with_no_mutation(project: Path) -> None:
    (project / "test_pkg.py").write_text(TESTS + "\n\ndef test_broken():\n    assert False\n")
    commit(project)
    done = mutate(project, BOUNDARY)
    assert done.returncode == 2
    assert done.stdout == ""
    assert "pytest test_pkg.py exits 1 with no mutation" in done.stderr


@pytest.mark.parametrize("changed", ["pkg.py", "test_pkg.py"])
def test_the_check_does_not_start_while_a_tracked_file_differs_from_the_commit(
    project: Path, changed: str
) -> None:
    path = project / changed
    edited = path.read_text() + "\n# not committed\n"
    path.write_text(edited)
    done = mutate(project, BOUNDARY)
    assert done.returncode == 2
    assert "commit these files first" in done.stderr
    assert changed in done.stderr
    assert path.read_text() == edited


@pytest.mark.parametrize(
    ("entry", "error"),
    [
        ({"name": "x", "old": "a", "new": "b", "extra": 1}, "must have exactly"),
        ({"name": "x", "old": "a", "new": "a"}, "new != old"),
        ({"name": "x", "old": "a", "new": "b", "tests": []}, "list of pytest arguments"),
    ],
)
def test_a_malformed_spec_stops_the_check_before_any_test(
    project: Path, entry: dict[str, Any], error: str
) -> None:
    done = mutate(project, entry)
    assert done.returncode == 2
    assert error in done.stderr


def test_a_name_used_twice_in_a_spec_stops_the_check(project: Path) -> None:
    done = mutate(project, BOUNDARY, {**BOUNDARY, "old": "* 2", "new": "* 3"})
    assert done.returncode == 2
    assert "names used more than once: boundary" in done.stderr
