"""Static analysis of the file effects of one shell command string.

`analyse` parses a command with tree-sitter-bash, follows the working directory and the
variables assigned inside the command, and asks the models in `commands` what each command
does with its arguments. The result has two parts of equal weight: the effects the analysis
can determine, and an `opaque` list with one reason for everything it cannot determine. An
empty `opaque` list means the effects are complete under the assumptions below. Some reasons
stand only for reads (`ShellAnalysis.opaque_reads`, see `fieldkit.footprint.scope`): when
every reason does, each change of the command is among the effects, and only reads are not
known in full. A path that is not known stands for a read when the command reads it; a
directory that `cd` goes to and that is not known stands for nothing by itself, since each
relative path after it has a reason of its own; the arguments of a program file whose known
content has only reasons that stand for reads stand for reads. Every other reason that the
walk gives can stand for a change.

Assumptions:

- Every command succeeds, so `cd dir && cmd` and `cd dir; cmd` both run `cmd` in `dir`. The
  right side of `||` and the bodies of `if`, `case` and loops are treated as conditional:
  their effects are reported, and a variable or directory they change is unknown afterwards
  unless every path through the construct agrees on it.
- Paths are normalised as text. Symbolic links are not followed.
- Only variables assigned inside the command string are known. A variable from the
  environment, a positional parameter, `~` and the output of a command substitution are not
  known, and a path that needs one of them is reported as `unresolved:<text>`. Two command
  substitutions have a known output: `$(pwd)` and a single `mktemp` (see Conventions).
- `TMPDIR` is not set, so a program that makes temporary files makes them in `/tmp`.
- Option tables follow GNU tools.
- A launcher that the caller declares starts its command with the arguments it receives, and
  does nothing else.
- A file name that the command does not spell out (a match of a glob, a path that `find`
  prints) has no blank, quote, backslash or glob character and does not start with `-`. The
  shell and `xargs` then give such a name back as one word that is a path, also when the
  command does not quote it.

Conventions:

- Effects are listed in the order the shell performs them: the redirections of a command
  come before the effects of the command itself.
- `/dev/null`, `/dev/stdin`, `/dev/stdout`, `/dev/stderr`, `/dev/tty` and `/dev/fd/N` are
  streams, not files. Effects on them are dropped.
- A write that only makes a directory (`DIRECTORY_RULES`) is dropped on `/` and on the
  working directory of the command: both exist, so it makes nothing there.
- A glob is not expanded. It is reported as a pattern with `is_glob` set. A `**` segment
  stands for any number of directories, also none. A pattern that ends in `/**` stands for
  the directory in front of it and every path below that directory.
- The variable of `for f in *.csv` is one of the paths the pattern matches. A word with such
  a variable is reported as a pattern: `"$f"` as `*.csv`, `"$f.bak"` as `*.csv.bak`. The
  pattern is a superset of the paths the loop uses. A use that needs the text of the name,
  such as `${f%.csv}` or a script that contains `$f`, is reported as `unresolved:$f`.
- `find DIR -exec CMD {} ;` and `find DIR | xargs CMD` are analysed as `CMD` with the pattern
  `DIR/**` in place of the paths. A `-name PATTERN` test that every path must pass narrows
  that to `DIR/**/PATTERN`.
- `cp a b` and `mv a b` report a write to `b`. When `b` is an existing directory the file
  lands inside it; the command line does not say which case applies.
- `$(mktemp -d)` is the path that `mktemp` made: a pattern with `?` in place of the letters
  that `mktemp` made up, as `/tmp/tmp.??????????`. A word with it is reported as a pattern,
  in the same way as the variable of `for f in *.csv`.

File contents:

- The analysis follows the content of a file when the command spells all of it out: a
  here-document or here-string in which the shell expands nothing, given to `cat` with one
  redirection of standard output or to `tee`, and the words of `echo` and `printf`. The
  caller can give the contents that earlier commands left behind.
- When a command then runs such a file with Python or a shell, or starts it as a program
  with a `#!` line that names one of them, the content is analysed as the program: the words
  of the command line are its arguments. The file has its execute effect, the reasons of the
  content, and no `exec:<path>` reason.
- A content is known until the command changes the file in another way: a write, an append, a
  delete, a move, or a pattern or a directory that reaches the path. A change of the
  attributes of the path (`chmod`, `touch`, `mkdir`) keeps it.
- Every opaque reason that can stand for a change stands for something that can change any
  file. A file that runs after such a reason is still analysed with the content that is
  known, and the command has the reason `script-may-have-changed:<path>`. A reason that
  stands only for reads changes no file, so it puts no content in doubt.
- A write counts only where it runs one time and in sequence. The right side of `&&` is
  such a place: the content that it writes is used as if the left side succeeded. That is
  the first assumption above, which the analysis makes for every effect it reports. When
  the left side fails, the file keeps the content it had, and the analysis does not see
  that.
- What a branch, the right side of `||`, a loop with an unknown number of turns, an element
  of a pipeline or a background job writes is known inside that part and not after it.
  After `exit`, `return`, `break`, `continue`, `exec` or `trap`, the command sets no
  content. The same holds after a background job or a process substitution that changes a
  file or has an opaque reason that can stand for a change.
- Python reads all of its program file before it runs it. A shell reads its program while it
  runs: a shell program that changes its own file has the reason
  `script-may-have-changed:<path>`.
- A job that the shell does not wait for can start a file after the statements that follow
  it: a background job, a process substitution, the handler of `trap`, the command of
  `setsid` without `--wait` and of `sudo -b`, and a program that Python source starts. When
  a file ran in such a job with a known content, and a later statement of the command
  changes the file or has an opaque reason that can stand for a change, the command has the
  reason
  `script-may-have-changed:<path>`: the other content can be the one that ran. A change by a
  later command, while a job of this command still runs the file, is not followed.

The import path of Python. A Python run looks for a module first in one directory: the
directory of the program file, or the working directory for `-c`, `-m` and source from
standard input. With `-I` or `-P` it has no such directory. A file in that directory with
the name of a module takes the place of the module (see `fieldkit.footprint.inline_python`
for the rule and its limits). When the command itself writes or deletes such a file, before
or after the run, it has the reason `python:import-shadowed:<name>`. The directory is not
known when the working directory is not known, or when the source of a run with `-c` or from
standard input changes the working directory or runs another program file inside the
interpreter. Then a changed file with the name of a module in any directory counts. A change
through a pattern, or of a directory as a whole, is not counted. The result names the
directories (`module_directories`), so that a caller can do the same test with the changes
of earlier commands.
"""

from __future__ import annotations

import fnmatch
import itertools
import posixpath
import re
import unicodedata
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager, nullcontext
from dataclasses import dataclass, field, replace
from enum import Enum

import tree_sitter_bash
from tree_sitter import Language, Node, Parser

from fieldkit.footprint.commands import (
    CONTENT_KEEPING_RULES,
    DIRECTORY_RULES,
    FILE_COMPARISON_OPERATORS,
    FILE_TEST_OPERATORS,
    RULE_PROGRAM_ARGUMENT,
    RULE_TEST_OPERAND,
    RULE_UNKNOWN_COMMAND_ARGUMENT,
    SYSTEM_BINARY_DIRECTORIES,
    Argument,
    ImportDirectory,
    Interpreter,
    PathList,
    Stdin,
    StdinKind,
    escape_glob,
    find_model,
    is_interpreter,
    report_path_arguments,
)
from fieldkit.footprint.inline_python import (
    RULE_RUN_PATH,
    CommandForm,
    PythonCommand,
    analyse_python,
    import_shadowed_reason,
    module_of_entry,
    shadowed_modules,
    url_host,
)
from fieldkit.footprint.scope import Hides, Reasons, hides_for
from fieldkit.footprint.sessions import Session, session_of
from fieldkit.model import Effect
from fieldkit.resources import path_matches

OPAQUE_PARSE_ERROR = "parse-error"
OPAQUE_NESTING_LIMIT = "nesting-limit"
OPAQUE_ANALYSIS_LIMIT = "analysis-limit"
OPAQUE_RECURSION = "unmodelled:recursion"

RULE_REDIRECT_IN = "redirect.in"
RULE_REDIRECT_OUT = "redirect.out"
RULE_REDIRECT_APPEND = "redirect.append"
RULE_DIRECT_EXECUTION = "exec.direct"
RULE_LAUNCHER = "exec.launcher"

_LANGUAGE = Language(tree_sitter_bash.language())

# Characters that tree-sitter-bash must not see. With glibc its scanner reads memory it does
# not own on some code points that Unicode does not assign, and the process crashes: `{`
# followed by U+EE563 crashed 15 of 20 fresh processes on Linux with tree-sitter 0.27.0 and
# tree-sitter-bash 0.25.1, and as often with the releases back to 0.24.0 and 0.23.3. Every
# crash that scans of all code points found was on an unassigned one; none was on macOS.
# The parser therefore gets each unassigned or private-use character as an assigned symbol
# of the same length in UTF-8. The shell reads both as an ordinary character of a word, the
# offsets of the tree stay those of the source, and every text comes from the source.
_UNSAFE_CATEGORIES = frozenset({"Cn", "Co"})
_STAND_INS = {2: "\u00a9", 3: "\u2603", 4: "\U0001f600"}

_IGNORED_PATHS = frozenset({"/dev/null", "/dev/stdin", "/dev/stdout", "/dev/stderr", "/dev/tty"})
_IGNORED_PREFIX = "/dev/fd/"
_PROCESS_SUBSTITUTION_PATH = "/dev/fd/63"

# Limits that keep the analysis bounded on hostile input. Reaching one adds an opaque reason.
_MAX_DEPTH = 50
_MAX_SHELL_DEPTH = 8
_MAX_STATEMENTS = 200_000
_MAX_WORDS = 1024
_MAX_BRACES = 64
_MAX_BRACE_WORD_LENGTH = 4096
_MAX_LOOP_ITEMS = 64
_MAX_PATTERN_SUBJECT = 4096
_MAX_REASON_LENGTH = 120
_MAX_PARSES = 8

_EXPANSION_TYPES = frozenset(
    {"simple_expansion", "expansion", "command_substitution", "arithmetic_expansion"}
)
# Pattern nodes whose text the grammar does not parse further.
_RAW_PATTERN_TYPES = frozenset({"regex", "extglob_pattern"})
_LITERAL_TYPES = frozenset(
    {"word", "number", "regex", "test_operator", "brace_expression", "extglob_pattern"}
)
_OUTPUT_OPERATORS = frozenset({">", ">|", "&>", ">&"})
_APPEND_OPERATORS = frozenset({">>", "&>>"})
_DUPLICATION_OPERATORS = frozenset({"<&", ">&"})
_ASSIGNMENT_OPERATORS = frozenset(
    {"=", "+=", "-=", "*=", "/=", "%=", "<<=", ">>=", "&=", "|=", "^=", "**="}
)
_DEFAULT_OPERATORS = frozenset({":-", "-", ":=", "=", ":+", "+", ":?", "?"})
_REMOVAL_OPERATORS = frozenset({"#", "##", "%", "%%"})
_DIRECTORY_COMMANDS = frozenset({"cd", "pushd", "popd"})
_VARIABLE_COMMANDS = frozenset({"mapfile", "readarray", "getopts", "let"})
_ARBITRARY_COMMANDS = frozenset({"eval", "source", ".", "command", "builtin", "trap", "exec"})
# Commands after which the rest of the command, or a part of it, does not run in sequence:
# the shell leaves a loop, a function or itself, or runs a handler at a later time.
_ESCAPE_COMMANDS = frozenset({"break", "continue", "exec", "exit", "logout", "return", "trap"})
# Commands that end the shell that runs them. `exec` with a program replaces the shell.
_SHELL_ENDING_COMMANDS = frozenset({"exit", "logout"})
# Commands that give the positional parameters other values.
_PARAMETER_COMMANDS = frozenset({"set", "shift"})
# The names of the positional parameters that the analysis follows.
_PARAMETERS = tuple("123456789")
_CHANGE_EFFECTS = frozenset({Effect.WRITE, Effect.DELETE})
# The node types of a word in which the shell expands nothing.
_SPELLED_OUT_TYPES = frozenset(
    {"word", "number", "raw_string", "string", "string_content", "concatenation", '"'}
)
_DECLARATION_COMMANDS = frozenset({"export", "declare", "typeset", "local", "readonly", "unset"})
_STATEMENT_GAP_CONTAINERS = frozenset(
    {
        "program",
        "command",
        "command_name",
        "redirected_statement",
        "pipeline",
        "list",
        "subshell",
        "compound_statement",
        "if_statement",
        "elif_clause",
        "else_clause",
        "while_statement",
        "for_statement",
        "do_group",
        "case_statement",
        "case_item",
        "function_definition",
        "command_substitution",
        "process_substitution",
        "negated_command",
        "variable_assignments",
        "declaration_command",
        "unset_command",
        "file_redirect",
        "herestring_redirect",
    }
)
# The name of `$name` and of `$1`, as the shell reads it after the `$`.
_PARAMETER_NAME = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*|[0-9]")
# The text after a `$` that makes it an expansion: a name, a special parameter, `{` or `(`.
_PARAMETER_START = re.compile(rb"[A-Za-z_][A-Za-z0-9_]*|[0-9@*#?$!{(-]")
_PATTERN_CHARACTER = re.compile(r"[*?\[]")
_BRACE_NUMBERS = re.compile(r"(-?\d{1,18})\.\.(-?\d{1,18})(?:\.\.(-?\d{1,18}))?")
_BRACE_LETTERS = re.compile(r"([A-Za-z])\.\.([A-Za-z])(?:\.\.(-?\d{1,18}))?")
_EXPANSION_START = frozenset(
    "abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ_0123456789{(@*#?$!-"
)
_ANSI_C_ESCAPES = {
    "a": "\a",
    "b": "\b",
    "e": "\x1b",
    "E": "\x1b",
    "f": "\f",
    "n": "\n",
    "r": "\r",
    "t": "\t",
    "v": "\v",
    "\\": "\\",
    "'": "'",
    '"': '"',
    "?": "?",
}


@dataclass(frozen=True)
class PathEffect:
    """One effect on one path.

    `path` is absolute and normalised with `posixpath.normpath`. When `is_glob` is set it is a
    shell pattern. `rule` is the stable id of the rule that produced the effect.
    """

    path: str
    effect: Effect
    rule: str
    is_glob: bool = False


@dataclass(frozen=True)
class ProgramCall:
    """One call of a program file, as the command line states it.

    `program` is the absolute, normalised path of the file. `arguments` are the words after
    the program. An argument is None when it is exactly one word whose text is not known,
    such as `"$(cat note.txt)"`. `arguments` is None when the number of words is not known:
    a word can become several words or none (an unquoted expansion, a pattern, the `{}` of
    `find -exec`, the words that `xargs` adds), or the grammar lost text of the source that
    holds the call (the result then has `parse-error`). A word list that is not None is the
    exact word list of the call. `cwd` is the directory in which the program runs, or None
    when it is not known.
    """

    program: str
    arguments: tuple[str | None, ...] | None
    cwd: str | None


