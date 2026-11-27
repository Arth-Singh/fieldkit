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

Commands
--------

A program can take a subcommand, and its effects can depend on the words of the call.
`[[program.command]]` tables declare that:

    [[program]]
    name = "hub"
    path = "/**/all/hub"
    source = "who declared it, and from what"
    effects = [ { effect = "read", path = "{dir}/.state/**" } ]

    [[program.command]]
    name = "check"
    options = { "--wait" = 1 }
    effects = [ { effect = "read", path = "{1}" } ]

    [[program.command]]
    name = "job submit"
    options = { "--cores" = 1 }
    effects = [ { effect = "read", path = "{2}/**" } ]

    [[program.command]]
    name = "show"
    effects = [ { effect = "read", named = "{1}" } ]

The rules:

1. A program without `command` tables: its effects hold for every call, and the words
   of the call are not read.
2. A program with `command` tables: each call must match a command. The effects of the
   call are the effects of the program plus the effects of the command.
3. Words. The first word after the program is the subcommand. The words after it are
   read with the `options` of a command, which give each option the number of words it
   takes as values:
   - a word that starts with `-` and is longer than `-` is an option, until a word `--`.
     After `--`, every word is a positional;
   - `--name=value` gives one value to `--name`, which must be declared with 1;
   - a declared option takes the next words as its values, whatever they are;
   - every other word is a positional. Positionals are numbered from 1, after the
     subcommand.
4. Match. The first word of `name` is a pattern for the subcommand. Each further word
   of `name` is a pattern for positional 1, 2 and so on. A pattern is for one word: `*`,
   `?` and `[...]` have their usual meaning, and a plain word matches itself. Commands
   are tried in file order, and the first that matches wins. A command does not match
   when the words cannot be read with its options: an option it does not declare, or
   an option with too few words after it.
5. Paths. The `path` of an effect of a command is a fixed path as in a program, or
   `{N}` or `{--option}`, each with an optional suffix that starts with `/`, such as
   `{2}/**`. The argument is a path: it is resolved against the directory in which the
   program runs, and the suffix is added. Glob characters in the argument are plain
   characters. The result is a pattern only when the suffix holds one. An option that the
   call gives several times gives one effect for each value. An effect whose positional
   or option is not in the call is skipped, and so is an argument that is empty.
6. Names. An effect with `named = "{N}"` or `named = "{--option}"` in place of `path`:
   the argument is a name that the setup gives to a file, such as the id of a ticket.
   The caller of `explain` supplies what each name stands for.
7. A call that the profile does not explain gives one reason and no effect, not the
   effects of the program either:
   - the number of words is not known: `undeclared-call:<profile>:unknown-words`;
   - the subcommand is not known, or no command matches:
     `undeclared-command:<profile>:<subcommand>`, with `?` for a subcommand whose text is
     not known and nothing for a call without words;
   - every command with the right first word fails on an option it does not declare:
     `undeclared-option:<profile>:<subcommand>:<option>`;
   - the text of a word is not known, and the word is not the value of an option, or an
     effect of the matched command needs it: `unknown-argument:<profile>:<subcommand>`;
   - an argument is a relative path and the directory of the call is not known:
     `unresolved-argument:<profile>:<subcommand>`;
   - a name stands for nothing in the run: `unbound-name:<profile>:<subcommand>`.
   A word with unknown text is fine as the value of an option that no effect uses.
   A reason holds only the start of the subcommand and of the option, never another
   word of the call.

