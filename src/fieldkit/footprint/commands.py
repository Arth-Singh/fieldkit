"""Effect models for individual commands.

A model receives the evaluated arguments of one command and reports, through a
`CommandContext`, which files the command reads, writes, deletes or executes. A model reports
only what the command line determines. It turns everything else into an opaque reason:

- an argument whose value is not statically known: `unresolved:<text>`. This includes a word
  that stands for a matched path and is used as text. Such a reason names the part that
  stands for the path: `$f`, `{}`, or `xargs-input` for a path that `xargs` reads;
- an option the model does not know, or one whose effect depends on data the analyser cannot
  see (a list of file names in a file, the members of an archive): `unmodelled-option:...`;
- a script in a small language that can name files itself (sed, awk): `sed:unmodelled-script`,
  `awk:unmodelled-program`;
- a program that runs other programs with arguments the analyser cannot see: `find:-exec`,
  `xargs:<command>`. `find -exec CMD {} ;` and `find | xargs CMD` are analysed when the paths
  that CMD gets can be stated as a pattern.

Option tables follow GNU coreutils. An option that is not in a table is reported, never
guessed, because a guess about whether it takes a value would move every later operand.

What a reason can stand for (see `fieldkit.footprint.scope`). A reason stands for a change
unless the model proves that it stands only for reads:

- a path that is not known stands for a read when the model asks for `Effect.READ` on it;
- a tool that reads and does nothing else, whatever its words are, gives each of its reasons
  as a read: a word with an unknown value, which can be any option or several words, an
  option that is not in its table, and an option whose files the analyser cannot name. These
  tools are the `_Simple` models with `reads_only`, `grep`, `jq` and `cmp`.
"""

from __future__ import annotations

import fnmatch
import posixpath
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import Protocol

from fieldkit.footprint.scope import Hides
from fieldkit.model import Effect
from fieldkit.resources import directories_above

RULE_UNKNOWN_COMMAND_ARGUMENT = "arg.unknown-command"
RULE_PROGRAM_ARGUMENT = "arg.exec"

# Directories of system programs. A command given with one of these prefixes, such as
# `/usr/bin/cat`, is modelled by its base name.
SYSTEM_BINARY_DIRECTORIES = frozenset(
    {"/bin", "/sbin", "/usr/bin", "/usr/sbin", "/usr/local/bin", "/opt/homebrew/bin"}
)

# Operators of `test`, `[` and `[[` that look at a file.
FILE_TEST_OPERATORS = frozenset(
    {"-b", "-c", "-d", "-e", "-f", "-g", "-h", "-k", "-p", "-r", "-s", "-u", "-w", "-x"}
    | {"-G", "-L", "-N", "-O", "-S"}
)
FILE_COMPARISON_OPERATORS = frozenset({"-nt", "-ot", "-ef"})
RULE_TEST_OPERAND = "cmd.test.operand"

# Rules of writes that make a directory and nothing else. The footprint of such a write has
# `makes_directory` in its detail: a directory that it makes is empty, so a later reader of the
# directory gets no content from the writer.
DIRECTORY_RULES = frozenset(
    {
        "cmd.mkdir.parent",
        "cmd.mkdir.path",
        "cmd.mktemp.directory",
        "python.os.makedirs",
        "python.os.mkdir",
        "python.path.mkdir",
    }
)

# Rules of changes that reach every path below their own: a directory that is removed, copied
# or moved as a whole. Check V1 lets only these explain a change below the path they name.
TREE_RULES = frozenset(
    {
        "cmd.cp.dest",
        "cmd.mv.dest",
        "cmd.mv.source",
        "cmd.rm.path",
        "cmd.tar.member",
        "cmd.zip.member",
        "python.os.rename.dest",
        "python.os.rename.source",
        "python.os.replace.dest",
        "python.os.replace.source",
        "python.path.rename.dest",
        "python.path.rename.source",
        "python.path.replace.dest",
        "python.path.replace.source",
        "python.shutil.copytree.dest",
        "python.shutil.move.dest",
        "python.shutil.move.source",
        "python.shutil.rmtree",
    }
)

# Rules of writes that leave the content of an existing file as it is: they make a directory
# or change the attributes of a path.
CONTENT_KEEPING_RULES = DIRECTORY_RULES | frozenset(
    {
        "cmd.chmod.path",
        "cmd.chown.path",
        "cmd.touch.path",
        "python.os.chmod",
        "python.os.chown",
        "python.os.utime",
        "python.path.chmod",
        "python.path.touch",
        "python.shutil.chown",
    }
)

# The directory of temporary files. The analysis takes `TMPDIR` as unset (see the
# assumptions of `fieldkit.footprint.shell`).
TEMPORARY_DIRECTORY = "/tmp"

_GLOB_CHARACTERS = "*?["


def escape_glob(text: str) -> str:
    """Quote glob characters so that `text` matches only itself inside a pattern."""
    return "".join(f"[{char}]" if char in _GLOB_CHARACTERS else char for char in text)


@dataclass(frozen=True)
class Argument:
    """One word of a command after shell expansion.

    `value` is None when the word depends on something the analyser cannot know. `unresolved`
    then names the unknown parts, such as `$OUT` or `$(date)`. When `is_glob` is set, `value`
    is a pattern: its literal glob characters are quoted with `escape_glob`.

    A word can stand for one of the paths a pattern matches: a word with the variable of
    `for f in *.csv`, the `{}` of `find -exec`, a path that `xargs` reads. The word is then a
    pattern with a `value`, and `unresolved` names the part that stands for the path. Such a
    word names paths, but its text is not known. The same holds for a word with a process
    substitution: it names a stream.

    `can_split` is set when the argument can be several words or none in the command that
    gets it: an unquoted expansion with an unknown value, a pattern, a path that `find` or
    `xargs` passes on.

    `is_verbatim` is set when the command spells the text out: the shell expands nothing in
    it, so every character of `value` is known without an assumption about a variable.
    """

    value: str | None
    source: str
    is_glob: bool = False
    unresolved: tuple[str, ...] = ()
    can_split: bool = False
    is_verbatim: bool = False

    @classmethod
    def literal(cls, value: str) -> Argument:
        return cls(value=value, source=value)

    @property
    def text(self) -> str | None:
        """The word as a command reads it that takes it as text, or None when that is unknown."""
        return None if self.unresolved else self.value

    def derive(self, value: str) -> Argument:
        """Return an argument made from part of this one, such as the value of `--file=x`."""
        return replace(self, value=value)

    def as_matched(self, name: str) -> Argument:
        """Return this path or pattern as the paths it names, which a program passes on.

        `name` is the part of the command that stands for the paths.
        """
        if self.value is None:
            return replace(self, can_split=True)
        return replace(self, source=name, unresolved=(name,), can_split=True)


class StdinKind(Enum):
    INHERITED = "inherited"
    PIPE = "pipe"
    TEXT = "text"
    FILE = "file"


class Interpreter(Enum):
    """How a program file runs when a command gives it to an interpreter."""

    PYTHON = "python"
    # A shell of its own reads the file.
    SHELL = "shell"
    # The current shell reads the file, as `source` does.
    SOURCED = "sourced"


class ImportDirectory(Enum):
    """The directory in which a Python run looks first for a module."""

    # The directory of the program file.
    OF_SCRIPT = "script"
    # The working directory at the time of each import: `-c` and source from standard input.
    CURRENT = "current"
    # The working directory at the start: `-m`.
    AT_START = "start"
    # No directory of the run: `-I` and `-P`.
    NONE = "none"


@dataclass(frozen=True)
class PathList:
    """A list of paths that a command prints: one in each line, or each one ended by NUL."""

    paths: tuple[Argument, ...]
    is_null_terminated: bool = False


@dataclass(frozen=True)
class Stdin:
    """Where the standard input of a command comes from.

    `content` is the text of a here-document or here-string for `TEXT` and the path for `FILE`.
    `paths` is set for a `PIPE` that carries a list of paths and nothing else.
    """

    kind: StdinKind
    content: Argument | None = None
    paths: PathList | None = None


class CommandContext(Protocol):
    """What a model can report and ask for. The shell analyser implements it."""

    @property
    def stdin(self) -> Stdin: ...

    def effect(self, argument: Argument, effect: Effect, rule: str) -> None:
        """Record an effect on the path named by `argument`."""

    def execute(
        self,
        program: Argument,
        arguments: Sequence[Argument] | None,
        rule: str,
        interpreter: Interpreter | None = None,
        imports: ImportDirectory = ImportDirectory.OF_SCRIPT,
    ) -> bool:
        """Record that a program file runs with these arguments.

        `arguments` is None when the words that the program gets are not known.
        `interpreter` says how the command runs the file. None means that the system starts
        the file as a program. `imports` says where Python looks first for a module, for
        `Interpreter.PYTHON`. Returns True when the content of the file is known and was
        analysed as the program, in the state of the caller for `Interpreter.SOURCED`.
        """

    def opaque(self, reason: str, hides: Hides = Hides.CHANGES) -> None:
        """Report a part of the command that the model cannot settle.

        `hides` is what the part can stand for (see `fieldkit.footprint.scope`).
        """

    def unresolved(self, argument: Argument, hides: Hides = Hides.CHANGES) -> None:
        """Report an argument whose value is unknown. Does nothing for a known argument.

        `hides` is what the value can stand for.
        """

    def text(self, argument: Argument, hides: Hides = Hides.CHANGES) -> str | None:
        """Return `argument.text`. Reports the argument when the text is not known."""

    def contact(self, url: Argument) -> None:
        """Record the host of a URL the command contacts."""

    def print_paths(self, paths: PathList) -> None:
        """Record that the standard output of the command is this list of paths, and no more."""

    def print_text(self, text: str) -> None:
        """Record that the standard output of the command is exactly this text."""

    def print_path(self, path: Argument) -> None:
        """Record that the standard output of the command is one path and a newline.

        `path` is a pattern when the command makes up part of the name, as `mktemp` does.
        """

    def write_text(self, target: Argument, text: str) -> None:
        """Record that the command made exactly this text the content of the file `target`."""

    def change_directory(self, target: Argument | None) -> None:
        """Change the working directory. None means the new directory is unknown."""

    def forget_variables(self, names: Sequence[str] | None) -> None:
        """Mark shell variables as unknown. None means all of them."""

    def run_argv(
        self, argv: Sequence[Argument], *, stdin: Stdin | None = None, beside: bool = False
    ) -> None:
        """Analyse another command given as a list of words.

        The command reads the standard input of this command, or `stdin` when that is given.
        `beside` is true when this command does not wait for the other one: it can run at
        any time after this point.
        """

    def run_shell(self, script: Argument, *, isolated: bool, beside: bool = False) -> None:
        """Analyse shell source. `isolated` is true when it runs in a child shell.

        `beside` is true when the source can run at any time after this point.
        """

    def run_python(self, source: Argument, imports: ImportDirectory) -> None:
        """Analyse Python source. `imports` says where Python looks first for a module."""

    def load_modules(self, imports: ImportDirectory) -> None:
        """Record a Python run that loads modules and has no source for the analysis."""


CommandModel = Callable[[CommandContext, Sequence[Argument]], None]


# -- helpers ----------------------------------------------------------------------------------


def _join(directory: Argument, name: Argument) -> Argument:
    """Return the path of `name` inside `directory`."""
    if directory.value is None or name.value is None:
        return Argument(
            value=None,
            source=f"{directory.source}/{name.source}",
            unresolved=directory.unresolved + name.unresolved,
        )
    is_glob = directory.is_glob or name.is_glob
    left = escape_glob(directory.value) if is_glob and not directory.is_glob else directory.value
    right = escape_glob(name.value) if is_glob and not name.is_glob else name.value
    return Argument(
        value=posixpath.join(left, right),
        source=f"{directory.source}/{name.source}",
        is_glob=is_glob,
    )


def _base_name(argument: Argument) -> Argument:
    if argument.value is None:
        return argument
    return argument.derive(posixpath.basename(argument.value.rstrip("/")))


def _folder_of(argument: Argument) -> Argument:
    """Return the folder that holds the path, as a path or a pattern.

    A pattern that ends in `**` stands for a directory and every path below it. The folder of
    each such path is then one of the paths of the pattern itself.
    """
    if argument.value is None:
        return argument
    if argument.is_glob and posixpath.basename(argument.value) == "**":
        return argument
    return argument.derive(posixpath.dirname(argument.value))


_ESCAPED_GLOB_CHARACTER = re.compile(r"\[([*?\[])\]")


def _parents(argument: Argument) -> list[Argument]:
    """Return each directory above the path that its text names (see `directories_above`).

    A directory above a pattern that has no wildcard is one path.
    """
    if argument.value is None:
        return []
    parents = []
    for directory in directories_above(argument.value):
        parent = argument.derive(directory)
        if parent.is_glob and parent.value is not None:
            plain = _ESCAPED_GLOB_CHARACTER.sub("", parent.value)
            if not any(character in plain for character in _GLOB_CHARACTERS):
                literal = _ESCAPED_GLOB_CHARACTER.sub(r"\1", parent.value)
                parent = replace(parent, value=literal, is_glob=False)
        parents.append(parent)
    return parents


def _with_suffix(argument: Argument, suffix: str) -> Argument:
    if argument.value is None:
        return argument
    return argument.derive(argument.value + (escape_glob(suffix) if argument.is_glob else suffix))


def _names_directory(argument: Argument) -> bool:
    """True when the text of a path can only name a directory."""
    value = argument.value
    return value is not None and (value.endswith("/") or posixpath.basename(value) in {".", ".."})


def _is_path_like(argument: Argument) -> bool:
    value = argument.value
    if not value or "://" in value:
        return False
    return argument.is_glob or "/" in value or value in {".", ".."}


def report_path_arguments(
    context: CommandContext,
    arguments: Sequence[Argument],
    rule: str,
    hides: Hides = Hides.CHANGES,
) -> None:
    """Report the arguments of a program without a model that look like paths, as reads.

    An argument looks like a path when it contains a slash, is `.` or `..`, or is a glob. The
    value of `--option=value` is checked in the same way. `hides` is what an argument with an
    unknown value can stand for: a change, unless the caller knows what the program does
    with its words.
    """
    for argument in arguments:
        if argument.value is None:
            context.unresolved(argument, hides)
            continue
        candidate = argument
        if argument.value.startswith("-"):
            _, separator, inline = argument.value.partition("=")
            if not separator:
                continue
            candidate = argument.derive(inline)
        if _is_path_like(candidate):
            context.effect(candidate, Effect.READ, rule)


def _unmodelled_option(
    context: CommandContext, command: str, option: str, hides: Hides = Hides.CHANGES
) -> None:
    context.opaque(f"unmodelled-option:{command}:{option}", hides)


# -- option parsing ---------------------------------------------------------------------------


@dataclass(frozen=True)
class _Options:
    """The options of one command.

    `flags` and `values` are the short option letters without and with a value. `long_flags`
    and `long_values` are the long option names without the dashes. A long flag can carry an
    inline value (`--color=auto`); the tables list a long option as a flag only when that
    value is not a path. `optional` and `long_optional` are the options whose value is
    optional: it is the rest of the word (`-w16`, `--width=16`), never the next word.
    """

    flags: str = ""
    values: str = ""
    long_flags: frozenset[str] = frozenset()
    long_values: frozenset[str] = frozenset()
    digits: bool = False
    optional: str = ""
    long_optional: frozenset[str] = frozenset()