@dataclass(frozen=True)
class WrittenFile:
    """A file that the command wrote in full, with a text that the command spells out.

    `text` is the content of the file when the command ends. `doubts` are the opaque reasons
    of the command that came after the write. Each one stands for something that may have
    changed the file again.
    """

    text: str
    doubts: tuple[str, ...] = ()


@dataclass(frozen=True)
class ScriptDoubt:
    """A program file that ran with a content that may not be the one the analysis used.

    `reasons` are the opaque reasons that came between the write of the known content and
    the run. The reason `changed_script_reason(path)` itself is among them when a known
    change is the cause: the caller said that the file may have changed, or another part of
    the command that runs at the same time or in a later turn of a loop changes the file.
    """

    path: str
    reasons: tuple[str, ...]


@dataclass(frozen=True)
class ShellAnalysis:
    """The result of `analyse`.

    `effects` are de-duplicated and in first-seen order. `opaque` holds one reason for each
    thing the analysis could not determine. `opaque_reads` are the reasons in `opaque` that
    stand only for reads (see `fieldkit.footprint.scope`); `hidden_changes` are the others.
    When `hidden_changes` is empty, every change the command makes is among `effects`.
    `hosts` are the network hosts the command contacts.
    `calls` are the calls of program files that the command makes, each one time, in
    first-seen order. What a program does is not known, so each program also has the reason
    `exec_reason(path)` in `opaque`, one time. A program that the command names with a
    pattern has the reason and no call: which file runs is not known. A declared launcher
    is not in `calls`: what it does is known, and it has an execute effect with
    `RULE_LAUNCHER`. A program file with a known content that an interpreter runs is not in
    `calls` either: its content was analysed.

    `files` holds each file that the command leaves behind with a content it spelled out.
    A content given to `analyse` is no longer the content of its file when a write or delete
    in `effects` reaches the path (see `change_reaches`) and its rule is not in
    `CONTENT_KEEPING_RULES`. `doubts` has one entry for each cause of a reason
    `changed_script_reason(path)` in `opaque`. `given_runs` names each path of the given
    contents that the command ran with the given text, each one time, in first-seen order.

    `module_directories` has each directory in which a Python run of the command looks
    first for a module, with the modules that the source of such a run imports. The key None
    stands for a directory that is not known. A run that the analysis could not read is not
    in it: it has an opaque reason of its own.

    `changes_directory` is true when the shell of the command may end in another working
    directory than the one it started in: it ran `cd`, `pushd` or `popd` outside a subshell,
    shell text that the analysis did not read, or sourced a file whose content came from an
    earlier command (that content can still turn out to be in doubt); or anywhere in it a
    command may have started a shell on the same file system that reads the input after the
    command (`su`, `sudo -i`, `tmux`: see `fieldkit.footprint.sessions`). A shell that keeps
    its directory from one command to the next then starts the next command in an unknown
    directory.

    `leaves_the_system` is true when anywhere in the command, in a subshell or a pipeline
    too, a command may have started a session on another host or under another root
    (`ssh host`, `chroot DIR`, `docker exec -it`) that reads the input after the command.
    The next command of such a shell may run there, where no path means what it says.
    """

    effects: tuple[PathEffect, ...]
    opaque: tuple[str, ...]
    hosts: tuple[str, ...]
    calls: tuple[ProgramCall, ...] = ()
    files: Mapping[str, WrittenFile] = field(default_factory=dict)
    doubts: tuple[ScriptDoubt, ...] = ()
    given_runs: tuple[str, ...] = ()
    module_directories: Mapping[str | None, frozenset[str]] = field(default_factory=dict)
    changes_directory: bool = False
    opaque_reads: tuple[str, ...] = ()
    leaves_the_system: bool = False

    @property
    def hidden_changes(self) -> tuple[str, ...]:
        """The reasons in `opaque` that can stand for a change."""
        reads = set(self.opaque_reads)
        return tuple(reason for reason in self.opaque if reason not in reads)


def exec_reason(path: str) -> str:
    """Return the opaque reason for a program file whose effects are not known."""
    return f"exec:{path}"


def changed_script_reason(path: str) -> str:
    """Return the opaque reason for a program file that may have changed before it ran.

    The effects of the content that the analysis knows are reported. The file may have had
    another content when it ran.
    """
    return f"script-may-have-changed:{path}"


def change_reaches(changed: str, is_pattern: bool, path: str) -> bool:
    """True when a write or delete of `changed` can change the file `path`.

    That is the case when `changed` names the file itself or a directory above it. Both
    paths are absolute and normalised. With `is_pattern`, `changed` is a pattern for
    `fieldkit.resources.path_matches`.
    """
    if not is_pattern:
        return path == changed or path.startswith(changed.rstrip("/") + "/")
    if not path.startswith(pattern_start(changed)):
        return False
    parts = path.split("/")
    return any(path_matches(changed, "/".join(parts[:end])) for end in range(len(parts), 1, -1))


def _entries_below(directory: str | None, paths: Iterable[str]) -> Iterator[str]:
    """Yield the entry of `directory` through which each path below the directory goes.

    For a directory that is not known, every name on a path can be such an entry.
    """
    if directory is None:
        for path in paths:
            yield from filter(None, path.split("/"))
        return
    prefix = directory.rstrip("/") + "/"
    for path in paths:
        if path.startswith(prefix) and len(path) > len(prefix):
            yield path[len(prefix) :].partition("/")[0]


def pattern_start(pattern: str) -> str:
    """Return the text in front of the first pattern character. Every match starts with it."""
    return _PATTERN_CHARACTER.split(pattern, maxsplit=1)[0]


def has_command_model(name: str) -> bool:
    """True when the analyser knows what the command with this name does with its arguments."""
    return find_model(name) is not None


def analyse(
    command: str,
    *,
    cwd: str = "/",
    cwd_reason: str | None = None,
    launchers: Sequence[tuple[str, str]] = (),
    files: Mapping[str, str] | None = None,
    changed: Container[str] = (),
) -> ShellAnalysis:
    """Analyse one shell command string. Never raises.

    `cwd` is the directory the command starts in. When it is not absolute the start directory
    is unknown, and every relative path is reported as unresolved. `cwd_reason` then names
    why: a relative path in the start directory gives that reason in place of
    `unresolved:<path>`.

    `launchers` declares program files that start a known command with the same arguments.
    Each entry is a pattern for `fieldkit.resources.path_matches` and a command name. The
    pattern is matched against the absolute, normalised path of the program. A command that
    names its program by a path that matches is analysed as the command with that name, and
    the launcher file gets an execute effect. The first entry that matches wins. A command name
    without a slash is never a launcher, because its path is not known. A command name without
    a model (see `has_command_model`) gives the reason `unknown-command:<name>`.

    `files` gives the content of files as earlier commands left it: the absolute, normalised
    path of each file and its text. `changed` names the paths in `files` whose file may have
    changed since: a run of such a file is analysed with the given text and has the reason
    `changed_script_reason(path)`.
    """
    start = _normalise_directory(cwd)
    analyser = _Analyser(start, tuple(launchers), files or {}, changed)
    if start is None:
        analyser.start_in_unknown_directory(cwd_reason)
    try:
        analyser.run_source(command, Stdin(StdinKind.INHERITED))
    except RecursionError:
        analyser.add_opaque(OPAQUE_NESTING_LIMIT)
        analyser.stop_early()
    except Exception as error:
        # The contract is that `analyse` never raises. An unexpected error is not hidden: it
        # becomes an opaque reason, so the caller knows that the result is incomplete.
        analyser.add_opaque(f"internal-error:{type(error).__name__}")
        analyser.stop_early()
    return analyser.result()


# -- words ------------------------------------------------------------------------------------


class _Kind(Enum):
    """How the shell treats one character of a word after quote removal."""

    # Unquoted source text: braces, glob characters and a leading tilde are active.
    LITERAL = "literal"
    # Result of an unquoted expansion: field splitting and glob characters are active.
    EXPANDED = "expanded"
    # Quoted or escaped text: nothing is active.
    QUOTED = "quoted"
    # Part of a pattern that stands for one path it matches: only glob characters are active.
    MATCHED = "matched"


_Char = tuple[str, _Kind]


@dataclass
class _Word:
    """A word while it is expanded.

    `quoted` is set when the word has a quoted part, because such a word is one field even
    when it is empty. `unresolved` names the parts whose value is not known. `matched` names
    the parts that stand for a path that a pattern matches: the word is then a pattern, and
    its text is not known.
    """

    chars: list[_Char] = field(default_factory=list)
    unresolved: list[str] = field(default_factory=list)
    matched: list[str] = field(default_factory=list)
    streams: list[str] = field(default_factory=list)
    quoted: bool = False

    def add(self, text: str, kind: _Kind) -> None:
        self.chars.extend((char, kind) for char in text)


def brief(text: str) -> str:
    """Return text from a command in a form short enough for an opaque reason."""
    text = text.strip()
    if len(text) <= _MAX_REASON_LENGTH:
        return text
    return text[:_MAX_REASON_LENGTH] + "..."


def _normalise_directory(path: str) -> str | None:
    if not path.startswith("/"):
        return None
    return normalise_path(path)


def normalise_path(path: str) -> str:
    """Return a path without `.` and `..` parts and without doubled slashes."""
    normalised = posixpath.normpath(path)
    # POSIX keeps exactly two leading slashes. On Linux they mean the same as one.
    if normalised.startswith("//"):
        return "/" + normalised.lstrip("/")
    return normalised


def _is_stream(path: str) -> bool:
    return path in _IGNORED_PATHS or path.startswith(_IGNORED_PREFIX)


def _literal_chars(text: str) -> list[_Char]:
    """Read unquoted source text: a backslash quotes the next character."""
    chars: list[_Char] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text):
            following = text[index + 1]
            if following != "\n":
                chars.append((following, _Kind.QUOTED))
            index += 2
        else:
            chars.append((char, _Kind.LITERAL))
            index += 1
    return chars


def _unescape(text: str, specials: str) -> str:
    """Remove the backslashes that quote one of `specials`. Backslash-newline disappears."""
    result: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char == "\\" and index + 1 < len(text) and text[index + 1] in specials:
            if text[index + 1] != "\n":
                result.append(text[index + 1])
            index += 2
        else:
            result.append(char)
            index += 1
    return "".join(result)


def _code_point(digits: str, base: int) -> str:
    value = int(digits, base)
    if value > 0x10FFFF or 0xD800 <= value <= 0xDFFF:
        return "\ufffd"
    return chr(value)


def _take(text: str, start: int, limit: int, allowed: str) -> str:
    end = start
    while end < len(text) and end - start < limit and text[end] in allowed:
        end += 1
    return text[start:end]


def _decode_ansi_c(text: str) -> str:
    """Decode the body of a `$'...'` string."""
    result: list[str] = []
    index = 0
    while index < len(text):
        char = text[index]
        if char != "\\" or index + 1 >= len(text):
            result.append(char)
            index += 1
            continue
        escape = text[index + 1]
        index += 2
        if escape in _ANSI_C_ESCAPES:
            result.append(_ANSI_C_ESCAPES[escape])
        elif escape in "01234567":
            digits = escape + _take(text, index, 2, "01234567")
            index += len(digits) - 1
            result.append(chr(int(digits, 8) & 0xFF))
        elif escape in "xuU":
            digits = _take(text, index, {"x": 2, "u": 4, "U": 8}[escape], "0123456789abcdefABCDEF")
            index += len(digits)
            result.append(_code_point(digits, 16) if digits else f"\\{escape}")
        elif escape == "c" and index < len(text):
            result.append(chr(ord(text[index]) & 0x1F))
            index += 1
        else:
            result.append(f"\\{escape}")
    return "".join(result)


def _unparsed_expansion(raw: str, *, commands_only: bool = False) -> str | None:
    """Return the first expansion left in literal text, with the rest of its line, or None.

    The grammar sometimes leaves a `$name` or `$(...)` of a here-document inside the literal
    text. Such text does not have a known value. With `commands_only`, only a command
    substitution counts.
    """
    index = 0
    while index < len(raw):
        char = raw[index]
        if char == "\\":
            index += 2
            continue
        following = raw[index + 1 : index + 2]
        is_command = char == "`" or (char == "$" and following == "(")
        is_parameter = char == "$" and following in _EXPANSION_START
        if is_command or (is_parameter and not commands_only):
            line_end = raw.find("\n", index)
            return brief(raw[index:] if line_end < 0 else raw[index:line_end])
        index += 1
    return None


def _sequence_values(first: int, last: int, step_text: str | None) -> range:
    """Return the values of a brace sequence, cut off after `_MAX_WORDS + 1` values.

    The extra value lets the caller see that the sequence is too long to enumerate.
    """
    step = abs(int(step_text)) if step_text else 1
    direction = 1 if last >= first else -1
    values = range(first, last + direction, direction * max(step, 1))
    return values[: _MAX_WORDS + 1]


def _brace_sequence(inner: str) -> list[str] | None:
    """Return the words of a `{1..5}` or `{a..e}` sequence, or None when it is not one."""
    numbers = _BRACE_NUMBERS.fullmatch(inner)
    if numbers is not None:
        first_text, last_text, step_text = numbers.groups()
        digits = (first_text.lstrip("-"), last_text.lstrip("-"))
        is_padded = any(len(text) > 1 and text.startswith("0") for text in digits)
        width = max(len(first_text), len(last_text)) if is_padded else 0
        values = _sequence_values(int(first_text), int(last_text), step_text)
        return [f"{value:0{width}d}" for value in values]
    letters = _BRACE_LETTERS.fullmatch(inner)
    if letters is not None:
        first_letter, last_letter, step_text = letters.groups()
        values = _sequence_values(ord(first_letter), ord(last_letter), step_text)
        return [chr(value) for value in values]
    return None


def _find_brace_group(chars: Sequence[_Char]) -> tuple[int, int, list[list[_Char]]] | None:
    """Find the first brace expansion. Returns (start, end, alternatives)."""
    for start, (char, kind) in enumerate(chars):
        if char != "{" or kind is not _Kind.LITERAL:
            continue
        depth = 0
        commas: list[int] = []
        end = -1
        for index in range(start, len(chars)):
            inner_char, inner_kind = chars[index]
            if inner_kind is not _Kind.LITERAL:
                continue
            if inner_char == "{":
                depth += 1
            elif inner_char == "}":
                depth -= 1
                if depth == 0:
                    end = index
                    break
            elif inner_char == "," and depth == 1:
                commas.append(index)
        if end < 0:
            continue
        if commas:
            bounds = [start, *commas, end]
            alternatives = [
                list(chars[left + 1 : right]) for left, right in itertools.pairwise(bounds)
            ]
            return start, end, alternatives
        inner = chars[start + 1 : end]
        if all(inner_kind is _Kind.LITERAL for _, inner_kind in inner):
            sequence = _brace_sequence("".join(inner_char for inner_char, _ in inner))
            if sequence is not None:
                return start, end, [[(c, _Kind.LITERAL) for c in text] for text in sequence]
    return None