Commands are read in order, so a word with unknown text stops the search at the first
command that cannot be decided: a later command is never taken in place of an earlier
one that could have matched.
"""

from __future__ import annotations

import functools
import posixpath
import re
import tomllib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from dataclasses import field as dataclass_field
from enum import Enum
from fnmatch import fnmatchcase
from pathlib import Path
from types import MappingProxyType
from typing import Annotated

from pydantic import ConfigDict, Field, ValidationError, field_validator, model_validator

from fieldkit.footprint.commands import escape_glob
from fieldkit.footprint.shell import ProgramCall, brief, has_command_model, normalise_path
from fieldkit.model import Effect, Record
from fieldkit.resources import has_pattern, path_matches

DIR_PLACEHOLDER = "{dir}"
PROGRAM_TABLE = "program"
LAUNCHER_TABLE = "launcher"
COMMAND_TABLE = "command"

# The kinds of reason for a call that a profile with commands does not explain.
UNDECLARED_CALL = "undeclared-call"
UNDECLARED_COMMAND = "undeclared-command"
UNDECLARED_OPTION = "undeclared-option"
UNKNOWN_ARGUMENT = "unknown-argument"
UNRESOLVED_ARGUMENT = "unresolved-argument"
UNBOUND_NAME = "unbound-name"
UNKNOWN_WORDS = "unknown-words"
UNKNOWN_SUBCOMMAND = "?"

NO_NAMES: Mapping[str, str | None] = MappingProxyType({})

_ARGUMENT_PLACEHOLDER = re.compile(r"\{([0-9]+|-[^{}]*)\}")
_ANY_PLACEHOLDER = re.compile(r"\{[^{}]*\}")
_PATH_FORMS = (
    f"an absolute path, {DIR_PLACEHOLDER}/..., or {{N}} or {{--option}} "
    "with an optional suffix that starts with /"
)


class DeclaredEffect(Record):
    """An effect of every call of a program, on a fixed path."""

    effect: Effect
    path: str

    @field_validator("path")
    @classmethod
    def _check_path(cls, value: str) -> str:
        return _checked_relative_to_program(value)


@dataclass(frozen=True)
class _Template:
    """The `path` or `named` of an effect of a command, taken apart.

    `argument` is the number of a positional or the name of an option, and `rest` is the
    suffix after it. For a fixed path, `argument` is None and `rest` is the path.
    """

    argument: int | str | None
    rest: str


@functools.cache
def _read_template(text: str) -> _Template:
    if text.startswith(("/", DIR_PLACEHOLDER + "/")):
        return _Template(None, _checked_relative_to_program(text))
    match = _ARGUMENT_PLACEHOLDER.match(text)
    suffix = text[match.end() :] if match else ""
    has_bad_suffix = bool(suffix) and (not suffix.startswith("/") or "{" in suffix or "}" in suffix)
    if match is None or has_bad_suffix:
        raise ValueError(f"path must be {_PATH_FORMS}; got {text!r}")
    key = match.group(1)
    if not key.startswith("-"):
        if int(key) == 0:
            raise ValueError(f"positionals are numbered from 1, after the subcommand; got {text!r}")
        return _Template(int(key), suffix)
    if not _is_option_name(key):
        raise ValueError(f"{{{key}}} does not name an option; got {text!r}")
    return _Template(key, suffix)


class CommandEffect(Record):
    """An effect of one command, on the file that `path` or `named` gives.

    `path` is a fixed path, or the path that an argument of the call names: `{N}` or
    `{--option}`, with an optional suffix that starts with `/`. `named` is `{N}` or
    `{--option}`: the argument is a name that the setup gives to a file.
    """

    effect: Effect
    path: str | None = None
    named: str | None = None

    @model_validator(mode="after")
    def _check_target(self) -> CommandEffect:
        if (self.path is None) == (self.named is None):
            raise ValueError("an effect of a command needs exactly one of `path` and `named`")
        if self.named is not None and _ARGUMENT_PLACEHOLDER.fullmatch(self.named) is None:
            raise ValueError(f"named must be {{N}} or {{--option}}, got {self.named!r}")
        _read_template(self.path or self.named or "")
        return self

    @property
    def template(self) -> _Template:
        return _read_template(self.path or self.named or "")


class ProgramCommand(Record):
    """One subcommand of a program: how to read its words, and its effects.

    `name` holds one pattern for the subcommand and one for each of the first positionals
    that select this command. `options` gives each option the number of words it takes as
    values.
    """

    name: str
    options: dict[str, Annotated[int, Field(strict=True, ge=0)]] = Field(default_factory=dict)
    effects: tuple[CommandEffect, ...] = ()

    @field_validator("name")
    @classmethod
    def _check_name(cls, value: str) -> str:
        words = value.split()
        if not words:
            raise ValueError("the name of a command must hold at least one word")
        return " ".join(words)

    @field_validator("options")
    @classmethod
    def _check_options(cls, value: dict[str, int]) -> dict[str, int]:
        for name in value:
            if not _is_option_name(name):
                raise ValueError(
                    f"an option name must start with - and hold no blank and no =, got {name!r}"
                )
        return value

    @model_validator(mode="after")
    def _check_templates(self) -> ProgramCommand:
        for row in self.effects:
            argument = row.template.argument
            if isinstance(argument, str) and self.options.get(argument) != 1:
                raise ValueError(
                    f"command {self.name!r}: an effect uses {{{argument}}}, "
                    f"so the option {argument} must be declared with 1 value"
                )
        return self

    @property
    def words(self) -> tuple[str, ...]:
        return tuple(self.name.split())


@dataclass(frozen=True)
class CallEffect:
    """One effect of a call that a profile explains.

    `path` is absolute, and `is_glob` says that it is a pattern. `name` is set for an
    effect through a name: the name that stands for the file.
    """

    effect: str
    path: str
    is_glob: bool
    name: str | None = None


@dataclass(frozen=True)
class Explanation:
    """What a profile says about one call.

    `reason` is None when the profile explains the call. `effects` are then all the
    effects of the call, and `command` is the name of the command that matched, or None
    for a program without commands. With a `reason`, the profile states no effect.
    """

    effects: tuple[CallEffect, ...] = ()
    command: str | None = None
    reason: str | None = None


class ProgramProfile(Record):
    """The declared effects of one program. `source` says who declared them, and from what.

    A profile with no effects declares that the program changes and reads no file, for
    example a client that only talks to a service. `commands` declares the subcommands of
    the program; the `command` tables of the profile file fill it.
    """

    model_config = ConfigDict(populate_by_name=True)

    name: str = Field(min_length=1)
    path: str
    source: str = Field(min_length=1)
    effects: tuple[DeclaredEffect, ...]
    depends_on: tuple[str, ...] = ()
    commands: tuple[ProgramCommand, ...] = Field(default=(), alias=COMMAND_TABLE)

    @field_validator("path")
    @classmethod
    def _check_program_path(cls, value: str) -> str:
        return _checked_absolute(value)

    @field_validator("depends_on")
    @classmethod
    def _check_dependencies(cls, value: tuple[str, ...]) -> tuple[str, ...]:
        return tuple(_checked_relative_to_program(path) for path in value)

    @model_validator(mode="after")
    def _check_command_names(self) -> ProgramProfile:
        names = [command.name for command in self.commands]
        repeated = sorted({name for name in names if names.count(name) > 1})
        if repeated:
            raise ValueError(
                f"program {self.name!r}: command names used more than once: {repeated}"
            )
        return self

    def dependency_paths(self, program: str) -> tuple[str, ...]:
        return tuple(_resolve(path, program) for path in self.depends_on)

    def explain(self, call: ProgramCall, names: Mapping[str, str | None] = NO_NAMES) -> Explanation:
        """Return the effects that this profile declares for one call of its program.

        `names` gives the file that each name of the setup stands for at the time of the
        call: an absolute path, or None for a name that stands for a thing without a file.
        """
        effects = [_fixed_effect(row.effect, row.path, call.program) for row in self.effects]
        if not self.commands:
            return Explanation(effects=tuple(effects))
        if call.arguments is None:
            return self._unexplained(UNDECLARED_CALL, UNKNOWN_WORDS)
        if not call.arguments:
            return self._unexplained(UNDECLARED_COMMAND, "")
        subcommand = call.arguments[0]
        if subcommand is None:
            return self._unexplained(UNDECLARED_COMMAND, UNKNOWN_SUBCOMMAND)
        label = _label(subcommand)
        candidates = [
            command for command in self.commands if fnmatchcase(subcommand, command.words[0])
        ]
        undeclared: list[str] = []
        for command in candidates:
            words = _read_words(call.arguments[1:], command.options)
            if words.problem is _Problem.UNKNOWN_WORD:
                return self._unexplained(UNKNOWN_ARGUMENT, label)
            if words.problem is _Problem.UNDECLARED_OPTION:
                undeclared.append(words.option)
            elif words.problem is None and _selects(command, words.positionals):
                problem = _add_command_effects(effects, command, words, call, names)
                if problem is not None:
                    return self._unexplained(problem, label)
                return Explanation(effects=tuple(effects), command=command.name)
        if candidates and len(undeclared) == len(candidates):
            return self._unexplained(UNDECLARED_OPTION, f"{label}:{_label(undeclared[0], '=')}")
        return self._unexplained(UNDECLARED_COMMAND, label)

    def _unexplained(self, kind: str, detail: str) -> Explanation:
        return Explanation(reason=f"{kind}:{self.name}:{detail}")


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


class _Problem(Enum):
    """Why the words of a call cannot be read with the options of a command."""

    UNKNOWN_WORD = "a word with unknown text that is not the value of an option"
    UNDECLARED_OPTION = "an option that the command does not declare"
    MISSING_VALUE = "an option with too few words after it"


@dataclass(frozen=True)
class _Words:
    """The words of a call after the subcommand, read with the options of one command.

    `values` holds, for each option in the call, the values of each use of it. `option` is
    the option that the command does not declare, for that problem.
    """

    positionals: tuple[str, ...] = ()
    values: Mapping[str, Sequence[tuple[str | None, ...]]] = dataclass_field(default_factory=dict)
    problem: _Problem | None = None
    option: str = ""


def _is_option(word: str) -> bool:
    return word.startswith("-") and len(word) > 1


def _is_option_name(name: str) -> bool:
    return _is_option(name) and name != "--" and "=" not in name and name.split() == [name]


def _read_words(words: Sequence[str | None], options: Mapping[str, int]) -> _Words:
    positionals: list[str] = []
    values: dict[str, list[tuple[str | None, ...]]] = {}
    index = 0
    are_options_over = False
    while index < len(words):
        word = words[index]
        index += 1
        if word is None:
            # The word can be an option or `--`, so the words after it cannot be read.
            return _Words(problem=_Problem.UNKNOWN_WORD)
        if are_options_over or not _is_option(word):
            positionals.append(word)
        elif word == "--":
            are_options_over = True
        else:
            # Only an option with two dashes can hold its value: `--name=value`.
            name, has_value, value = (
                word.partition("=") if word.startswith("--") else (word, "", "")
            )
            count = options.get(name)
            if count is None or (has_value and count != 1):
                return _Words(problem=_Problem.UNDECLARED_OPTION, option=name)
            if has_value:
                values.setdefault(name, []).append((value,))
                continue
            taken = tuple(words[index : index + count])
            if len(taken) < count:
                return _Words(problem=_Problem.MISSING_VALUE)
            index += count
            values.setdefault(name, []).append(taken)
    return _Words(tuple(positionals), values)


def _selects(command: ProgramCommand, positionals: Sequence[str]) -> bool:
    """True when the first positionals match the words of the name after the subcommand."""
    patterns = command.words[1:]
    return len(positionals) >= len(patterns) and all(
        fnmatchcase(word, pattern) for word, pattern in zip(positionals, patterns, strict=False)
    )


def _add_command_effects(
    effects: list[CallEffect],
    command: ProgramCommand,
    words: _Words,
    call: ProgramCall,
    names: Mapping[str, str | None],
) -> str | None:
    """Add the effects of the command that matched.

    Returns None, or the kind of reason when an effect cannot be stated.
    """
    for row in command.effects:
        template = row.template
        if template.argument is None:
            effects.append(_fixed_effect(row.effect, template.rest, call.program))
            continue
        for argument in _arguments_of(words, template.argument):
            if argument is None:
                return UNKNOWN_ARGUMENT
            if row.named is not None:
                if argument not in names:
                    return UNBOUND_NAME
                bound = names[argument]
                if bound is not None:
                    effects.append(CallEffect(row.effect, normalise_path(bound), False, argument))
            elif argument:
                if not argument.startswith("/") and call.cwd is None:
                    return UNRESOLVED_ARGUMENT
                path = normalise_path(posixpath.join(call.cwd or "/", argument))
                is_glob = has_pattern(template.rest)
                base = escape_glob(path) if is_glob else path
                target = normalise_path(base.rstrip("/") + template.rest) if template.rest else base
                effects.append(CallEffect(row.effect, target, is_glob))
    return None


def _arguments_of(words: _Words, argument: int | str) -> list[str | None]:
    """Return the arguments of a call that a template stands for: none, one or several."""
    if isinstance(argument, int):
        return list(words.positionals[argument - 1 : argument])
    return [value[0] for value in words.values.get(argument, ())]


def _fixed_effect(effect: str, path: str, program: str) -> CallEffect:
    resolved = _resolve(path, program)
    return CallEffect(effect, resolved, has_pattern(resolved))


def _label(word: str, stops: str = "") -> str:
    """Return the start of a word of a call, for a reason: up to the first blank or stop."""
    parts = re.split(rf"[\s{re.escape(stops)}]", word.strip(), maxsplit=1)
    return brief(parts[0])


def _checked_absolute(path: str) -> str:
    if not path.startswith("/"):
        raise ValueError(f"program path must be absolute, got {path!r}")
    return path


def _checked_relative_to_program(path: str) -> str:
    if not path.startswith(("/", DIR_PLACEHOLDER + "/")):
        raise ValueError(f"path must be absolute or start with {DIR_PLACEHOLDER}/, got {path!r}")
    if _ANY_PLACEHOLDER.search(path.removeprefix(DIR_PLACEHOLDER)):
        raise ValueError(
            f"a placeholder can stand only at the start of a path, got {path!r}; "
            f"a path is {_PATH_FORMS}"
        )
    return path


def _resolve(path: str, program: str) -> str:
    if path.startswith(DIR_PLACEHOLDER + "/"):
        path = posixpath.dirname(program) + path.removeprefix(DIR_PLACEHOLDER)
    return normalise_path(path)