def _options(
    flags: str = "",
    values: str = "",
    long_flags: str = "",
    long_values: str = "",
    *,
    digits: bool = False,
    optional: str = "",
    long_optional: str = "",
) -> _Options:
    return _Options(
        flags=flags,
        values=values,
        long_flags=frozenset(long_flags.split()),
        long_values=frozenset(long_values.split()),
        digits=digits,
        optional=optional,
        long_optional=frozenset(long_optional.split()),
    )


@dataclass
class _Parsed:
    """The options and operands of a command.

    `order` holds each option value with its option, and each operand with None, in the
    order of the command line.
    """

    flags: set[str] = field(default_factory=set)
    values: dict[str, list[Argument]] = field(default_factory=dict)
    operands: list[Argument] = field(default_factory=list)
    order: list[tuple[str | None, Argument]] = field(default_factory=list)

    def add_value(self, option: str, value: Argument) -> None:
        self.values.setdefault(option, []).append(value)
        self.order.append((option, value))

    def add_operands(self, operands: Sequence[Argument]) -> None:
        self.operands.extend(operands)
        self.order.extend((None, operand) for operand in operands)

    def has(self, *options: str) -> bool:
        return any(option in self.flags or option in self.values for option in options)

    def values_of(self, *options: str) -> list[Argument]:
        return [value for option in options for value in self.values.get(option, [])]


def _parse(
    context: CommandContext,
    command: str,
    arguments: Sequence[Argument],
    options: _Options,
    *,
    stop_at_operand: bool = False,
    operand_pattern: re.Pattern[str] | None = None,
    hides: Hides = Hides.CHANGES,
) -> _Parsed:
    """Split arguments into options and operands.

    An argument with an unknown value is reported and kept as an operand. An option that is
    not in `options` is reported. With `stop_at_operand`, everything from the first operand on
    is an operand, which is how commands that run another command read their arguments.

    An argument with an unknown value can be any option, also one that is not in `options`,
    and it can be several words. `hides` is what such an argument and an option that is not
    in `options` can stand for: `Hides.READS` only for a tool that reads and does nothing
    else, whatever its words are (see `_Simple.reads_only`).
    """
    parsed = _Parsed()
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        text = argument.value
        if text is None:
            context.unresolved(argument, hides)
        is_operand = (
            text is None
            or text == "-"
            or not text.startswith("-")
            or (operand_pattern is not None and operand_pattern.fullmatch(text) is not None)
        )
        if text is None or is_operand:
            parsed.add_operands([argument])
            if stop_at_operand:
                parsed.add_operands(arguments[index:])
                break
            continue
        if text == "--":
            parsed.add_operands(arguments[index:])
            break
        if text.startswith("--"):
            name, separator, inline = text[2:].partition("=")
            option = f"--{name}"
            if name in options.long_values:
                if separator:
                    parsed.add_value(option, argument.derive(inline))
                elif index < len(arguments):
                    parsed.add_value(option, arguments[index])
                    index += 1
            elif name in options.long_optional:
                if separator:
                    parsed.add_value(option, argument.derive(inline))
                else:
                    parsed.flags.add(option)
            elif name in options.long_flags:
                parsed.flags.add(option)
            else:
                _unmodelled_option(context, command, option, hides)
            continue
        if options.digits and text[1:].isdigit():
            continue
        position = 1
        while position < len(text):
            letter = text[position]
            position += 1
            option = f"-{letter}"
            if letter in options.values:
                attached = text[position:]
                if attached:
                    parsed.add_value(option, argument.derive(attached))
                elif index < len(arguments):
                    parsed.add_value(option, arguments[index])
                    index += 1
                break
            if letter in options.optional:
                attached = text[position:]
                if attached:
                    parsed.add_value(option, argument.derive(attached))
                else:
                    parsed.flags.add(option)
                break
            if letter in options.flags:
                parsed.flags.add(option)
            else:
                _unmodelled_option(context, command, option, hides)
    for value in (value for values in parsed.values.values() for value in values):
        context.unresolved(value, hides)
    return parsed


# -- table-driven models ----------------------------------------------------------------------


@dataclass(frozen=True)
class _Simple:
    """A command whose operands are paths that all get the same effect.

    `reads` and `writes` map an option to the rule suffix for the file its value names.
    `opaque_options` are options that make the effects depend on data the analyser cannot see.

    `reads_only` states that the tool reads and does nothing else, whatever its words are:
    no option of the GNU, BSD or BusyBox tool, in the table or not, writes, deletes, runs a
    program or sends, and every operand is read. A word with an unknown value, an option that
    is not in the table and an opaque option then stand only for reads.

    `response_files` states that an operand `@FILE` names a file of more options, as in GNU
    binutils: the tool reads FILE, and the options in it are not known. When FILE cannot be
    read, the word is the name of a file, so both paths are reads.
    """

    options: _Options
    effect: Effect | None = Effect.READ
    role: str = "file"
    skip: int = 0
    reads: Mapping[str, str] = field(default_factory=dict)
    writes: Mapping[str, str] = field(default_factory=dict)
    opaque_options: tuple[str, ...] = ()
    default_current_directory: bool = False
    plus_operands: bool = False
    dash_is_stdin: bool = True
    reads_only: bool = False
    response_files: bool = False

    def __post_init__(self) -> None:
        if self.reads_only and (self.writes or self.effect not in (Effect.READ, None)):
            raise ValueError("a tool that only reads has no write and no other effect")


def _run_simple(
    context: CommandContext, name: str, spec: _Simple, arguments: Sequence[Argument]
) -> None:
    hides = Hides.READS if spec.reads_only else Hides.CHANGES
    parsed = _parse(context, name, arguments, spec.options, hides=hides)
    for option in spec.opaque_options:
        if parsed.has(option):
            _unmodelled_option(context, name, option, hides)
    for option, role in spec.reads.items():
        for value in parsed.values_of(option):
            context.effect(value, Effect.READ, f"cmd.{name}.{role}")
    for option, role in spec.writes.items():
        for value in parsed.values_of(option):
            context.effect(value, Effect.WRITE, f"cmd.{name}.{role}")
    if spec.effect is None:
        return
    operands = parsed.operands[spec.skip :]
    if spec.plus_operands:
        operands = [
            operand
            for operand in operands
            if operand.value is None or not operand.value.startswith("+")
        ]
    if not operands and spec.default_current_directory:
        context.effect(Argument.literal("."), spec.effect, f"cmd.{name}.{spec.role}")
    for operand in operands:
        if spec.response_files and operand.value is not None and operand.value.startswith("@"):
            _unmodelled_option(context, name, "@file", hides)
            context.effect(operand.derive(operand.value[1:]), Effect.READ, f"cmd.{name}.options")
        if operand.value != "-" or not spec.dash_is_stdin:
            context.effect(operand, spec.effect, f"cmd.{name}.{spec.role}")


_CHECKSUM_OPTIONS = _options(
    "bctwz",
    "al",
    "binary check text tag zero ignore-missing quiet status strict warn",
    "algorithm length",
)

_CAT = _Simple(
    _options(
        "AbeEnstTuv",
        long_flags="show-all number-nonblank show-ends number squeeze-blank show-tabs "
        "show-nonprinting",
    ),
    reads_only=True,
)

_SIMPLE_MODELS: dict[str, _Simple] = {
    "tac": _Simple(_options("br", "s", "before regex", "separator"), reads_only=True),
    "head": _Simple(
        _options("qvz", "nc", "quiet silent verbose zero-terminated", "lines bytes", digits=True),
        reads_only=True,
    ),
    "tail": _Simple(
        _options(
            "fFqvzr",
            "ncs",
            "follow retry quiet silent verbose zero-terminated",
            "lines bytes pid sleep-interval max-unchanged-stats",
            digits=True,
        ),
        reads_only=True,
    ),
    "more": _Simple(
        _options("dflpcsu", "n", "silent logical no-pause print-over clean-print squeeze plain"),
        plus_operands=True,
    ),
    "less": _Simple(
        _options("aBcCdeEfFgGiIJKLmMnNqQrRsSuUVwWX", "bhjkoOpPtTxyz", "", "log-file LOG-FILE"),
        writes={"-o": "log", "-O": "log", "--log-file": "log", "--LOG-FILE": "log"},
        plus_operands=True,
    ),
    "wc": _Simple(
        _options("clmwL", "", "bytes chars lines words max-line-length", "files0-from total"),
        reads={"--files0-from": "name-list"},
        opaque_options=("--files0-from",),
        reads_only=True,
    ),
    "nl": _Simple(
        _options(
            "p",
            "bdfhilnsvw",
            "no-renumber",
            "body-numbering section-delimiter footer-numbering header-numbering line-increment "
            "join-blank-lines number-format number-separator starting-line-number number-width",
        ),
        reads_only=True,
    ),
    "cut": _Simple(
        _options(
            "nsz",
            "bcdf",
            "complement only-delimited zero-terminated",
            "bytes characters delimiter fields output-delimiter",
        ),
        reads_only=True,
    ),
    "sort": _Simple(
        _options(
            "bdfgiMhnRrVcCmsuz",
            "kotST",
            "ignore-leading-blanks dictionary-order ignore-case general-numeric-sort "
            "ignore-nonprinting month-sort human-numeric-sort numeric-sort random-sort reverse "
            "version-sort check merge stable unique zero-terminated debug",
            "key output field-separator buffer-size temporary-directory parallel batch-size "
            "sort files0-from random-source compress-program",
        ),
        reads={"--files0-from": "name-list", "--random-source": "random-source"},
        writes={"-o": "output", "--output": "output"},
        opaque_options=("--files0-from", "--compress-program"),
    ),
    "diff": _Simple(
        _options(
            "abBcdEeilNnpqrsTtuwyZ",
            "CDFILSUWxX",
            "brief report-identical-files side-by-side recursive new-file ignore-case "
            "ignore-all-space ignore-space-change ignore-blank-lines ignore-tab-expansion "
            "ignore-trailing-space text minimal strip-trailing-cr normal suppress-common-lines "
            "expand-tabs initial-tab show-c-function no-dereference unified context color "
            "ed rcs left-column speed-large-files",
            "label exclude exclude-from ignore-matching-lines width from-file to-file "
            "starting-file show-function-line tabsize",
        ),
        reads={
            "-X": "exclude-list",
            "--exclude-from": "exclude-list",
            "--from-file": "file",
            "--to-file": "file",
        },
        reads_only=True,
    ),
    "ls": _Simple(
        _options(
            "aAbBcCdfFgGhHiklLmnNopqQrRsStuUvxXZ1",
            "IwT",
            "all almost-all escape ignore-backups directory classify file-type full-time "
            "group-directories-first no-group human-readable si dereference-command-line "
            "dereference inode kibibytes numeric-uid-gid literal hide-control-chars "
            "show-control-chars quote-name reverse recursive size context color format "
            "indicator-style quoting-style sort time time-style hyperlink author zero",
            "block-size hide ignore tabsize width",
        ),
        role="path",
        default_current_directory=True,
        reads_only=True,
    ),
    "stat": _Simple(
        _options("Lft", "c", "dereference file-system terse", "format printf cached"),
        role="path",
        reads_only=True,
    ),
    "file": _Simple(
        _options(
            "bchikLNnprsSzZ0",
            "eFfmP",
            "brief checking-printout no-dereference mime mime-type mime-encoding keep-going "
            "dereference no-buffer no-pad preserve-date raw special-files uncompress print0 "
            "extension apple",
            "exclude separator files-from magic-file parameter",
        ),
        role="path",
        reads={
            "-f": "name-list",
            "--files-from": "name-list",
            "-m": "magic-file",
            "--magic-file": "magic-file",
        },
        opaque_options=("-f", "--files-from"),
    ),
    "du": _Simple(
        _options(
            "abcDhHkLlmPsSx0",
            "dBt",
            "all apparent-size bytes total dereference-args human-readable si summarize "
            "separate-dirs one-file-system dereference no-dereference count-links null time "
            "inodes",
            "max-depth block-size threshold exclude exclude-from time-style files0-from",
        ),
        role="path",
        reads={"--exclude-from": "exclude-list", "--files0-from": "name-list"},
        opaque_options=("--files0-from",),
        default_current_directory=True,
        reads_only=True,
    ),
    "rm": _Simple(
        _options(
            "dfiIrRv",
            "",
            "dir force interactive recursive verbose one-file-system no-preserve-root "
            "preserve-root",
        ),
        effect=Effect.DELETE,
        role="path",
        dash_is_stdin=False,
    ),
    "touch": _Simple(
        _options("acfhm", "drt", "no-create no-dereference", "date reference time"),
        effect=Effect.WRITE,
        role="path",
        reads={"-r": "reference", "--reference": "reference"},
        dash_is_stdin=False,
    ),
    "realpath": _Simple(
        _options(
            "eLmPqsz",
            "",
            "canonicalize-existing canonicalize-missing logical physical quiet strip "
            "no-symlinks zero",
            "relative-to relative-base",
        ),
        role="path",
        reads_only=True,
    ),
    "readlink": _Simple(
        _options(
            "efmnqsvz",
            "",
            "canonicalize canonicalize-existing canonicalize-missing no-newline quiet silent "
            "verbose zero",
        ),
        role="path",
        reads_only=True,
    ),
    "paste": _Simple(
        _options("sz", "d", "serial zero-terminated help version", "delimiters"), reads_only=True
    ),
    # GNU binutils. `-` is `--all`, so no operand is standard input.
    "strings": _Simple(
        _options(
            "adfowhvV",
            "ntesTU",
            "all data print-file-name include-all-whitespace help version",
            "bytes radix encoding output-separator target unicode",
            digits=True,
        ),
        reads_only=True,
        response_files=True,
    ),
    # procps-ng. The words name processes, users and fields, never files; a BSD option such
    # as `aux` is an operand without an effect.
    "ps": _Simple(
        _options(
            "AadeNcfFjlMyHwLmTVZ",
            "CGgpqstuUoO",
            "deselect context forest cumulative headers no-headers no-heading signames help "
            "info version",
            "Group group pid ppid quick-pid sid tty user User format cols columns width lines "
            "rows sort",
        ),
        effect=None,
        reads_only=True,
    ),
    # procps-ng. The operand is a pattern for the names of processes.
    "pgrep": _Simple(
        _options(
            "cfilanovwxLAHVh",
            "dgGOPstuUFr",
            "count full ignore-case list-name list-full newest oldest inverse lightweight exact "
            "logpidfile ignore-ancestors require-handler version help",
            "delimiter pgroup group older parent session terminal euid uid pidfile runstates ns "
            "nslist cgroup env",
        ),
        effect=None,
        reads={"-F": "pidfile", "--pidfile": "pidfile"},
        reads_only=True,
    ),
    # net-tools (netstat.c). It reads /proc and opens no file to write; it takes no operand.
    "netstat": _Simple(
        _options(
            "CFMacdeghilnNoprsStuUvVWw2fx64Z",
            "A",
            long_flags="version interfaces help route masquerade tcp sctp udp udplite raw unix "
            "l2cap rfcomm listening all timers continuous extend programs verbose statistics "
            "notrim wide numeric numeric-hosts numeric-ports numeric-users symbolic cache fib "
            "groups context",
            long_values="protocol",
        ),
        effect=None,
        reads_only=True,
    ),
    "date": _Simple(
        _options(
            "ujRI",
            "dfrs",
            "utc universal debug rfc-email iso-8601 rfc-3339",
            "date file reference set",
        ),
        effect=None,
        reads={"-f": "file", "--file": "file", "-r": "reference", "--reference": "reference"},
        # `-s` sets the clock of the system.
        opaque_options=("-s", "--set"),
    ),
}
for _checksum in (
    "md5sum",
    "sha1sum",
    "sha224sum",
    "sha256sum",
    "sha384sum",
    "sha512sum",
    "b2sum",
    "cksum",
    "shasum",
):
    # `-c` reads the files that a list names.
    _SIMPLE_MODELS[_checksum] = _Simple(
        _CHECKSUM_OPTIONS, opaque_options=("-c", "--check"), role="file", reads_only=True
    )