def _expand_braces(chars: list[_Char]) -> list[list[_Char]] | None:
    """Apply brace expansion. Returns None when the result is too large to enumerate."""
    braces = sum(1 for char, kind in chars if char == "{" and kind is _Kind.LITERAL)
    if braces == 0:
        return [chars]
    if braces > _MAX_BRACES or len(chars) > _MAX_BRACE_WORD_LENGTH:
        return None
    results: list[list[_Char]] = []
    pending = [chars]
    while pending:
        current = pending.pop()
        group = _find_brace_group(current)
        if group is None:
            results.append(current)
            continue
        start, end, alternatives = group
        if len(results) + len(pending) + len(alternatives) > _MAX_WORDS:
            return None
        for alternative in reversed(alternatives):
            pending.append([*current[:start], *alternative, *current[end + 1 :]])
    return results


def _split_fields(chars: Sequence[_Char]) -> list[list[_Char]]:
    """Split a word at the whitespace that came from an unquoted expansion."""
    fields: list[list[_Char]] = []
    current: list[_Char] = []
    for char, kind in chars:
        if kind is _Kind.EXPANDED and char in " \t\n":
            if current:
                fields.append(current)
                current = []
        else:
            current.append((char, kind))
    if current:
        fields.append(current)
    return fields


def _has_active_glob(chars: Sequence[_Char]) -> bool:
    """True when a word has a glob character that the shell treats as one.

    An unquoted `[` is one when a `]` follows with at least one character between them.
    """
    last_closing_bracket = max(
        (index for index, (char, _) in enumerate(chars) if char == "]"), default=-1
    )
    for index, (char, kind) in enumerate(chars):
        if kind is _Kind.QUOTED:
            continue
        if char in "*?" or (char == "[" and last_closing_bracket >= index + 2):
            return True
    return False


def _to_argument(chars: Sequence[_Char], source: str, matched: Sequence[str] = ()) -> Argument:
    if not _has_active_glob(chars):
        return Argument(value="".join(char for char, _ in chars), source=source)
    pattern = "".join(escape_glob(char) if kind is _Kind.QUOTED else char for char, kind in chars)
    return Argument(
        value=pattern, source=source, is_glob=True, unresolved=tuple(dict.fromkeys(matched))
    )


def _call_words(arguments: Sequence[Argument]) -> tuple[str | None, ...] | None:
    """Return the words of a call, or None when their number is not known."""
    if any(argument.can_split for argument in arguments):
        return None
    return tuple(argument.text for argument in arguments)


def _has_unexpanded_reference(chars: Sequence[_Char]) -> bool:
    """True when an unquoted `$` stands in front of unquoted text that it expands.

    The shell never keeps such a `$` as text. It is in a word only when the analyser did not
    see the expansion: the grammar did not parse it, or a brace expansion or a line
    continuation put the two parts together.
    """
    return any(
        first == ("$", _Kind.LITERAL) and kind is _Kind.LITERAL and char in _EXPANSION_START
        for first, (char, kind) in itertools.pairwise(chars)
    )


def _has_assignment_tilde(chars: Sequence[_Char]) -> bool:
    """True when an assignment value has a tilde that the shell expands."""
    for index, (char, kind) in enumerate(chars):
        if char != "~" or kind is not _Kind.LITERAL:
            continue
        if index == 0 or chars[index - 1] == (":", _Kind.LITERAL):
            return True
    return False


def _remove_pattern(value: str, pattern: str, operator: str) -> str:
    """Apply `${value#pattern}`, `##`, `%` or `%%`."""
    cuts = range(len(value) + 1)
    if operator in {"#", "##"}:
        for cut in cuts if operator == "#" else reversed(cuts):
            if fnmatch.fnmatchcase(value[:cut], pattern):
                return value[cut:]
        return value
    for cut in reversed(cuts) if operator == "%" else cuts:
        if fnmatch.fnmatchcase(value[cut:], pattern):
            return value[:cut]
    return value


# -- state ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class _Source:
    """Shell source in the form the parser read it.

    The grammar cuts a word in front of some `$name`: it reads `$a/$b.csv` as the word `$a/$`
    and a second word `b.csv`. It reads `${name}` correctly, and the shell gives both forms
    the same meaning. `data` therefore has such a name in braces. `added` holds the offsets
    of these braces in `data`, so that `text` returns the text of the command as written.
    """

    data: bytes
    added: frozenset[int] = frozenset()

    def text(self, start: int, end: int) -> str:
        data = self.data[start:end]
        if self.added:
            kept = (byte for offset, byte in enumerate(data, start) if offset not in self.added)
            data = bytes(kept)
        return data.decode("utf-8", errors="replace")


def _cut_names(data: bytes, root: Node) -> list[tuple[int, int]]:
    """Find each `$name` that the grammar read as a lone `$` and a separate word.

    Returns the byte range of each name, in source order.
    """
    names: list[tuple[int, int]] = []
    stack = [root]
    while stack:
        node = stack.pop()
        stack.extend(node.children)
        parent = node.parent
        if node.type == "$" and parent is not None and parent.type not in _EXPANSION_TYPES:
            name = _PARAMETER_NAME.match(data, node.end_byte)
            if name is not None:
                names.append(name.span())
    return sorted(names)


def _parser_input(data: bytes) -> bytes:
    """Return `data` with each character the parser must not see replaced by a stand-in.

    `data` is UTF-8. The result has the same length and the same characters at the same
    offsets, except the replaced ones (see `_UNSAFE_CATEGORIES`).
    """
    if data.isascii():
        return data
    text = data.decode("utf-8")
    safe = "".join(
        _STAND_INS[len(char.encode())] if unicodedata.category(char) in _UNSAFE_CATEGORIES else char
        for char in text
    ).encode()
    assert len(safe) == len(data)
    return safe


def _parse_tree(data: bytes) -> Node:
    return Parser(_LANGUAGE).parse(_parser_input(data)).root_node


def _parse_source(text: str) -> tuple[_Source, Node]:
    """Parse shell source. Returns the source as it was parsed and the root of its tree."""
    data = text.encode("utf-8", errors="replace")
    is_added = bytes(len(data))
    root = _parse_tree(data)
    for _ in range(_MAX_PARSES):
        names = [] if root.has_error else _cut_names(data, root)
        if not names:
            break
        pieces: list[bytes] = []
        flags: list[bytes] = []
        cursor = 0
        for start, end in names:
            pieces += [data[cursor:start], b"{", data[start:end], b"}"]
            flags += [is_added[cursor:start], b"\x01", is_added[start:end], b"\x01"]
            cursor = end
        data = b"".join([*pieces, data[cursor:]])
        is_added = b"".join([*flags, is_added[cursor:]])
        root = _parse_tree(data)
    added = frozenset(offset for offset, flag in enumerate(is_added) if flag)
    return _Source(data, added), root


@dataclass(frozen=True)
class _Function:
    source: _Source
    body: Node


@dataclass(frozen=True)
class _Matches:
    """The value of a variable that is one of the paths a pattern matches.

    A `for` loop over a glob gives its variable such a value. `pattern` is a glob pattern in
    which literal glob characters are quoted with `escape_glob`.
    """

    pattern: str


_Value = str | _Matches | None
_Environment = Mapping[str, _Value]


@dataclass
class _State:
    """What the analysis knows at one point of the command.

    `cwd` is None when the directory is unknown. `cwd_reason` is then the reason for a
    relative path, when the directory is the unknown one the command started in.
    `changed_directory` is true when this shell changed its directory, or may have. A
    variable maps to None when it is assigned but its value is unknown. A variable that is
    not in the map was never assigned in the command, so its value comes from the environment
    and is unknown as well.
    """

    cwd: str | None
    cwd_reason: str | None = None
    changed_directory: bool = False
    variables: dict[str, _Value] = field(default_factory=dict)
    exported: set[str] = field(default_factory=set)
    functions: dict[str, _Function] = field(default_factory=dict)

    def fork(self) -> _State:
        return _State(
            cwd=self.cwd,
            cwd_reason=self.cwd_reason,
            changed_directory=self.changed_directory,
            variables=dict(self.variables),
            exported=set(self.exported),
            functions=dict(self.functions),
        )

    def move(self, cwd: str | None) -> None:
        """The shell changed its directory, or may have: `cwd` is the new one, if known."""
        self.cwd = cwd
        self.cwd_reason = None
        self.changed_directory = True


def _sets_parameters(arguments: Sequence[Argument]) -> bool:
    """True when `set` with these words can give the positional parameters other values.

    Only words that are options keep the parameters: `set -e`, `set -euo pipefail`,
    `set +x`. The option `o` takes the next word as its value.
    """
    takes_value = False
    for argument in arguments:
        word = argument.value
        if word is None:
            return True
        if takes_value:
            takes_value = False
        elif word in {"-", "--"} or not word.startswith(("-", "+")):
            return True
        else:
            takes_value = "o" in word[1:]
    return False


def _loop_value(item: Argument) -> _Value:
    """Return what a loop variable is for one word of the loop.

    A pattern runs the loop once for each path it matches, so the variable is one of them.
    """
    if item.is_glob and item.value is not None:
        return _Matches(item.value)
    return item.value


_MISSING = object()


def _merge_states(states: Sequence[_State]) -> _State:
    """Keep what all the given states agree on. Everything else becomes unknown."""
    first = states[0]
    merged = _State(cwd=first.cwd if all(state.cwd == first.cwd for state in states) else None)
    if all(state.cwd_reason == first.cwd_reason for state in states):
        merged.cwd_reason = first.cwd_reason
    merged.changed_directory = any(state.changed_directory for state in states)
    for state in states:
        merged.exported |= state.exported
        merged.functions.update(state.functions)
    names = dict.fromkeys(name for state in states for name in state.variables)
    for name in names:
        values = {state.variables.get(name, _MISSING) for state in states}
        merged.variables[name] = first.variables.get(name) if len(values) == 1 else None
    return merged


@dataclass
class _Mutations:
    """What a part of the command can change in the shell state."""

    names: set[str] = field(default_factory=set)
    all_variables: bool = False
    directory: bool = False


@dataclass
class _Redirection:
    """The redirections of one command.

    `arguments` are words that the grammar attaches to a redirection although they belong to
    the command. `continuation` holds the statements that the grammar nests inside a
    here-document redirection: the rest of a pipeline or of an `&&` / `||` list.
    """

    stdin: Stdin | None = None
    arguments: list[Argument] = field(default_factory=list)
    continuation: list[tuple[Node, str]] = field(default_factory=list)
    # The file of the first redirection that gives standard output a new, empty file.
    stdout: Argument | None = None
    # False when another redirection also takes standard output, or can put other text into
    # the same file: a second file, an append, a copy of a descriptor, the error text.
    is_stdout_plain: bool = True

    def add_output(self, target: Argument, operator: str, descriptor: str | None) -> None:
        """Take note of a redirection of output to a file."""
        if operator in {">", ">|"} and descriptor in {None, "1"} and self.stdout is None:
            self.stdout = target
        elif not (descriptor == "2" and operator in {">", ">|", ">>"} and _names_stream(target)):
            self.is_stdout_plain = False

    def merge_output(self, other: _Redirection) -> None:
        """Add the output redirections of another part of the same command."""
        if self.stdout is not None and other.stdout is not None:
            self.is_stdout_plain = False
        self.stdout = self.stdout or other.stdout
        self.is_stdout_plain &= other.is_stdout_plain

    @property
    def output(self) -> Argument | None:
        """The file whose content is exactly the standard output of the command, if any."""
        return self.stdout if self.is_stdout_plain else None


def _names_stream(target: Argument) -> bool:
    return target.value is not None and _is_stream(normalise_path(target.value))


@dataclass(frozen=True)
class _Content:
    """The content of one file as the analysis knows it.

    `since` is the time of the write on the clock of opaque reasons. `has_changed` is set for
    a content from the caller that may have changed before the command started.
    """

    text: str
    since: int
    has_changed: bool = False


class _Files:
    """The files whose content is known at one point of the command.

    The caller can give many contents, so the given contents are never walked: a given
    content is known as long as no change of the command reaches its path.
    """

    def __init__(self, given: Mapping[str, str], changed: Container[str]) -> None:
        self._given = given
        self._changed = changed
        self._written: dict[str, _Content] = {}
        # The writes and deletes of the command so far: path or pattern, and which it is.
        self._changes: dict[tuple[str, bool], None] = {}

    def get(self, path: str) -> _Content | None:
        content = self._written.get(path)
        if content is not None:
            return content
        text = self._given.get(path)
        if text is None or any(change_reaches(*change, path) for change in self._changes):
            return None
        return _Content(text, 0, path in self._changed)

    def write(self, path: str, content: _Content) -> None:
        self._written[path] = content

    def drop(self, path: str) -> None:
        """Forget a content that the command wrote."""
        self._written.pop(path, None)

    def change(self, changed: str, is_pattern: bool) -> list[str]:
        """A write or delete of `changed` ran. Return the written files it reaches."""
        self._changes[changed, is_pattern] = None
        reached = [path for path in self._written if change_reaches(changed, is_pattern, path)]
        for path in reached:
            del self._written[path]
        return reached

    @property
    def written(self) -> Mapping[str, _Content]:
        return self._written


@dataclass(frozen=True)
class _ModuleSearch:
    """The directory in which one Python run looks first for a module.

    `directory` is None when it is not known. `is_current` is set when the entry is the
    working directory at the time of each import, which the source can change.
    """

    directory: str | None
    is_current: bool = False


class _PartKind(Enum):
    """Why a part of the command does not run exactly one time, in sequence."""

    # It runs or not: a branch, the right side of `||`, a background job.
    BRANCH = "branch"
    # Its elements run any number of times, in any order: the body of a loop, the programs
    # that Python source starts.
    LOOP = "loop"
    # Its elements run one time each, at the same time: a pipeline.
    PIPELINE = "pipeline"


@dataclass
class _Part:
    """A part of the command that does not run exactly one time, in sequence.

    The part keeps what each of its elements does with the known contents. `element` is the
    index of the element that is analysed. `clock` is the time on the clock of opaque reasons
    at which the part started.
    """

    kind: _PartKind
    clock: int
    element: int = 0
    # Path -> the element that set the content that the file has now.
    set_by: dict[str, int] = field(default_factory=dict)
    # Element -> the paths it ran with a content that it did not set itself.
    used: dict[int, set[str]] = field(default_factory=dict)
    # Element -> its writes and deletes: path or pattern, and which it is.
    changed: dict[int, set[tuple[str, bool]]] = field(default_factory=dict)
    # The elements with an opaque reason.
    doubted: set[int] = field(default_factory=set)
    # The paths that ran with a known content in the part.
    ran: set[str] = field(default_factory=set)

    def raced(self) -> list[tuple[str, bool]]:
        """Return the files that ran with a content that another run of the part can change.

        In a loop, a later turn runs the file as any element left it in an earlier turn. In
        a pipeline, another element can change the file before this element reads it. Each
        path comes with True when a known change is the cause, and False when an opaque
        reason is.
        """
        raced: dict[str, bool] = {}
        if self.kind is _PartKind.BRANCH:
            return []
        for element, paths in self.used.items():
            others = {*self.changed, *self.doubted}
            if self.kind is _PartKind.PIPELINE:
                others.discard(element)
            for path in sorted(paths):
                is_changed = any(
                    change_reaches(changed, is_pattern, path)
                    for other in others
                    for changed, is_pattern in self.changed.get(other, ())
                )
                if is_changed or any(other in self.doubted for other in others):
                    raced[path] = raced.get(path, False) or is_changed
        return list(raced.items())


