#!/usr/bin/env python3
"""Mutation check: every mutation of a spec must make its tests fail.

A spec is a JSON list of mutations:

    [{"name": "a short name, unique in the spec",
      "file": "src/fieldkit/store.py",
      "old": "text that occurs exactly once in the file",
      "new": "the text that replaces it",
      "tests": ["tests/test_store.py", "-k", "rewrite"]}]

For each mutation the script writes the file with `new` in place of `old`, runs
`python -B -m pytest -x -p no:cacheprovider TESTS` from the root with a new, empty
PYTHONPYCACHEPREFIX, and writes the file back as it was. Without the empty prefix, Python
can load the bytecode of the file as it was before the mutation: a mutation that keeps the
size of the file and lands in the same second as the last write passes the check that
Python makes on bytecode.

A mutation is caught when pytest exits 1 (a test failed); exit 0 means it survived. Any
other exit, an `old` that does not occur exactly once, and a mutated Python file that does
not compile are errors of the spec. Before the first mutation, every test selection must
pass on the code as it is, and no mutated file may differ from the commit, so that the
result belongs to one commit, which the last line names.

    .venv/bin/python scripts/mutate.py tests/mutations/atif.json [more specs]

Exit 0 when every mutation is caught, 1 when one survived or a spec is wrong, 2 when the
check cannot start.
"""

from __future__ import annotations

import argparse
import json
import os
import signal
import subprocess
import sys
import tempfile
from dataclasses import dataclass
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
KEYS = frozenset({"name", "file", "old", "new", "tests"})


class CannotStart(Exception):
    """The check cannot run: a spec is malformed, a file is changed, or a test fails as is."""


@dataclass(frozen=True)
class Mutation:
    spec: str
    name: str
    file: str
    old: str
    new: str
    tests: tuple[str, ...]

    @property
    def label(self) -> str:
        return f"{self.spec}: {self.name}"


def load(spec: Path) -> list[Mutation]:
    try:
        entries = json.loads(spec.read_text(encoding="utf-8"))
    except (OSError, ValueError) as error:
        raise CannotStart(f"{spec}: {error}") from error
    if not isinstance(entries, list):
        raise CannotStart(f"{spec}: a spec is a JSON list of mutations")
    mutations: list[Mutation] = []
    for index, entry in enumerate(entries):
        if not isinstance(entry, dict) or set(entry) != KEYS:
            raise CannotStart(f"{spec}: mutation {index} must have exactly {sorted(KEYS)}")
        texts = [entry[key] for key in ("name", "file", "old", "new")]
        tests = entry["tests"]
        if not all(isinstance(text, str) for text in texts) or entry["old"] == entry["new"]:
            raise CannotStart(f"{spec}: mutation {index} needs four strings and new != old")
        if not tests or not all(isinstance(test, str) for test in tests):
            raise CannotStart(f"{spec}: mutation {index} needs a list of pytest arguments")
        name, file, old, new = texts
        mutations.append(Mutation(spec.name, name, file, old, new, tuple(tests)))
    names = [mutation.name for mutation in mutations]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise CannotStart(f"{spec}: names used more than once: {', '.join(repeated)}")
    return mutations


def git(root: Path, *arguments: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(["git", *arguments], cwd=root, capture_output=True, text=True)


def commit_of(root: Path, specs: list[Path]) -> str:
    """The commit the check runs on: no tracked file may differ from it, the specs aside."""
    head = git(root, "rev-parse", "--short", "HEAD")
    if head.returncode != 0:
        raise CannotStart(f"{root} is not a git checkout with a commit: {head.stderr.strip()}")
    inside = [spec.resolve() for spec in specs if spec.resolve().is_relative_to(root)]
    excluded = [f":(exclude){spec.relative_to(root)}" for spec in inside]
    changed = git(root, "status", "--porcelain", "--untracked-files=no", "--", ".", *excluded)
    if changed.stdout.strip():
        raise CannotStart(
            "commit these files first, or write them back if a killed run left a mutation:\n"
            + changed.stdout.rstrip()
        )
    return head.stdout.strip()


def pytest(root: Path, tests: tuple[str, ...]) -> int:
    with tempfile.TemporaryDirectory(prefix="mutate-pycache-") as cache:
        environment = {**os.environ, "PYTHONPYCACHEPREFIX": cache, "PYTHONDONTWRITEBYTECODE": "1"}
        command = [sys.executable, "-B", "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider"]
        return subprocess.run(
            [*command, *tests],
            cwd=root,
            env=environment,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        ).returncode


def outcome(root: Path, mutation: Mutation) -> str:
    """Apply one mutation, run its tests, and write the file back as it was."""
    path = root / mutation.file
    if not path.resolve().is_relative_to(root):
        return f"SPEC-ERROR {mutation.label}: {mutation.file} is outside {root}"
    try:
        original = path.read_bytes()
    except OSError as error:
        return f"SPEC-ERROR {mutation.label}: {error.strerror}: {mutation.file}"
    text = original.decode("utf-8")
    found = text.count(mutation.old)
    if found != 1:
        return f"SPEC-ERROR {mutation.label}: old occurs {found} times in {mutation.file}"
    mutated = text.replace(mutation.old, mutation.new)
    if path.suffix == ".py":
        try:
            compile(mutated, mutation.file, "exec")
        except SyntaxError as error:
            return f"SPEC-ERROR {mutation.label}: the mutated file does not compile: {error.msg}"
    times = path.stat()
    try:
        path.write_text(mutated, encoding="utf-8")
        code = pytest(root, mutation.tests)
    finally:
        path.write_bytes(original)
        os.utime(path, ns=(times.st_atime_ns, times.st_mtime_ns))
    if code == 1:
        return f"caught {mutation.label}"
    if code == 0:
        return f"SURVIVED {mutation.label}"
    return f"SPEC-ERROR {mutation.label}: pytest exited {code}"


def main(arguments: list[str]) -> int:
    parser = argparse.ArgumentParser(
        description="Every mutation of a spec must make its tests fail."
    )
    parser.add_argument("specs", nargs="+", type=Path, help="JSON spec files")
    parser.add_argument("--root", type=Path, default=ROOT, help="the checkout to mutate")
    options = parser.parse_args(arguments)
    root = options.root.resolve()
    # A SIGTERM ends the run through the `finally` that writes the mutated file back.
    signal.signal(signal.SIGTERM, lambda *_: sys.exit(143))
    try:
        mutations = [mutation for spec in options.specs for mutation in load(spec)]
        commit = commit_of(root, options.specs)
        for tests in dict.fromkeys(mutation.tests for mutation in mutations):
            code = pytest(root, tests)
            if code != 0:
                raise CannotStart(f"pytest {' '.join(tests)} exits {code} with no mutation")
    except CannotStart as error:
        print(f"mutate: {error}", file=sys.stderr)
        return 2
    lines = []
    for mutation in mutations:
        line = outcome(root, mutation)
        print(line, flush=True)
        lines.append(line)
    caught = sum(line.startswith("caught ") for line in lines)
    survived = sum(line.startswith("SURVIVED ") for line in lines)
    errors = len(lines) - caught - survived
    print(f"{caught} of {len(lines)} caught at {commit}; {survived} survived, {errors} spec errors")
    return 0 if caught == len(lines) else 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
