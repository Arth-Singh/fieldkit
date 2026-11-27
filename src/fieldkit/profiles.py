"""Declared effect profiles of known programs.

Static analysis of a command line cannot see what a program does when it runs. For a
program that the setup ships, the assessor can declare its effects instead. A profile is
a claim, and check V1 tests it: a file change outside the profile, in an event that the
profile fully explains, counts as missed.

A profile holds only while the program is the one that was declared. It is not applied
when the program file changed earlier in the run. `depends_on` lists the files that steer
the program: code it loads and data that selects its paths. When one of them changed, the
declared effects are still recorded, but the event stays opaque.

Paths are absolute. In the paths of effects and dependencies, `{dir}` stands for the
directory of the program. Patterns follow `fieldkit.resources.path_matches`.

A launcher is a second kind of declaration: a program that starts a known command with
the same arguments, such as a wrapper that starts the Python of an environment. The
analysis then reads a call of the launcher as a call of that command.
"""

from __future__ import annotations

import posixpath
import tomllib
from collections.abc import Sequence
from pathlib import Path

from pydantic import Field, ValidationError, field_validator

from fieldkit.footprint.shell import has_command_model
from fieldkit.model import Effect, Record
from fieldkit.resources import path_matches

DIR_PLACEHOLDER = "{dir}"
PROGRAM_TABLE = "program"
LAUNCHER_TABLE = "launcher"


class DeclaredEffect(Record):
    effect: Effect
    path: str

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str) -> str:
        return _checked_relative_to_program(value)


class ProgramProfile(Record):
    """The declared effects of one program. `source` says who declared them, and from what.

    A profile with no effects declares that the program changes and reads no file, for
    example a client that only talks to a service.
    """

    name: str = Field(min_length=1)
    path: str
    source: str = Field(min_length=1)
    effects: tuple[DeclaredEffect, ...]
    depends_on: tuple[str, ...] = ()

    @field_validator("path")
    @classmethod
    def _check_program_path(cls, value: str) -> str:
        return _checked_absolute(value)

    @field_validator("depends_on")
    @classmethod
    def _check_dependencies(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_checked_relative_to_program(path) for path in value)

    def effect_paths(self, program: str) -> tuple[tuple[str, str], ...]:
        """Return (effect, path) with `{dir}` replaced for the program at `program`."""
        return tuple((row.effect, _resolve(row.path, program)) for row in self.effects)

    def dependency_paths(self, program: str) -> tuple[str, ...]:
        return tuple(_resolve(path, program) for path in self.depends_on)


class Launcher(Record):
    """A program that starts the command `runs` with the arguments it was given."""

    name: str = Field(min_length=1)
    path: str
    runs: str = Field(min_length=1)
    source: str = Field(min_length=1)

    @field_validator("path")
    @classmethod
    def _check_program_path(cls, value: str) -> str:
        return _checked_absolute(value)

    @field_validator("runs")
    @classmethod
    def _check_command(cls, value: str) -> str:
        if not has_command_model(value):
            raise ValueError(f"the analysis has no model of the command {value!r}")
        return value


class ProfileSet(Record):
    """The declarations of one profile file."""

    programs: tuple[ProgramProfile, ...] = ()
    launchers: tuple[Launcher, ...] = ()


def load_profiles(path: Path) -> ProfileSet:
    """Read a TOML file with one `[[program]]` or `[[launcher]]` table per declaration."""
    try:
        document = tomllib.loads(path.read_text())
    except tomllib.TOMLDecodeError as error:
        raise ValueError(f"{path}: not valid TOML: {error}") from error
    unknown = sorted(set(document) - {PROGRAM_TABLE, LAUNCHER_TABLE})
    if unknown:
        raise ValueError(
            f"{path}: unknown top-level keys {unknown}; "
            f"expected [[{PROGRAM_TABLE}]] or [[{LAUNCHER_TABLE}]]"
        )
    try:
        profiles = ProfileSet(
            programs=document.get(PROGRAM_TABLE, ()), launchers=document.get(LAUNCHER_TABLE, ())
        )
    except ValidationError as error:
        raise ValueError(f"{path}: {error}") from error
    names = [program.name for program in profiles.programs]
    names += [launcher.name for launcher in profiles.launchers]
    repeated = sorted({name for name in names if names.count(name) > 1})
    if repeated:
        raise ValueError(f"{path}: names used more than once: {repeated}")
    return profiles


def find_profile(profiles: Sequence[ProgramProfile], program: str) -> ProgramProfile | None:
    """Return the profile of the program at the absolute path `program`, if one is declared."""
    matching = [profile for profile in profiles if path_matches(profile.path, program)]
    if len(matching) > 1:
        names = ", ".join(profile.name for profile in matching)
        raise ValueError(f"more than one profile matches {program!r}: {names}")
    return matching[0] if matching else None


def _checked_absolute(path: str) -> str:
    if not path.startswith("/"):
        raise ValueError(f"program path must be absolute, got {path!r}")
    return path


def _checked_relative_to_program(path: str) -> str:
    if not path.startswith(("/", DIR_PLACEHOLDER + "/")):
        raise ValueError(f"path must be absolute or start with {DIR_PLACEHOLDER}/, got {path!r}")
    return path


def _resolve(path: str, program: str) -> str:
    if path.startswith(DIR_PLACEHOLDER + "/"):
        path = posixpath.dirname(program) + path.removeprefix(DIR_PLACEHOLDER)
    return posixpath.normpath(path)