def _interpreter_line(text: str) -> list[str] | None:
    """Return the words of the `#!` line of a program file, or None when it has none.

    The system gives the text after the interpreter to it as one word. `env -S` splits its
    word at blanks.
    """
    first = text.split("\n", 1)[0]
    if not first.startswith("#!"):
        return None
    words = first[2:].split(None, 1)
    if not words or not words[0].startswith("/"):
        return None
    program = normalise_path(words[0])
    rest = words[1].strip() if len(words) > 1 else ""
    directory, name = posixpath.split(program)
    if name != "env" or directory not in SYSTEM_BINARY_DIRECTORIES:
        if not rest:
            return [program]
        return None if any(blank in rest for blank in " \t") else [program, rest]
    command = rest.split()
    if command[:1] == ["-S"]:
        command = command[1:]
    elif len(command) != 1:
        return None
    return command or None


def _has_dropped_text(data: bytes, root: Node) -> bool:
    """True when the grammar skipped source text without marking an error.

    The children of a statement cover all of its text except whitespace and line
    continuations. The one known exception is a lone `-` word, which the grammar drops in
    front of some redirections and strings. The analyser puts that word back, so it is not
    counted here.
    """
    stack = [root]
    while stack:
        node = stack.pop()
        children = node.children
        stack.extend(children)
        if node.type not in _STATEMENT_GAP_CONTAINERS or not children:
            continue
        is_root = node.type == "program"
        cursor = 0 if is_root else node.start_byte
        for child in children:
            gap = data[cursor : child.start_byte].replace(b"\\\n", b"").strip()
            is_restored_dash = gap == b"-" and node.type in {"command", "redirected_statement"}
            if gap and not is_restored_dash:
                return True
            cursor = max(cursor, child.end_byte)
        end = len(data) if is_root else node.end_byte
        if data[cursor:end].replace(b"\\\n", b"").strip():
            return True
    return False


# -- analyser ---------------------------------------------------------------------------------