# Commands whose arguments name no files. Their arguments can have any value.
_PURE_COMMANDS = frozenset(
    {
        ":",
        "basename",
        "bg",
        "break",
        "clear",
        "continue",
        "dirname",
        "disown",
        "exit",
        "expr",
        "false",
        "fg",
        "hash",
        "id",
        "jobs",
        "logout",
        "nproc",
        "printenv",
        "pwd",
        "return",
        "seq",
        "set",
        "shift",
        "shopt",
        "sleep",
        "times",
        "tr",
        "true",
        "tty",
        "type",
        "ulimit",
        "umask",
        "uname",
        "wait",
        "which",
        "whoami",
        "yes",
    }
)


def _pure(context: CommandContext, arguments: Sequence[Argument]) -> None:
    del context, arguments


# -- commands that change the state of a process or of the system -----------------------------

_KILL_LISTS = frozenset({"-l", "-L", "--list", "--table"})
_KILL_SIGNAL_ZERO = (["-0"], ["-s", "0"], ["-n", "0"], ["--signal", "0"])


def _kill(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `kill`: it sends a signal, which changes the state of a process.

    The analysis has no footprint for a process, so a signal gives the reason `signal:kill`,
    which stands for a change. Two forms send no signal (the `kill` builtin of bash, kill(1)
    of procps-ng, kill(2)): `-l`, `-L`, `--list` or `--table` as the first word lists the
    names of signals, and the signal 0 only checks that the process exists.
    """
    words = [argument.value for argument in arguments]
    if words[:1] and words[0] in _KILL_LISTS:
        return
    if words[:1] in _KILL_SIGNAL_ZERO or words[:2] in _KILL_SIGNAL_ZERO:
        return
    context.opaque("signal:kill")


def _signals(name: str) -> CommandModel:
    """Model a command that sends a signal to the processes it selects: `pkill`, `killall`."""

    def model(context: CommandContext, arguments: Sequence[Argument]) -> None:
        del arguments
        context.opaque(f"signal:{name}")

    return model


# The `hostname` of Debian and of GNU inetutils.
_HOSTNAME_OPTIONS = _options(
    "adfAiIsyvVhb",
    "F",
    "alias aliases domain fqdn long all-fqdns ip-address ip-addresses all-ip-addresses short "
    "yp nis verbose version help boot",
    "file",
)


def _hostname(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `hostname`: with a name, `-F FILE` or `-b` it sets the name of the system."""
    parsed = _parse(context, "hostname", arguments, _HOSTNAME_OPTIONS)
    for value in parsed.values_of("-F", "--file"):
        context.effect(value, Effect.READ, "cmd.hostname.file")
    if parsed.operands or parsed.has("-F", "--file", "-b", "--boot"):
        context.opaque("hostname:set")


# The ldconfig of glibc (elf/ldconfig.c), with the options that argp adds.
_LDCONFIG_OPTIONS = _options(
    "pvNXnliV", "rCfc", "print-cache verbose ignore-aux-cache help usage version", "format"
)
_LDCONFIG_CACHE = "/etc/ld.so.cache"


def _ldconfig(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `ldconfig` of glibc.

    With `-p` it prints the cache, `-C CACHE` or /etc/ld.so.cache, and exits before it reads
    the configuration, builds the cache or links a library (glibc, elf/ldconfig.c). Before
    that it looks at each operand as a directory. Any other form can build the cache and
    update the links of the libraries in the configured directories, which gives the reason
    `ldconfig:cache`. `-r ROOT` reads the cache below ROOT, and `-l` links the operands; both
    are reported.
    """
    parsed = _parse(context, "ldconfig", arguments, _LDCONFIG_OPTIONS)
    if parsed.has("-V", "--version", "--help", "--usage"):
        return
    unmodelled = [option for option in ("-r", "-l") if parsed.has(option)]
    for option in unmodelled:
        _unmodelled_option(context, "ldconfig", option)
    if unmodelled:
        return
    if not parsed.has("-p", "--print-cache"):
        context.opaque("ldconfig:cache")
        return
    cache = parsed.values_of("-C")[-1:] or [Argument.literal(_LDCONFIG_CACHE)]
    context.effect(cache[0], Effect.READ, "cmd.ldconfig.cache")
    for operand in parsed.operands:
        context.effect(operand, Effect.READ, "cmd.ldconfig.directory")


# -- commands with a known output -------------------------------------------------------------


def _spelled_out(arguments: Sequence[Argument]) -> list[str] | None:
    """Return the words of a command when it spells every one of them out, or None."""
    words: list[str] = []
    for argument in arguments:
        if not argument.is_verbatim or argument.text is None:
            return None
        words.append(argument.text)
    return words


def _stdin_text(context: CommandContext) -> str | None:
    """Return the text on standard input when the command spells all of it out, or None."""
    stdin = context.stdin
    if stdin.kind is StdinKind.TEXT and stdin.content is not None and stdin.content.is_verbatim:
        return stdin.content.text
    return None


def _cat(context: CommandContext, arguments: Sequence[Argument]) -> None:
    _run_simple(context, "cat", _CAT, arguments)
    if all(argument.value == "-" for argument in arguments):
        text = _stdin_text(context)
        if text is not None:
            context.print_text(text)


def _echo(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `echo`: it names no file, and it prints its words.

    The output is reported only where bash, dash, zsh and the program `echo` print the same
    text: with no option but one `-n`, and with no backslash in a word.
    """
    words = _spelled_out(arguments)
    if words is None:
        return
    ending = "\n"
    if words and words[0] == "-n":
        ending = ""
        words = words[1:]
    if (words and words[0].startswith("-")) or any("\\" in word for word in words):
        return
    context.print_text(" ".join(words) + ending)


# The escapes of a `printf` format that every shell reads the same way.
_PRINTF_ESCAPES = {
    "\\": "\\",
    "a": "\a",
    "b": "\b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
}


def _printf_pieces(template: str) -> list[str | None] | None:
    """Split a `printf` format into its text and its `%s` places. A place is None.

    Returns None for a format with a part that this model does not read: a conversion other
    than `%s` and `%%`, or an escape that is not in `_PRINTF_ESCAPES`.
    """
    pieces: list[str | None] = []
    literal: list[str] = []
    position = 0
    while position < len(template):
        char = template[position]
        following = template[position + 1 : position + 2]
        if char == "\\":
            if following not in _PRINTF_ESCAPES:
                return None
            literal.append(_PRINTF_ESCAPES[following])
            position += 2
        elif char != "%":
            literal.append(char)
            position += 1
        elif following == "%":
            literal.append("%")
            position += 2
        elif following == "s":
            pieces.extend(["".join(literal), None])
            literal = []
            position += 2
        else:
            return None
    pieces.append("".join(literal))
    return pieces


def _printf_text(arguments: Sequence[Argument]) -> str | None:
    """Return what `printf` prints for a format and words that the command spells out."""
    words = _spelled_out(arguments)
    if not words or words[0].startswith("-"):
        return None
    pieces = _printf_pieces(words[0])
    if pieces is None:
        return None
    values = words[1:]
    places = sum(1 for piece in pieces if piece is None)
    output: list[str] = []
    # The format is used again as long as words are left. A place without a word is empty.
    while True:
        for piece in pieces:
            if piece is not None:
                output.append(piece)
            elif values:
                output.append(values.pop(0))
        if not values or not places:
            return "".join(output)


# -- text tools -------------------------------------------------------------------------------

_GREP_OPTIONS = _options(
    "EFGPivwxcLlqsobHhnRrTUZzIa",
    "efmABCdD",
    "extended-regexp fixed-strings basic-regexp perl-regexp ignore-case no-ignore-case "
    "invert-match word-regexp line-regexp count files-without-match files-with-matches quiet "
    "silent no-messages only-matching byte-offset with-filename no-filename line-number "
    "recursive dereference-recursive initial-tab null null-data text line-buffered color "
    "colour binary",
    "regexp file max-count after-context before-context context include exclude exclude-dir "
    "exclude-from directories devices binary-files label",
    digits=True,
)


def _grep(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `grep`. No option of GNU or BSD grep writes or runs anything: it only reads."""
    parsed = _parse(context, "grep", arguments, _GREP_OPTIONS, hides=Hides.READS)
    for value in parsed.values_of("-f", "--file", "--exclude-from"):
        context.effect(value, Effect.READ, "cmd.grep.pattern-file")
    operands = parsed.operands
    if not parsed.has("-e", "--regexp", "-f", "--file"):
        operands = operands[1:]
    for operand in operands:
        if operand.value != "-":
            context.effect(operand, Effect.READ, "cmd.grep.file")
    if not operands and parsed.has("-r", "-R", "--recursive", "--dereference-recursive"):
        context.effect(Argument.literal("."), Effect.READ, "cmd.grep.file")


_RIPGREP_OPTIONS = _options(
    "ivwxclnNHIFSsUuzLpPaoq",
    "efgtTABCmMjEr",
    "ignore-case smart-case case-sensitive invert-match word-regexp line-regexp count "
    "count-matches files-with-matches files-without-match line-number no-line-number "
    "with-filename no-filename fixed-strings hidden no-ignore no-ignore-vcs no-ignore-parent "
    "follow multiline multiline-dotall pcre2 text only-matching quiet json files no-heading "
    "heading vimgrep column trim stats null no-messages unrestricted search-zip no-config "
    "pretty glob-case-insensitive color colors",
    "regexp file glob iglob type type-not after-context before-context context max-count "
    "max-columns threads encoding replace max-depth max-filesize sort sortr path-separator "
    "ignore-file pre pre-glob",
)


def _ripgrep(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "rg", arguments, _RIPGREP_OPTIONS)
    if parsed.has("--pre"):
        _unmodelled_option(context, "rg", "--pre")
    for value in parsed.values_of("-f", "--file", "--ignore-file"):
        context.effect(value, Effect.READ, "cmd.rg.pattern-file")
    operands = parsed.operands
    if not parsed.has("-e", "--regexp", "-f", "--file", "--files"):
        operands = operands[1:]
    for operand in operands:
        if operand.value != "-":
            context.effect(operand, Effect.READ, "cmd.rg.file")
    if not operands and context.stdin.kind is StdinKind.INHERITED:
        context.effect(Argument.literal("."), Effect.READ, "cmd.rg.file")


_SED_OPTIONS = _options(
    "nErsuz",
    "efl",
    "quiet silent regexp-extended separate unbuffered null-data posix debug sandbox "
    "follow-symlinks",
    "expression file line-length",
)
_SED_IN_PLACE_SHORT = re.compile(r"-([nErsuz]*)i(.*)", re.DOTALL)
# GNU sed edits a file in place through a new file in the folder of the file: `mkostemp`
# makes `sed` and six letters or digits, and sed renames it over the file at the end.
_SED_TEMPORARY = Argument(value="sed??????", source="sed??????", is_glob=True)
_SED_ARGUMENT_FREE_COMMANDS = frozenset("dDgGhHlnNpPqQxz=")
_SED_SUBSTITUTE_FLAGS = frozenset("gpiImM0123456789 \t")


def _skip_delimited(text: str, position: int, delimiter: str, *, regex: bool) -> int:
    """Return the index after the next unescaped `delimiter`, or -1 when there is none.

    In a regular expression a delimiter inside a bracket expression does not end the section.
    """
    while position < len(text):
        char = text[position]
        if char == "\\":
            position += 2
            continue
        if regex and char == "[":
            closing = text.find("]", position + 2)
            if closing < 0:
                return -1
            position = closing + 1
            continue
        if char == delimiter:
            return position + 1
        position += 1
    return -1


def _skip_blanks(text: str, position: int) -> int:
    while position < len(text) and text[position] in " \t":
        position += 1
    return position


def _skip_digits(text: str, position: int) -> int:
    while position < len(text) and text[position].isdigit():
        position += 1
    return position


def _skip_sed_address(text: str, position: int) -> int:
    """Skip one sed address (a line number, `$` or a regular expression). -1 on a bad one."""
    if position >= len(text):
        return position
    char = text[position]
    if char.isdigit():
        position = _skip_digits(text, position)
        if position < len(text) and text[position] == "~":
            position = _skip_digits(text, position + 1)
        return position
    if char == "$":
        return position + 1
    if char == "/":
        position = _skip_delimited(text, position + 1, "/", regex=True)
    elif char == "\\" and position + 1 < len(text):
        position = _skip_delimited(text, position + 2, text[position + 1], regex=True)
    else:
        return position
    while 0 <= position < len(text) and text[position] in "IM":
        position += 1
    return position


def _skip_sed_addresses(text: str, position: int) -> int:
    position = _skip_sed_address(text, position)
    if position < 0:
        return -1
    position = _skip_blanks(text, position)
    if position < len(text) and text[position] == ",":
        position = _skip_blanks(text, position + 1)
        if position < len(text) and text[position] in "+~":
            position += 1
        position = _skip_sed_address(text, position)
        if position < 0:
            return -1
        position = _skip_blanks(text, position)
    while position < len(text) and text[position] in "! \t":
        position += 1
    return position


def _line_end(text: str, position: int) -> int:
    end = text.find("\n", position)
    return len(text) if end < 0 else end


def _sed_script_is_plain(script: str) -> bool:
    """True when no command of a sed script reads, writes or runs anything by itself.

    The commands `r`, `R`, `w`, `W` and `e`, and the `w` and `e` flags of `s`, name files or
    run programs. A script that has one of them, or that this scanner cannot read, is not
    plain.
    """
    position = 0
    while position < len(script):
        char = script[position]
        if char in " \t\n;{}":
            position += 1
            continue
        if char == "#":
            position = _line_end(script, position)
            continue
        position = _skip_sed_addresses(script, position)
        if position < 0 or position >= len(script):
            return False
        command = script[position]
        position += 1
        if command in "{}":
            continue
        if command in _SED_ARGUMENT_FREE_COMMANDS:
            position = _skip_digits(script, _skip_blanks(script, position))
        elif command in "sy":
            if position >= len(script):
                return False
            delimiter = script[position]
            position = _skip_delimited(script, position + 1, delimiter, regex=command == "s")
            if position < 0:
                return False
            position = _skip_delimited(script, position, delimiter, regex=False)
            if position < 0:
                return False
            while position < len(script) and script[position] not in ";\n}":
                if script[position] not in _SED_SUBSTITUTE_FLAGS:
                    return False
                position += 1
        elif command in "aic":
            position = _line_end(script, position)
            while position < len(script) and script[position - 1] == "\\":
                position = _line_end(script, position + 1)
        elif command in "btT:":
            while position < len(script) and script[position] not in ";\n":
                position += 1
        else:
            return False
    return True


def _sed(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `sed`. With `-i`, each file gets the effects of GNU sed.

    Sed writes the new content to a file with a name that the command does not give (see
    `_SED_TEMPORARY`), a pattern write and delete in the folder of the file. With a backup
    suffix, sed first renames the file to the backup: a delete of the file and a write of
    the backup. Then it renames the new file over the file: a write of the file.
    """
    in_place = False
    backup_suffix = ""
    remaining: list[Argument] = []
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        text = argument.value
        short = None if text is None else _SED_IN_PLACE_SHORT.fullmatch(text)
        if text is not None and (text == "--in-place" or text.startswith("--in-place=")):
            in_place = True
            backup_suffix = text.partition("=")[2]
        elif short is not None:
            in_place = True
            backup_suffix = short.group(2)
            if short.group(1):
                remaining.append(argument.derive(f"-{short.group(1)}"))
            # BSD sed takes the backup suffix as a separate word, and `-i ''` means no backup.
            if not backup_suffix and index < len(arguments) and arguments[index].value == "":
                index += 1
        else:
            remaining.append(argument)

    parsed = _parse(context, "sed", remaining, _SED_OPTIONS)
    scripts = parsed.values_of("-e", "--expression")
    operands = parsed.operands
    for script_file in parsed.values_of("-f", "--file"):
        context.effect(script_file, Effect.READ, "cmd.sed.script-file")
        context.opaque("sed:script-file")
    if not parsed.has("-e", "--expression", "-f", "--file"):
        scripts = operands[:1]
        operands = operands[1:]
    texts = [context.text(script) for script in scripts]
    if any(text is not None and not _sed_script_is_plain(text) for text in texts):
        context.opaque("sed:unmodelled-script")
    if "*" in backup_suffix or "/" in backup_suffix:
        _unmodelled_option(context, "sed", "-i")
        backup_suffix = ""
    for operand in operands:
        if operand.value == "-":
            continue
        context.effect(operand, Effect.READ, "cmd.sed.file")
        if in_place:
            temporary = _join(_folder_of(operand), _SED_TEMPORARY)
            context.effect(temporary, Effect.WRITE, "cmd.sed.temporary")
            if backup_suffix:
                backup = _with_suffix(operand, backup_suffix)
                context.effect(operand, Effect.DELETE, "cmd.sed.backup")
                context.effect(backup, Effect.WRITE, "cmd.sed.backup")
            context.effect(temporary, Effect.DELETE, "cmd.sed.temporary")
            context.effect(operand, Effect.WRITE, "cmd.sed.in-place")


_AWK_OPTIONS = _options("", "Fvf", "posix traditional", "field-separator assign file")
_AWK_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)
_AWK_REGEX_PRECEDERS = frozenset("(,{};~!&|=\n")
_AWK_EFFECT_WORDS = ("system", "getline", "@include", "@load")


def _awk_code(program: str) -> str | None:
    """Return an awk program without its string, regular expression and comment text.

    Returns None when a string or regular expression does not end. A slash starts a regular
    expression only where an operand can start; everywhere else it is a division and is kept.
    """
    code: list[str] = []
    previous = "\n"
    position = 0
    while position < len(program):
        char = program[position]
        if char == '"':
            position = _skip_delimited(program, position + 1, '"', regex=False)
            if position < 0:
                return None
            previous = '"'
            continue
        if char == "/" and previous in _AWK_REGEX_PRECEDERS:
            position = _skip_delimited(program, position + 1, "/", regex=True)
            if position < 0:
                return None
            previous = "/"
            continue
        if char == "#":
            position = _line_end(program, position)
            continue
        code.append(char)
        if char == "\n" or not char.isspace():
            previous = char
        position += 1
    return "".join(code)


def _awk_program_is_plain(program: str) -> bool:
    """True when an awk program has no redirection, pipe, `getline` or `system`.

    A `>` comparison counts as a redirection, because telling the two apart needs a full awk
    parser. Such a program is reported as not plain, which is the safe direction.
    """
    code = _awk_code(program)
    if code is None or any(word in code for word in _AWK_EFFECT_WORDS):
        return False
    code = code.replace("||", "").replace(">=", "")
    return ">" not in code and "|" not in code


def _awk(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "awk", arguments, _AWK_OPTIONS)
    operands = parsed.operands
    program_files = parsed.values_of("-f", "--file")
    for program_file in program_files:
        context.effect(program_file, Effect.READ, "cmd.awk.program-file")
        context.opaque("awk:program-file")
    if not program_files:
        program = context.text(operands[0]) if operands else None
        if program is not None and not _awk_program_is_plain(program):
            context.opaque("awk:unmodelled-program")
        operands = operands[1:]
    for operand in operands:
        if operand.value is not None and (
            operand.value == "-" or _AWK_ASSIGNMENT.fullmatch(operand.value)
        ):
            continue
        context.effect(operand, Effect.READ, "cmd.awk.file")


_JQ_OPTIONS = _options(
    "nrjaCMSsecRhV",
    "fL",
    "null-input raw-input slurp compact-output raw-output raw-output0 join-output ascii-output "
    "sort-keys color-output monochrome-output exit-status tab stream stream-errors seq "
    "unbuffered help version",
    "from-file indent",
)
_JQ_NAMED_VALUE_OPTIONS = frozenset({"--arg", "--argjson"})
_JQ_NAMED_FILE_OPTIONS = frozenset({"--slurpfile", "--rawfile"})
_JQ_POSITIONAL_OPTIONS = frozenset({"--args", "--jsonargs"})


def _jq(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `jq`. jq has no option or filter that writes a file or runs a program: it only
    reads its input, its data files and its modules.
    """
    remaining: list[Argument] = []
    operands_are_values = False
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        text = argument.value
        if text in _JQ_NAMED_VALUE_OPTIONS:
            index += 3
        elif text in _JQ_NAMED_FILE_OPTIONS:
            if index + 2 < len(arguments):
                context.effect(arguments[index + 2], Effect.READ, "cmd.jq.data-file")
            index += 3
        elif text in _JQ_POSITIONAL_OPTIONS:
            operands_are_values = True
            index += 1
        else:
            remaining.append(argument)
            index += 1

    parsed = _parse(context, "jq", remaining, _JQ_OPTIONS, hides=Hides.READS)
    operands = parsed.operands
    filter_files = parsed.values_of("-f", "--from-file")
    for filter_file in filter_files:
        context.effect(filter_file, Effect.READ, "cmd.jq.filter-file")
        context.opaque("jq:filter-file", Hides.READS)
    if not filter_files:
        program = operands[0].value if operands else None
        if program is not None and ("import " in program or "include " in program):
            context.opaque("jq:module-import", Hides.READS)
        operands = operands[1:]
    if operands_are_values:
        return
    for operand in operands:
        context.effect(operand, Effect.READ, "cmd.jq.file")


_UNIQ_OPTIONS = _options(
    "cdDiuz",
    "fsw",
    "count repeated all-repeated ignore-case unique zero-terminated group",
    "skip-fields skip-chars check-chars",
)


def _uniq(context: CommandContext, arguments: Sequence[Argument]) -> None:
    operands = _parse(context, "uniq", arguments, _UNIQ_OPTIONS).operands
    if operands and operands[0].value != "-":
        context.effect(operands[0], Effect.READ, "cmd.uniq.file")
    if len(operands) > 1 and operands[1].value != "-":
        context.effect(operands[1], Effect.WRITE, "cmd.uniq.output")


_CMP_OPTIONS = _options("bls", "in", "print-bytes verbose quiet silent", "ignore-initial bytes")


def _cmp(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `cmp`, which only reads."""
    operands = _parse(context, "cmp", arguments, _CMP_OPTIONS, hides=Hides.READS).operands
    for operand in operands[:2]:
        if operand.value != "-":
            context.effect(operand, Effect.READ, "cmd.cmp.file")


_OD_OPTIONS = _options(
    "abcdfilosxv",
    "AjNSt",
    "output-duplicates traditional help version",
    "address-radix endian skip-bytes read-bytes format",
    optional="w",
    long_optional="strings width",
)
# An offset in the old forms of `od`: octal, decimal with a dot, or hexadecimal with `0x`,
# each with an optional `b` or `B` for blocks.
_OD_OFFSET = re.compile(r"\+?(?:0[xX][0-9a-fA-F]+|[0-9]+\.?)[bB]?")


def _od(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `od`, which only reads its files.

    The old forms of GNU `od` take an offset where a file can stand: `od FILE [+]OFFSET`, a
    lone operand that starts with `+`, and with `--traditional` an offset and a label in
    place of the file (GNU coreutils, `od` invocation). An operand that one of these forms
    can read as an offset gives the reason `od:offset-or-file` and is not taken as a file.
    """
    parsed = _parse(context, "od", arguments, _OD_OPTIONS, hides=Hides.READS)
    traditional = parsed.has("--traditional")
    for position, operand in enumerate(parsed.operands):
        value = operand.value
        if value == "-":
            continue
        if (
            value is not None
            and _OD_OFFSET.fullmatch(value) is not None
            and (position > 0 or value.startswith("+") or traditional)
        ):
            context.opaque("od:offset-or-file", Hides.READS)
            continue
        context.effect(operand, Effect.READ, "cmd.od.file")


# The options of `xxd` (the manual of xxd in Vim). xxd knows an option by the first two
# characters of its word, so `-c 8`, `-cols 8` and `-c8` are one option; it reads `--name` as
# `-name`. These tables hold the spellings of the manual and nothing more.
_XXD_FLAGS = frozenset(
    {
        *("-a", "-autoskip", "-b", "-bits", "-C", "-capitalize", "-E", "-EBCDIC", "-e"),
        *("-i", "-include", "-p", "-ps", "-postscript", "-plain", "-r", "-revert"),
        *("-u", "-uppercase", "-d", "-decimal"),
    }
)
_XXD_VALUES = frozenset(
    {"-c", "-cols", "-g", "-groupsize", "-l", "-len", "-n", "-name", "-o", "-offset", "-s"}
    | {"-seek", "-R"}
)
# The options whose value can follow the letter in one word: a number, as in `-c8`.
_XXD_ATTACHED = re.compile(r"-[cglos][+-]?(?:0[xX][0-9a-fA-F]+|[0-9]+)")
# Options that print a text and end xxd before it opens a file.
_XXD_EXITS = frozenset({"-h", "-help", "-v", "-version"})


def _xxd(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `xxd [options] [infile [outfile]]`: it reads `infile` and writes `outfile`.

    `-` as either operand is standard input or output. With `-r` xxd writes `outfile` in
    place without cutting it short, which is a write too. An option that is not in the
    tables is reported, and the operands are then not known.
    """
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        text = argument.value
        if text is None or text == "-" or not text.startswith("-"):
            break
        index += 1
        if text == "--":
            break
        word = text[1:] if text.startswith("--") else text
        if word in _XXD_EXITS:
            return
        if word in _XXD_FLAGS or _XXD_ATTACHED.fullmatch(word):
            continue
        if word in _XXD_VALUES and index < len(arguments):
            context.unresolved(arguments[index])
            index += 1
            continue
        _unmodelled_option(context, "xxd", text)
        return
    operands = arguments[index:]
    if len(operands) > 2:
        # xxd stops with its usage.
        return
    for position, operand in enumerate(operands):
        if operand.value is None and operand.can_split:
            # The word can be both operands or none, so each place is not known.
            context.unresolved(operand)
        if operand.value == "-":
            continue
        if position == 0:
            context.effect(operand, Effect.READ, "cmd.xxd.input")
        else:
            context.effect(operand, Effect.WRITE, "cmd.xxd.output")


_TEE_OPTIONS = _options("aip", "", "append ignore-interrupts output-error")


def _tee(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "tee", arguments, _TEE_OPTIONS)
    appends = parsed.has("-a", "--append")
    rule = "cmd.tee.append" if appends else "cmd.tee.file"
    text = _stdin_text(context)
    for operand in parsed.operands:
        if operand.value != "-":
            context.effect(operand, Effect.WRITE, rule)
            if text is not None and not appends:
                context.write_text(operand, text)
    if text is not None and all(operand.value != "-" for operand in parsed.operands):
        context.print_text(text)


# -- file management --------------------------------------------------------------------------

_COPY_OPTIONS = _options(
    "abdfHiLlnPpRrsTuvxZ",
    "tS",
    "archive force interactive link dereference no-dereference no-clobber preserve "
    "no-preserve parents recursive symbolic-link no-target-directory update verbose "
    "one-file-system backup reflink sparse strip-trailing-slashes attributes-only "
    "remove-destination debug",
    "target-directory suffix",
)
_MOVE_OPTIONS = _options(
    "bfinTuvZ",
    "tS",
    "force interactive no-clobber no-target-directory update verbose backup "
    "strip-trailing-slashes debug",
    "target-directory suffix",
)


def _transfer(
    context: CommandContext,
    arguments: Sequence[Argument],
    *,
    name: str,
    options: _Options,
    source_effect: Effect,
) -> None:
    """Model `cp` and `mv`.

    With one source and a destination that is not written as a directory, the destination
    operand itself is reported. When that operand is an existing directory the file lands
    inside it; the command line does not say which case applies.
    """
    parsed = _parse(context, name, arguments, options)
    if parsed.has("--parents"):
        _unmodelled_option(context, name, "--parents")
    targets = parsed.values_of("-t", "--target-directory")
    operands = parsed.operands
    if targets:
        sources, destination = operands, targets[-1]
    elif len(operands) >= 2:
        sources, destination = operands[:-1], operands[-1]
    else:
        return
    for source in sources:
        context.effect(source, source_effect, f"cmd.{name}.source")
    if targets or len(sources) > 1 or _names_directory(destination):
        for source in sources:
            context.effect(_join(destination, _base_name(source)), Effect.WRITE, f"cmd.{name}.dest")
    else:
        context.effect(destination, Effect.WRITE, f"cmd.{name}.dest")


def _cp(context: CommandContext, arguments: Sequence[Argument]) -> None:
    _transfer(context, arguments, name="cp", options=_COPY_OPTIONS, source_effect=Effect.READ)


def _mv(context: CommandContext, arguments: Sequence[Argument]) -> None:
    _transfer(context, arguments, name="mv", options=_MOVE_OPTIONS, source_effect=Effect.DELETE)


_MKDIR_OPTIONS = _options("pvZ", "m", "parents verbose", "mode context")


def _mkdir(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `mkdir`. With `-p`, a directory above an operand is made when it is missing.

    Which of them are missing is not known, so each directory above that the operand names
    gets a write (see `_parents`). The analyser drops the writes of `/` and of the working
    directory, which exist.
    """
    parsed = _parse(context, "mkdir", arguments, _MKDIR_OPTIONS)
    makes_parents = parsed.has("-p", "--parents")
    for operand in parsed.operands:
        if makes_parents:
            for parent in _parents(operand):
                context.effect(parent, Effect.WRITE, "cmd.mkdir.parent")
        context.effect(operand, Effect.WRITE, "cmd.mkdir.path")


_RMDIR_OPTIONS = _options("pv", "", "parents verbose ignore-fail-on-non-empty")
# The last part of a directory that `rmdir` can never remove: the root, `.` and `..`.
_NOT_REMOVABLE = frozenset({"", ".", ".."})


def _rmdir(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `rmdir`. With `-p`, the directories above an operand go next, from the bottom.

    Which of them are empty is not known, so each one gets a delete, up to the first that
    `rmdir` can never remove (`/`, `.` or `..`): there it stops, as it does at any failure.
    """
    parsed = _parse(context, "rmdir", arguments, _RMDIR_OPTIONS)
    removes_parents = parsed.has("-p", "--parents")
    for operand in parsed.operands:
        context.effect(operand, Effect.DELETE, "cmd.rmdir.path")
        if not removes_parents:
            continue
        for parent in reversed(_parents(operand)):
            if parent.value is None or posixpath.basename(parent.value) in _NOT_REMOVABLE:
                break
            context.effect(parent, Effect.DELETE, "cmd.rmdir.parent")


_LN_OPTIONS = _options(
    "bfinLPrsTv",
    "tS",
    "backup force interactive no-dereference logical physical relative symbolic "
    "no-target-directory verbose",
    "target-directory suffix",
)


def _ln(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "ln", arguments, _LN_OPTIONS)
    targets = parsed.values_of("-t", "--target-directory")
    operands = parsed.operands
    if not operands:
        return
    if targets:
        links = [_join(targets[-1], _base_name(operand)) for operand in operands]
    elif len(operands) == 1:
        links = [_base_name(operands[0])]
    elif len(operands) == 2 and not _names_directory(operands[1]):
        links = [operands[1]]
    else:
        links = [_join(operands[-1], _base_name(operand)) for operand in operands[:-1]]
    for link in links:
        context.effect(link, Effect.WRITE, "cmd.ln.link")


_CHMOD_OPTIONS = _options(
    "cfhRv",
    "",
    "changes silent quiet verbose recursive preserve-root no-preserve-root no-dereference",
    "reference",
)
_CHMOD_MODE = re.compile(r"-[rwxXstugo,+=-]+")


def _change_attributes(context: CommandContext, arguments: Sequence[Argument], name: str) -> None:
    """Model `chmod`, `chown` and `chgrp`: the first operand is the mode or the owner."""
    parsed = _parse(context, name, arguments, _CHMOD_OPTIONS, operand_pattern=_CHMOD_MODE)
    references = parsed.values_of("--reference")
    for reference in references:
        context.effect(reference, Effect.READ, f"cmd.{name}.reference")
    paths = parsed.operands if references else parsed.operands[1:]
    for path in paths:
        context.effect(path, Effect.WRITE, f"cmd.{name}.path")


def _chmod(context: CommandContext, arguments: Sequence[Argument]) -> None:
    _change_attributes(context, arguments, "chmod")


def _chown(context: CommandContext, arguments: Sequence[Argument]) -> None:
    _change_attributes(context, arguments, "chown")


_FIND_GLOBAL_OPTIONS = frozenset({"-H", "-L", "-P"})
_FIND_EXEC_ACTIONS = frozenset({"-exec", "-execdir", "-ok", "-okdir"})
_FIND_OUTPUT_ACTIONS = frozenset({"-fprint", "-fprint0", "-fls"})
# After one of these, a test in front of it does not have to hold for the paths that reach
# a later action.
_FIND_ALTERNATIVES = frozenset({",", "-o", "-or"})
_FIND_NEGATIONS = frozenset({"!", "-not"})
# Actions that print something else than the paths `-print` and `-print0` print.
_FIND_OTHER_OUTPUT = frozenset({"-ls", "-printf"})
_FIND_PLACEHOLDER = "{}"
_FIND_REFERENCE_TESTS = frozenset({"-newer", "-anewer", "-cnewer", "-samefile"})
_FIND_NEWER_FILE = re.compile(r"-newer[aBcm][aBcm]")
_FIND_NEWER_TIME = re.compile(r"-newer[aBcm]t")
_FIND_VALUE_PRIMARIES = frozenset(
    {
        "-amin",
        "-atime",
        "-cmin",
        "-context",
        "-ctime",
        "-fstype",
        "-gid",
        "-group",
        "-ilname",
        "-iname",
        "-inum",
        "-ipath",
        "-iregex",
        "-iwholename",
        "-links",
        "-lname",
        "-maxdepth",
        "-mindepth",
        "-mmin",
        "-mtime",
        "-name",
        "-path",
        "-perm",
        "-printf",
        "-regex",
        "-regextype",
        "-size",
        "-type",
        "-uid",
        "-used",
        "-user",
        "-wholename",
        "-xtype",
    }
)
_FIND_PLAIN_PRIMARIES = frozenset(
    {
        "!",
        "(",
        ")",
        ",",
        "-a",
        "-and",
        "-d",
        "-daystart",
        "-depth",
        "-empty",
        "-executable",
        "-false",
        "-follow",
        "-ignore_readdir_race",
        "-ls",
        "-mount",
        "-nogroup",
        "-noignore_readdir_race",
        "-noleaf",
        "-not",
        "-nouser",
        "-nowarn",
        "-o",
        "-or",
        "-print",
        "-print0",
        "-prune",
        "-quit",
        "-readable",
        "-true",
        "-warn",
        "-writable",
        "-xdev",
    }
)


def _tree_pattern(root: Argument) -> Argument:
    """Return the pattern `root/**`, which stands for `root` and every path below it."""
    if root.value is None:
        return root
    base = root.value if root.is_glob else escape_glob(root.value)
    return Argument(value=posixpath.join(base, "**"), source=root.source, is_glob=True)


def _find_targets(root: Argument, name: Argument | None) -> list[Argument]:
    """Return patterns for the paths under `root` that reach an action of `find`.

    `name` is the pattern of a `-name` test that every such path passed. The result is then
    `root/**/name`, and `root` itself when its own name matches. Without `name`, or when the
    narrower pattern cannot be stated, the result is `root/**`.
    """
    pattern = None if name is None else name.value
    # `find` and the users of a pattern read `*` and `?` in the same way. They do not agree
    # on each form of a bracket expression and of a backslash.
    if root.value is None or root.is_glob or not pattern or any(c in pattern for c in "/[\\"):
        return [_tree_pattern(root)]
    below = posixpath.join(escape_glob(root.value), "**", pattern)
    targets = [Argument(value=below, source=root.source, is_glob=True)]
    own_name = posixpath.basename(root.value.rstrip("/")) or root.value
    if fnmatch.fnmatchcase(own_name, pattern):
        targets.append(root)
    return targets


def _find_exec_end(arguments: Sequence[Argument], start: int) -> int | None:
    """Return the index of the `;` or `+` that ends the command of `-exec`, or None."""
    for index in range(start, len(arguments)):
        text = arguments[index].value
        follows_placeholder = index > start and arguments[index - 1].value == _FIND_PLACEHOLDER
        if text == ";" or (text == "+" and follows_placeholder):
            return index
    return None


def _find_exec(
    context: CommandContext, words: Sequence[Argument], targets: Sequence[Argument]
) -> None:
    """Analyse the command of `find -exec`, in which `{}` stands for each path that is found."""
    values = [word.value for word in words]
    is_inside_word = any(
        value is not None and value != _FIND_PLACEHOLDER and _FIND_PLACEHOLDER in value
        for value in values
    )
    if is_inside_word:
        # `{}` inside a longer word gives a path that is not one of the paths found.
        context.opaque("find:-exec")
        return
    if _FIND_PLACEHOLDER not in values:
        context.run_argv(words)
        return
    for target in targets:
        path = target.as_matched(_FIND_PLACEHOLDER)
        context.run_argv([path if word.value == _FIND_PLACEHOLDER else word for word in words])


def _find(context: CommandContext, arguments: Sequence[Argument]) -> None:
    index = 0
    roots: list[Argument] = []
    while index < len(arguments):
        text = arguments[index].value
        if text in _FIND_GLOBAL_OPTIONS:
            index += 1
        elif text == "-D":
            index += 2
        elif text is not None and (text in {"(", ")", "!"} or text.startswith("-")):
            break
        else:
            roots.append(arguments[index])
            index += 1
    if not roots:
        roots = [Argument.literal(".")]
    for root in roots:
        context.effect(root, Effect.READ, "cmd.find.root")

    # `name` is the pattern of a `-name` test that every path passed which reaches the current
    # point of the expression. It narrows the paths of the next action.
    name: Argument | None = None
    is_negated = False
    has_alternatives = False
    printed: list[Argument] = []
    terminators: set[bool] = set()
    prints_only_paths = True

    def targets() -> list[Argument]:
        return [target for root in roots for target in _find_targets(root, name)]

    while index < len(arguments):
        argument = arguments[index]
        text = argument.value
        index += 1
        negates, is_negated = is_negated, text in _FIND_NEGATIONS
        if text is None:
            # The word can be an operator, so the tests in front of it can be optional.
            context.unresolved(argument)
            name = None
            has_alternatives = True
            prints_only_paths = False
        elif text in _FIND_ALTERNATIVES or text == ")":
            name = None
            has_alternatives = has_alternatives or text in _FIND_ALTERNATIVES
        elif text in {"-print", "-print0"}:
            printed.extend(targets())
            terminators.add(text == "-print0")
        elif text == "-delete":
            prints_only_paths = False
            for target in targets():
                context.effect(target, Effect.DELETE, "cmd.find.delete")
        elif text in _FIND_EXEC_ACTIONS:
            prints_only_paths = False
            end = _find_exec_end(arguments, index)
            if text == "-exec" and end is not None:
                _find_exec(context, arguments[index:end], targets())
            else:
                context.opaque("find:-exec")
            index = len(arguments) if end is None else end + 1
        elif text in _FIND_OUTPUT_ACTIONS or text == "-fprintf":
            prints_only_paths = False
            if index < len(arguments):
                context.effect(arguments[index], Effect.WRITE, "cmd.find.output")
            index += 2 if text == "-fprintf" else 1
        elif text in _FIND_REFERENCE_TESTS or _FIND_NEWER_FILE.fullmatch(text):
            if index < len(arguments):
                context.effect(arguments[index], Effect.READ, "cmd.find.reference")
            index += 1
        elif text in _FIND_VALUE_PRIMARIES or _FIND_NEWER_TIME.fullmatch(text):
            value = arguments[index] if index < len(arguments) else None
            if value is not None:
                context.unresolved(value)
            if text == "-name" and name is None and not negates and value is not None:
                name = None if value.text is None or value.is_glob else value
            prints_only_paths = prints_only_paths and text not in _FIND_OTHER_OUTPUT
            index += 1
        elif text not in _FIND_PLAIN_PRIMARIES:
            _unmodelled_option(context, "find", text)
            prints_only_paths = False
        elif text in _FIND_OTHER_OUTPUT:
            prints_only_paths = False

    if prints_only_paths and len(terminators) <= 1:
        if not terminators:
            # Without an action, `find` prints each path for which the whole expression holds.
            name = None if has_alternatives else name
            printed = targets()
        context.print_paths(PathList(tuple(printed), is_null_terminated=True in terminators))


# -- temporary files --------------------------------------------------------------------------

_MKTEMP_OPTIONS = _options(
    "dqut", "p", "directory quiet dry-run help version", "suffix", long_optional="tmpdir"
)
# The template of GNU mktemp when the command gives none.
_MKTEMP_TEMPLATE = "tmp.XXXXXXXXXX"
# The last run of `X` in a template, and the rest of its last part.
_MKTEMP_RUN = re.compile(r"(X+)([^X/]*)$")
_MKTEMP_LEAST_RUN = 3


def _as_pattern(argument: Argument) -> str:
    """Return the text of a known argument as a pattern."""
    assert argument.value is not None
    return argument.value if argument.is_glob else escape_glob(argument.value)


def _mktemp(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `mktemp` (GNU coreutils): it makes a file, or a directory with `-d`.

    mktemp replaces the last run of `X` in its template with as many letters and digits,
    and prints the path. The path is reported as a pattern with a `?` for each `X`. Without
    a template the template is `tmp.XXXXXXXXXX` in the directory of temporary files. With
    `-p DIR`, `--tmpdir[=DIR]` or `-t`, the template is a name in DIR or, without DIR, in
    the directory of temporary files. `-u` makes nothing.

    mktemp fails and makes nothing for a template whose last part has fewer than three `X`
    in its last run, for `--suffix` with a template that does not end in `X`, for an
    absolute template in a directory, for `-t` with a slash in the template, and for more
    than one template.
    """
    parsed = _parse(context, "mktemp", arguments, _MKTEMP_OPTIONS)
    if parsed.has("--help", "--version") or len(parsed.operands) > 1:
        return
    template = parsed.operands[0] if parsed.operands else Argument.literal(_MKTEMP_TEMPLATE)
    directories = [value for value in parsed.values_of("-p", "--tmpdir") if value.value != ""]
    in_directory = not parsed.operands or parsed.has("-t", "-p", "--tmpdir")
    suffixes = parsed.values_of("--suffix")
    if any(part.value is None for part in (template, *directories[-1:], *suffixes[-1:])):
        # `_parse` reported each part that is not known: the place of the path is not known.
        return
    name = _as_pattern(template)
    suffix = _as_pattern(suffixes[-1]) if suffixes else ""
    run = _MKTEMP_RUN.search(name)
    if (
        run is None
        or len(run.group(1)) < _MKTEMP_LEAST_RUN
        or (suffix and run.group(2))
        or "/" in suffix
        or (in_directory and name.startswith("/"))
        or (parsed.has("-t") and "/" in name)
    ):
        return
    name = name[: run.start(1)] + "?" * len(run.group(1)) + run.group(2) + suffix
    if in_directory:
        directory = _as_pattern(directories[-1]) if directories else TEMPORARY_DIRECTORY
        name = posixpath.join(directory, name)
    created = Argument(value=name, source="mktemp", is_glob=True)
    if not parsed.has("-u", "--dry-run"):
        if parsed.has("-d", "--directory"):
            context.effect(created, Effect.WRITE, "cmd.mktemp.directory")
        else:
            context.effect(created, Effect.WRITE, "cmd.mktemp.file")
    context.print_path(created)


# -- compilers --------------------------------------------------------------------------------

# The GCC driver under its names `gcc`, `cc`, `g++` and `c++`, from the GCC manual: Overall
# Options, Options for Linking, Directory Options, Preprocessor Options, and `TMPDIR` in
# Environment Variables. Each table holds the options that the model follows and nothing more.
_GCC_FLAGS = frozenset(
    {
        *("-c", "-S", "-E", "-v", "-w", "-s", "-pipe", "-ansi", "-pedantic", "-pedantic-errors"),
        *("-static", "-static-libgcc", "-shared", "-pthread", "-pie", "-no-pie", "-rdynamic"),
        *("-fsyntax-only", "-fanalyzer", "-fPIC", "-fpic", "-fPIE", "-fpie", "-fwrapv"),
        *("-fno-strict-aliasing", "-fno-common", "-fno-omit-frame-pointer", "-fopenmp"),
        *("-m32", "-m64"),
    }
)
# Options of the optimiser, of debug output, of the language, of the target and of
# warnings. A `-W` option controls diagnostics, except `-Wa,`, `-Wl,` and `-Wp,`, which pass
# options to the assembler, the linker and the preprocessor.
_GCC_PLAIN = re.compile(
    r"-(O[0-3sgz]?|Ofast|g(gdb|dwarf(-[2-5])?)?[0-3]?|(std|march|mtune|mcpu)=.+|W(?![alp],).*)"
)
# Options that print a text and compile nothing.
_GCC_INFO = frozenset(
    {
        *("--version", "--help", "-###", "-dumpversion", "-dumpfullversion", "-dumpmachine"),
        *("-dumpspecs", "-print-search-dirs", "-print-libgcc-file-name", "-print-multiarch"),
        *("-print-multi-directory", "-print-multi-lib", "-print-sysroot"),
    }
)
_GCC_INFO_PREFIXES = ("-print-file-name=", "-print-prog-name=")
# Options with a value in the same word or in the next one.
_GCC_VALUE_OPTIONS = frozenset({"-o", "-x", "-D", "-U", "-I", "-L", "-l"})
# Options with a value in the next word: a directory of the search path, or a file to read.
_GCC_SEARCH_OPTIONS = frozenset({"-isystem", "-iquote", "-idirafter"})
_GCC_READ_OPTIONS = frozenset({"-include", "-imacros"})
# Options of the linker after `-Wl,`, from the manual of GNU ld; `-z` takes a keyword.
_GCC_LINKER_FLAGS = frozenset(
    {"-Bstatic", "-Bdynamic", "--as-needed", "--no-as-needed", "--no-undefined", "--gc-sections"}
    | {"-O1", "--start-group", "--end-group", "-s", "--strip-all", "--export-dynamic"}
)
_GCC_LINKER_KEYWORDS = frozenset({"relro", "norelro", "now", "lazy", "noexecstack", "defs"})
_GCC_SOURCE_SUFFIXES = frozenset(
    {".c", ".i", ".ii", ".cc", ".cp", ".cxx", ".cpp", ".CPP", ".c++", ".C", ".s", ".S", ".sx"}
    | {".m", ".mi", ".mm", ".M", ".mii"}
)
_GCC_HEADER_SUFFIXES = frozenset({".h", ".hh", ".H", ".hp", ".hxx", ".hpp", ".HPP", ".h++", ".tcc"})
_GCC_SOURCE_LANGUAGES = frozenset(
    {"c", "c++", "assembler", "assembler-with-cpp", "cpp-output", "c++-cpp-output"}
    | {"objective-c", "objective-c++"}
)
_GCC_HEADER_LANGUAGES = frozenset({"c-header", "c++-header"})
# The temporary files of the driver and of the programs it runs: `cc` and six letters in
# the directory of temporary files, then a suffix.
_GCC_TEMPORARY = Argument(
    value=escape_glob(TEMPORARY_DIRECTORY) + "/cc*", source="gcc-temporary", is_glob=True
)


class _GccInput(Enum):
    SOURCE = "source"
    HEADER = "header"
    LINKER = "linker"


def _gcc_input_kind(name: str, language: str | None) -> _GccInput | None:
    """Return what GCC does with an input file, or None for a language the model does not know.

    `language` is the value of the last `-x`, or None for `-x none` and for no `-x`. Without
    a language, the suffix decides, and a file without a known suffix goes to the linker.
    """
    if language is None:
        suffix = posixpath.splitext(name)[1]
        if suffix in _GCC_SOURCE_SUFFIXES:
            return _GccInput.SOURCE
        if suffix in _GCC_HEADER_SUFFIXES:
            return _GccInput.HEADER
        return _GccInput.LINKER
    if language in _GCC_SOURCE_LANGUAGES:
        return _GccInput.SOURCE
    if language in _GCC_HEADER_LANGUAGES:
        return _GccInput.HEADER
    return None


def _gcc_linker_options(context: CommandContext, text: str) -> None:
    """Check the linker options of `-Wl,A,B,...`. Report each that is not in the tables."""
    words = text.split(",")[1:]
    index = 0
    while index < len(words):
        word = words[index]
        index += 1
        if word in _GCC_LINKER_FLAGS:
            continue
        if word == "-z" and index < len(words) and words[index] in _GCC_LINKER_KEYWORDS:
            index += 1
            continue
        if word in {"-rpath", "-rpath-link"} and index < len(words):
            # A directory that the program or the linker searches later; no file of the
            # command.
            index += 1
            continue
        # The words after an option that the model does not know can be its values.
        _unmodelled_option(context, "gcc", f"-Wl,{word}")
        return


def _gcc(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model the GCC driver: it reads its inputs and writes its output and temporary files.

    Each word that is not an option is an input file. `-x LANGUAGE` sets the language of
    the inputs after it, and the suffix sets it without `-x`: a source is compiled, a header
    becomes a precompiled header (`gcc:precompiled-header`), and any other file goes to the
    linker. `-` is a source on standard input.

    The first of `-E`, `-S` and `-c` stops the driver after the preprocessor, the compiler
    or the assembler, and `-fsyntax-only` after the check of the sources. The output is the
    value of `-o`; without `-o` it is standard output for `-E`, `SOURCE.s` and `SOURCE.o` in
    the working directory for `-S` and `-c`, and `a.out` for a link; `-E -o -` writes to
    standard output, and `-o -` in another stage is reported. `-o` with several
    sources and one of these stages makes GCC fail, and so does an option without its
    value at the end of the command. The assembler and the linker remove an
    output that exists before they write it, so their outputs are a delete and a write.

    A run that assembles or links makes temporary files in the directory of temporary files
    and removes them again: the pattern `/tmp/cc*`. The headers and libraries that the
    driver finds in its search path are not on the command line: they give the reason
    `gcc:search-path`, which stands for reads. An option that prints a text compiles
    nothing. An option that is not in the tables is reported.
    """
    inputs: list[tuple[Argument, _GccInput]] = []
    outputs: list[Argument] = []
    stages: set[str] = set()
    language: str | None = None
    prints = False
    has_unknown_word = False
    index = 0
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        text = argument.value
        if text is None:
            # The word can be any option, also `-o FILE`, an input, or several words.
            context.unresolved(argument)
            has_unknown_word = True
            continue
        if text == "-" or not text.startswith("-"):
            if text.startswith("@"):
                _unmodelled_option(context, "gcc", "@file")
                continue
            kind = _gcc_input_kind(text, language)
            if kind is None:
                _unmodelled_option(context, "gcc", f"-x {language}")
                continue
            inputs.append((argument, kind))
            continue
        if text in _GCC_INFO or text.startswith(_GCC_INFO_PREFIXES):
            prints = True
            continue
        if text[:2] in _GCC_VALUE_OPTIONS:
            option = text[:2]
            if len(text) > 2:
                value = argument.derive(text[2:])
            elif index < len(arguments):
                value = arguments[index]
                index += 1
            else:
                # GCC stops: the option has no value.
                return
            if option == "-o":
                outputs.append(value)
            elif option == "-x":
                if value.value is None:
                    context.unresolved(value)
                language = None if value.value == "none" else value.value
            elif value.value is None:
                context.unresolved(value, Hides.CHANGES if value.can_split else Hides.READS)
            continue
        if text in _GCC_SEARCH_OPTIONS or text in _GCC_READ_OPTIONS:
            if index >= len(arguments):
                return
            value = arguments[index]
            index += 1
            if text in _GCC_READ_OPTIONS:
                context.effect(value, Effect.READ, "cmd.gcc.include")
            elif value.value is None:
                context.unresolved(value, Hides.CHANGES if value.can_split else Hides.READS)
            continue
        if text.startswith("-Wl,"):
            _gcc_linker_options(context, text)
            continue
        if text in ("-c", "-S", "-E", "-fsyntax-only"):
            stages.add(text)
        if text in _GCC_FLAGS or _GCC_PLAIN.fullmatch(text):
            continue
        _unmodelled_option(context, "gcc", text)
    if prints or not (inputs or has_unknown_word):
        return
    _gcc_effects(context, inputs, outputs, stages)


def _gcc_effects(
    context: CommandContext,
    inputs: Sequence[tuple[Argument, _GccInput]],
    outputs: Sequence[Argument],
    stages: set[str],
) -> None:
    """Report the effects of a GCC run that compiles, assembles or links its inputs."""
    stage = next((stage for stage in ("-E", "-fsyntax-only", "-S", "-c") if stage in stages), None)
    links = stage is None
    for argument, kind in inputs:
        if argument.value != "-" and (links or kind is not _GccInput.LINKER):
            context.effect(argument, Effect.READ, "cmd.gcc.input")
    context.opaque("gcc:search-path", Hides.READS)
    sources = [argument for argument, kind in inputs if kind is _GccInput.SOURCE]
    if stage == "-fsyntax-only":
        return
    if any(kind is _GccInput.HEADER for _, kind in inputs) and stage != "-E":
        # GCC makes `HEADER.gch` and does not link: the model does not follow it.
        context.opaque("gcc:precompiled-header")
        return
    if stage == "-E":
        for output in outputs:
            if output.value != "-":
                context.effect(output, Effect.WRITE, "cmd.gcc.output")
        return
    if links:
        targets = list(outputs) or [Argument.literal("a.out")]
    elif outputs:
        if len(sources) > 1:
            return
        targets = list(outputs)
    else:
        suffix = ".s" if stage == "-S" else ".o"
        targets = []
        for source in sources:
            if source.value == "-":
                context.opaque("gcc:output-of-standard-input")
                continue
            name = _base_name(source)
            assert name.value is not None
            targets.append(name.derive(posixpath.splitext(name.value)[0] + suffix))
    if stage != "-S":
        context.effect(_GCC_TEMPORARY, Effect.WRITE, "cmd.gcc.temporary")
        context.effect(_GCC_TEMPORARY, Effect.DELETE, "cmd.gcc.temporary")
    for target in targets:
        if target.value == "-":
            # Only `-E -o -` is known to write to standard output.
            _unmodelled_option(context, "gcc", "-o -")
            continue
        if stage != "-S":
            context.effect(target, Effect.DELETE, "cmd.gcc.output")
        context.effect(target, Effect.WRITE, "cmd.gcc.output")


# -- archives ---------------------------------------------------------------------------------

# GNU tar. `--owner`, `--group`, `--mtime`, `--sort`, `--format`, `--mode`, `--transform`
# and `--clamp-mtime` set what the archive records about a member, or its name in the
# archive; they name no file, except a `--mtime` that starts with `/` or `.`, which is a
# file whose time tar reads.
_TAR_OPTIONS = _options(
    "cxtruzjJvpkmOhaZ",
    "fCTXIH",
    "create extract get list append update gzip gunzip bzip2 xz zstd lzip lzma lzop "
    "auto-compress verbose preserve-permissions same-permissions keep-old-files touch "
    "to-stdout dereference no-same-owner no-same-permissions numeric-owner overwrite totals "
    "remove-files clamp-mtime",
    "file directory files-from exclude exclude-from use-compress-program strip-components "
    "owner group mtime sort format mode transform xform",
)
_TAR_BUNDLE = re.compile(r"[A-Za-z]+")
_TAR_OPAQUE_OPTIONS = ("-T", "--files-from", "-I", "--use-compress-program")


def _unbundle_tar(arguments: Sequence[Argument]) -> list[Argument]:
    """Rewrite the traditional form `tar czf a.tar x` into `tar -c -z -f a.tar x`.

    In the traditional form the values of the bundled options follow the bundle in order.
    """
    if not arguments:
        return []
    first = arguments[0].value
    if first is None or _TAR_BUNDLE.fullmatch(first) is None:
        return list(arguments)
    rest = list(arguments[1:])
    rewritten: list[Argument] = []
    for letter in first:
        rewritten.append(Argument.literal(f"-{letter}"))
        if letter in _TAR_OPTIONS.values and rest:
            rewritten.append(rest.pop(0))
    return rewritten + rest


def _tar(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "tar", _unbundle_tar(arguments), _TAR_OPTIONS)
    for option in _TAR_OPAQUE_OPTIONS:
        if parsed.has(option):
            _unmodelled_option(context, "tar", option)
    for value in parsed.values_of("-T", "--files-from", "-X", "--exclude-from"):
        context.effect(value, Effect.READ, "cmd.tar.name-list")
    for value in parsed.values_of("--mtime"):
        if value.value is not None and value.value.startswith(("/", ".")):
            context.effect(value, Effect.READ, "cmd.tar.reference")
    archives = [
        archive for archive in parsed.values_of("-f", "--file")[-1:] if archive.value != "-"
    ]
    creates = parsed.has("-c", "--create")
    appends = parsed.has("-r", "--append", "-u", "--update")
    lists = parsed.has("-t", "--list")
    extracts = parsed.has("-x", "--extract", "--get")
    if creates or appends:
        # `-C DIR` makes the members after it relative to DIR, which is relative to the
        # directory of the `-C` before it.
        directory: Argument | None = None
        for name, word in parsed.order:
            if name in ("-C", "--directory"):
                directory = word if directory is None else _join(directory, word)
            elif name is None:
                member = word if directory is None else _join(directory, word)
                context.effect(member, Effect.READ, "cmd.tar.member")
                if parsed.has("--remove-files"):
                    context.effect(member, Effect.DELETE, "cmd.tar.member")
        for archive in archives:
            if appends:
                context.effect(archive, Effect.READ, "cmd.tar.archive")
            context.effect(archive, Effect.WRITE, "cmd.tar.archive")
    elif lists or extracts:
        for archive in archives:
            context.effect(archive, Effect.READ, "cmd.tar.archive")
        if extracts and not parsed.has("-O", "--to-stdout"):
            context.opaque("tar:extracted-members")
    else:
        context.opaque("tar:unmodelled-mode")


_ZIP_OPTIONS = _options("rqjv0123456789uyXDTm", "bntPO", "", "output-file")


def _zip(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "zip", arguments, _ZIP_OPTIONS)
    operands = parsed.operands
    if not operands:
        return
    archives = [operands[0]]
    if archives[0].value is not None and "." not in posixpath.basename(archives[0].value):
        # `zip` adds `.zip` to a name without an extension. A path that a pattern matches can
        # have an extension that the pattern does not show.
        with_suffix = _with_suffix(archives[0], ".zip")
        archives = [*archives, with_suffix] if archives[0].is_glob else [with_suffix]
    outputs = parsed.values_of("-O", "--output-file")
    if outputs:
        for archive in archives:
            context.effect(archive, Effect.READ, "cmd.zip.archive")
    for output in outputs or archives:
        context.effect(output, Effect.WRITE, "cmd.zip.archive")
    for member in operands[1:]:
        context.effect(member, Effect.READ, "cmd.zip.member")
        if parsed.has("-m"):
            context.effect(member, Effect.DELETE, "cmd.zip.member")


_UNZIP_OPTIONS = _options("lptvzZTcfnouqjaCLMVX", "dPx")
_UNZIP_READ_ONLY = ("-l", "-t", "-p", "-c", "-v", "-z", "-Z")


def _unzip(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "unzip", arguments, _UNZIP_OPTIONS)
    if parsed.operands:
        context.effect(parsed.operands[0], Effect.READ, "cmd.unzip.archive")
        if not parsed.has(*_UNZIP_READ_ONLY):
            context.opaque("unzip:extracted-members")


_GZIP_OPTIONS = _options(
    "cdfhklLnNqrtvV123456789",
    "S",
    "stdout to-stdout decompress uncompress force keep list no-name name quiet recursive test "
    "verbose fast best",
    "suffix",
)
_GZIP_SUFFIXES = {".gz": "", ".tgz": ".tar", ".taz": ".tar", ".z": "", ".Z": ""}


def _gzip(context: CommandContext, arguments: Sequence[Argument], *, decompress: bool) -> None:
    parsed = _parse(context, "gzip", arguments, _GZIP_OPTIONS)
    if parsed.has("-r", "--recursive"):
        _unmodelled_option(context, "gzip", "-r")
        return
    decompress = decompress or parsed.has("-d", "--decompress", "--uncompress")
    read_only = parsed.has("-c", "--stdout", "--to-stdout", "-l", "--list", "-t", "--test")
    keeps = parsed.has("-k", "--keep")
    custom_suffixes = [suffix.value for suffix in parsed.values_of("-S", "--suffix")]
    for operand in parsed.operands:
        if operand.value == "-":
            continue
        context.effect(operand, Effect.READ, "cmd.gzip.file")
        if read_only or operand.value is None:
            continue
        if custom_suffixes:
            _unmodelled_option(context, "gzip", "-S")
            continue
        if decompress:
            suffix = next((s for s in _GZIP_SUFFIXES if operand.value.endswith(s)), None)
            if suffix is None:
                context.opaque("gzip:unknown-suffix")
                continue
            stem = operand.value[: -len(suffix)] + _GZIP_SUFFIXES[suffix]
            context.effect(operand.derive(stem), Effect.WRITE, "cmd.gzip.output")
        else:
            context.effect(_with_suffix(operand, ".gz"), Effect.WRITE, "cmd.gzip.output")
        if not keeps:
            context.effect(operand, Effect.DELETE, "cmd.gzip.file")


def _gzip_compress(context: CommandContext, arguments: Sequence[Argument]) -> None:
    _gzip(context, arguments, decompress=False)


def _gunzip(context: CommandContext, arguments: Sequence[Argument]) -> None:
    _gzip(context, arguments, decompress=True)


def _zcat(context: CommandContext, arguments: Sequence[Argument]) -> None:
    for operand in _parse(context, "zcat", arguments, _GZIP_OPTIONS).operands:
        if operand.value != "-":
            context.effect(operand, Effect.READ, "cmd.zcat.file")


# -- network ----------------------------------------------------------------------------------

# The ss of iproute2 (misc/ss.c).
_SS_OPTIONS = _options(
    "halBetuwxnro460spTbEmMivVzZKHQSO",
    "fADFN",
    "numeric resolve options extended memory info processes threads bpf events tcp sctp udp "
    "raw unix tipc vsock all listening bound-inactive ipv4 ipv6 packet summary version help "
    "context contexts tipcinfo tos cgroup kill no-header no-queues xdp mptcp oneline "
    "inet-sockopt bpf-maps",
    "family socket query diag filter net bpf-map-id",
)


def _ss(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `ss` of iproute2, which shows sockets.

    The operands are a filter expression and name no file (misc/ss.c). `-F FILE` reads the
    filter from FILE, and `-D FILE` can write raw data of TCP sockets to FILE; a value that
    starts with `-` stands for standard input or output. `-h`, `-v` and `-V` exit after the
    options. `-K` closes the sockets that the filter selects, and `-N NAME` moves ss into a
    network namespace; both are reported.
    """
    parsed = _parse(context, "ss", arguments, _SS_OPTIONS)
    for value in parsed.values_of("-F", "--filter"):
        if value.value is None or not value.value.startswith("-"):
            context.effect(value, Effect.READ, "cmd.ss.filter")
    if parsed.has("-h", "--help", "-v", "-V", "--version"):
        return
    for option in ("-K", "--kill", "-N", "--net"):
        if parsed.has(option):
            _unmodelled_option(context, "ss", option)
    for value in parsed.values_of("-D", "--diag"):
        if value.value is None or not value.value.startswith("-"):
            context.effect(value, Effect.WRITE, "cmd.ss.diag")


_CURL_OPTIONS = _options(
    "sSLfkIivgGOJNRq#046Z",
    "odHXAeuxmwbcDFTKErCyYzQ",
    "silent show-error location fail insecure head include verbose compressed progress-bar "
    "globoff get remote-name remote-header-name no-buffer remote-time fail-with-body http1.0 "
    "http1.1 http2 ipv4 ipv6 create-dirs no-progress-meter location-trusted path-as-is tlsv1 "
    "tlsv1.2 tlsv1.3 no-keepalive tcp-nodelay parallel remote-name-all fail-early ssl-reqd "
    "disable",
    "output data data-raw data-binary data-urlencode data-ascii json header request "
    "user-agent referer user proxy max-time connect-timeout write-out cookie cookie-jar "
    "dump-header form form-string upload-file config cert key cacert capath retry "
    "retry-delay retry-max-time range continue-at speed-time speed-limit time-cond url "
    "output-dir trace trace-ascii stderr resolve connect-to limit-rate max-redirs proto "
    "interface netrc-file oauth2-bearer max-filesize etag-save etag-compare quote "
    "unix-socket",
)
_CURL_WRITE_OPTIONS = {
    "-c": "cookie-jar",
    "--cookie-jar": "cookie-jar",
    "-D": "dump-header",
    "--dump-header": "dump-header",
    "--trace": "trace",
    "--trace-ascii": "trace",
    "--stderr": "stderr",
    "--etag-save": "etag",
}
_CURL_READ_OPTIONS = {
    "-K": "config",
    "--config": "config",
    "-T": "upload-file",
    "--upload-file": "upload-file",
    "--cert": "credential",
    "-E": "credential",
    "--key": "credential",
    "--cacert": "credential",
    "--netrc-file": "credential",
    "--etag-compare": "etag",
}
# Options whose value is `@file` when the data comes from a file.
_CURL_DATA_OPTIONS = (
    "-d",
    "--data",
    "--data-binary",
    "--data-ascii",
    "--json",
    "-H",
    "--header",
    "-w",
    "--write-out",
)
_CURL_OPAQUE_OPTIONS = ("-K", "--config", "-J", "--remote-header-name")


def _curl_named_files(parsed: _Parsed) -> list[Argument]:
    """Return the files named inside form fields, URL-encoded data and cookie options."""
    files: list[Argument] = []
    for value in parsed.values_of("-F", "--form"):
        content = (value.value or "").partition("=")[2]
        if content[:1] in {"@", "<"}:
            files.append(value.derive(content[1:].split(";")[0]))
    for value in parsed.values_of("--data-urlencode"):
        text = value.value or ""
        if "=" not in text and "@" in text:
            files.append(value.derive(text.partition("@")[2]))
    for value in parsed.values_of("-b", "--cookie"):
        # curl reads a cookie argument without `=` as the name of a cookie file.
        if value.value is not None and "=" not in value.value:
            files.append(value)
    return files


def _remote_name(url: Argument) -> Argument | None:
    """Return the file name curl and wget derive from a URL, or None when it is not plain."""
    if url.value is None:
        return None
    remainder = url.value.split("://", 1)[-1]
    if any(char in remainder for char in "?#%") or "/" not in remainder:
        return None
    name = remainder.rsplit("/", 1)[1]
    return Argument.literal(name) if name else None


def _curl(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "curl", arguments, _CURL_OPTIONS)
    for option in _CURL_OPAQUE_OPTIONS:
        if parsed.has(option):
            _unmodelled_option(context, "curl", option)
    urls = parsed.operands + parsed.values_of("--url")
    for url in urls + parsed.values_of("-x", "--proxy"):
        context.contact(url)
    for option, role in _CURL_WRITE_OPTIONS.items():
        for value in parsed.values_of(option):
            if value.value != "-":
                context.effect(value, Effect.WRITE, f"cmd.curl.{role}")
    for option, role in _CURL_READ_OPTIONS.items():
        for value in parsed.values_of(option):
            if value.value != "-":
                context.effect(value, Effect.READ, f"cmd.curl.{role}")
    for value in parsed.values_of(*_CURL_DATA_OPTIONS):
        if value.value is not None and value.value.startswith("@") and value.value != "@-":
            context.effect(value.derive(value.value[1:]), Effect.READ, "cmd.curl.data-file")
    for named_file in _curl_named_files(parsed):
        context.effect(named_file, Effect.READ, "cmd.curl.data-file")

    directories = parsed.values_of("--output-dir")
    for output in parsed.values_of("-o", "--output"):
        if output.value == "-":
            continue
        if output.value is not None and "#" in output.value:
            _unmodelled_option(context, "curl", "--output")
            continue
        target = _join(directories[-1], output) if directories else output
        context.effect(target, Effect.WRITE, "cmd.curl.output")
    if parsed.has("-O", "--remote-name", "--remote-name-all"):
        for url in urls:
            name = _remote_name(url)
            if name is None:
                context.opaque("curl:remote-name")
            else:
                target = _join(directories[-1], name) if directories else name
                context.effect(target, Effect.WRITE, "cmd.curl.remote-name")


_WGET_OPTIONS = _options(
    "qvcNSx46bd",
    "OoaPitTwUelARDIXQB",
    "quiet verbose no-verbose continue timestamping server-response force-directories "
    "no-check-certificate no-clobber no-directories no-host-directories no-parent spider "
    "show-progress no-cache no-cookies inet4-only inet6-only retry-connrefused random-wait "
    "no-config https-only background debug recursive mirror page-requisites convert-links "
    "content-disposition trust-server-names delete-after",
    "output-document output-file append-output directory-prefix input-file tries timeout wait "
    "user-agent header post-data post-file body-data body-file method user password "
    "http-user http-password level accept reject domains progress limit-rate load-cookies "
    "save-cookies ca-certificate certificate private-key execute cut-dirs max-redirect "
    "waitretry read-timeout dns-timeout connect-timeout bind-address config referer",
)
_WGET_TWO_LETTER_FLAGS = frozenset({"-nv", "-nc", "-nd", "-nH", "-np"})
_WGET_WRITE_OPTIONS = {
    "-o": "log",
    "--output-file": "log",
    "-a": "log",
    "--append-output": "log",
    "--save-cookies": "cookie-jar",
}
_WGET_READ_OPTIONS = {
    "-i": "url-list",
    "--input-file": "url-list",
    "--post-file": "data-file",
    "--body-file": "data-file",
    "--load-cookies": "cookie-jar",
    "--config": "config",
    "--ca-certificate": "credential",
    "--certificate": "credential",
    "--private-key": "credential",
}
_WGET_OPAQUE_OPTIONS = (
    "-i",
    "--input-file",
    "-r",
    "--recursive",
    "-m",
    "--mirror",
    "-p",
    "--page-requisites",
    "--content-disposition",
    "--trust-server-names",
    "-b",
    "--background",
    "-x",
    "--force-directories",
    "--config",
    "-e",
    "--execute",
)


def _wget(context: CommandContext, arguments: Sequence[Argument]) -> None:
    plain = [argument for argument in arguments if argument.value not in _WGET_TWO_LETTER_FLAGS]
    parsed = _parse(context, "wget", plain, _WGET_OPTIONS)
    for option in _WGET_OPAQUE_OPTIONS:
        if parsed.has(option):
            _unmodelled_option(context, "wget", option)
    for url in parsed.operands:
        context.contact(url)
    for option, role in _WGET_WRITE_OPTIONS.items():
        for value in parsed.values_of(option):
            context.effect(value, Effect.WRITE, f"cmd.wget.{role}")
    for option, role in _WGET_READ_OPTIONS.items():
        for value in parsed.values_of(option):
            if value.value != "-":
                context.effect(value, Effect.READ, f"cmd.wget.{role}")

    documents = parsed.values_of("-O", "--output-document")
    if documents:
        for document in documents:
            if document.value != "-":
                context.effect(document, Effect.WRITE, "cmd.wget.output")
        return
    if parsed.has("--spider", "--delete-after"):
        return
    prefixes = parsed.values_of("-P", "--directory-prefix")
    for url in parsed.operands:
        name = _remote_name(url)
        if name is None:
            context.opaque("wget:default-name")
        else:
            target = _join(prefixes[-1], name) if prefixes else name
            context.effect(target, Effect.WRITE, "cmd.wget.default-name")


# -- interpreters -----------------------------------------------------------------------------

_PYTHON_NAME = re.compile(r"python(\d(\.\d+)?)?")
_PYTHON_FLAGS = frozenset("bBdEhiIOPqRsSuvVx")
_PYTHON_VALUE_OPTIONS = frozenset("WX")


def _script_from_stdin(
    context: CommandContext, name: str, *, python_imports: ImportDirectory | None
) -> None:
    """Model an interpreter that reads its program from standard input.

    `python_imports` is None for a shell. For Python it says where the run looks first for a
    module.
    """
    stdin = context.stdin
    if stdin.kind is StdinKind.TEXT and stdin.content is not None:
        if python_imports is None:
            context.run_shell(stdin.content, isolated=True)
        else:
            context.run_python(stdin.content, python_imports)
    elif stdin.kind is StdinKind.FILE and stdin.content is not None:
        # The words that a script from standard input gets are not modelled.
        rule = f"cmd.{name}.script"
        if python_imports is None:
            context.execute(stdin.content, None, rule, Interpreter.SHELL)
        else:
            context.execute(stdin.content, None, rule, Interpreter.PYTHON, python_imports)
    else:
        context.opaque("exec:stdin")


def _python_module(
    context: CommandContext,
    module: Argument,
    arguments: Sequence[Argument],
    imports: ImportDirectory,
) -> None:
    if module.value is None:
        context.unresolved(module)
        return
    if module.value == "json.tool":
        context.load_modules(imports)
        operands = [argument for argument in arguments if argument.value != "-"]
        paths = [
            operand
            for operand in operands
            if operand.value is None or not operand.value.startswith("-")
        ]
        if paths:
            context.effect(paths[0], Effect.READ, "cmd.python.json-tool.input")
        if len(paths) > 1:
            context.effect(paths[1], Effect.WRITE, "cmd.python.json-tool.output")
        return
    context.opaque(f"python:module:{module.value}")
    report_path_arguments(context, arguments, RULE_PROGRAM_ARGUMENT)


def _python(context: CommandContext, arguments: Sequence[Argument]) -> None:
    index = 0
    # With `-i` the interpreter reads more source from standard input after the script.
    reads_more = False
    # With `-I` or `-P` no directory of the run is on the import path.
    has_safe_path = False

    def imports(directory: ImportDirectory) -> ImportDirectory:
        return ImportDirectory.NONE if has_safe_path else directory

    while index < len(arguments):
        argument = arguments[index]
        index += 1
        text = argument.value
        if text is None:
            context.unresolved(argument)
            return
        if text == "-":
            _script_from_stdin(context, "python", python_imports=imports(ImportDirectory.CURRENT))
            return
        if text.startswith("--"):
            if text not in {"--version", "--help"}:
                _unmodelled_option(context, "python", text)
            return
        if not text.startswith("-"):
            interpreter = None if reads_more else Interpreter.PYTHON
            context.execute(
                argument,
                arguments[index:],
                "cmd.python.script",
                interpreter,
                imports(ImportDirectory.OF_SCRIPT),
            )
            return
        for position in range(1, len(text)):
            letter = text[position]
            attached = text[position + 1 :]
            if letter in "cm" or letter in _PYTHON_VALUE_OPTIONS:
                if attached:
                    value: Argument | None = argument.derive(attached)
                elif index < len(arguments):
                    value = arguments[index]
                    index += 1
                else:
                    value = None
                if letter == "c" and value is not None:
                    context.run_python(value, imports(ImportDirectory.CURRENT))
                if letter == "m" and value is not None:
                    _python_module(
                        context, value, arguments[index:], imports(ImportDirectory.AT_START)
                    )
                if letter in "cm":
                    return
                break
            if letter not in _PYTHON_FLAGS:
                _unmodelled_option(context, "python", f"-{letter}")
            reads_more |= letter == "i"
            has_safe_path |= letter in "IP"
    _script_from_stdin(context, "python", python_imports=imports(ImportDirectory.CURRENT))


_SHELL_FLAGS = frozenset("abefhiklmnprtuvxBCDEHPT")
_SHELL_LONG_FLAGS = frozenset(
    {"--login", "--norc", "--noprofile", "--posix", "--restricted", "--verbose", "--noediting"}
)


def _shell(context: CommandContext, arguments: Sequence[Argument]) -> None:
    index = 0
    # With `-n` the shell reads the script and runs none of it.
    runs_nothing = False
    while index < len(arguments):
        argument = arguments[index]
        index += 1
        text = argument.value
        if text is None:
            context.unresolved(argument)
            return
        if text in {"--rcfile", "--init-file"}:
            if index < len(arguments):
                # The start file reads the words of the shell that loads it.
                context.execute(arguments[index], None, "cmd.sh.script")
            index += 1
        elif text in {"-o", "+o", "-O", "+O"}:
            index += 1
        elif text in {"--", "-"} or text in _SHELL_LONG_FLAGS:
            continue
        elif text.startswith("--"):
            _unmodelled_option(context, "sh", text)
        elif len(text) > 1 and text[0] in "-+":
            letters = text[1:]
            for letter in letters:
                if letter not in _SHELL_FLAGS and letter not in "cs":
                    _unmodelled_option(context, "sh", f"-{letter}")
            if text[0] == "-" and "c" in letters:
                if index < len(arguments):
                    context.run_shell(arguments[index], isolated=True)
                return
            if text[0] == "-" and "s" in letters:
                break
            runs_nothing |= text[0] == "-" and "n" in letters
        else:
            interpreter = None if runs_nothing else Interpreter.SHELL
            context.execute(argument, arguments[index:], "cmd.sh.script", interpreter)
            return
    _script_from_stdin(context, "sh", python_imports=None)


# -- shell builtins and commands that run other commands --------------------------------------


_CD_OPTION = re.compile(r"-[LPe@]+")
_PUSHD_OPTION = re.compile("-n")
_PUSHD_ROTATION = re.compile(r"[+-][0-9]+")


def _directory_operands(
    arguments: Sequence[Argument], options: re.Pattern[str]
) -> list[Argument] | None:
    """Return the words after the options of `cd` or `pushd`, or None for an unknown option.

    `--` ends the options. bash refuses an option that it does not know. A `-` before `--`
    goes to $OLDPWD, which the analyser does not know, so it counts as such an option.
    """
    index = 0
    while index < len(arguments):
        text = arguments[index].value
        if text == "--":
            return list(arguments[index + 1 :])
        if text is None or not text.startswith("-"):
            break
        if options.fullmatch(text) is None:
            return None
        index += 1
    return list(arguments[index:])


def _cd(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `cd [-L|-P [-e]] [-@] [--] [DIR]` (bash).

    `cd` goes to $HOME and `cd -` to $OLDPWD. The analyser knows neither.
    """
    operands = _directory_operands(arguments, _CD_OPTION)
    if not operands or operands[0].value == "-":
        context.change_directory(None)
    else:
        context.change_directory(operands[0])


def _pushd(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `pushd [-n] [+N | -N | DIR]` (bash).

    With `-n` the directory stays. Without a word, and with `+N` or `-N`, pushd goes to a
    directory of its stack, which the analyser does not follow.
    """
    operands = _directory_operands(arguments, _PUSHD_OPTION)
    if operands is None:
        context.change_directory(None)
        return
    if any(argument.value == "-n" for argument in arguments[: len(arguments) - len(operands)]):
        return
    if not operands or _PUSHD_ROTATION.fullmatch(operands[0].value or "") is not None:
        context.change_directory(None)
    else:
        context.change_directory(operands[0])


def _popd(context: CommandContext, arguments: Sequence[Argument]) -> None:
    del arguments
    context.change_directory(None)


_READ_OPTIONS = _options("ers", "adnNptui")


def _read(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "read", arguments, _READ_OPTIONS)
    names = [context.text(operand) for operand in [*parsed.operands, *parsed.values_of("-a")]]
    if any(name is None for name in names):
        context.forget_variables(None)
    else:
        context.forget_variables([name for name in names if name is not None] or ["REPLY"])


def _forget_all(context: CommandContext, arguments: Sequence[Argument]) -> None:
    del arguments
    context.forget_variables(None)


def _printf(context: CommandContext, arguments: Sequence[Argument]) -> None:
    if arguments and arguments[0].value == "-v":
        name = context.text(arguments[1]) if len(arguments) > 1 else None
        context.forget_variables(None if name is None else [name])
        return
    text = _printf_text(arguments)
    if text is not None:
        context.print_text(text)


def _declare(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `export`, `declare` and friends when they are reached through another command."""
    names: list[str] = []
    for argument in arguments:
        text = argument.text
        if text is None:
            context.forget_variables(None)
            return
        if not text.startswith("-"):
            names.append(text.partition("=")[0])
    context.forget_variables(names)


def _eval(context: CommandContext, arguments: Sequence[Argument]) -> None:
    if not arguments:
        return
    unknown = [argument for argument in arguments if argument.text is None]
    source = " ".join(argument.source for argument in arguments)
    if unknown:
        script = Argument(
            value=None,
            source=source,
            unresolved=tuple(text for argument in unknown for text in argument.unresolved),
        )
    else:
        script = Argument(
            value=" ".join(argument.value or "" for argument in arguments), source=source
        )
    context.run_shell(script, isolated=False)


def _source(context: CommandContext, arguments: Sequence[Argument]) -> None:
    if not arguments:
        return
    rule = "cmd.source.script"
    if not context.execute(arguments[0], arguments[1:], rule, Interpreter.SOURCED):
        # What the file assigns, and where it moves the shell, are not known.
        context.forget_variables(None)
        context.change_directory(None)


def _trap(context: CommandContext, arguments: Sequence[Argument]) -> None:
    operands = [
        argument
        for argument in arguments
        if argument.value is None or not argument.value.startswith("-") or argument.value == "-"
    ]
    if len(operands) >= 2 and operands[0].value not in {"", "-"}:
        # The handler runs when its signal comes, after statements that follow.
        context.run_shell(operands[0], isolated=True, beside=True)


_ENV_ASSIGNMENT = re.compile(r"[A-Za-z_][A-Za-z0-9_]*=.*", re.DOTALL)


def _env(context: CommandContext, arguments: Sequence[Argument]) -> None:
    index = 0
    while index < len(arguments):
        text = arguments[index].value
        if text is None:
            context.unresolved(arguments[index])
            return
        if text in {"-i", "-", "--ignore-environment"} or text.startswith("--unset="):
            index += 1
        elif text in {"-u", "--unset"}:
            index += 2
        elif text == "--":
            index += 1
            break
        elif text.startswith("-"):
            _unmodelled_option(context, "env", text)
            return
        elif _ENV_ASSIGNMENT.fullmatch(text):
            index += 1
        else:
            break
    if index < len(arguments):
        context.run_argv(arguments[index:])


@dataclass(frozen=True)
class _Wrapper:
    """A command that runs the command given after its own options and leading operands."""

    options: _Options
    leading_operands: int = 0
    opaque_options: tuple[str, ...] = ()


_WRAPPERS: dict[str, _Wrapper] = {
    "time": _Wrapper(_options("p")),
    "nohup": _Wrapper(_options()),
    "builtin": _Wrapper(_options()),
    "exec": _Wrapper(_options("cl", "a")),
    "setsid": _Wrapper(_options("cfw", "", "ctty fork wait")),
    "nice": _Wrapper(_options("", "n", "", "adjustment")),
    "timeout": _Wrapper(
        _options("v", "ks", "preserve-status foreground verbose", "kill-after signal"),
        leading_operands=1,
    ),
    "stdbuf": _Wrapper(_options("", "ioe", "", "input output error")),
    "sudo": _Wrapper(
        _options("AbEHiKknPSs", "CDghprTtUu", "login non-interactive preserve-env", "user group"),
        opaque_options=("-D", "-i", "-s", "--login"),
    ),
}


def _run_wrapper(
    context: CommandContext, name: str, wrapper: _Wrapper, arguments: Sequence[Argument]
) -> None:
    parsed = _parse(context, name, arguments, wrapper.options, stop_at_operand=True)
    for option in wrapper.opaque_options:
        if parsed.has(option):
            _unmodelled_option(context, name, option)
    command = parsed.operands[wrapper.leading_operands :]
    if command:
        context.run_argv(command, beside=_returns_early(name, parsed))


def _returns_early(name: str, parsed: _Parsed) -> bool:
    """True when the wrapper can return before the command that it starts ends."""
    if name == "setsid":
        # `setsid` starts the command in a new process when it leads a process group, and
        # waits for it only with `--wait`.
        return not parsed.has("-w", "--wait")
    return name == "sudo" and parsed.has("-b")


_COMMAND_OPTIONS = _options("pvV")


def _command(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "command", arguments, _COMMAND_OPTIONS, stop_at_operand=True)
    if parsed.operands and not parsed.has("-v", "-V"):
        context.run_argv(parsed.operands)


_XARGS_OPTIONS = _options(
    "0eilrtpxo",
    "IEnPsdLa",
    "null no-run-if-empty verbose interactive exit open-tty show-limits",
    "arg-file delimiter max-args max-procs replace max-lines max-chars eof process-slot-var",
)


# Options with which the words that `xargs` gives its command are not the paths it reads.
_XARGS_OPAQUE_OPTIONS = ("-I", "-i", "--replace", "-a", "--arg-file", "-d", "--delimiter")
# The name of a path that `xargs` reads, in a reason.
_XARGS_INPUT = "xargs-input"


def _xargs(context: CommandContext, arguments: Sequence[Argument]) -> None:
    parsed = _parse(context, "xargs", arguments, _XARGS_OPTIONS, stop_at_operand=True)
    for value in parsed.values_of("-a", "--arg-file"):
        context.effect(value, Effect.READ, "cmd.xargs.arg-file")
    printed = context.stdin.paths
    if (
        printed is None
        or parsed.has(*_XARGS_OPAQUE_OPTIONS)
        or parsed.has("-0", "--null") != printed.is_null_terminated
    ):
        command = parsed.operands[0].value if parsed.operands else "echo"
        context.opaque(f"xargs:{command if command is not None else '?'}")
        return
    words = parsed.operands or [Argument.literal("echo")]
    paths = [path.as_matched(_XARGS_INPUT) for path in printed.paths]
    # The command does not read the list of paths: `xargs` reads all of it.
    stdin = Stdin(StdinKind.PIPE)
    if not parsed.has("-r", "--no-run-if-empty"):
        # Without input, GNU `xargs` runs the command one time with no path.
        context.run_argv(words, stdin=stdin)
    context.run_argv([*words, *paths], stdin=stdin)


def _test(context: CommandContext, arguments: Sequence[Argument]) -> None:
    """Model `test` and `[`: a file operator reads the metadata of its operand."""
    for index, argument in enumerate(arguments):
        if argument.value in FILE_TEST_OPERATORS and index + 1 < len(arguments):
            context.effect(arguments[index + 1], Effect.READ, RULE_TEST_OPERAND)
        elif argument.value in FILE_COMPARISON_OPERATORS and 0 < index < len(arguments) - 1:
            context.effect(arguments[index - 1], Effect.READ, RULE_TEST_OPERAND)
            context.effect(arguments[index + 1], Effect.READ, RULE_TEST_OPERAND)


# -- registry ---------------------------------------------------------------------------------


def _simple_model(name: str, spec: _Simple) -> CommandModel:
    def model(context: CommandContext, arguments: Sequence[Argument]) -> None:
        _run_simple(context, name, spec, arguments)

    return model


def _wrapper_model(name: str, wrapper: _Wrapper) -> CommandModel:
    def model(context: CommandContext, arguments: Sequence[Argument]) -> None:
        _run_wrapper(context, name, wrapper, arguments)

    return model


def _build_models() -> dict[str, CommandModel]:
    models: dict[str, CommandModel] = dict.fromkeys(_PURE_COMMANDS, _pure)
    models.update({name: _simple_model(name, spec) for name, spec in _SIMPLE_MODELS.items()})
    models.update({name: _wrapper_model(name, spec) for name, spec in _WRAPPERS.items()})
    custom: dict[str, CommandModel] = {
        "cat": _cat,
        "echo": _echo,
        "grep": _grep,
        "egrep": _grep,
        "fgrep": _grep,
        "rg": _ripgrep,
        "sed": _sed,
        "awk": _awk,
        "gawk": _awk,
        "mawk": _awk,
        "jq": _jq,
        "uniq": _uniq,
        "cmp": _cmp,
        "od": _od,
        "xxd": _xxd,
        "kill": _kill,
        "pkill": _signals("pkill"),
        "killall": _signals("killall"),
        "hostname": _hostname,
        "ldconfig": _ldconfig,
        "tee": _tee,
        "cp": _cp,
        "mv": _mv,
        "mkdir": _mkdir,
        "rmdir": _rmdir,
        "ln": _ln,
        "chmod": _chmod,
        "chown": _chown,
        "chgrp": _chown,
        "find": _find,
        "tar": _tar,
        "mktemp": _mktemp,
        "gcc": _gcc,
        "cc": _gcc,
        "g++": _gcc,
        "c++": _gcc,
        "zip": _zip,
        "unzip": _unzip,
        "gzip": _gzip_compress,
        "gunzip": _gunzip,
        "zcat": _zcat,
        "gzcat": _zcat,
        "ss": _ss,
        "curl": _curl,
        "wget": _wget,
        "python": _python,
        "sh": _shell,
        "bash": _shell,
        "zsh": _shell,
        "dash": _shell,
        "ksh": _shell,
        "cd": _cd,
        "pushd": _pushd,
        "popd": _popd,
        "read": _read,
        "mapfile": _forget_all,
        "readarray": _forget_all,
        "getopts": _forget_all,
        "let": _forget_all,
        "printf": _printf,
        "export": _declare,
        "declare": _declare,
        "typeset": _declare,
        "local": _declare,
        "readonly": _declare,
        "unset": _declare,
        "eval": _eval,
        "source": _source,
        ".": _source,
        "trap": _trap,
        "env": _env,
        "command": _command,
        "xargs": _xargs,
        "test": _test,
        "[": _test,
    }
    models.update(custom)
    return models


_MODELS = _build_models()


def find_model(name: str) -> CommandModel | None:
    """Return the model for a command name, or None when the command has no model."""
    model = _MODELS.get(name)
    if model is None and _PYTHON_NAME.fullmatch(name) is not None:
        return _python
    return model


def is_interpreter(name: str) -> bool:
    """True when the command with this name is modelled as a Python interpreter or a shell."""
    return find_model(name) in (_python, _shell)