class _Analyser:
    """Walks the parse tree of a command and collects effects, opaque reasons and hosts."""

    def __init__(
        self,
        cwd: str | None,
        launchers: tuple[tuple[str, str], ...] = (),
        files: Mapping[str, str] | None = None,
        changed: Container[str] = (),
    ) -> None:
        self._launchers = launchers
        self._effects: dict[PathEffect, None] = {}
        self._opaque = Reasons()
        self._hosts: dict[str, None] = {}
        self._calls: dict[ProgramCall, None] = {}
        self._state = _State(cwd=cwd)
        # True when the analysis stopped before the end of the command.
        self._stopped_early = False
        # The sessions that a command may have started, from any shell of the command: an
        # interactive program reads the terminal also from a subshell or a pipeline.
        self._sessions: set[Session] = set()
        self._source = _Source(b"")
        self._depth = 0
        self._shell_depth = 0
        self._dispatch_depth = 0
        # What the last command printed, with the dispatch depth of that command.
        self._printed: tuple[int, PathList] | None = None
        self._printed_text: tuple[int, str] | None = None
        self._printed_path: tuple[int, Argument] | None = None
        self._files = _Files(files or {}, changed)
        # The clock of the opaque reasons that can stand for a change: each such reason has
        # the time at which it last came up. A reason that stands only for reads changes no
        # file, so it does not move the clock.
        self._clock = 0
        # The number of opaque reasons of either scope that came up so far, with repeats.
        self._reported = 0
        self._reason_times: dict[str, int] = {}
        self._doubts: dict[ScriptDoubt, None] = {}
        # The files that ran with a content from the caller.
        self._given_runs: dict[str, None] = {}
        # Directory in which a Python run looks first for a module -> the modules that the
        # source of such a run imports. None is a directory that is not known.
        self._module_directories: dict[str | None, dict[str, None]] = {}
        # The parts that are analysed now, the outer one first.
        self._parts: list[_Part] = []
        # False from the point after which a write is not certain to run in sequence.
        self._sets_contents = True
        # The files that ran with a known content in a job beside the statements that
        # follow it. Such a job can start the file after a later statement.
        self._ran_beside: dict[str, None] = {}
        # True while the walk is in source of which the grammar lost text. The lost text
        # can be a word of any command of that source.
        self._has_lost_text = False
        self._statements = 0
        self._active_functions: set[str] = set()
        self._handlers: dict[str, Callable[[Node, Stdin], None]] = {
            "command": self._command,
            "redirected_statement": self._redirected,
            "pipeline": self._pipeline,
            "list": self._list,
            "subshell": self._subshell,
            "compound_statement": self._compound,
            "do_group": self._children,
            "negated_command": self._children,
            "if_statement": self._if,
            "while_statement": self._while,
            "for_statement": self._for,
            "c_style_for_statement": self._c_style_for,
            "case_statement": self._case,
            "function_definition": self._function_definition,
            "test_command": self._test_command,
            "variable_assignment": self._assignment,
            "variable_assignments": self._children,
            "declaration_command": self._declaration,
            "unset_command": self._unset,
            "file_redirect": self._bare_redirect,
            "herestring_redirect": self._bare_redirect,
            "heredoc_redirect": self._bare_redirect,
        }

    @property
    def clock(self) -> int:
        """The number of opaque reasons for a change that came up so far, with repeats."""
        return self._clock

    @property
    def reported(self) -> int:
        """The number of opaque reasons of either scope that came up so far, with repeats."""
        return self._reported

    def result(self) -> ShellAnalysis:
        for name in self._shadowed_modules():
            self._opaque.add(import_shadowed_reason(name), Hides.CHANGES)
        return ShellAnalysis(
            changes_directory=self._state.changed_directory
            or self._stopped_early
            or Session.SAME_SYSTEM in self._sessions,
            leaves_the_system=Session.ELSEWHERE in self._sessions,
            effects=tuple(self._effects),
            opaque=self._opaque.all(),
            opaque_reads=self._opaque.reads(),
            hosts=tuple(self._hosts),
            calls=tuple(self._calls),
            files={
                path: WrittenFile(content.text, tuple(self._reasons_since(content.since)))
                for path, content in self._files.written.items()
            },
            doubts=tuple(self._doubts),
            given_runs=tuple(self._given_runs),
            module_directories={
                directory: frozenset(modules)
                for directory, modules in self._module_directories.items()
            },
        )

    def _shadowed_modules(self) -> list[str]:
        """Return the modules of which a file that the command changed can take the place."""
        changed = [
            effect.path
            for effect in self._effects
            if effect.effect in _CHANGE_EFFECTS
            and not effect.is_glob
            and effect.rule not in CONTENT_KEEPING_RULES
        ]
        shadowed: dict[str, None] = {}
        for directory, imported in self._module_directories.items():
            found = {
                module
                for entry in _entries_below(directory, changed)
                if (module := module_of_entry(entry)) is not None
            }
            shadowed.update(dict.fromkeys(shadowed_modules(found, imported)))
        return list(shadowed)

    # -- recording ----------------------------------------------------------------------

    def add_opaque(self, reason: str, hides: Hides = Hides.CHANGES) -> None:
        self._opaque.add(reason, hides)
        self._reported += 1
        if hides is Hides.CHANGES:
            self._tick(reason)

    def _tick(self, reason: str) -> None:
        """Record that something came up that can change any file."""
        self._clock += 1
        self._reason_times[reason] = self._clock
        for part in self._parts:
            part.doubted.add(part.element)
        for path in self._ran_beside:
            # The job may start the file only now, after what the reason stands for.
            self._opaque.add(changed_script_reason(path), Hides.CHANGES)
            self._doubts.setdefault(ScriptDoubt(path, (reason,)))

    def _reasons_since(self, time: int) -> list[str]:
        """Return the opaque reasons that came up after `time`."""
        return [reason for reason, latest in self._reason_times.items() if latest > time]

    def report_unresolved(self, argument: Argument, hides: Hides = Hides.CHANGES) -> None:
        """Report an argument whose value is unknown. `hides` is what the value can hide."""
        if argument.value is None:
            for text in argument.unresolved or (argument.source,):
                self.add_opaque(f"unresolved:{brief(text)}", hides)

    def text(self, argument: Argument, hides: Hides = Hides.CHANGES) -> str | None:
        """Return the text of an argument that is read as text, or None after reporting it."""
        if argument.text is None:
            for text in argument.unresolved or (argument.source,):
                self.add_opaque(f"unresolved:{brief(text)}", hides)
        return argument.text

    def resolve(self, argument: Argument, hides: Hides) -> str | None:
        """Return the absolute path an argument names, or None after reporting why not.

        `hides` is what a path that is not known can hide.
        """
        if argument.value is None:
            self.report_unresolved(argument, hides)
            return None
        if not argument.value:
            return None
        path = self._absolute(argument.value)
        if path is None:
            reason = self._state.cwd_reason or f"unresolved:{brief(argument.value)}"
            self.add_opaque(reason, hides)
        return path

    def start_in_unknown_directory(self, reason: str | None) -> None:
        """The command starts in an unknown directory, for `reason` (see `analyse`)."""
        self._state.cwd = None
        self._state.cwd_reason = reason

    def _skip(self, reason: str) -> None:
        """Report a part of the shell text that the analysis does not read.

        The part runs in the current shell, so it may change the directory.
        """
        self.add_opaque(reason)
        self._state.changed_directory = True

    def stop_early(self) -> None:
        """The analysis ends before the end of the command: the rest can change anything."""
        self._stopped_early = True

    def _absolute(self, value: str) -> str | None:
        """Return the absolute path that `value` names, or None when the directory is unknown."""
        if value.startswith("/"):
            return normalise_path(value)
        if self._state.cwd is None:
            return None
        return normalise_path(posixpath.join(self._state.cwd, value))

    def record(self, argument: Argument, effect: Effect, rule: str) -> None:
        path = self.resolve(argument, hides_for(effect))
        if rule in DIRECTORY_RULES and path in ("/", self._state.cwd):
            return
        if path is not None and not _is_stream(path):
            self._effects.setdefault(PathEffect(path, effect, rule, argument.is_glob))
            if effect in _CHANGE_EFFECTS and rule not in CONTENT_KEEPING_RULES:
                self._change_file(path, argument.is_glob)

    # -- file contents ------------------------------------------------------------------

    def _change_file(self, changed: str, is_pattern: bool) -> None:
        """A write or delete of `changed` ran: the files it reaches have an unknown content."""
        reached = self._files.change(changed, is_pattern)
        for part in self._parts:
            part.changed.setdefault(part.element, set()).add((changed, is_pattern))
            for path in reached:
                part.set_by.pop(path, None)
        started_late = [
            path for path in self._ran_beside if change_reaches(changed, is_pattern, path)
        ]
        for path in started_late:
            # A job beside this statement may start the file only now, with another content.
            del self._ran_beside[path]
            self._doubt_script(path, [changed_script_reason(path)])

    def set_content(self, target: Argument, text: str) -> None:
        """A command made `text` the content of the file `target`, after its write effect."""
        if not self._sets_contents or target.is_glob or target.text is None:
            return
        path = self._absolute(target.text)
        if path is None or _is_stream(path):
            return
        self._files.write(path, _Content(text, self._clock))
        for part in self._parts:
            part.changed.setdefault(part.element, set()).add((path, False))
            part.set_by[path] = part.element

    def record_printed_text(self, depth: int, text: str) -> None:
        self._printed_text = (depth, text)

    def record_printed_path(self, depth: int, path: Argument) -> None:
        self._printed_path = (depth, path)

    def _begin_part(self, kind: _PartKind) -> _Part:
        part = _Part(kind, self._clock)
        self._parts.append(part)
        return part

    def _end_part(self, part: _Part) -> None:
        """Leave a part: what it set is not known after it, and its races are reported."""
        self._parts.pop()
        for path in part.set_by:
            self._files.drop(path)
            for outer in self._parts:
                outer.set_by.pop(path, None)
        reasons = self._reasons_since(part.clock)
        for path, is_changed in part.raced():
            causes = [changed_script_reason(path)] if is_changed else reasons
            self._doubt_script(path, causes)

    @contextmanager
    def _part(self, kind: _PartKind) -> Iterator[_Part]:
        """Analyse what the caller does inside as one part of the command."""
        part = self._begin_part(kind)
        try:
            yield part
        finally:
            self._end_part(part)

    def _doubt_script(self, path: str, causes: Sequence[str]) -> None:
        """Record that the file ran with a content that may not be the known one."""
        self._opaque.add(changed_script_reason(path), Hides.CHANGES)
        self._doubts.setdefault(ScriptDoubt(path, tuple(causes)))
        # What ran is not known for certain, so it can change any file as its causes can.
        for cause in causes:
            self._tick(cause)

    def run_script(
        self,
        program: Argument,
        arguments: Sequence[Argument] | None,
        rule: str,
        interpreter: Interpreter | None,
        stdin: Stdin,
        environment: _Environment,
        imports: ImportDirectory | _ModuleSearch | None = ImportDirectory.OF_SCRIPT,
    ) -> bool:
        """Analyse a program file as the program it is, when its content is known.

        `imports` says where a Python run of the file looks first for a module (see
        `_module_search`). Returns False when the content is not known or the way it runs
        is not modelled. Nothing is recorded then.
        """
        if program.is_glob or program.text is None:
            return False
        if self._has_lost_text:
            # The words of the call are not known, as for a call of an unknown program.
            arguments = None
        path = self._absolute(program.text)
        if path is None or _is_stream(path):
            return False
        content = self._files.get(path)
        if content is None:
            return False
        if interpreter is None:
            if rule != RULE_DIRECT_EXECUTION or arguments is None:
                return False
            words = self._interpreter_words(content.text)
            if words is None:
                return False
            # The system starts the interpreter of the `#!` line with the path of the file.
            self._effects.setdefault(PathEffect(path, Effect.EXECUTE, rule))
            argv = [*map(Argument.literal, words), program, *arguments]
            self.dispatch(argv, stdin, environment)
            return True
        self._effects.setdefault(PathEffect(path, Effect.EXECUTE, rule))
        if path not in self._files.written:
            self._given_runs.setdefault(path)
        causes = self._reasons_since(content.since)
        if content.has_changed:
            causes.append(changed_script_reason(path))
        for part in self._parts:
            part.ran.add(path)
            if part.set_by.get(path) != part.element:
                part.used.setdefault(part.element, set()).add(path)
        if causes:
            self._doubt_script(path, causes)
        if interpreter is Interpreter.SOURCED and (causes or path not in self._files.written):
            # The file runs in the current shell. Its content came from an earlier command or
            # is in doubt, and a later check can still find the content in doubt (see
            # `fieldkit.enrich`), so the real file may change the directory.
            self._state.changed_directory = True
        if self._shell_depth >= _MAX_SHELL_DEPTH:
            if interpreter is Interpreter.SOURCED:
                self._skip(OPAQUE_NESTING_LIMIT)
            else:
                self.add_opaque(OPAQUE_NESTING_LIMIT)
        elif interpreter is Interpreter.PYTHON:
            words_of_call = None if arguments is None else _call_words([program, *arguments])
            self._shell_depth += 1
            try:
                self._run_python_text(content.text, environment, words_of_call, path, imports)
            finally:
                self._shell_depth -= 1
        elif interpreter is Interpreter.SHELL:
            saved = self._state
            self._state = self._child_state(environment)
            self._set_parameters(program, arguments)
            try:
                self._run_shell_text(path, content, stdin)
            finally:
                self._state = saved
        else:
            if arguments:
                self._set_parameters(None, arguments)
            self._run_shell_text(path, content, stdin)
            if arguments:
                # The parameters of the caller come back. The analysis did not keep them.
                self.forget_variables(_PARAMETERS)
        return True

    def _run_shell_text(self, path: str, content: _Content, stdin: Stdin) -> None:
        """Analyse the content of a program file that a shell runs."""
        self.run_source(content.text, stdin)
        if self._files.get(path) != content:
            # A shell reads its program while it runs. After a change of the file, what it
            # reads is not the rest of the known text.
            self._doubt_script(path, [changed_script_reason(path)])

    def _interpreter_words(self, text: str) -> list[str] | None:
        """Return the command of the `#!` line when it starts Python or a shell, or None."""
        words = _interpreter_line(text)
        if words is None:
            return None
        program = words[0]
        if "/" not in program:
            return words if is_interpreter(program) else None
        launcher = self._find_launcher(Argument.literal(program))
        if launcher is not None:
            return words if is_interpreter(launcher[1]) else None
        directory, name = posixpath.split(program)
        is_modelled = directory in SYSTEM_BINARY_DIRECTORIES and is_interpreter(name)
        return words if is_modelled else None

    def _set_parameters(
        self, program: Argument | None, arguments: Sequence[Argument] | None
    ) -> None:
        """Give the positional parameters the words of a call. None keeps `$0` as it is."""
        variables = self._state.variables
        words = None if arguments is None else _call_words(arguments)
        if program is not None:
            variables["0"] = program.text
        for index, name in enumerate(_PARAMETERS):
            if words is None:
                variables[name] = None
            else:
                variables[name] = words[index] if index < len(words) else ""

    # -- programs -----------------------------------------------------------------------

    def record_execution(
        self, program: Argument, arguments: Sequence[Argument] | None, rule: str
    ) -> None:
        """Record that a program file runs. What the program does is not known.

        `arguments` are the words that the program gets, or None when they are not known.
        """
        path = self.resolve(program, Hides.CHANGES)
        if path is not None:
            if not _is_stream(path):
                self._effects.setdefault(PathEffect(path, Effect.EXECUTE, rule, program.is_glob))
            if not program.is_glob:
                words = None
                if arguments is not None and not self._has_lost_text:
                    # A word that the grammar lost can be one of the words of this call.
                    words = _call_words(arguments)
                self._calls.setdefault(ProgramCall(path, words, self._state.cwd))
            self.add_opaque(exec_reason(path))

    def record_printed(self, depth: int, paths: PathList) -> None:
        self._printed = (depth, paths)

    def record_host(self, url: Argument) -> None:
        text = self.text(url)
        if text is None:
            return
        host = url_host(text)
        if host is None:
            self.add_opaque(f"unresolved:{brief(text)}")
        else:
            self._hosts.setdefault(host)

    def change_directory(self, target: Argument | None) -> None:
        """Move the shell to `target`. None means the new directory is unknown.

        A directory that is not known hides nothing by itself: a later relative path has a
        reason of its own, with the scope of its effect.
        """
        if target is None:
            self._state.move(None)
        elif target.is_glob:
            self.add_opaque(f"unresolved:{brief(target.source)}", Hides.READS)
            self._state.move(None)
        elif target.value != "":
            self._state.move(self.resolve(target, Hides.READS))

    def forget_variables(self, names: Iterable[str] | None) -> None:
        for name in self._state.variables if names is None else names:
            self._state.variables[name] = None

    # -- sources ------------------------------------------------------------------------

    def run_source(self, text: str, stdin: Stdin) -> None:
        """Parse shell source and analyse it in the current state."""
        source, root = _parse_source(text)
        has_lost_text = root.has_error or _has_dropped_text(source.data, root)
        saved = self._source, self._has_lost_text
        self._source = source
        self._has_lost_text |= has_lost_text
        self._shell_depth += 1
        try:
            if has_lost_text:
                self._skip(OPAQUE_PARSE_ERROR)
            self._block(root.children, stdin)
        finally:
            self._source, self._has_lost_text = saved
            self._shell_depth -= 1

    def run_shell(
        self,
        script: Argument,
        *,
        isolated: bool,
        environment: _Environment,
        stdin: Stdin,
    ) -> None:
        """Analyse a script given as a word: `bash -c`, `eval`, a here-document for `sh`."""
        text = self.text(script)
        if text is None:
            if not isolated:
                self._weaken(_Mutations(all_variables=True, directory=True))
            return
        if self._shell_depth >= _MAX_SHELL_DEPTH:
            if isolated:
                self.add_opaque(OPAQUE_NESTING_LIMIT)
            else:
                self._skip(OPAQUE_NESTING_LIMIT)
            return
        if not isolated:
            self.run_source(text, stdin)
            return
        saved = self._state
        self._state = self._child_state(environment)
        try:
            self.run_source(text, stdin)
        finally:
            self._state = saved

    def run_python(
        self, source: Argument, environment: _Environment, imports: ImportDirectory
    ) -> None:
        text = self.text(source)
        if text is not None:
            self._run_python_text(text, environment, None, None, imports)

    def load_modules(self, imports: ImportDirectory) -> None:
        """Record a Python run that loads modules and has no source for the analysis."""
        search = self._module_search(imports, None)
        if search is not None:
            self._module_directories.setdefault(search.directory, {})

    def _module_search(
        self, imports: ImportDirectory | _ModuleSearch | None, file: str | None
    ) -> _ModuleSearch | None:
        """Return where a Python run looks first for a module, or None for no directory.

        `imports` names the kind of directory. For a file that runs inside another Python
        run, it is the search of that run. `file` is the path of the program file.
        """
        if not isinstance(imports, ImportDirectory):
            return imports
        if imports is ImportDirectory.NONE:
            return None
        if imports is ImportDirectory.OF_SCRIPT:
            return _ModuleSearch(None if file is None else posixpath.dirname(file))
        return _ModuleSearch(self._state.cwd, is_current=imports is ImportDirectory.CURRENT)

    def _run_python_text(
        self,
        text: str,
        environment: _Environment,
        argv: Sequence[str | None] | None,
        file: str | None,
        imports: ImportDirectory | _ModuleSearch | None,
    ) -> None:
        """Analyse Python source.

        `argv` and `file` are those of `analyse_python`. `imports` is that of
        `_module_search`.
        """
        analysis = analyse_python(text, argv=argv, file=file)
        search = self._module_search(imports, file)
        if search is not None:
            runs_files = any(command.form is CommandForm.SCRIPT for command in analysis.commands)
            if search.is_current and (analysis.changes_directory or runs_files):
                # The source, or a file that it runs, can change the directory before an
                # import.
                search = _ModuleSearch(None, is_current=True)
            self._module_directories.setdefault(search.directory, {}).update(
                dict.fromkeys(analysis.modules)
            )
        for effect in analysis.effects:
            argument = Argument(value=effect.path, source=effect.path, is_glob=effect.is_glob)
            self.record(argument, effect.effect, effect.rule)
        reads = set(analysis.opaque_reads)
        for reason in analysis.opaque:
            self.add_opaque(reason, Hides.READS if reason in reads else Hides.CHANGES)
        for host in analysis.hosts:
            self._hosts.setdefault(host)
        # The analysis of Python does not say whether a program starts, how many times, or
        # in which order the programs start.
        part = self._begin_part(_PartKind.LOOP)
        try:
            for index, command in enumerate(analysis.commands):
                part.element = index
                self._run_python_command(command, environment, search)
        finally:
            self._end_part(part)
            # The source can start a program and not wait for it.
            self._ran_beside.update(dict.fromkeys(sorted(part.ran)))

    def _run_python_command(
        self, command: PythonCommand, environment: _Environment, search: _ModuleSearch | None
    ) -> None:
        """Analyse a program that Python source starts, in the state of a child process.

        `search` is where the Python run of the source looks first for a module.
        """
        saved = self._state
        if command.has_unknown_cwd:
            directory = None
        elif command.cwd is None:
            directory = saved.cwd
        else:
            directory = self.resolve(Argument.literal(command.cwd), Hides.CHANGES)
        # Without the environment of the interpreter, no variable of the program is known.
        child = _State(cwd=None)
        if command.inherits_environment:
            child = self._child_state(environment)
        child.cwd = directory
        child.cwd_reason = None if command.has_unknown_cwd else saved.cwd_reason
        self._state = child
        try:
            if command.form is CommandForm.SCRIPT:
                # The file runs in the interpreter. It sees the words of the interpreter.
                program = Argument.literal(command.words[0])
                stdin = Stdin(StdinKind.INHERITED)
                # It also finds its modules where the interpreter looks for them.
                if not self.run_script(
                    program, None, RULE_RUN_PATH, Interpreter.PYTHON, stdin, environment, search
                ):
                    self.record_execution(program, None, RULE_RUN_PATH)
            elif self._shell_depth >= _MAX_SHELL_DEPTH:
                self.add_opaque(OPAQUE_NESTING_LIMIT)
            elif command.form is CommandForm.SHELL:
                self.run_source(command.words[0], Stdin(StdinKind.INHERITED))
            else:
                self._shell_depth += 1
                try:
                    argv = [Argument.literal(word) for word in command.words]
                    self.dispatch(argv, Stdin(StdinKind.INHERITED), {})
                finally:
                    self._shell_depth -= 1
        finally:
            self._state = saved

    def _child_state(self, environment: _Environment) -> _State:
        """Return the state a child shell starts with: only exported variables are passed on."""
        variables = {name: self._state.variables.get(name) for name in self._state.exported}
        variables.update(environment)
        return _State(
            cwd=self._state.cwd,
            cwd_reason=self._state.cwd_reason,
            variables=variables,
            exported=set(variables),
        )

    # -- text ---------------------------------------------------------------------------

    def _slice(self, start: int, end: int) -> str:
        return self._source.text(start, end)

    def _text(self, node: Node) -> str:
        return self._slice(node.start_byte, node.end_byte)

    # -- statements ---------------------------------------------------------------------

    def _block(self, nodes: Iterable[Node], stdin: Stdin) -> None:
        for node in nodes:
            if not node.is_named or node.type == "comment":
                continue
            following = node.next_sibling
            if following is not None and following.type == "&":
                with self.beside():
                    self._statement(node, stdin)
            else:
                self._statement(node, stdin)

    @contextmanager
    def beside(self) -> Iterator[None]:
        """Analyse what the caller does inside as a job that runs beside what follows it.

        A background job and a process substitution run in a shell of their own, and so
        does what a command starts and does not wait for. When their writes run is not
        known, so what they set is not known after them. A job that can change a file can
        do so at any later time, so the command sets no content from here on. A file that
        the job runs can start at any later time, so a later change of the file is a doubt
        about the content that ran.
        """
        saved = self._state
        self._state = saved.fork()
        part = self._begin_part(_PartKind.BRANCH)
        try:
            yield
        finally:
            self._end_part(part)
            self._state = saved
            if part.changed or part.doubted:
                self._sets_contents = False
            self._ran_beside.update(dict.fromkeys(sorted(part.ran)))

    def _children(self, node: Node, stdin: Stdin) -> None:
        self._block(node.children, stdin)

    def _statement(self, node: Node, stdin: Stdin) -> None:
        if node.is_error or node.is_missing:
            return
        handler = self._handlers.get(node.type)
        if handler is None:
            self._skip(f"unmodelled:{node.type}")
            return
        self._statements += 1
        if self._statements > _MAX_STATEMENTS:
            self._skip(OPAQUE_ANALYSIS_LIMIT)
            return
        if self._depth >= _MAX_DEPTH:
            self._skip(OPAQUE_NESTING_LIMIT)
            return
        self._depth += 1
        try:
            handler(node, stdin)
        finally:
            self._depth -= 1

    def _run_isolated(self, nodes: Iterable[Node], stdin: Stdin) -> None:
        """Analyse statements that run in a subshell: their state changes are discarded."""
        saved = self._state
        self._state = saved.fork()
        try:
            self._block(nodes, stdin)
        finally:
            self._state = saved

    def _run_substitutions(self, node: Node) -> None:
        """Analyse the command and process substitutions at or below `node`.

        This is for a construct whose value the analyser does not compute, such as an
        arithmetic expression. A command inside it still runs, so it is still analysed.
        """
        stack = [node]
        while stack:
            current = stack.pop()
            if current.type == "command_substitution":
                self._run_isolated(current.children, Stdin(StdinKind.INHERITED))
            elif current.type == "process_substitution":
                with self.beside():
                    self._block(current.children, Stdin(StdinKind.INHERITED))
            elif current.type in _RAW_PATTERN_TYPES and not current.children:
                self._report_unparsed_command(self._text(current))
            else:
                stack.extend(reversed(current.children))

    def _report_unparsed_command(self, raw: str) -> None:
        """Report a command substitution that the grammar left in literal text.

        The command runs, whatever reads the text, and the analyser cannot see it.
        """
        missed = _unparsed_expansion(raw, commands_only=True)
        if missed is not None:
            self.add_opaque(f"unresolved:{missed}")

    def _branch(self, nodes: Iterable[Node], stdin: Stdin) -> _State:
        """Analyse statements that may or may not run. Returns the state after them."""
        saved = self._state
        self._state = saved.fork()
        try:
            with self._part(_PartKind.BRANCH):
                self._block(nodes, stdin)
            return self._state
        finally:
            self._state = saved

    def _command(
        self,
        node: Node,
        stdin: Stdin,
        extra: Sequence[Argument] = (),
        outer: _Redirection | None = None,
    ) -> None:
        """Analyse one command. `outer` holds the redirections that the grammar put around it."""
        assignments: list[Node] = []
        redirects: list[Node] = []
        # Runs of word nodes. Between two runs stands a lone `-` that the grammar dropped.
        runs: list[list[Node]] = [[]]
        cursor = node.start_byte
        for index, child in enumerate(node.children):
            if self._is_dropped_dash(cursor, child.start_byte):
                runs.append([])
            cursor = child.end_byte
            role = node.field_name_for_child(index)
            if child.type == "variable_assignment":
                assignments.append(child)
            elif role == "name":
                runs[-1].extend(child.children or [child])
            elif role == "argument":
                runs[-1].append(child)
            elif role == "redirect":
                redirects.append(child)
            elif child.is_named and not child.is_error and child.type != "comment":
                self.add_opaque(f"unmodelled:{child.type}")
        redirection = self._redirections(redirects)
        argv = self._arguments(runs[0])
        for run in runs[1:]:
            argv.append(Argument.literal("-"))
            argv.extend(self._arguments(run))
        argv.extend(redirection.arguments)
        argv.extend(extra)
        if not argv:
            for assignment in assignments:
                self._assign(assignment)
            return
        environment = {
            name: value
            for name, value in (self._assignment_parts(assignment) for assignment in assignments)
            if name is not None
        }
        if outer is not None:
            redirection.merge_output(outer)
        with self._beside_pipe(redirection) as pipe:
            self.dispatch(argv, redirection.stdin or stdin, environment)
            target = redirection.output
            printed = self._printed_text
            if target is not None and printed is not None:
                depth, text = printed
                # A command that this one starts is deeper. Its output is not known to be
                # all of the output.
                if depth == self._dispatch_depth + 1:
                    self.set_content(target, text)
            self._continue(redirection, stdin, pipe)

    def dispatch(self, argv: Sequence[Argument], stdin: Stdin, environment: _Environment) -> None:
        """Analyse one command given as its words after expansion."""
        if not argv:
            return
        self._dispatch_depth += 1
        # Only the output of the last command counts: a command substitution in the words
        # of this command ran before it.
        self._printed = None
        self._printed_text = None
        self._printed_path = None
        try:
            self._dispatch(argv, stdin, environment)
        finally:
            self._dispatch_depth -= 1

    def _dispatch(self, argv: Sequence[Argument], stdin: Stdin, environment: _Environment) -> None:
        context = _Context(self, stdin, environment, self._dispatch_depth)
        name, arguments = argv[0], argv[1:]
        if name.value is None:
            self.report_unresolved(name)
            report_path_arguments(context, arguments, RULE_UNKNOWN_COMMAND_ARGUMENT)
            return
        if name.value in _ESCAPE_COMMANDS:
            self._sets_contents = False
        if name.value in _SHELL_ENDING_COMMANDS or (name.value == "exec" and arguments):
            # This shell may end here. A shell that keeps its directory from one command to
            # the next then runs the next one in another shell, whose directory the command
            # does not show.
            self._state.changed_directory = True
        session = session_of(name.value, [argument.value for argument in arguments])
        if session is not None:
            self._sessions.add(session)
        if name.value == "shift" or (name.value == "set" and _sets_parameters(arguments)):
            self.forget_variables(_PARAMETERS)
        if "/" in name.value:
            launcher = self._find_launcher(name)
            if launcher is not None:
                path, command = launcher
                self._run_launcher(path, command, context, arguments)
                return
            directory, base = posixpath.split(name.value)
            model = find_model(base) if directory in SYSTEM_BINARY_DIRECTORIES else None
            if model is None:
                context.execute(name, arguments, RULE_DIRECT_EXECUTION)
            else:
                model(context, arguments)
            return
        function = self._state.functions.get(name.value)
        if function is not None:
            self._call_function(name.value, function, stdin)
            return
        self._run_named(name.value, context, arguments)

    def _run_named(self, name: str, context: _Context, arguments: Sequence[Argument]) -> None:
        """Analyse a command that is known only by its name."""
        model = find_model(name)
        if model is None:
            self.add_opaque(f"unknown-command:{brief(name)}")
            report_path_arguments(context, arguments, RULE_UNKNOWN_COMMAND_ARGUMENT)
        else:
            model(context, arguments)

    def _find_launcher(self, program: Argument) -> tuple[str, str] | None:
        """Return the path of a declared launcher and the name of the command it starts."""
        if not self._launchers or program.value is None or program.is_glob:
            return None
        path = self._absolute(program.value)
        if path is None:
            return None
        for pattern, command in self._launchers:
            if path_matches(pattern, path):
                return path, command
        return None

    def _run_launcher(
        self, path: str, command: str, context: _Context, arguments: Sequence[Argument]
    ) -> None:
        """Analyse a launcher: the launcher file runs, then the command it starts.

        The command runs in a process of its own, so it cannot change the state of this shell.
        """
        if not _is_stream(path):
            self._effects.setdefault(PathEffect(path, Effect.EXECUTE, RULE_LAUNCHER))
        saved = self._state
        self._state = saved.fork()
        try:
            self._run_named(command, context, arguments)
        finally:
            self._state = saved

    def _call_function(self, name: str, function: _Function, stdin: Stdin) -> None:
        if name in self._active_functions:
            self._skip(OPAQUE_RECURSION)
            return
        saved = self._source
        self._source = function.source
        self._active_functions.add(name)
        # Inside the function the positional parameters are the words of the call. The
        # analysis does not follow them.
        parameters = {
            parameter: self._state.variables[parameter]
            for parameter in _PARAMETERS
            if parameter in self._state.variables
        }
        self.forget_variables(parameters)
        try:
            self._statement(function.body, stdin)
        finally:
            self._state.variables.update(parameters)
            self._active_functions.discard(name)
            self._source = saved

    def _redirected(self, node: Node, stdin: Stdin) -> None:
        body = node.child_by_field_name("body")
        self._redirect(body, node.children_by_field_name("redirect"), stdin)

    def _redirect(self, body: Node | None, redirects: Sequence[Node], stdin: Stdin) -> None:
        """Analyse a statement with the redirections that the grammar put after it."""
        if body is not None and body.type == "list":
            # The shell gives a redirection after `a && b` to `b`. The grammar gives it to
            # the list, so the words of the redirection must wait for what `a` changes.
            self._list(body, stdin, redirects)
            return
        redirection = self._redirections(redirects)
        extra = list(redirection.arguments)
        effective = redirection.stdin or stdin
        with self._beside_pipe(redirection) as pipe:
            if body is None:
                pass
            elif body.type == "command":
                if redirects and self._is_dropped_dash(body.end_byte, redirects[0].start_byte):
                    extra.insert(0, Argument.literal("-"))
                self._command(body, effective, extra, redirection)
            elif body.type == "pipeline":
                self._pipeline(body, stdin, last_stdin=redirection.stdin, last_extra=extra)
            else:
                if extra:
                    self.add_opaque("unmodelled:redirect-arguments")
                self._statement(body, effective)
            self._continue(redirection, stdin, pipe)

    @contextmanager
    def _beside_pipe(self, redirection: _Redirection) -> Iterator[_Part | None]:
        """Analyse a command and what follows a pipe after its here-document as a pipeline.

        The grammar puts what follows the pipe inside the redirection. Both run at the same
        time. Without such a pipe there is no part.
        """
        if any(relation == "|" for _, relation in redirection.continuation):
            with self._part(_PartKind.PIPELINE) as part:
                yield part
        else:
            yield None

    def _continue(self, redirection: _Redirection, stdin: Stdin, pipe: _Part | None = None) -> None:
        """Analyse what follows a here-document on its first line.

        `pipe` is the part that `_beside_pipe` opened for the redirection.
        """
        for node, relation in redirection.continuation:
            if relation == "|":
                if pipe is not None:
                    pipe.element += 1
                self._run_isolated(node.children, Stdin(StdinKind.PIPE))
                # The grammar puts the rest of the line inside this pipeline, also the part
                # after `&&` that runs in the current shell. Its state changes are unknown.
                self._weaken(self._mutations(node))
            elif relation == "||":
                self._conditionally(node, stdin)
            else:
                self._statement(node, stdin)

    def _pipeline(
        self,
        node: Node,
        stdin: Stdin,
        *,
        last_stdin: Stdin | None = None,
        last_extra: Sequence[Argument] = (),
    ) -> None:
        elements = [child for child in node.children if child.is_named and child.type != "comment"]
        first = elements[0] if elements else None
        body = None if first is None else first.child_by_field_name("body")
        if (
            first is not None
            and first.type == "redirected_statement"
            and body is not None
            and body.type == "list"
            and len(elements) > 1
        ):
            redirects = first.children_by_field_name("redirect")
            self._list_into_pipe(body, redirects, elements[1:], stdin, last_stdin, last_extra)
            return
        if len(elements) < 2:
            self._pipeline_elements(elements, stdin, None, last_stdin, last_extra)
            return
        with self._part(_PartKind.PIPELINE) as part:
            self._pipeline_elements(elements, stdin, part, last_stdin, last_extra)

    def _list_into_pipe(
        self,
        body: Node,
        redirects: Sequence[Node],
        rest: Sequence[Node],
        stdin: Stdin,
        last_stdin: Stdin | None,
        last_extra: Sequence[Argument],
    ) -> None:
        """Analyse `a && b 2>&1 | c`, which the grammar reads as `(a && b) 2>&1 | c`.

        The shell reads it as `a && (b 2>&1 | c)`: the list runs in the current shell, and
        its last statement, with the redirections, is the first element of the pipeline. A
        pipeline changes no state of the shell, so after `||` it needs no branch of its own.
        """
        # The grammar gives a list two statements: the first one can be a list itself.
        *before, last = [
            child for child in body.children if child.is_named and child.type != "comment"
        ]
        for statement in before:
            self._statement(statement, stdin)
        with self._part(_PartKind.PIPELINE) as part:
            self._pipeline_elements(
                [last, *rest], stdin, part, last_stdin, last_extra, first_redirects=redirects
            )

    def _pipeline_elements(
        self,
        elements: Sequence[Node],
        stdin: Stdin,
        part: _Part | None,
        last_stdin: Stdin | None,
        last_extra: Sequence[Argument],
        first_redirects: Sequence[Node] = (),
    ) -> None:
        """Analyse the elements of a pipeline, each in a subshell.

        `first_redirects` are redirections of the first element that the grammar put outside
        it (see `_list_into_pipe`).
        """
        # The list of paths that the element in front of the pipe prints, when it is one.
        printed: PathList | None = None
        for index, element in enumerate(elements):
            if part is not None:
                part.element = index
            is_last = index == len(elements) - 1
            element_stdin = stdin if index == 0 else Stdin(StdinKind.PIPE, paths=printed)
            if is_last and last_stdin is not None:
                element_stdin = last_stdin
            printed = None
            self._printed = None
            saved = self._state
            self._state = saved.fork()
            try:
                if index == 0 and first_redirects:
                    self._redirect(element, first_redirects, element_stdin)
                elif is_last and last_extra and element.type == "command":
                    self._command(element, element_stdin, last_extra)
                else:
                    if is_last and last_extra:
                        self.add_opaque("unmodelled:redirect-arguments")
                    self._statement(element, element_stdin)
            finally:
                self._state = saved
            if self._printed is not None and self._pipes_only_output(element):
                depth, paths = self._printed
                # A command that the element starts indirectly is deeper. Its output is not
                # known to be all of the output of the element.
                printed = paths if depth == self._dispatch_depth + 1 else None

    def _pipes_only_output(self, element: Node) -> bool:
        """True when the pipe after `element` gets the standard output of one command only."""
        following = element.next_sibling
        if following is None or following.type != "|":
            return False
        if element.type == "command":
            return True
        body = element.child_by_field_name("body")
        if element.type != "redirected_statement" or body is None or body.type != "command":
            return False
        # A redirection of standard error to a file leaves standard output as it is.
        for redirect in element.children_by_field_name("redirect"):
            descriptor = redirect.child_by_field_name("descriptor")
            operators = {child.type for child in redirect.children if not child.is_named}
            is_error_to_file = (
                redirect.type == "file_redirect"
                and descriptor is not None
                and self._text(descriptor) == "2"
                and operators <= {">", ">>"}
            )
            if not is_error_to_file:
                return False
        return True

    def _list(self, node: Node, stdin: Stdin, redirects: Sequence[Node] = ()) -> None:
        """Analyse `a && b || c`. `redirects` are the redirections of its last statement."""
        statements = [
            child for child in node.children if child.is_named and child.type != "comment"
        ]
        last = statements[-1].id if statements else None
        operator = ""
        for child in node.children:
            if not child.is_named:
                operator = child.type
                continue
            if child.type == "comment":
                continue
            own = redirects if child.id == last else ()
            if operator == "||":
                self._conditionally(child, stdin, own)
            elif own:
                self._redirect(child, own, stdin)
            else:
                self._statement(child, stdin)

    def _conditionally(self, node: Node, stdin: Stdin, redirects: Sequence[Node] = ()) -> None:
        """Analyse a statement that may or may not run, with the redirections after it."""
        saved = self._state
        self._state = saved.fork()
        try:
            with self._part(_PartKind.BRANCH):
                if redirects:
                    self._redirect(node, redirects, stdin)
                else:
                    self._statement(node, stdin)
            outcome = self._state
        finally:
            self._state = saved
        self._state = _merge_states([saved, outcome])

    def _subshell(self, node: Node, stdin: Stdin) -> None:
        self._run_isolated(node.children, stdin)

    def _compound(self, node: Node, stdin: Stdin) -> None:
        if node.children and node.children[0].type == "((":
            self._run_substitutions(node)
            self._weaken(self._mutations(node))
        else:
            self._block(node.children, stdin)

    def _if(self, node: Node, stdin: Stdin) -> None:
        conditions: list[Node] = []
        body: list[Node] = []
        clauses: list[Node] = []
        for index, child in enumerate(node.children):
            if child.type in {"elif_clause", "else_clause"}:
                clauses.append(child)
            elif node.field_name_for_child(index) == "condition":
                conditions.append(child)
            else:
                body.append(child)
        self._block(conditions, stdin)
        outcomes = [self._branch(body, stdin)]
        has_else = False
        for clause in clauses:
            children = clause.children
            if clause.type == "else_clause":
                has_else = True
                outcomes.append(self._branch(children, stdin))
                continue
            then = next((i for i, child in enumerate(children) if child.type == "then"), 0)
            # The condition of `elif` runs only when the conditions before it failed.
            with self._part(_PartKind.BRANCH):
                self._block(children[:then], stdin)
            outcomes.append(self._branch(children[then:], stdin))
        if not has_else:
            outcomes.append(self._state)
        self._state = _merge_states(outcomes)

    def _while(self, node: Node, stdin: Stdin) -> None:
        mutations = self._mutations(node)
        self._weaken(mutations)
        with self._part(_PartKind.LOOP):
            self._block(node.children_by_field_name("condition"), stdin)
            body = node.child_by_field_name("body")
            if body is not None:
                self._block(body.children, stdin)
        self._weaken(mutations)

    def _for(self, node: Node, stdin: Stdin) -> None:
        variable = node.child_by_field_name("variable")
        body = node.child_by_field_name("body")
        body_nodes = [] if body is None else body.children
        mutations = self._mutations(node)
        items = self._arguments(node.children_by_field_name("value"))
        iterates_words = any(child.type == "in" for child in node.children)
        is_select = bool(node.children) and node.children[0].type == "select"
        known = (
            variable is not None
            and iterates_words
            and not is_select
            and len(items) <= _MAX_LOOP_ITEMS
            and all(item.value is not None for item in items)
        )
        # A word that is spelled out gives one turn. A pattern gives any number of turns.
        runs_in_sequence = known and not any(item.is_glob for item in items)
        with nullcontext() if runs_in_sequence else self._part(_PartKind.LOOP):
            if known and variable is not None:
                name = self._text(variable)
                for item in items:
                    self._weaken(mutations)
                    self._state.variables[name] = _loop_value(item)
                    self._block(body_nodes, stdin)
            else:
                self._weaken(mutations)
                self._block(body_nodes, stdin)
        self._weaken(mutations)

    def _c_style_for(self, node: Node, stdin: Stdin) -> None:
        mutations = self._mutations(node)
        self._weaken(mutations)
        body = node.child_by_field_name("body")
        with self._part(_PartKind.LOOP):
            for child in node.children:
                if body is None or child.id != body.id:
                    self._run_substitutions(child)
            if body is not None:
                self._statement(body, stdin)
        self._weaken(mutations)

    def _case(self, node: Node, stdin: Stdin) -> None:
        subject = node.child_by_field_name("value")
        if subject is not None:
            self._fields([subject])
        outcomes = [self._state]
        for item in node.children:
            if item.type != "case_item":
                continue
            for pattern in item.children_by_field_name("value"):
                self._run_substitutions(pattern)
            statements = [
                child
                for index, child in enumerate(item.children)
                if item.field_name_for_child(index) is None
            ]
            outcomes.append(self._branch(statements, stdin))
        self._state = _merge_states(outcomes)

    def _function_definition(self, node: Node, stdin: Stdin) -> None:
        del stdin
        name = node.child_by_field_name("name")
        body = node.child_by_field_name("body")
        if name is not None and body is not None:
            self._state.functions[self._text(name)] = _Function(self._source, body)

    def _test_command(self, node: Node, stdin: Stdin) -> None:
        """Model `[ ... ]` and `[[ ... ]]`: a file operator reads the metadata of its operand."""
        stack = [node]
        while stack:
            current = stack.pop()
            if current.type == "command_substitution":
                self._run_isolated(current.children, stdin)
                continue
            if current.type == "process_substitution":
                with self.beside():
                    self._block(current.children, stdin)
                continue
            operator = current.child_by_field_name("operator")
            operator_text = "" if operator is None else self._text(operator)
            operands: list[Node | None] = []
            if current.type == "unary_expression" and operator_text in FILE_TEST_OPERATORS:
                operands = [current.children[-1]]
            elif current.type == "binary_expression" and operator_text in FILE_COMPARISON_OPERATORS:
                operands = [
                    current.child_by_field_name("left"),
                    current.child_by_field_name("right"),
                ]
            for operand in operands:
                while operand is not None and operand.type == "binary_expression":
                    operand = operand.child_by_field_name("left")
                if operand is not None and operand.is_named:
                    self.record(self._single([operand]), Effect.READ, RULE_TEST_OPERAND)
            stack.extend(reversed(current.children))

    # -- variables ----------------------------------------------------------------------

    def _assignment(self, node: Node, stdin: Stdin) -> None:
        del stdin
        self._assign(node)

    def _assign(self, node: Node) -> str | None:
        """Apply an assignment to the shell state. Returns the name of the variable."""
        name, value = self._assignment_parts(node)
        if name is not None:
            self._state.variables[name] = value
        return name

    def _assignment_parts(self, node: Node) -> tuple[str | None, _Value]:
        """Return the name and the new value of an assignment. The value can be unknown."""
        target = node.child_by_field_name("name")
        value_node = node.child_by_field_name("value")
        if target is None:
            return None, None
        if target.type != "variable_name":
            # An element of an array: `name[index]=value`.
            base = target.child_by_field_name("name")
            self._run_substitutions(target)
            if value_node is not None:
                self._fields([value_node])
            return (None if base is None else self._text(base)), None
        name = self._text(target)
        value = self._assignment_value(value_node)
        if any(child.type == "+=" for child in node.children):
            previous = self._variable(name)
            if previous is None or not isinstance(value, str):
                return name, None
            return name, previous + value
        return name, value

    def _assignment_value(self, node: Node | None) -> _Value:
        if node is None:
            return ""
        if node.type == "array":
            self._arguments([child for child in node.children if child.is_named])
            return None
        word = _Word()
        self._expand(node, word, quoted=False)
        if word.unresolved or _has_assignment_tilde(word.chars):
            return None
        if _has_unexpanded_reference(word.chars):
            return None
        if word.matched:
            # An assignment does not expand a pattern, so the other characters are text.
            return _Matches(
                "".join(
                    char if kind is _Kind.MATCHED else escape_glob(char)
                    for char, kind in word.chars
                )
            )
        return "".join(char for char, _ in word.chars)

    def _declaration(self, node: Node, stdin: Stdin) -> None:
        """Model `export`, `declare`, `typeset`, `local` and `readonly`."""
        del stdin
        children = node.children
        keyword = children[0].type if children else ""
        exports = keyword == "export"
        for child in children[1:]:
            if child.type == "variable_assignment":
                name = self._assign(child)
                if exports and name is not None:
                    self._state.exported.add(name)
            elif child.type == "variable_name":
                name = self._text(child)
                if exports:
                    self._state.exported.add(name)
                elif keyword == "local":
                    self._state.variables[name] = None
            elif child.type == "word" and self._text(child).startswith("-"):
                exports = exports or "x" in self._text(child)
            elif child.is_named:
                # A computed declaration such as `export "$NAME=value"`.
                for argument in self._fields([child]):
                    text = argument.text
                    if text is None:
                        self.forget_variables(None)
                        continue
                    name, separator, value = text.partition("=")
                    self._state.variables[name] = value if separator else None
                    if exports:
                        self._state.exported.add(name)

    def _unset(self, node: Node, stdin: Stdin) -> None:
        del stdin
        removes_functions = False
        for child in node.children[1:]:
            text = self._text(child)
            if child.type == "word" and text.startswith("-"):
                removes_functions = "f" in text
            elif child.type in {"variable_name", "word"}:
                if removes_functions:
                    self._state.functions.pop(text, None)
                else:
                    self._state.variables[text] = None
            elif child.is_named:
                self.forget_variables(None)

    def _variable(self, name: str) -> str | None:
        """Return the text of a variable, or None when the text is not known."""
        if name == "PWD":
            return self._state.cwd
        value = self._state.variables.get(name)
        return value if isinstance(value, str) else None

    def _mutations(self, node: Node) -> _Mutations:
        """Find what the statements below `node` can change, without running them."""
        mutations = _Mutations()
        stack = [node]
        while stack:
            current = stack.pop()
            stack.extend(current.children)
            kind = current.type
            if kind in {"variable_assignment", "for_statement"}:
                target = current.child_by_field_name(
                    "name" if kind != "for_statement" else "variable"
                )
                if target is not None and target.type != "variable_name":
                    target = target.child_by_field_name("name")
                if target is not None:
                    mutations.names.add(self._text(target))
            elif kind in {"unset_command", "declaration_command"}:
                for child in current.children[1:]:
                    if child.type == "variable_name":
                        mutations.names.add(self._text(child))
                    elif child.type not in {"variable_assignment", "word"}:
                        mutations.all_variables = True
            elif kind == "command":
                self._command_mutations(current, mutations)
            elif kind in {"postfix_expression", "unary_expression"}:
                if any(child.type in {"++", "--"} for child in current.children):
                    mutations.names.update(
                        self._text(child) for child in current.children if child.is_named
                    )
            elif kind == "binary_expression":
                operator = current.child_by_field_name("operator")
                left = current.child_by_field_name("left")
                if (
                    operator is not None
                    and left is not None
                    and operator.type in _ASSIGNMENT_OPERATORS
                    and left.type in {"variable_name", "word"}
                ):
                    mutations.names.add(self._text(left))
            elif kind == "expansion" and any(
                child.type in {":=", "="} for child in current.children
            ):
                mutations.names.update(
                    self._text(child) for child in current.children if child.type == "variable_name"
                )
        return mutations

    def _command_mutations(self, node: Node, mutations: _Mutations) -> None:
        name_node = node.child_by_field_name("name")
        if name_node is None:
            return
        name = self._text(name_node)
        arguments = node.children_by_field_name("argument")
        is_plain = name_node.child_count == 1 and name_node.children[0].type == "word"
        if name in _DIRECTORY_COMMANDS:
            mutations.directory = True
        elif not is_plain or name in _ARBITRARY_COMMANDS or name in self._state.functions:
            mutations.all_variables = True
            mutations.directory = True
        elif name in _VARIABLE_COMMANDS or name in _DECLARATION_COMMANDS:
            mutations.all_variables = True
        elif name in _PARAMETER_COMMANDS:
            mutations.names.update(_PARAMETERS)
        elif name == "read":
            if all(argument.type == "word" for argument in arguments):
                mutations.names.update(self._text(argument) for argument in arguments)
                mutations.names.add("REPLY")
            else:
                mutations.all_variables = True
        elif name == "printf" and any(self._text(argument) == "-v" for argument in arguments):
            mutations.all_variables = True

    def _weaken(self, mutations: _Mutations) -> None:
        """Mark what `mutations` names as unknown."""
        self.forget_variables(None if mutations.all_variables else mutations.names)
        if mutations.directory:
            self._state.move(None)

    # -- redirections -------------------------------------------------------------------

    def _bare_redirect(self, node: Node, stdin: Stdin) -> None:
        """A redirection without a command, such as the `< file` of `$(< file)`."""
        redirection = self._redirections([node])
        with self._beside_pipe(redirection) as pipe:
            self._continue(redirection, stdin, pipe)

    def _redirections(self, nodes: Sequence[Node]) -> _Redirection:
        """Record the file effects of redirections and find where standard input comes from."""
        redirection = _Redirection()
        for node in nodes:
            if node.type == "file_redirect":
                self._file_redirect(node, redirection)
            elif node.type == "heredoc_redirect":
                self._heredoc_redirect(node, redirection)
            elif node.type == "herestring_redirect":
                content = self._single([child for child in node.children if child.is_named])
                if content.value is not None:
                    content = content.derive(content.value + "\n")
                redirection.stdin = Stdin(StdinKind.TEXT, content)
            else:
                self.add_opaque(f"unmodelled:{node.type}")
                redirection.is_stdout_plain = False
        return redirection

    def _file_redirect(self, node: Node, redirection: _Redirection) -> None:
        operator = next(
            (child.type for child in node.children if not child.is_named and not child.is_error),
            "",
        )
        destinations = node.children_by_field_name("destination")
        if not destinations:
            return
        target_node = destinations[0]
        # The grammar attaches the words after the target to the redirection. They are
        # arguments of the command.
        redirection.arguments.extend(self._arguments(destinations[1:]))
        descriptor_node = node.child_by_field_name("descriptor")
        descriptor = None if descriptor_node is None else self._text(descriptor_node)
        is_descriptor = target_node.type == "number" or self._text(target_node) == "-"
        if operator in _DUPLICATION_OPERATORS and (is_descriptor or operator == "<&"):
            # A copy of an output descriptor can send other text to the file of standard
            # output, or standard output to another place.
            redirection.is_stdout_plain &= operator == "<&"
            return
        target = self._single([target_node])
        if operator == "<":
            self.record(target, Effect.READ, RULE_REDIRECT_IN)
            if descriptor in {None, "0"}:
                redirection.stdin = Stdin(StdinKind.FILE, target)
        elif operator in _OUTPUT_OPERATORS:
            self.record(target, Effect.WRITE, RULE_REDIRECT_OUT)
            redirection.add_output(target, operator, descriptor)
        elif operator in _APPEND_OPERATORS:
            self.record(target, Effect.WRITE, RULE_REDIRECT_APPEND)
            redirection.add_output(target, operator, descriptor)
        else:
            self.add_opaque(f"unmodelled:redirect{operator}")
            redirection.is_stdout_plain = False

    def _heredoc_redirect(self, node: Node, redirection: _Redirection) -> None:
        start: Node | None = None
        body: Node | None = None
        strips_tabs = False
        relation = ""
        # A redirection of standard input after the here-document on its line. It wins.
        later_stdin: Stdin | None = None
        for index, child in enumerate(node.children):
            role = node.field_name_for_child(index)
            if child.type in {"<<", "<<-"}:
                strips_tabs = child.type == "<<-"
                if self._text(child).lstrip().startswith("-"):
                    # The grammar reads `cmd -<<EOF` as one operator. The dash is an argument.
                    redirection.arguments.append(Argument.literal("-"))
            elif child.type == "heredoc_start":
                start = child
            elif child.type == "heredoc_body":
                body = child
            elif role == "argument":
                redirection.arguments.extend(self._arguments([child]))
            elif role == "redirect":
                nested = self._redirections([child])
                redirection.arguments.extend(nested.arguments)
                redirection.continuation.extend(nested.continuation)
                redirection.merge_output(nested)
                later_stdin = nested.stdin or later_stdin
            elif role == "operator":
                relation = child.type
            elif child.type == "pipeline":
                redirection.continuation.append((child, "|"))
            elif role == "right":
                redirection.continuation.append((child, relation))
            elif child.is_named and child.type not in {"heredoc_end", "comment", "ERROR"}:
                self.add_opaque(f"unmodelled:{child.type}")
        is_literal = start is not None and any(char in self._text(start) for char in "'\"\\")
        content = self._heredoc_content(body, is_literal=is_literal)
        if strips_tabs and content.value is not None:
            lines = content.value.split("\n")
            content = content.derive("\n".join(line.lstrip("\t") for line in lines))
        redirection.stdin = later_stdin or Stdin(StdinKind.TEXT, content)

    def _heredoc_content(self, body: Node | None, *, is_literal: bool) -> Argument:
        """Return the text of a here-document as the command reads it."""
        if body is None:
            return Argument.literal("")
        source = "<<here-document"
        if is_literal:
            return Argument(value=self._text(body), source=source, is_verbatim=True)
        word = _Word()
        self._expand_quoted_region(
            body.children, body.start_byte, body.end_byte, word, specials="$`\\\n"
        )
        unknown = [*word.unresolved, *word.matched]
        if unknown:
            return Argument(value=None, source=source, unresolved=tuple(unknown))
        return Argument(
            value="".join(char for char, _ in word.chars),
            source=source,
            is_verbatim=all(child.type == "heredoc_content" for child in body.children),
        )

    # -- words --------------------------------------------------------------------------

    def _arguments(self, nodes: Sequence[Node]) -> list[Argument]:
        """Expand the word nodes of a command into its arguments.

        Nodes with no blank between them are one word. The grammar splits a word at a line
        continuation and in front of `$"..."`.
        """
        groups: list[list[Node]] = []
        for node in nodes:
            if groups and self._continues_word(groups[-1][-1], node):
                groups[-1].append(node)
            else:
                groups.append([node])
        return [argument for group in groups for argument in self._fields(group)]

    def _is_dropped_dash(self, start: int, end: int) -> bool:
        """True when the source between two nodes is a lone `-` word.

        The grammar drops that word in front of some redirections and strings, for example
        in `python3 - <<EOF`.
        """
        return self._source.data[start:end].replace(b"\\\n", b"").strip() == b"-"

    def _continues_word(self, previous: Node, node: Node) -> bool:
        if node.start_byte < previous.end_byte:
            return False
        gap = self._source.data[previous.end_byte : node.start_byte]
        return not gap.replace(b"\\\n", b"")

    def _fields(self, nodes: Sequence[Node]) -> list[Argument]:
        """Expand one word into the fields it becomes: none, one or several arguments."""
        source = self._slice(nodes[0].start_byte, nodes[-1].end_byte)
        word = _Word()
        self._expand_sequence(nodes, word, quoted=False)
        unresolved = tuple(dict.fromkeys(word.unresolved))
        is_tilde = bool(word.chars) and word.chars[0] == ("~", _Kind.LITERAL)
        alternatives = None if unresolved or is_tilde else _expand_braces(word.chars)
        if alternatives is None or any(map(_has_unexpanded_reference, alternatives)):
            return [
                Argument(
                    value=None,
                    source=source,
                    unresolved=unresolved or (source,),
                    can_split=not self._is_one_word(nodes),
                )
            ]
        arguments: list[Argument] = []
        for chars in alternatives:
            fields = _split_fields(chars)
            if not fields and word.quoted:
                fields = [[]]
            arguments.extend(
                _to_argument(field_chars, source, word.matched) for field_chars in fields
            )
        if word.streams:
            # The word names a stream of this run. Its text differs from run to run.
            streams = tuple(word.streams)
            arguments = [
                replace(argument, unresolved=(*argument.unresolved, *streams))
                for argument in arguments
            ]
        if any(argument.is_glob for argument in arguments):
            # The shell replaces a pattern by the paths it matches. A quoted word with a
            # variable that stands for one matched path stays one word.
            can_split = not (word.matched and self._is_one_word(nodes))
            arguments = [
                replace(argument, can_split=can_split) if argument.is_glob else argument
                for argument in arguments
            ]
        elif len(arguments) == 1 and not word.streams and self._is_spelled_out(nodes):
            # bash replaces a `~` without quotes also inside a word that looks like an
            # assignment, such as `PATH=~/bin`.
            has_tilde = any(char == "~" and kind is _Kind.LITERAL for char, kind in word.chars)
            arguments = [replace(arguments[0], is_verbatim=not has_tilde)]
        return arguments

    def _is_spelled_out(self, nodes: Sequence[Node]) -> bool:
        """True when these nodes are text and quotes only: the shell expands nothing in them."""
        stack = list(nodes)
        while stack:
            node = stack.pop()
            if node.has_error or node.type not in _SPELLED_OUT_TYPES:
                return False
            stack.extend(node.children)
        return True

    def _is_one_word(self, nodes: Sequence[Node]) -> bool:
        """True when the shell makes exactly one word from these nodes, whatever they hold.

        An expansion without quotes, a pattern and a brace expansion can give several words
        or none. In double quotes, only `$@` and an array with `[@]` can.
        """
        for node in nodes:
            if node.has_error:
                return False
            if node.type == "concatenation":
                if not self._is_one_word(node.children):
                    return False
            elif node.type == "string":
                expansions = [
                    child
                    for child in node.named_children
                    if child.type in {"simple_expansion", "expansion"}
                ]
                if any("@" in self._text(child) for child in expansions):
                    return False
            elif node.type in {"word", "number"}:
                if any(char in self._text(node) for char in "{*?["):
                    return False
            elif node.type not in {"raw_string", "ansi_c_string"}:
                return False
        return True

    def _single(self, nodes: Sequence[Node]) -> Argument:
        """Expand a word that must be exactly one field, such as a redirection target."""
        if not nodes:
            return Argument.literal("")
        fields = self._fields(nodes)
        if len(fields) == 1:
            return fields[0]
        source = self._slice(nodes[0].start_byte, nodes[-1].end_byte)
        return Argument(value=None, source=source, unresolved=(source,))

    def _expand_sequence(self, nodes: Sequence[Node], word: _Word, *, quoted: bool) -> None:
        """Expand the nodes that make up one word, or one part of a word."""
        for index, node in enumerate(nodes):
            # The `$` of `$"..."` marks a string for translation. It is not part of the text.
            is_locale_prefix = (
                node.type == "$" and index + 1 < len(nodes) and nodes[index + 1].type == "string"
            )
            if not is_locale_prefix:
                self._expand(node, word, quoted=quoted)

    def _expand(self, node: Node, word: _Word, *, quoted: bool) -> None:
        if self._depth >= _MAX_DEPTH:
            self.add_opaque(OPAQUE_NESTING_LIMIT)
            word.unresolved.append(brief(self._text(node)))
            return
        self._depth += 1
        try:
            self._expand_node(node, word, quoted=quoted)
        finally:
            self._depth -= 1

    def _expand_node(self, node: Node, word: _Word, *, quoted: bool) -> None:
        kind = node.type
        if node.has_error:
            word.unresolved.append(brief(self._text(node)))
        elif kind in _LITERAL_TYPES:
            text = self._text(node)
            is_extended_glob = kind == "extglob_pattern" and "(" in text
            if is_extended_glob or (kind != "brace_expression" and node.named_child_count):
                self._run_substitutions(node)
                word.unresolved.append(brief(text))
            elif quoted:
                word.add(text, _Kind.QUOTED)
            else:
                word.chars.extend(_literal_chars(text))
        elif kind == "$":
            name = _PARAMETER_START.match(self._source.data, node.end_byte)
            if name is None:
                word.add("$", _Kind.QUOTED if quoted else _Kind.LITERAL)
            else:
                # The shell expands `$` in front of this text. The grammar did not parse the
                # expansion, so the `$` is not text and the value is not known.
                word.unresolved.append("$" + name.group().decode("utf-8", errors="replace"))
        elif kind == "raw_string":
            word.quoted = True
            word.add(self._text(node)[1:-1], _Kind.QUOTED)
        elif kind == "ansi_c_string":
            word.quoted = True
            word.add(_decode_ansi_c(self._text(node)[2:-1]), _Kind.QUOTED)
        elif kind == "string":
            self._expand_string(node, word)
        elif kind == "concatenation":
            self._expand_sequence(node.children, word, quoted=quoted)
        elif kind in {"simple_expansion", "expansion"}:
            self._expand_parameter(node, word, quoted=quoted)
        elif kind == "command_substitution":
            self._expand_command_substitution(node, word, quoted=quoted)
        elif kind == "arithmetic_expansion":
            self._run_substitutions(node)
            self._weaken(self._mutations(node))
            word.unresolved.append(brief(self._text(node)))
        elif kind == "process_substitution":
            with self.beside():
                self._block(node.children, Stdin(StdinKind.INHERITED))
            word.add(_PROCESS_SUBSTITUTION_PATH, _Kind.QUOTED)
            word.streams.append(brief(self._text(node)))
        else:
            self._run_substitutions(node)
            word.unresolved.append(brief(self._text(node)))

    def _expand_string(self, node: Node, word: _Word) -> None:
        """Expand a double-quoted string.

        The literal text is everything between the quotes that is not inside an expansion
        node. It is taken from the byte ranges of the children, because the grammar attaches
        leading blanks to some tokens inside a string.
        """
        children = node.children
        if len(children) < 2 or children[0].type != '"' or children[-1].type != '"':
            self._run_substitutions(node)
            word.unresolved.append(brief(self._text(node)))
            return
        word.quoted = True
        self._expand_quoted_region(
            children[1:-1], children[0].end_byte, node.end_byte - 1, word, specials='$`"\\\n'
        )

    def _expand_quoted_region(
        self, children: Sequence[Node], start: int, end: int, word: _Word, *, specials: str
    ) -> None:
        """Expand the text from `start` to `end`, in which only `$` and backquote are active.

        `children` are the nodes inside the region. `specials` are the characters that a
        backslash quotes there.
        """
        cursor = start
        for child in children:
            if child.type not in _EXPANSION_TYPES:
                continue
            raw = self._source.data[child.start_byte : child.end_byte]
            leading_blanks = len(raw) - len(raw.lstrip())
            self._add_quoted_literal(cursor, child.start_byte + leading_blanks, word, specials)
            self._expand(child, word, quoted=True)
            cursor = child.end_byte
        self._add_quoted_literal(cursor, end, word, specials)

    def _add_quoted_literal(self, start: int, end: int, word: _Word, specials: str) -> None:
        raw = self._slice(start, end)
        missed = _unparsed_expansion(raw)
        if missed is not None:
            word.unresolved.append(missed)
            self._report_unparsed_command(raw)
        word.add(_unescape(raw, specials), _Kind.QUOTED)

    def _expand_parameter(self, node: Node, word: _Word, *, quoted: bool) -> None:
        # A changed IFS changes how an unquoted expansion is split into fields.
        is_split_unknown = not quoted and "IFS" in self._state.variables
        pattern = self._matched_pattern(node)
        if pattern is not None and not is_split_unknown:
            word.add(pattern, _Kind.MATCHED)
            word.matched.append(brief(self._text(node)))
            return
        value = self._parameter_value(node)
        if value is None or is_split_unknown:
            word.unresolved.append(brief(self._text(node)))
        else:
            word.add(value, _Kind.QUOTED if quoted else _Kind.EXPANDED)

    def _matched_pattern(self, node: Node) -> str | None:
        """Return the pattern of `$name` or `${name}` when the variable is a matched path."""
        inner = [child for child in node.children if child.type not in {"$", "${", "}"}]
        if len(inner) != 1 or inner[0].type != "variable_name":
            return None
        value = self._state.variables.get(self._text(inner[0]))
        return value.pattern if isinstance(value, _Matches) else None

    def _parameter_value(self, node: Node) -> str | None:
        """Return the value of `$name` or `${name...}`, or None when it is not known.

        A command substitution inside the expansion is analysed exactly once: when the
        operand is evaluated, or through `_run_substitutions` when it is not.
        """
        inner = [child for child in node.children if child.type not in {"$", "${", "}"}]
        if not inner:
            return None
        first = inner[0]
        if first.type == "#" and len(inner) == 2 and inner[1].type == "variable_name":
            value = self._variable(self._text(inner[1]))
            return None if value is None else str(len(value))
        if first.type != "variable_name":
            self._run_substitutions(node)
            return None
        name = self._text(first)
        value = self._variable(name)
        if len(inner) == 1:
            return value
        if node.type != "expansion":
            return None
        operator = inner[1].type
        operands = inner[2:]
        if operator in _DEFAULT_OPERATORS:
            return self._parameter_default(name, value, operator, operands)
        if operator in _REMOVAL_OPERATORS and value is not None:
            if not operands:
                return value
            pattern = self._text(operands[0])
            is_plain = (
                len(operands) == 1
                and operands[0].type in {"regex", "word"}
                and not any(char in pattern for char in "\\'\"$`")
            )
            if is_plain and len(value) <= _MAX_PATTERN_SUBJECT:
                return _remove_pattern(value, pattern, operator)
        for operand in operands:
            self._run_substitutions(operand)
        return None

    def _parameter_default(
        self, name: str, value: str | None, operator: str, operands: Sequence[Node]
    ) -> str | None:
        """Evaluate `${name:-word}`, `${name:=word}`, `${name:+word}` and `${name:?word}`."""
        assigns = operator in {":=", "="}
        if value is None:
            # The variable can come from the environment, so the result is not known. The
            # operand can run commands, so it is analysed although it is not evaluated.
            for operand in operands:
                self._run_substitutions(operand)
            if assigns:
                self._state.variables[name] = None
            return None
        is_set = bool(value) or ":" not in operator
        if operator in {":+", "+"}:
            return self._operand_text(operands) if is_set else ""
        if is_set:
            return value
        if operator in {":?", "?"}:
            # The shell expands the operand for its error message and then stops.
            for operand in operands:
                self._run_substitutions(operand)
            return None
        default = self._operand_text(operands)
        if assigns:
            self._state.variables[name] = default
        return default

    def _operand_text(self, operands: Sequence[Node]) -> str | None:
        word = _Word()
        for operand in operands:
            self._expand(operand, word, quoted=True)
        if word.unresolved or word.matched:
            return None
        return "".join(char for char, _ in word.chars)

    def _expand_command_substitution(self, node: Node, word: _Word, *, quoted: bool) -> None:
        statements = [child for child in node.children if child.is_named]
        is_pwd = len(statements) == 1 and self._text(statements[0]).strip() == "pwd"
        if is_pwd and self._state.cwd is not None:
            word.add(self._state.cwd, _Kind.QUOTED if quoted else _Kind.EXPANDED)
            return
        depth = self._dispatch_depth
        self._printed_path = None
        self._run_isolated(node.children, Stdin(StdinKind.INHERITED))
        printed = self._printed_path
        # The output is the one path that a single command prints, without its newline. A
        # command that this one starts is deeper: its output is not known to be all of it.
        if (
            len(statements) == 1
            and statements[0].type == "command"
            and printed is not None
            and printed[0] == depth + 1
            and printed[1].value is not None
            and printed[1].is_glob
        ):
            word.add(printed[1].value, _Kind.MATCHED)
            word.matched.append(brief(self._text(node)))
            return
        word.unresolved.append(brief(self._text(node)))


class _Context:
    """The `CommandContext` of one command: the analyser plus what belongs to the command."""

    def __init__(
        self, analyser: _Analyser, stdin: Stdin, environment: _Environment, depth: int
    ) -> None:
        self._analyser = analyser
        self._stdin = stdin
        self._environment = environment
        self._depth = depth

    @property
    def stdin(self) -> Stdin:
        return self._stdin

    def effect(self, argument: Argument, effect: Effect, rule: str) -> None:
        self._analyser.record(argument, effect, rule)

    def execute(
        self,
        program: Argument,
        arguments: Sequence[Argument] | None,
        rule: str,
        interpreter: Interpreter | None = None,
        imports: ImportDirectory = ImportDirectory.OF_SCRIPT,
    ) -> bool:
        analyser = self._analyser
        clock, reported = analyser.clock, analyser.reported
        is_known = analyser.run_script(
            program, arguments, rule, interpreter, self._stdin, self._environment, imports
        )
        if is_known and analyser.reported == reported and analyser.clock == clock:
            # The content says all that the program does with its arguments.
            return True
        if not is_known:
            analyser.record_execution(program, arguments, rule)
        # A known content whose reasons stand only for reads does nothing with its arguments
        # but read: an argument with an unknown value hides a read then.
        hides = Hides.READS if is_known and analyser.clock == clock else Hides.CHANGES
        report_path_arguments(self, arguments or (), RULE_PROGRAM_ARGUMENT, hides)
        return is_known

    def opaque(self, reason: str, hides: Hides = Hides.CHANGES) -> None:
        self._analyser.add_opaque(reason, hides)

    def unresolved(self, argument: Argument, hides: Hides = Hides.CHANGES) -> None:
        self._analyser.report_unresolved(argument, hides)

    def text(self, argument: Argument, hides: Hides = Hides.CHANGES) -> str | None:
        return self._analyser.text(argument, hides)

    def contact(self, url: Argument) -> None:
        self._analyser.record_host(url)

    def print_paths(self, paths: PathList) -> None:
        self._analyser.record_printed(self._depth, paths)

    def print_text(self, text: str) -> None:
        self._analyser.record_printed_text(self._depth, text)

    def print_path(self, path: Argument) -> None:
        self._analyser.record_printed_path(self._depth, path)

    def write_text(self, target: Argument, text: str) -> None:
        self._analyser.set_content(target, text)

    def change_directory(self, target: Argument | None) -> None:
        self._analyser.change_directory(target)

    def forget_variables(self, names: Sequence[str] | None) -> None:
        self._analyser.forget_variables(names)

    def run_argv(
        self, argv: Sequence[Argument], *, stdin: Stdin | None = None, beside: bool = False
    ) -> None:
        with self._analyser.beside() if beside else nullcontext():
            self._analyser.dispatch(argv, stdin or self._stdin, self._environment)

    def run_shell(self, script: Argument, *, isolated: bool, beside: bool = False) -> None:
        with self._analyser.beside() if beside else nullcontext():
            self._analyser.run_shell(
                script, isolated=isolated, environment=self._environment, stdin=self._stdin
            )

    def run_python(self, source: Argument, imports: ImportDirectory) -> None:
        self._analyser.run_python(source, self._environment, imports)

    def load_modules(self, imports: ImportDirectory) -> None:
        self._analyser.load_modules(imports)
