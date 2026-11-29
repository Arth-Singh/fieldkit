"""Static analysis of inline Python source for file, process and network effects.

The analysis reads the source with the standard `ast` module and never runs it. It reports the
file effects it can prove from constant paths and lists every construct it cannot follow as an
opaque reason, so a caller can tell a complete result from a partial one.

Paths are returned as written in the source. A relative path is relative to the working
directory of the interpreter, which only the caller knows.

Soundness rests on these rules:

1. A module outside the allowlists below adds `python:import:<module>`, because its functions
   can do anything. A module in the allowlists can hold another module: `shlex.os.system` is
   `os.system`. A name that goes through such a module is reported as
   `python:unmodelled-call:<name>` or `python:indirect-call:<name>`.
2. A call into a modelled module (`os`, `shutil`, `pathlib`, `zipfile`, ...) is either
   modelled, known to be free of effects, or reported as `python:unmodelled-call:<name>`. The
   same holds for a method of an object that the analyser knows (see "Objects" below):
   `python:unmodelled-call:ZipFile.extractall`.
3. A file method (`read_text`, `unlink`, ...) on a value that is not a known path adds
   `python:dynamic-path`. So does a method with a file effect of the objects of a modelled
   module (`extractall`, `add`, the `write` of an `ElementTree`) on a value that the analyser
   does not know, when the source imports that module.
4. Dynamic execution (`exec`, `eval`, `__import__`) and reflection (`getattr`, `globals`, ...)
   are reported, because they can hide any of the calls above. Dynamic execution is also a
   function made of a code object (`types.FunctionType`), a `compile` whose result is used,
   and `typing.get_type_hints`, which evaluates annotations given as text. Reflection is
   also: an attribute that leads to an object which the source does not name
   (`__subclasses__`, `__globals__`, `__dict__`, `__self__`, `f_globals`, ...), the name
   `__builtins__`, `operator.attrgetter` and `operator.methodcaller`, and a store to an
   attribute of a known module, as in `json.dumps = os.remove`.
   The class of a value is such an object: `type(f)('/b', 'w')` opens a file when `f` is an
   open file. `type(value)`, `value.__class__` and the name `type` as a value are reported,
   unless the source only shows or compares the class. These forms do that:
   - an argument of `print`, `str` or `repr`, and a field of an f-string;
   - the object of `.__name__`, `.__qualname__` and `.__module__`;
   - in these two places, either value of `a if test else b`, but not the test;
   - an operand of `is` and `is not`;
   - an operand of `==` and `!=` when the other operand is plain: a constant, a dotted name
     of a module or a builtin that the source cannot store, or another class of a value;
   - the right operand of `in` and `not in`; the left operand when the right one is a
     display of plain operands or a name that holds only a tuple of them; an item of such
     a display when the left operand is plain;
   - in `isinstance` and `issubclass` with two arguments and no keyword: the second
     argument and each item of it, and the first argument when the second one is plain or
     a display of plain operands.
   In any other comparison, code of the source can stand behind the other operand and get
   the class. A list or a set that a name holds can get other items before the comparison,
   so only a tuple counts.
   `__init__` makes a value again: `f.__init__('/b', 'w')` opens `/b` when `f` is a raw
   open file. So the attribute `__init__` is reported, unless its object is a call of
   `super`, which leads to a class that the source names.
   Python also gives the class of a value to `__subclasshook__` and `__subclasscheck__`, in
   a class test. A source that holds one of these names is reported: as a name, an
   attribute, a keyword, a text constant, or the name that a definition, an import, an
   `except` clause or a pattern of `match` binds. So are the ways to give a class a method
   under a name that is a value: `type` with a namespace that is not a display of constant
   names, `types.new_class`, `dataclasses.make_dataclass`, a class of classes
   (`abc.ABCMeta`) in any place but the `metaclass` of a class statement, and
   `functools.wraps` or `functools.update_wrapper` with the names to copy.
   `string.Formatter` is reported in any use, because its methods read attributes that a
   text names.
5. A function with an effect that is used as a value, as in `map(os.remove, names)`, adds
   `python:indirect-call:<name>`, because the analyser does not see the call. A name that
   the body of a class binds is an attribute of the class: `class A: f = open` is such a use
   of `open`, and `class A: import os` adds `python:indirect-call:os`.
6. A call that starts another program (`subprocess.run`, `os.system`, `runpy.run_path`, ...) is
   returned as a `PythonCommand` when the program and its arguments are constant. The caller
   analyses it, because only the caller knows the commands. Any other such call adds
   `python:subprocess`, and a `runpy.run_path` of a path that is not constant adds
   `python:dynamic-exec`.
7. A use of `sys.path` adds `python:import-path`, because it can change where an import
   looks. A read of one item, as in `sys.path[0]`, `len` and `print` are the only uses
   without the reason. Every use of `sys.modules`, `sys.meta_path`, `sys.path_hooks` and
   `sys.path_importer_cache` adds the reason: they hold the modules and the objects that
   load them, so they give a way to every call.

What a reason can stand for (see `fieldkit.footprint.scope`). `python:dynamic-path` stands only
for reads where the call can only read the path it does not know: `open` and the openers of
modelled modules with a constant mode that only reads, a call that reads a file
(`hashlib.file_digest`, `ElementTree.parse`, ...), a call with one path and a read effect
(`os.listdir`, `os.stat`, ...), the source of a call with two paths whose source it reads, a
search with `glob`, a method of `pathlib.Path` that reads (`read_text`, `exists`, `iterdir`,
...) on a path that is not known, the files that `argparse` reads for `fromfile_prefix_chars`,
and the reads with a relative path that the source makes after it changes its directory. Each
other reason, `python:dynamic-path` in any other place among them, can stand for a change.

A module in `_PURE_MODULES` is taken to have no file, process or network effect of its own.
The calls of these modules that have one are modelled or reported: `io.open`, `io.FileIO`,
`io.open_code`, `argparse.FileType`, the `main` of `ast`, `base64` and `json.tool`,
`shlex.shlex`, and the calls that read a file to show a line of it.

The source can change its own working directory and environment. The analyser does not follow
the order of such changes. After a call of `os.chdir` or `contextlib.chdir` anywhere in the
source, every relative path is unknown. When the source uses `os.environ`, `os.putenv` or
`os.unsetenv`, or passes `env=`, the environment of a program it starts is unknown.

The caller can give the words of the command line and the path of the program file. Then
`sys.argv[N]` and `__file__` are constants, as long as the source only reads them: an index
or a slice of `sys.argv` and `len(sys.argv)` are the only uses that keep the list known.
`__file__` is the absolute path of the file, as Python 3.9 and later set it.

Constant text. A path, a command or a URL has a known value when the source builds it from
constants: `+`, `/` on a path, an f-string, `%` with `%s`, `str.format` with plain fields,
and some methods of `str` and `pathlib.Path`. The cost is kept in bounds for any source: a
name is evaluated one time, and text of more than 1,048,576 characters (`_MAX_TEXT`) has no
known value. A use of such a value as a path adds `python:dynamic-path`. A `%` template with
a width, and a `format` field with a format, a conversion or an attribute, have no known
value either, because they can make text of any length.

Objects. The analyser knows what a value is when a call that makes one kind of object gives
it: an open file (`open`, `gzip.open`, `io.BytesIO`, the standard streams), an archive
(`zipfile.ZipFile`, `tarfile.open`), an `ElementTree` or a plain container (`set()`, a list).
It knows what a name holds when every binding of the name in the source is a plain assignment
or the `as` name of a `with` statement, and each of them gives an object of the same kind.
Three rules follow:

- An open file has no path of its own. The effect is reported at the call that opened it,
  and its methods add nothing.
- A call that takes a path or an open file (`gzip.open`, `zipfile.ZipFile`, `tarfile.open`,
  `ElementTree.parse`, `ElementTree.write`) has an effect only for a path. A value that is
  neither a constant path nor a known object adds `python:dynamic-path`.
- The mode of an archive decides the effect, as it does for `open`. The mode `a` also reads,
  because the archive keeps its members. A file that goes into an archive is read
  (`ZipFile.write`, `TarFile.add`). Members that come out of an archive get names that the
  source does not give, so `extract` and `extractall` have no model.

`tempfile` makes a file or a directory with a name that the source does not give. Each such
call adds `python:dynamic-path`. `tempfile.gettempdir` is taken to have no effect: on its
first call Python makes a file in the directory and removes it again.

`concurrent.futures` starts callables of the source. Rule 5 holds for them, and the body of
a function of the source is analysed where it stands.

The import path. A module that the source imports without a reason is taken to be the module
that its name stands for. Python looks for a module first in one directory of the run: the
directory of the program file, or the working directory for `-c`, `-m` and source from
standard input. A file with the name of the module in that directory takes its place. Python
also loads modules that the source does not name: `import csv` loads `re`, the text of an
error that nothing catches comes from `traceback` (Python 3.13 and later), and
`"x".encode("idna")` loads `stringprep`. So every Python run has this doubt, also a run of
source without an import. The analysis of the source cannot settle it. The caller knows the
directory and the files that the run changed, and gives the reason
`python:import-shadowed:<name>` (see `shadowed_modules`). For that, the analysis returns the
modules that the source imports without a reason, and whether the source changes its working
directory.

Limits of the import path:

- Only a file that a known write or delete of the run names by its path is seen. A file that
  was in the directory before the run is not seen. Nor is a file from an event with an opaque
  reason, or one that came with a change through a pattern or of a whole directory, as a
  copy of a directory or an archive does.
- `PYTHONPATH` and a `.pth` file put other directories in front of the standard library.
  They are not followed.
- The names of the standard library are those of the Python that runs the analysis
  (`sys.stdlib_module_names`). The run can use another version, with other names.

Limit of the objects: only the public methods of an object are known. A method with a leading
underscore, such as `TarFile._extract_member`, adds no reason on a value that the analyser
does not know.
"""

from __future__ import annotations

import ast
import functools
import importlib
import posixpath
import re
import sys
import warnings
from collections.abc import Callable, Iterable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from dataclasses import dataclass, field, replace
from enum import Enum
from string import Formatter
from types import ModuleType
from urllib.parse import urlsplit

from fieldkit.footprint.scope import Hides, Reasons, hides_for
from fieldkit.model import Effect
from fieldkit.resources import directories_above

OPAQUE_SYNTAX_ERROR = "python:syntax-error"
OPAQUE_DYNAMIC_PATH = "python:dynamic-path"
OPAQUE_DYNAMIC_MODE = "python:dynamic-mode"
OPAQUE_DYNAMIC_URL = "python:dynamic-url"
OPAQUE_DYNAMIC_EXEC = "python:dynamic-exec"
OPAQUE_REFLECTION = "python:reflection"
OPAQUE_SUBPROCESS = "python:subprocess"
OPAQUE_IMPORT_STAR = "python:import-star"
OPAQUE_IMPORT_PATH = "python:import-path"

RULE_RUN_PATH = "python.runpy.run_path"

_MAX_DEPTH = 64
# The longest text that an operation of the source can make and still have a known value. A
# path or a command is far shorter. The limit keeps the cost of the analysis in bounds for
# source that makes long text, such as `a = a0 + a0`, `b = a + a` and so on.
_MAX_TEXT = 1 << 20
# A `%` template with no conversion but `%s`. A width, as in `%99999s`, can make text of
# any length.
_PLAIN_PERCENT_TEMPLATE = re.compile(r"(?:[^%]|%[s%])*")


@dataclass(frozen=True)
class PythonEffect:
    """One file effect. `path` is as written in the source and can be relative."""

    path: str
    effect: Effect
    rule: str
    is_glob: bool = False


class CommandForm(Enum):
    """How the source starts a program."""

    # The words of one command, started without a shell.
    ARGV = "argv"
    # Shell source, started with `sh -c`.
    SHELL = "shell"
    # The path of a Python program file that runs inside the interpreter.
    SCRIPT = "script"


@dataclass(frozen=True)
class PythonCommand:
    """One program that the source starts. The caller analyses it.

    `words` holds the argument vector for `ARGV`, and one item for the other forms: the shell
    source for `SHELL`, the path as written for `SCRIPT`.

    `cwd` is the directory the program starts in, as written in the source. None means the
    directory of the interpreter. When `has_unknown_cwd` is set, the directory is not known and
    `cwd` is None. `inherits_environment` is false when the program can see other variables
    than the interpreter was started with.
    """

    form: CommandForm
    words: tuple[str, ...]
    cwd: str | None = None
    has_unknown_cwd: bool = False
    inherits_environment: bool = True


@dataclass(frozen=True)
class PythonAnalysis:
    """The result of `analyse_python`.

    `opaque_reads` are the reasons in `opaque` that stand only for reads (see
    `fieldkit.footprint.scope`). `modules` are the top-level names of the modules that the
    source imports without a reason, each one time. `changes_directory` is true when the
    source can change its working directory.
    """

    effects: tuple[PythonEffect, ...]
    opaque: tuple[str, ...]
    hosts: tuple[str, ...]
    commands: tuple[PythonCommand, ...]
    modules: tuple[str, ...] = ()
    changes_directory: bool = False
    opaque_reads: tuple[str, ...] = ()


# The modules that Python has loaded before it puts a directory of the run on its import path.
# A file with such a name cannot take the place of the module. These are the names that
# CPython 3.9, 3.11, 3.12 and 3.14 on macOS all had in `sys.modules` after a start with
# `-S -E`. With `site`, and from Python 3.11 on, more modules are loaded or frozen. They are
# not left out, because a run can use `-S` or an earlier Python.
LOADED_AT_START = frozenset(
    {
        "_codecs",
        "_frozen_importlib",
        "_frozen_importlib_external",
        "_imp",
        "_io",
        "_signal",
        "_thread",
        "_warnings",
        "_weakref",
        "builtins",
        "codecs",
        "encodings",
        "marshal",
        "posix",
        "sys",
        "time",
        "zipimport",
    }
)
# The names that Python can load without a word of the source: every module of the standard
# library that is not loaded at the start.
_LOADED_UNASKED = frozenset(sys.stdlib_module_names) - LOADED_AT_START


def import_shadowed_reason(name: str) -> str:
    """Return the opaque reason for a module of which a file of the run can take the place."""
    return f"python:import-shadowed:{name}"


def module_of_entry(entry: str) -> str | None:
    """Return the module that Python can load from a directory entry with this name, or None.

    That is a source file, a compiled file, an extension module, or a directory, which can be
    a package.
    """
    name, dot, suffix = entry.partition(".")
    if not dot or suffix in ("py", "pyc", "so") or suffix.endswith(".so"):
        return name
    return None


def shadowed_modules(found: AbstractSet[str], imported: Iterable[str]) -> list[str]:
    """Return the modules that a Python run can load from its first directory, in order.

    `found` are the modules that the entries of the directory can stand for (see
    `module_of_entry`), for the entries that the run changed. `imported` are the modules that
    the source of the run imports. A module counts when Python has not loaded it at the
    start, and it is a module of the standard library or the source imports it.
    """
    asked = (name for name in imported if name in found and name not in LOADED_AT_START)
    return sorted({*(_LOADED_UNASKED & found), *asked})


def url_host(url: str) -> str | None:
    """Return the host of a URL, or None when the text has no host.

    A URL without a scheme is read the way curl and wget read it: the text up to the first
    slash is the host.
    """
    candidate = url.strip()
    if "://" not in candidate:
        candidate = "//" + candidate
    try:
        host = urlsplit(candidate).hostname
    except ValueError:
        return None
    return host or None


def analyse_python(
    source: str, *, argv: Sequence[str | None] | None = None, file: str | None = None
) -> PythonAnalysis:
    """Analyse Python source text. Never raises.

    `argv` holds the words that the source finds in `sys.argv`. A word is None when its text
    is not known. `argv` is None when the number of words is not known. `file` is the
    absolute path of the file that holds the source, or None when no file does or its path
    is not known.
    """
    try:
        with warnings.catch_warnings():
            warnings.simplefilter("ignore")
            tree = ast.parse(source)
    except (SyntaxError, ValueError, RecursionError, MemoryError):
        return PythonAnalysis((), (OPAQUE_SYNTAX_ERROR,), (), ())
    analyser = _Analyser(tree, argv, file)
    analyser.run()
    return analyser.result()


@dataclass(frozen=True)
class _Text:
    value: str


@dataclass(frozen=True)
class _PathObject:
    value: str


@dataclass(frozen=True)
class _Request:
    """A `urllib.request.Request` built from a constant URL. Its host is already recorded."""


@dataclass(frozen=True, eq=False)
class _Class:
    """The methods of one kind of object.

    `name` is how a reason names the kind. A method in `files` has an effect on the file of
    its first argument, which can be an open file: it gives the effect, the keyword of the
    argument and the rule. A method in `makes` returns an object of that kind and has no
    file effect of its own. A method in `pure` has none either. `unmodelled` are the other
    public methods with a file effect. When `is_inert` is set, no method of the object has
    a file effect of its own.
    """

    name: str
    files: Mapping[str, tuple[Effect, str, str]] = field(default_factory=dict)
    makes: Mapping[str, _Class] = field(default_factory=dict)
    pure: frozenset[str] = frozenset()
    unmodelled: frozenset[str] = frozenset()
    is_inert: bool = False

    @property
    def effect_methods(self) -> frozenset[str]:
        return frozenset(self.files) | self.unmodelled


@dataclass(frozen=True)
class _Object:
    """A value of a known kind. Nothing more is known of it, such as the path of an open file."""

    made: _Class


_Value = _Text | _PathObject | _Request | _Object | None

# An open file, or an object in its place that works only on what it was made from.
_FILE = _Class("file", is_inert=True)
# A set, a list or another plain collection of Python.
_CONTAINER = _Class("container", is_inert=True)
_ZIP_FILE = _Class(
    "ZipFile",
    files={"write": (Effect.READ, "filename", "python.zipfile.write")},
    makes={"open": _FILE},
    pure=frozenset(
        {
            "close",
            "getinfo",
            "infolist",
            "mkdir",
            "namelist",
            "printdir",
            "read",
            "setpassword",
            "testzip",
            "writestr",
        }
    ),
    unmodelled=frozenset({"extract", "extractall", "writepy"}),
)
_TAR_FILE = _Class(
    "TarFile",
    files={
        "add": (Effect.READ, "name", "python.tarfile.add"),
        "gettarinfo": (Effect.READ, "name", "python.tarfile.add"),
    },
    makes={"extractfile": _FILE},
    pure=frozenset(
        {
            "addfile",
            "close",
            "fileobject",
            "getmember",
            "getmembers",
            "getnames",
            "list",
            "next",
            "tarinfo",
        }
    ),
    unmodelled=frozenset(
        {
            "bz2open",
            "chmod",
            "chown",
            "extract",
            "extractall",
            "gzopen",
            "makedev",
            "makedir",
            "makefifo",
            "makefile",
            "makelink",
            "makelink_with_filter",
            "makeunknown",
            "open",
            "taropen",
            "utime",
            "xzopen",
            "zstopen",
        }
    ),
)
_ELEMENT_TREE = _Class(
    "ElementTree",
    files={
        "parse": (Effect.READ, "source", "python.xml.parse"),
        "write": (Effect.WRITE, "file_or_filename", "python.xml.write"),
    },
    pure=frozenset({"find", "findall", "findtext", "getroot", "iter", "iterfind"}),
    unmodelled=frozenset({"write_c14n"}),
)
# Top-level module -> the methods with a file effect of the objects that its calls make. On
# a value that the analyser does not know, such a method is a reason when the source imports
# the module. `from_file` is a method of `zipfile.ZipInfo`.
_EFFECT_METHODS: dict[str, frozenset[str]] = {
    "tarfile": _TAR_FILE.effect_methods,
    "xml": _ELEMENT_TREE.effect_methods,
    "zipfile": _ZIP_FILE.effect_methods | {"from_file"},
}


@dataclass(frozen=True)
class _Opener:
    """A call that opens the file of its first argument with the mode of its second.

    The first argument can be an open file in place of a path. `path` is its keyword. `made`
    is the kind of object that the call returns. `file_object` is the position of the
    argument `fileobj`, an open file that the call then works on in place of the path.
    """

    made: _Class
    path: str
    rule: str
    file_object: int | None = None
    is_archive: bool = False


_TAR_OPENER = _Opener(_TAR_FILE, "name", "python.tarfile.open", file_object=2, is_archive=True)
_OPENERS: dict[str, _Opener] = {
    "gzip.GzipFile": _Opener(_FILE, "filename", "python.gzip.open", file_object=3),
    "gzip.open": _Opener(_FILE, "filename", "python.gzip.open"),
    "tarfile.TarFile": _TAR_OPENER,
    "tarfile.TarFile.open": _TAR_OPENER,
    "tarfile.open": _TAR_OPENER,
    "zipfile.ZipFile": _Opener(_ZIP_FILE, "file", "python.zipfile.open", is_archive=True),
}
# qualified name -> position and keyword of the argument, rule, for calls that read the file
# of one argument, which can be an open file. `traceback.FrameSummary` and
# `warnings.warn_explicit` read the line of a file that they show.
_FILE_READ_CALLS: dict[str, tuple[int, str, str]] = {
    "io.open_code": (0, "path", "python.io.open_code"),
    "platform.architecture": (0, "executable", "python.platform.architecture"),
    "platform.libc_ver": (0, "executable", "python.platform.libc_ver"),
    "tarfile.is_tarfile": (0, "name", "python.tarfile.is_tarfile"),
    "traceback.FrameSummary": (0, "filename", "python.traceback.line"),
    "warnings.warn_explicit": (2, "filename", "python.warnings.line"),
    "xml.etree.ElementTree.ElementTree": (1, "file", "python.xml.parse"),
    "xml.etree.ElementTree.iterparse": (0, "source", "python.xml.parse"),
    "xml.etree.ElementTree.parse": (0, "source", "python.xml.parse"),
    "zipfile.is_zipfile": (0, "filename", "python.zipfile.is_zipfile"),
}
# Calls that open a file which the command line names: the `main` of a standard module, and
# `argparse.FileType`, whose file is opened when the arguments are parsed.
_COMMAND_LINE_FILE_CALLS = frozenset(
    {"argparse.FileType", "ast.main", "base64.main", "json.tool.main"}
)
# With this argument, an `argparse.ArgumentParser` reads the files that the command line names.
_ARGUMENT_FILES_NAME = "fromfile_prefix_chars"
# Calls of the modules without effects that have an effect and no model. A `shlex.shlex` reads
# the files that its input names. `sys.__interactivehook__` reads the history file of the
# interactive interpreter and writes it when the run ends.
_UNMODELLED_CALLS = frozenset({"shlex.shlex", "sys.__interactivehook__"})
# Calls that make a file or a directory with a name that the source does not give.
_TEMPORARY_CALLS = frozenset(
    {
        "tempfile.NamedTemporaryFile",
        "tempfile.SpooledTemporaryFile",
        "tempfile.TemporaryDirectory",
        "tempfile.TemporaryFile",
        "tempfile.mkdtemp",
        "tempfile.mkstemp",
    }
)
# qualified name -> the kind of object that the call returns.
_MAKERS: dict[str, _Class] = {
    **{name: opener.made for name, opener in _OPENERS.items()},
    **dict.fromkeys(("dict", "frozenset", "list", "set", "tuple"), _CONTAINER),
    **dict.fromkeys(
        (
            "io.BufferedRandom",
            "io.BufferedReader",
            "io.BufferedWriter",
            "io.BytesIO",
            "io.FileIO",
            "io.StringIO",
            "io.TextIOWrapper",
            "io.open",
            "open",
            "tempfile.NamedTemporaryFile",
            "tempfile.SpooledTemporaryFile",
            "tempfile.TemporaryFile",
            "urllib.request.urlopen",
        ),
        _FILE,
    ),
    "xml.etree.ElementTree.ElementTree": _ELEMENT_TREE,
    "xml.etree.ElementTree.parse": _ELEMENT_TREE,
}
_STANDARD_STREAMS = frozenset(
    {
        "sys.__stderr__",
        "sys.__stdin__",
        "sys.__stdout__",
        "sys.stderr",
        "sys.stdin",
        "sys.stdout",
    }
)
# The attributes of an open file that are the open file below it.
_INNER_FILE_ATTRIBUTES = frozenset({"buffer", "raw"})
_CONTAINER_NODES = (
    ast.Dict,
    ast.DictComp,
    ast.List,
    ast.ListComp,
    ast.Set,
    ast.SetComp,
    ast.Tuple,
)

# Modules whose functions have no file, process or network effects of their own. `json` and
# `csv` work on file objects, so the effect is reported at the `open` call that made the object.
_PURE_MODULES = frozenset(
    {
        "__future__",
        "abc",
        "argparse",
        "array",
        "ast",
        "base64",
        "binascii",
        "bisect",
        "calendar",
        "cmath",
        "collections",
        "contextlib",
        "copy",
        "csv",
        "dataclasses",
        "datetime",
        "decimal",
        "difflib",
        "enum",
        "fnmatch",
        "fractions",
        "functools",
        "graphlib",
        "hashlib",
        "heapq",
        "hmac",
        "html",
        "io",
        "ipaddress",
        "itertools",
        "json",
        "keyword",
        "locale",
        "math",
        "numbers",
        "operator",
        "platform",
        "pprint",
        "queue",
        "random",
        "re",
        "reprlib",
        "secrets",
        "shlex",
        "statistics",
        "string",
        "struct",
        "sys",
        "textwrap",
        "time",
        "traceback",
        "types",
        "typing",
        "unicodedata",
        "uuid",
        "warnings",
        "weakref",
        "zlib",
    }
)

# Modules with effects that this analyser models call by call.
_MODELLED_MODULES = frozenset(
    {
        "concurrent",
        "glob",
        "gzip",
        "http",
        "httpx",
        "os",
        "pathlib",
        "requests",
        "runpy",
        "shutil",
        "subprocess",
        "tarfile",
        "tempfile",
        "urllib",
        "xml",
        "zipfile",
    }
)

_PATH_CLASSES = frozenset(
    {
        "pathlib.Path",
        "pathlib.PosixPath",
        "pathlib.PurePath",
        "pathlib.PurePosixPath",
    }
)
_PATH_CWD_CALLS = frozenset(f"{name}.cwd" for name in _PATH_CLASSES)

# Calls in modelled modules that have no file, process or network effect.
_PURE_CALLS = frozenset(
    {
        "concurrent.futures.BrokenExecutor",
        "concurrent.futures.CancelledError",
        "concurrent.futures.Executor",
        "concurrent.futures.Future",
        "concurrent.futures.InvalidStateError",
        "concurrent.futures.ProcessPoolExecutor",
        "concurrent.futures.ThreadPoolExecutor",
        "concurrent.futures.TimeoutError",
        "concurrent.futures.as_completed",
        "concurrent.futures.process.BrokenProcessPool",
        "concurrent.futures.thread.BrokenThreadPool",
        "concurrent.futures.wait",
        "glob.escape",
        "glob.has_magic",
        "gzip.BadGzipFile",
        "gzip.compress",
        "gzip.decompress",
        "os.cpu_count",
        "os.fsdecode",
        "os.fsencode",
        "os.fspath",
        "os.get_terminal_size",
        "os.getcwd",
        "os.getegid",
        "os.getenv",
        "os.geteuid",
        "os.getgid",
        "os.getlogin",
        "os.getpid",
        "os.getppid",
        "os.getuid",
        "os.isatty",
        "os.putenv",
        "os.strerror",
        "os.times",
        "os.umask",
        "os.uname",
        "os.unsetenv",
        "os.urandom",
        "shutil.disk_usage",
        "shutil.get_terminal_size",
        "shutil.which",
        "tarfile.AbsoluteLinkError",
        "tarfile.AbsolutePathError",
        "tarfile.CompressionError",
        "tarfile.ExtractError",
        "tarfile.FilterError",
        "tarfile.HeaderError",
        "tarfile.LinkOutsideDestinationError",
        "tarfile.OutsideDestinationError",
        "tarfile.ReadError",
        "tarfile.SpecialFileError",
        "tarfile.StreamError",
        "tarfile.TarError",
        "tarfile.TarInfo",
        "tarfile.data_filter",
        "tarfile.fully_trusted_filter",
        "tarfile.tar_filter",
        "tempfile.gettempdir",
        "tempfile.gettempdirb",
        "tempfile.gettempprefix",
        "tempfile.gettempprefixb",
        "tempfile.mktemp",
        "xml.etree.ElementTree.C14NWriterTarget",
        "xml.etree.ElementTree.Comment",
        "xml.etree.ElementTree.Element",
        "xml.etree.ElementTree.PI",
        "xml.etree.ElementTree.ParseError",
        "xml.etree.ElementTree.ProcessingInstruction",
        "xml.etree.ElementTree.QName",
        "xml.etree.ElementTree.SubElement",
        "xml.etree.ElementTree.TreeBuilder",
        "xml.etree.ElementTree.XML",
        "xml.etree.ElementTree.XMLID",
        "xml.etree.ElementTree.XMLParser",
        "xml.etree.ElementTree.XMLPullParser",
        "xml.etree.ElementTree.dump",
        "xml.etree.ElementTree.fromstring",
        "xml.etree.ElementTree.fromstringlist",
        "xml.etree.ElementTree.indent",
        "xml.etree.ElementTree.iselement",
        "xml.etree.ElementTree.register_namespace",
        "xml.etree.ElementTree.tostring",
        "xml.etree.ElementTree.tostringlist",
        "zipfile.BadZipFile",
        "zipfile.BadZipfile",
        "zipfile.LargeZipFile",
        "zipfile.ZipInfo",
    }
)
_PURE_PREFIXES = (
    "os.environ.",
    "os.linesep.",
    "os.path.",
    "os.pathsep.",
    "os.sep.",
    "pathlib.",
    "requests.exceptions.",
    "urllib.error.",
    "urllib.parse.",
)

# Names in modelled modules that are values, exception types or submodules, not functions with
# an effect. A reference to one of them is not an indirect call.
_PURE_VALUES = frozenset(
    {
        "http.HTTPStatus",
        "http.client",
        "httpx.HTTPError",
        "httpx.HTTPStatusError",
        "httpx.RequestError",
        "httpx.TimeoutException",
        "os.DirEntry",
        "os.PathLike",
        "os.altsep",
        "os.curdir",
        "os.devnull",
        "os.environ",
        "os.error",
        "os.extsep",
        "os.linesep",
        "os.name",
        "os.pardir",
        "os.path",
        "os.pathsep",
        "os.sep",
        "pathlib",
        "requests.ConnectionError",
        "requests.HTTPError",
        "requests.RequestException",
        "requests.Timeout",
        "requests.codes",
        "requests.exceptions",
        "shutil.Error",
        "shutil.SameFileError",
        "subprocess.CalledProcessError",
        "subprocess.CompletedProcess",
        "subprocess.DEVNULL",
        "subprocess.PIPE",
        "subprocess.STDOUT",
        "subprocess.SubprocessError",
        "subprocess.TimeoutExpired",
        "tempfile.tempdir",
        "urllib.error",
        "urllib.parse",
        "urllib.request",
    }
)
# A name in capital letters is a constant: `os.O_RDONLY`, `zipfile.ZIP_DEFLATED`.
_CONSTANT = re.compile(r"(?:concurrent\.futures|gzip|os|tarfile|tempfile|zipfile)\.[A-Z][A-Z0-9_]*")

# qualified name -> (effect, rule) for calls whose first argument is the path.
_ONE_PATH_CALLS: dict[str, tuple[Effect, str]] = {
    "os.remove": (Effect.DELETE, "python.os.remove"),
    "os.unlink": (Effect.DELETE, "python.os.unlink"),
    "os.rmdir": (Effect.DELETE, "python.os.rmdir"),
    "os.removedirs": (Effect.DELETE, "python.os.removedirs"),
    "os.makedirs": (Effect.WRITE, "python.os.makedirs"),
    "os.mkdir": (Effect.WRITE, "python.os.mkdir"),
    "os.chmod": (Effect.WRITE, "python.os.chmod"),
    "os.chown": (Effect.WRITE, "python.os.chown"),
    "os.lchown": (Effect.WRITE, "python.os.chown"),
    "os.utime": (Effect.WRITE, "python.os.utime"),
    "os.truncate": (Effect.WRITE, "python.os.truncate"),
    "os.listdir": (Effect.READ, "python.os.listdir"),
    "os.scandir": (Effect.READ, "python.os.listdir"),
    "os.walk": (Effect.READ, "python.os.walk"),
    "os.stat": (Effect.READ, "python.os.stat"),
    "os.lstat": (Effect.READ, "python.os.stat"),
    "os.access": (Effect.READ, "python.os.stat"),
    "os.path.exists": (Effect.READ, "python.os.stat"),
    "os.path.lexists": (Effect.READ, "python.os.stat"),
    "os.path.isfile": (Effect.READ, "python.os.stat"),
    "os.path.isdir": (Effect.READ, "python.os.stat"),
    "os.path.islink": (Effect.READ, "python.os.stat"),
    "os.path.getsize": (Effect.READ, "python.os.stat"),
    "os.path.getmtime": (Effect.READ, "python.os.stat"),
    "os.path.getatime": (Effect.READ, "python.os.stat"),
    "os.path.getctime": (Effect.READ, "python.os.stat"),
    "shutil.rmtree": (Effect.DELETE, "python.shutil.rmtree"),
    "shutil.chown": (Effect.WRITE, "python.shutil.chown"),
}
_DEFAULT_CURRENT_DIRECTORY = frozenset({"os.listdir", "os.scandir"})
# Calls that also make each directory above the path, as `Path.mkdir(parents=True)` does.
_PARENT_MAKING_CALLS = frozenset({"os.makedirs"})

# qualified name -> effect on the first path, effect on the second path, rule prefix.
_TWO_PATH_CALLS: dict[str, tuple[Effect | None, Effect, str]] = {
    "os.rename": (Effect.DELETE, Effect.WRITE, "python.os.rename"),
    "os.renames": (Effect.DELETE, Effect.WRITE, "python.os.rename"),
    "os.replace": (Effect.DELETE, Effect.WRITE, "python.os.replace"),
    "os.symlink": (None, Effect.WRITE, "python.os.symlink"),
    "os.link": (None, Effect.WRITE, "python.os.link"),
    "shutil.copy": (Effect.READ, Effect.WRITE, "python.shutil.copy"),
    "shutil.copy2": (Effect.READ, Effect.WRITE, "python.shutil.copy"),
    "shutil.copyfile": (Effect.READ, Effect.WRITE, "python.shutil.copy"),
    "shutil.copytree": (Effect.READ, Effect.WRITE, "python.shutil.copytree"),
    "shutil.copymode": (Effect.READ, Effect.WRITE, "python.shutil.copy"),
    "shutil.copystat": (Effect.READ, Effect.WRITE, "python.shutil.copy"),
    "shutil.move": (Effect.DELETE, Effect.WRITE, "python.shutil.move"),
}

_OPEN_CALLS = frozenset({"open", "io.open", "io.FileIO"})
_SUBPROCESS_CALLS = frozenset({"os.system", "os.popen", "os.fork", "os.forkpty", "os.startfile"})
_SUBPROCESS_PREFIXES = ("subprocess.", "os.exec", "os.spawn", "os.posix_spawn")
# Calls that start the program of an argument vector, or shell source when `shell=True`.
_PROCESS_CALLS = frozenset(
    {
        "subprocess.Popen",
        "subprocess.call",
        "subprocess.check_call",
        "subprocess.check_output",
        "subprocess.run",
    }
)
# Calls whose first argument is always shell source.
_SHELL_CALLS = frozenset(
    {"os.popen", "os.system", "subprocess.getoutput", "subprocess.getstatusoutput"}
)
# Keywords of the process calls that decide which program starts, where, and with which
# variables. The analyser reads them.
_PROCESS_COMMAND_KEYWORDS = frozenset({"args", "cwd", "env", "shell"})
# Keywords of the process calls that change none of these. A keyword outside both sets, such
# as `executable` or `preexec_fn`, makes the call opaque.
_PROCESS_PLAIN_KEYWORDS = frozenset(
    {
        "bufsize",
        "capture_output",
        "check",
        "close_fds",
        "encoding",
        "errors",
        "input",
        "pass_fds",
        "pipesize",
        "restore_signals",
        "start_new_session",
        "stderr",
        "stdin",
        "stdout",
        "text",
        "timeout",
        "universal_newlines",
    }
)
# Names through which the source can change the environment of the programs it starts.
_ENVIRONMENT_NAMES = frozenset({"os.environ", "os.environb", "os.putenv", "os.unsetenv"})
_CHANGE_DIRECTORY_CALLS = frozenset({"os.chdir", "contextlib.chdir"})
_IMPORT_PATH_NAME = "sys.path"
# The loaded modules, and the objects that find and load a module.
_IMPORT_OBJECT_NAMES = frozenset(
    {"sys.modules", "sys.meta_path", "sys.path_hooks", "sys.path_importer_cache"}
)
# `sys.executable` is the interpreter that runs the source. As the program of a command it is
# modelled as this command.
_INTERPRETER_NAME = "sys.executable"
_INTERPRETER_COMMAND = "python3"
_ARGUMENTS_NAME = "sys.argv"
_FILE_NAME = "__file__"
_HTTP_VERBS = frozenset({"get", "post", "put", "patch", "delete", "head", "options"})
_HTTP_CLIENTS = frozenset({"requests", "httpx"})
_HTTP_CONNECTIONS = frozenset({"http.client.HTTPConnection", "http.client.HTTPSConnection"})
# Makes a code object. Only a call whose result is not used, a check of the syntax, is
# known to run nothing: `type(function)(code, {})` makes a function of a code object.
_COMPILE_CALL = "compile"
# Calls that run text or a code object as Python. `typing.get_type_hints` evaluates the
# annotations that the source gives as text.
_DYNAMIC_EXEC_CALLS = frozenset(
    {
        "__import__",
        "breakpoint",
        "eval",
        "exec",
        "sys.__breakpointhook__",
        "sys.breakpointhook",
        "types.CodeType",
        "types.FunctionType",
        "types.LambdaType",
        "typing.ForwardRef",
        "typing.evaluate_forward_ref",
        "typing.get_type_hints",
    }
)
# Calls that read or change an attribute by a name that is a value, give all the names, or
# make a class with names that are values (`dataclasses.make_dataclass`, `types.new_class`).
_REFLECTION_CALLS = frozenset(
    {
        "dataclasses.make_dataclass",
        "delattr",
        "getattr",
        "globals",
        "locals",
        "operator.attrgetter",
        "operator.methodcaller",
        "setattr",
        "types.new_class",
        "vars",
    }
)
# Classes whose methods read attributes that a text names. Any use of them is reflection,
# also a use of a method through the class, as in `string.Formatter.get_field`.
_REFLECTION_CLASSES = frozenset({"string.Formatter"})
# Calls that copy attributes from one object to another. They are reflection when a call
# names the attributes, which is the argument at this position or of one of these names.
_COPY_ATTRIBUTE_CALLS = {"functools.update_wrapper": 2, "functools.wraps": 1}
_COPY_ATTRIBUTE_NAMES = ("assigned", "updated")
# The call and the attribute that give the class of a value.
_CLASS_CALL = "type"
_CLASS_ATTRIBUTE = "__class__"
# The method that makes a value again, and the call whose result leads to a class of the
# source.
_MAKE_AGAIN_ATTRIBUTE = "__init__"
_SUPER_CALL = "super"
_DISPLAYS = ast.Tuple | ast.List | ast.Set
# The tests that give their first argument to the methods of the class in the second one.
_CLASS_TESTS = frozenset({"isinstance", "issubclass"})
# Calls that make text of their arguments and do not call them.
_SHOW_CALLS = frozenset({"print", "repr", "str"})
# Attributes of a class that hold text.
_TEXT_ATTRIBUTES = frozenset({"__module__", "__name__", "__qualname__"})
# Methods that Python calls with the class of a value, in an `isinstance` test.
_CLASS_TEST_HOOKS = frozenset({"__subclasscheck__", "__subclasshook__"})
# Attributes that lead to an object that the source does not name: the classes around a
# class, the module and the names of a function, the function of a method, the code of a
# function, the frames of the run, the class in the result of `__reduce__`, the class of
# the object of a `super`.
_REFLECTION_ATTRIBUTES = frozenset(
    {
        "__base__",
        "__bases__",
        "__builtins__",
        "__closure__",
        "__code__",
        "__delattr__",
        "__dict__",
        "__func__",
        "__getattr__",
        "__getattribute__",
        "__globals__",
        "__loader__",
        "__mro__",
        "__objclass__",
        "__reduce__",
        "__reduce_ex__",
        "__self__",
        "__self_class__",
        "__setattr__",
        "__spec__",
        "__subclasses__",
        "__thisclass__",
        "__wrapped__",
        "ag_frame",
        "cr_frame",
        "f_back",
        "f_builtins",
        "f_globals",
        "f_locals",
        "gi_frame",
        "tb_frame",
    }
)
# Names that every module has, and that hold the builtins and the objects that load modules.
_REFLECTION_NAMES = frozenset({"__builtins__", "__loader__", "__spec__"})
# Attributes of a module that the source can store. The store has a model, or the
# attribute is a setting or a hook of the interpreter and no name that a call goes through.
_STORED_NAMES = frozenset(
    {
        "os.environ",
        "os.environb",
        "sys.argv",
        "sys.displayhook",
        "sys.dont_write_bytecode",
        "sys.excepthook",
        "sys.executable",
        "sys.meta_path",
        "sys.modules",
        "sys.path",
        "sys.path_hooks",
        "sys.path_importer_cache",
        "sys.ps1",
        "sys.ps2",
        "sys.tracebacklimit",
        "sys.unraisablehook",
    }
)

# Path method -> (effect, rule) on the path itself.
_PATH_METHODS: dict[str, tuple[Effect, str]] = {
    "read_text": (Effect.READ, "python.path.read_text"),
    "read_bytes": (Effect.READ, "python.path.read_bytes"),
    "write_text": (Effect.WRITE, "python.path.write_text"),
    "write_bytes": (Effect.WRITE, "python.path.write_bytes"),
    "unlink": (Effect.DELETE, "python.path.unlink"),
    "rmdir": (Effect.DELETE, "python.path.rmdir"),
    "mkdir": (Effect.WRITE, "python.path.mkdir"),
    "touch": (Effect.WRITE, "python.path.touch"),
    "chmod": (Effect.WRITE, "python.path.chmod"),
    "lchmod": (Effect.WRITE, "python.path.chmod"),
    "symlink_to": (Effect.WRITE, "python.path.symlink_to"),
    "hardlink_to": (Effect.WRITE, "python.path.hardlink_to"),
    "iterdir": (Effect.READ, "python.path.iterdir"),
    "glob": (Effect.READ, "python.path.glob"),
    "rglob": (Effect.READ, "python.path.glob"),
    "exists": (Effect.READ, "python.path.stat"),
    "is_file": (Effect.READ, "python.path.stat"),
    "is_dir": (Effect.READ, "python.path.stat"),
    "is_symlink": (Effect.READ, "python.path.stat"),
    "stat": (Effect.READ, "python.path.stat"),
    "lstat": (Effect.READ, "python.path.stat"),
    "samefile": (Effect.READ, "python.path.stat"),
    "owner": (Effect.READ, "python.path.stat"),
    "group": (Effect.READ, "python.path.stat"),
}
_PATH_MOVE_METHODS = frozenset({"rename", "replace"})
_PATH_PURE_METHODS = frozenset(
    {
        "absolute",
        "as_posix",
        "as_uri",
        "expanduser",
        "is_absolute",
        "is_relative_to",
        "joinpath",
        "match",
        "relative_to",
        "resolve",
        "with_name",
        "with_stem",
        "with_suffix",
    }
)
# Method names that mean a file effect when the receiver is not a known value. `replace` is
# counted only with one argument, because `str.replace` takes two. `group` and `owner` are
# left out, because they are common methods of other objects, such as a regular expression match.
_FILE_METHOD_NAMES = (frozenset(_PATH_METHODS) - {"group", "owner"}) | _PATH_MOVE_METHODS | {"open"}


def _path_method_hides(method: str) -> Hides:
    """Return what a file method on a receiver that is not known can hide.

    A method of `pathlib.Path` that only reads the path hides a read. No object of a modelled
    module has a method of that name (`_EFFECT_METHODS`). Every other method hides a change:
    `open` too, since the position of its mode depends on the class of the receiver.
    """
    effect = _PATH_METHODS.get(method)
    return Hides.READS if effect is not None and effect[0] is Effect.READ else Hides.CHANGES


_TEXT_METHODS = frozenset(
    {
        "format",
        "lower",
        "lstrip",
        "removeprefix",
        "removesuffix",
        "replace",
        "rstrip",
        "strip",
        "upper",
    }
)


@dataclass
class _Bindings:
    """What the names of the source are bound to.

    `constants` holds a name only when the whole source binds it once, with a plain assignment.
    `imports` holds a name only when every binding of it is the same import. `makers` holds a
    name only when every binding of it is a plain assignment or the `as` name of a `with`
    statement: it gives the expressions, of which the analyser reads the kind of object
    that each one makes. Any other name has a value this analyser does not follow.
    """

    constants: dict[str, ast.expr]
    imports: dict[str, str]
    makers: dict[str, tuple[ast.expr, ...]]
    bound: frozenset[str]
    opaque: list[str]
    # The top-level names of the modules that the source imports without a reason.
    modules: tuple[str, ...]


def _collect_bindings(tree: ast.Module) -> _Bindings:
    assigned: dict[str, list[ast.expr]] = {}
    entered: dict[str, list[ast.expr]] = {}
    imported: dict[str, set[str]] = {}
    other: set[str] = set()
    opaque: list[str] = []
    modules: dict[str, None] = {}
    plain_targets: set[int] = set()

    # `ast.walk` yields a parent before its children, so the target of a plain assignment or
    # of a `with` statement is registered before the walk reaches the `Name` node itself.
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign):
            for target in node.targets:
                if isinstance(target, ast.Name):
                    assigned.setdefault(target.id, []).append(node.value)
                    plain_targets.add(id(target))
        elif isinstance(node, ast.AnnAssign):
            if isinstance(node.target, ast.Name) and node.value is not None:
                assigned.setdefault(node.target.id, []).append(node.value)
                plain_targets.add(id(node.target))
        elif isinstance(node, ast.With):
            for item in node.items:
                if isinstance(item.optional_vars, ast.Name):
                    entered.setdefault(item.optional_vars.id, []).append(item.context_expr)
                    plain_targets.add(id(item.optional_vars))
        elif isinstance(node, ast.Name):
            if isinstance(node.ctx, ast.Store | ast.Del) and id(node) not in plain_targets:
                other.add(node.id)
        elif isinstance(node, ast.Import):
            for alias in node.names:
                top_level = alias.name.split(".")[0]
                _check_module(top_level, opaque, modules)
                if alias.asname is None:
                    imported.setdefault(top_level, set()).add(top_level)
                else:
                    imported.setdefault(alias.asname, set()).add(alias.name)
        elif isinstance(node, ast.ImportFrom):
            if node.level > 0 or node.module is None:
                opaque.append("python:import:.")
                other.update(alias.asname or alias.name for alias in node.names)
                continue
            _check_module(node.module.split(".")[0], opaque, modules)
            for alias in node.names:
                if alias.name == "*":
                    opaque.append(OPAQUE_IMPORT_STAR)
                else:
                    qualified = f"{node.module}.{alias.name}"
                    imported.setdefault(alias.asname or alias.name, set()).add(qualified)
        elif isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
            other.add(node.name)
        elif isinstance(node, ast.ClassDef):
            other.add(node.name)
            for part in _class_scope(node):
                if isinstance(part, ast.Name) and not isinstance(part.ctx, ast.Load):
                    other.add(part.id)
                elif isinstance(part, ast.Import):
                    opaque.extend(f"python:indirect-call:{alias.name}" for alias in part.names)
                elif isinstance(part, ast.ImportFrom):
                    module = "." * part.level + (part.module or "")
                    opaque.extend(
                        f"python:indirect-call:{module}.{alias.name}" for alias in part.names
                    )
        elif isinstance(node, ast.arg):
            other.add(node.arg)
        elif isinstance(node, ast.ExceptHandler | ast.MatchAs | ast.MatchStar):
            if node.name is not None:
                other.add(node.name)
        elif isinstance(node, ast.MatchMapping) and node.rest is not None:
            other.add(node.rest)

    constants = {
        name: values[0]
        for name, values in assigned.items()
        if len(values) == 1 and name not in other and name not in imported and name not in entered
    }
    imports = {
        name: next(iter(targets))
        for name, targets in imported.items()
        if len(targets) == 1 and name not in other and name not in assigned and name not in entered
    }
    makers = {
        name: (*assigned.get(name, ()), *entered.get(name, ()))
        for name in assigned.keys() | entered.keys()
        if name not in other and name not in imported
    }
    return _Bindings(
        constants=constants,
        imports=imports,
        makers=makers,
        bound=frozenset(assigned) | frozenset(entered) | frozenset(imported) | frozenset(other),
        opaque=opaque,
        modules=tuple(modules),
    )


def _class_scope(node: ast.ClassDef) -> list[ast.AST]:
    """Return the nodes of the body of a class that bind the attributes of the class.

    `class A: f = open` makes `A.f`, and `class A: import os` makes `A.os`. So such a name
    has no one known value, and the calls through such a module are not seen. The body of a
    function or of a class in the class has its own names.
    """
    found: list[ast.AST] = []
    pending: list[ast.AST] = list(node.body)
    while pending:
        part = pending.pop()
        if isinstance(part, ast.FunctionDef | ast.AsyncFunctionDef | ast.ClassDef | ast.Lambda):
            continue
        found.append(part)
        pending.extend(ast.iter_child_nodes(part))
    return found


def _check_module(top_level: str, opaque: list[str], modules: dict[str, None]) -> None:
    """Add the module to `modules` when the analysis knows it, or its reason to `opaque`."""
    if top_level in _PURE_MODULES or top_level in _MODELLED_MODULES:
        modules.setdefault(top_level)
    else:
        opaque.append(f"python:import:{top_level}")


def _mode_effects(mode: str) -> tuple[bool, bool]:
    """Return (reads, writes) for an `open` mode string."""
    creates = any(letter in mode for letter in "wax")
    updates = "+" in mode
    reads = "r" in mode or not creates or ("a" in mode and updates)
    return reads, creates or updates


def _archive_mode_effects(mode: str) -> tuple[bool, bool]:
    """Return (reads, writes) for the mode of an archive, such as `r`, `w:gz` or `a`.

    The mode `a` keeps the members of the archive, so it reads them.
    """
    letter = mode[:1]
    return letter not in ("w", "x"), letter in ("w", "x", "a")


def _part_of_module(module: ModuleType, name: str) -> object:
    """Return the attribute of a module, or the submodule of that name, or None."""
    if hasattr(module, name):
        return getattr(module, name)
    if hasattr(module, "__path__"):
        try:
            return importlib.import_module(f"{module.__name__}.{name}")
        except ImportError:
            return None
    return None


@functools.lru_cache(maxsize=65536)
def _reaches_other_module(qualified: str) -> bool:
    """True when a dotted name goes through a module that another module holds.

    `shlex.os.system` is `os.system`, because `shlex` imports `os`. A module can hold another
    one under any name, as `enum.bltns` shows, so the modules of the running Python are
    read. A part that the running Python does not have counts when it is the name of a
    standard module: another version of Python can have it. For a module outside the
    standard library, only the names are read.
    """
    root, *names = qualified.split(".")
    if root not in sys.stdlib_module_names:
        return any(name.lstrip("_") in sys.stdlib_module_names for name in names)
    try:
        module = importlib.import_module(root)
    except ImportError:
        return False
    for name in names:
        part = _part_of_module(module, name)
        if part is None:
            return name.lstrip("_") in sys.stdlib_module_names
        if not isinstance(part, ModuleType):
            return False
        is_own_part = part.__name__ == f"{module.__name__}.{name}"
        if not is_own_part and (module.__name__, name) != ("os", "path"):
            return True
        module = part
    return False


def _fits(*texts: str) -> bool:
    """True when the texts together are no longer than a known value can be."""
    return sum(map(len, texts)) <= _MAX_TEXT


def _plain_format_fields(template: str) -> int | None:
    """Return the number of fields of a `str.format` template that only puts values in.

    None when a field has a format or a conversion, which can make text of any length, or
    reads an attribute or an item of its value.
    """
    try:
        parts = list(Formatter().parse(template))
    except ValueError:
        return None
    count = 0
    for _, name, spec, conversion in parts:
        if name is None:
            continue
        if spec or conversion or not (name == "" or name.isdigit() or name.isidentifier()):
            return None
        count += 1
    return count


def _has_dynamic_arguments(call: ast.Call) -> bool:
    return any(isinstance(argument, ast.Starred) for argument in call.args) or any(
        keyword.arg is None for keyword in call.keywords
    )


def _is_none(node: ast.expr) -> bool:
    return isinstance(node, ast.Constant) and node.value is None


def _flag(node: ast.expr | None) -> bool | None:
    """Return the value of a flag argument, or None when it is not a constant.

    A flag that is missing or None is off.
    """
    if node is None or _is_none(node):
        return False
    if isinstance(node, ast.Constant) and type(node.value) is bool:
        return node.value
    return None


def _without_known_directory(command: PythonCommand) -> PythonCommand:
    """Return the command as it is after an `os.chdir`: only an absolute directory is kept."""
    if command.cwd is not None and command.cwd.startswith("/"):
        return command
    return replace(command, cwd=None, has_unknown_cwd=True)


def _constant_index(node: ast.Subscript) -> int | None:
    """Return the index of `value[N]` when N is an integer constant, also a negative one."""
    index = node.slice
    sign = 1
    if isinstance(index, ast.UnaryOp) and isinstance(index.op, ast.USub):
        index = index.operand
        sign = -1
    if isinstance(index, ast.Constant) and type(index.value) is int:
        return sign * index.value
    return None


def _values_of(node: ast.expr) -> set[int]:
    """Return the id of the node and of each node whose value it can have.

    `a if test else b` has the value of `a` or of `b`. The test is not such a node.
    """
    found: set[int] = set()
    pending = [node]
    while pending:
        part = pending.pop()
        found.add(id(part))
        if isinstance(part, ast.IfExp):
            pending.extend((part.body, part.orelse))
    return found


def _without_call_attributes(qualified: str) -> str:
    """Return the dotted name without the `.__call__` parts at its end.

    A call of `open.__call__`, or of `open.__call__.__call__`, is a call of `open`.
    """
    while qualified.endswith(".__call__"):
        qualified = qualified.removesuffix(".__call__")
    return qualified


def _has_arguments(call: ast.Call, number: int) -> bool:
    """True when the call gives exactly this number of arguments by position."""
    return len(call.args) == number and not any(isinstance(item, ast.Starred) for item in call.args)


def _has_constant_names(namespace: ast.expr) -> bool:
    """True for a display of a dictionary in which each key is a text constant."""
    return isinstance(namespace, ast.Dict) and all(
        isinstance(key, ast.Constant) and isinstance(key.value, str) for key in namespace.keys
    )


def _holds_name(node: ast.AST, names: frozenset[str]) -> bool:
    """True when the node spells one of the names.

    That is a name, an attribute, a keyword, a text constant, and the name that a
    definition, an import, an `except` clause or a pattern of `match` binds. In the body of
    a class, each binding makes an attribute of the class.
    """
    if isinstance(node, ast.Name):
        return node.id in names
    if isinstance(node, ast.Attribute):
        return node.attr in names
    if isinstance(node, ast.keyword):
        return node.arg in names
    if isinstance(node, ast.alias):
        return (node.asname or node.name) in names
    if isinstance(node, ast.MatchMapping):
        return node.rest in names
    if isinstance(
        node,
        ast.FunctionDef
        | ast.AsyncFunctionDef
        | ast.ClassDef
        | ast.ExceptHandler
        | ast.MatchAs
        | ast.MatchStar,
    ):
        return node.name in names
    return isinstance(node, ast.Constant) and isinstance(node.value, str) and node.value in names


@functools.lru_cache(maxsize=65536)
def _is_class_of_classes(qualified: str) -> bool:
    """True when the dotted name is a class whose objects are classes, as `abc.ABCMeta`.

    Another module can hold the class under its own name, as `typing.ABCMeta` shows, so the
    modules of the running Python are read. Only a standard module of the allowlists is
    imported: the import of another module can have an effect, as `import antigravity`
    opens a web browser. The source cannot reach another module without a reason (rule 1).
    """
    root, *names = qualified.split(".")
    is_allowed = root in _PURE_MODULES or root in _MODELLED_MODULES
    if not is_allowed or root not in sys.stdlib_module_names:
        return False
    try:
        part: object = importlib.import_module(root)
    except ImportError:
        return False
    for name in names:
        part = _part_of_module(part, name) if isinstance(part, ModuleType) else None
        if part is None:
            return False
    return isinstance(part, type) and issubclass(part, type)


def _argument(call: ast.Call, index: int, name: str | None) -> ast.expr | None:
    if index < len(call.args):
        return call.args[index]
    if name is not None:
        for keyword in call.keywords:
            if keyword.arg == name:
                return keyword.value
    return None


class _Analyser:
    def __init__(
        self, tree: ast.Module, argv: Sequence[str | None] | None = None, file: str | None = None
    ) -> None:
        self._tree = tree
        self._bindings = _collect_bindings(tree)
        # The words of the command line. `_survey` sets this to None when the source can
        # change `sys.argv`.
        self._arguments = argv
        self._file = file
        self._effects: dict[PythonEffect, None] = {}
        self._opaque = Reasons()
        for reason in self._bindings.opaque:
            self._opaque.add(reason, Hides.CHANGES)
        self._hosts: dict[str, None] = {}
        self._commands: dict[PythonCommand, None] = {}
        self._changes_directory = False
        self._changes_environment = False
        self._rebinds_interpreter = False
        # id of every `Name` node that reads a name, by name.
        self._reads: dict[str, set[int]] = {}
        # id of every node that is the command of a process call.
        self._process_commands: set[int] = set()
        # id of every call that is a statement: nothing uses its result.
        self._unused_results: set[int] = set()
        # The methods that have a file effect when the receiver is not a known value.
        self._file_methods = _FILE_METHOD_NAMES.union(
            *(_EFFECT_METHODS.get(module, ()) for module in self._bindings.modules)
        )
        # What a name holds, for each name that was asked for. None when the value is not
        # known, also inside the search for it.
        self._values: dict[str, _Value] = {}

    def run(self) -> None:
        nodes = list(ast.walk(self._tree))
        calls = [node for node in nodes if isinstance(node, ast.Call)]
        calls.sort(key=lambda call: (call.lineno, call.col_offset))
        self._survey(nodes, calls)
        self._reflection(nodes, calls)
        for call in calls:
            self._call(call)
        self._indirect_references(nodes, calls)

    def _survey(self, nodes: list[ast.AST], calls: list[ast.Call]) -> None:
        """Collect the facts about the whole source that the model of a process call needs."""
        # The nodes whose use cannot change a list: the list of `value[...]` that is read,
        # the argument of `len`, and what `print` prints.
        only_read: set[int] = set()
        for node in nodes:
            if isinstance(node, ast.Subscript) and isinstance(node.ctx, ast.Load):
                only_read.add(id(node.value))
            if isinstance(node, ast.Expr):
                self._unused_results.add(id(node.value))
            is_argument = isinstance(node, ast.keyword) and node.arg == _ARGUMENT_FILES_NAME
            if is_argument or (
                isinstance(node, ast.Attribute)
                and node.attr == _ARGUMENT_FILES_NAME
                and not isinstance(node.ctx, ast.Load)
            ):
                # The parser reads each file that an argument names after the prefix.
                self._add_opaque(OPAQUE_DYNAMIC_PATH, Hides.READS)
        for call in calls:
            qualified = self._qualified_name(call.func)
            if qualified in _PROCESS_CALLS:
                command = _argument(call, 0, "args")
                if command is not None:
                    self._process_commands.add(id(command))
            if qualified == "len" and len(call.args) == 1 and not call.keywords:
                only_read.add(id(call.args[0]))
            if qualified == "print":
                only_read.update(map(id, call.args))
        for node in nodes:
            if isinstance(node, ast.Name) and isinstance(node.ctx, ast.Load):
                self._reads.setdefault(node.id, set()).add(id(node))
            if isinstance(node, ast.Attribute) and node.attr == "executable":
                self._rebinds_interpreter |= not isinstance(node.ctx, ast.Load)
            if isinstance(node, ast.Name | ast.Attribute):
                qualified = self._qualified_name(node)
                self._changes_environment |= qualified in _ENVIRONMENT_NAMES
                if qualified == _ARGUMENTS_NAME and id(node) not in only_read:
                    # Any other use can change the list or give it another name.
                    self._arguments = None
                changes_path = qualified == _IMPORT_PATH_NAME and id(node) not in only_read
                if changes_path or qualified in _IMPORT_OBJECT_NAMES:
                    self._add_opaque(OPAQUE_IMPORT_PATH)

    def _reflection(self, nodes: list[ast.AST], calls: list[ast.Call]) -> None:
        """Report the ways to an object that go around the names of the source."""
        stored_values = {
            id(target): node.value
            for node in nodes
            if isinstance(node, ast.Assign)
            for target in node.targets
        }
        # The nodes that are no use of a value: the function of a call, and the value of a
        # plain assignment, because a use of the assigned name is resolved to the value.
        no_use = {id(call.func) for call in calls}
        no_use.update(id(value) for value in self._bindings.constants.values())
        metaclasses = {
            id(keyword.value)
            for node in nodes
            if isinstance(node, ast.ClassDef)
            for keyword in node.keywords
            if keyword.arg == "metaclass"
        }
        shown = self._shown(nodes, calls, no_use)
        for node in nodes:
            if isinstance(node, ast.Name) and node.id in _REFLECTION_NAMES:
                self._add_opaque(OPAQUE_REFLECTION)
            if _holds_name(node, _CLASS_TEST_HOOKS):
                self._add_opaque(OPAQUE_REFLECTION)
            if self._gives_class(node, no_use) and id(node) not in shown:
                self._add_opaque(OPAQUE_REFLECTION)
            if isinstance(node, ast.Call) and self._makes_class_of_values(node):
                self._add_opaque(OPAQUE_REFLECTION)
            if isinstance(node, ast.Name | ast.Attribute):
                qualified = self._qualified_name(node)
                if qualified in _REFLECTION_CLASSES:
                    self._add_opaque(OPAQUE_REFLECTION)
                if (
                    qualified is not None
                    and id(node) not in metaclasses
                    and _is_class_of_classes(qualified)
                ):
                    self._add_opaque(OPAQUE_REFLECTION)
            if not isinstance(node, ast.Attribute):
                continue
            if node.attr in _REFLECTION_ATTRIBUTES:
                self._add_opaque(OPAQUE_REFLECTION)
            if node.attr == _MAKE_AGAIN_ATTRIBUTE and not self._is_super_call(node.value):
                self._add_opaque(OPAQUE_REFLECTION)
            if not isinstance(node.ctx, ast.Load) and self._changes_module(
                node, stored_values.get(id(node))
            ):
                self._add_opaque(OPAQUE_REFLECTION)

    def _names_class_call(self, node: ast.expr) -> bool:
        """True for the name `type`, also when the source gives it another name.

        The name counts also when the source binds it: the analyser does not follow in which
        part of the source the name is the builtin.
        """
        if isinstance(node, ast.Name) and node.id == _CLASS_CALL:
            return True
        return self._qualified_name(node) in (_CLASS_CALL, f"builtins.{_CLASS_CALL}")

    def _is_super_call(self, node: ast.expr) -> bool:
        """True for a call of `super`, with or without arguments."""
        return isinstance(node, ast.Call) and self._qualified_name(node.func) == _SUPER_CALL

    def _gives_class(self, node: ast.AST, no_use: set[int]) -> bool:
        """True for an expression that gives the class of a value, or the way to it."""
        if isinstance(node, ast.Attribute) and node.attr == _CLASS_ATTRIBUTE:
            return True
        if isinstance(node, ast.Call):
            return self._names_class_call(node.func) and _has_arguments(node, 1)
        if isinstance(node, ast.Name | ast.Attribute) and isinstance(node.ctx, ast.Load):
            return id(node) not in no_use and self._names_class_call(node)
        return False

    def _makes_class_of_values(self, call: ast.Call) -> bool:
        """True for a call of `type` that can make a class with names that are values.

        `type(value)` makes no class. `type(name, bases, namespace)` makes one, and its
        names are those of the source when the namespace is a display of constant names.
        """
        if not self._names_class_call(call.func) or _has_arguments(call, 1):
            return False
        return not (_has_arguments(call, 3) and _has_constant_names(call.args[2]))

    def _shown(self, nodes: list[ast.AST], calls: list[ast.Call], no_use: set[int]) -> set[int]:
        """Return the id of each node whose value the source only shows or compares.

        No code of the source gets the value of such a node. A comparison gives an operand
        to the methods of the other operand, so the other operand must be plain.
        """
        shown: set[int] = set()
        compared: set[int] = set()
        not_plain: set[int] = set()
        for node in nodes:
            if isinstance(node, ast.FormattedValue):
                shown.update(_values_of(node.value))
            if isinstance(node, ast.Attribute) and node.attr in _TEXT_ATTRIBUTES:
                shown.update(_values_of(node.value))
            if isinstance(node, ast.Compare):
                operands = [node.left, *node.comparators]
                for left, operator, right in zip(operands, node.ops, operands[1:], strict=False):
                    compared.update((id(left), id(right)))
                    if isinstance(operator, ast.Is | ast.IsNot):
                        continue
                    if isinstance(operator, ast.Eq | ast.NotEq):
                        is_plain = self._is_plain(left, no_use), self._is_plain(right, no_use)
                    elif isinstance(operator, ast.In | ast.NotIn):
                        # Python compares the left operand with each item on the right. A
                        # class on the right is not given to the left operand.
                        items = right.elts if isinstance(right, _DISPLAYS) else []
                        compared.update(map(id, items))
                        if not self._is_plain(left, no_use):
                            not_plain.update(map(id, items))
                        is_plain = True, self._is_plain_display(right, no_use)
                    else:
                        is_plain = False, False
                    if not is_plain[1]:
                        not_plain.add(id(left))
                    if not is_plain[0]:
                        not_plain.add(id(right))
        for call in calls:
            qualified = self._qualified_name(call.func)
            if qualified in _SHOW_CALLS:
                for argument in call.args:
                    shown.update(_values_of(argument))
            elif qualified in _CLASS_TESTS and not call.keywords:
                shown.update(self._tested(call, no_use))
        return shown | (compared - not_plain)

    def _tested(self, call: ast.Call, no_use: set[int]) -> set[int]:
        """Return the id of each argument of a class test that no code of the source gets.

        Python gives the first argument to the methods of the classes in the second one. So
        a class in the second argument, alone or in a display, goes to no code of the
        source, and the first argument does not when the second is plain.
        """
        if len(call.args) != 2 or any(isinstance(item, ast.Starred) for item in call.args):
            return set()
        first, second = call.args
        tested = {id(second)}
        if isinstance(second, _DISPLAYS):
            tested.update(map(id, second.elts))
        if self._is_plain(second, no_use) or self._is_plain_display(second, no_use):
            tested.add(id(first))
        return tested

    def _is_plain(self, node: ast.expr, no_use: set[int]) -> bool:
        """True for an operand that no code of the source stands behind.

        That is a constant, a dotted name of a module or a builtin, and the class of a value.
        A name that the source can store, as `sys.excepthook`, can hold any object.
        """
        if isinstance(node, ast.Constant) or self._gives_class(node, no_use):
            return True
        qualified = self._qualified_name(node)
        return qualified is not None and qualified not in _STORED_NAMES

    def _is_plain_display(self, node: ast.expr, no_use: set[int]) -> bool:
        """True for a display of plain operands, or a name that holds only a tuple of them.

        A list or a set that a name holds can get other items before the comparison, as
        `kinds.append(value)` gives one.
        """
        if isinstance(node, ast.Name) and node.id in self._bindings.constants:
            node = self._bindings.constants[node.id]
            if not isinstance(node, ast.Tuple):
                return False
        if not isinstance(node, _DISPLAYS):
            return False
        return all(self._is_plain(item, no_use) for item in node.elts)

    def _changes_module(self, target: ast.Attribute, value: ast.expr | None) -> bool:
        """True when a store or a delete gives a name of a known module another meaning.

        `json.dumps = os.remove` and `sys.x = Path("/a")` are such stores. A standard stream
        can get another open file, because an open file has no effect of its own.
        """
        qualified = self._qualified_name(target)
        if qualified is None or qualified in _STORED_NAMES:
            return False
        root = qualified.partition(".")[0]
        if root not in _PURE_MODULES and root not in _MODELLED_MODULES:
            return False
        if qualified in _STANDARD_STREAMS and value is not None:
            return self._evaluate(value) != _Object(_FILE)
        return True

    def _indirect_references(self, nodes: list[ast.AST], calls: list[ast.Call]) -> None:
        """Report a function with an effect that is used as a value instead of being called.

        Three kinds of reference are not reported: the function of a call, which `_call`
        handles; the inner part of a dotted name; and the value of a plain assignment, because
        a call through the assigned name is resolved to the function.
        """
        handled = {id(call.func) for call in calls}
        handled.update(id(node.value) for node in nodes if isinstance(node, ast.Attribute))
        handled.update(id(value) for value in self._bindings.constants.values())
        for node in nodes:
            if not isinstance(node, ast.Name | ast.Attribute) or id(node) in handled:
                continue
            if not isinstance(node.ctx, ast.Load):
                continue
            qualified = self._qualified_name(node)
            if qualified is not None:
                if self._has_effect(qualified):
                    self._add_opaque(f"python:indirect-call:{qualified}")
            elif isinstance(node, ast.Attribute) and self._can_be_effect_method(node):
                self._add_opaque(f"python:indirect-call:.{node.attr}")

    def _can_be_effect_method(self, node: ast.Attribute) -> bool:
        """True when the attribute can be a method with a file effect of its object."""
        receiver = self._evaluate(node.value)
        if isinstance(receiver, _Text):
            return False
        if isinstance(receiver, _Object):
            return node.attr in receiver.made.effect_methods
        return node.attr in self._file_methods

    def _has_effect(self, qualified: str) -> bool:
        """True when calling this name can have an effect, modelled or not."""
        qualified = _without_call_attributes(qualified)
        if (
            qualified == _COMPILE_CALL
            or qualified in _DYNAMIC_EXEC_CALLS
            or qualified in _REFLECTION_CALLS
            or qualified in _COPY_ATTRIBUTE_CALLS
            or qualified in _CHANGE_DIRECTORY_CALLS
            or qualified in _COMMAND_LINE_FILE_CALLS
            or qualified in _FILE_READ_CALLS
            or qualified in _OPEN_CALLS
            or qualified in _ONE_PATH_CALLS
            or qualified in _TWO_PATH_CALLS
            or self._is_unbound_path_method(qualified)
        ):
            return True
        if qualified in _PURE_VALUES or _CONSTANT.fullmatch(qualified) is not None:
            return False
        return self._has_no_model(qualified)

    def result(self) -> PythonAnalysis:
        effects = list(self._effects)
        commands = list(self._commands)
        if self._changes_directory:
            # After `os.chdir` a relative path no longer refers to the caller's directory.
            relative = [effect.effect for effect in effects if not effect.path.startswith("/")]
            if relative:
                only_reads = all(effect is Effect.READ for effect in relative)
                self._opaque.add(OPAQUE_DYNAMIC_PATH, Hides.READS if only_reads else Hides.CHANGES)
            effects = [effect for effect in effects if effect.path.startswith("/")]
            commands = list(dict.fromkeys(map(_without_known_directory, commands)))
        return PythonAnalysis(
            effects=tuple(effects),
            opaque=self._opaque.all(),
            hosts=tuple(self._hosts),
            commands=tuple(commands),
            modules=self._bindings.modules,
            changes_directory=self._changes_directory,
            opaque_reads=self._opaque.reads(),
        )

    # -- names and values ---------------------------------------------------------------

    def _qualified_name(self, node: ast.expr, depth: int = 0) -> str | None:
        """Resolve `os.path.join`, or an alias of it, to its dotted name."""
        if depth > _MAX_DEPTH:
            return None
        if isinstance(node, ast.Name):
            if node.id in self._bindings.imports:
                return self._bindings.imports[node.id]
            if node.id in self._bindings.constants:
                return self._qualified_name(self._bindings.constants[node.id], depth + 1)
            if node.id not in self._bindings.bound:
                return node.id
            return None
        if isinstance(node, ast.Attribute):
            base = self._qualified_name(node.value, depth + 1)
            return None if base is None else f"{base}.{node.attr}"
        return None

    def _evaluate(self, node: ast.expr, depth: int = 0) -> _Value:
        """Return the constant value of an expression, or None when it is not constant."""
        if depth > _MAX_DEPTH:
            return None
        if isinstance(node, ast.Constant):
            return _Text(node.value) if isinstance(node.value, str) else None
        if isinstance(node, _CONTAINER_NODES):
            return _Object(_CONTAINER)
        is_name = isinstance(node, ast.Name | ast.Attribute)
        if is_name and self._qualified_name(node, depth + 1) in _STANDARD_STREAMS:
            return _Object(_FILE)
        if isinstance(node, ast.Name):
            if node.id == _FILE_NAME and node.id not in self._bindings.bound:
                return None if self._file is None else _Text(self._file)
            return self._value_of(node.id, depth)
        if isinstance(node, ast.Subscript):
            return self._evaluate_argument(node, depth)
        if isinstance(node, ast.JoinedStr):
            return self._evaluate_fstring(node, depth)
        if isinstance(node, ast.BinOp):
            return self._evaluate_operator(node, depth)
        if isinstance(node, ast.Call):
            return self._evaluate_call(node, depth)
        if isinstance(node, ast.Attribute):
            return self._evaluate_attribute(node, depth)
        return None

    def _value_of(self, name: str, depth: int) -> _Value:
        """Return what a name holds: its one constant, or the kind of object of every binding.

        A name is evaluated one time. So the cost does not double with each step of
        `b = a + a`, `c = b + b`, and a name in a chain of more than `_MAX_DEPTH` names has
        no value.
        """
        if name not in self._values:
            # A binding that reads the name itself finds no answer.
            self._values[name] = None
            bound = self._bindings.constants.get(name)
            if bound is not None:
                self._values[name] = self._evaluate(bound, depth + 1)
            else:
                makers = self._bindings.makers.get(name, ())
                made = {self._evaluate(maker, depth + 1) for maker in makers}
                if len(made) == 1:
                    (value,) = made
                    if isinstance(value, _Object):
                        self._values[name] = value
        return self._values[name]

    def _evaluate_argument(self, node: ast.Subscript, depth: int) -> _Value:
        """Return the value of `sys.argv[N]` when the caller gave that word."""
        index = _constant_index(node)
        if index is None or self._arguments is None:
            return None
        if self._qualified_name(node.value, depth + 1) != _ARGUMENTS_NAME:
            return None
        if not -len(self._arguments) <= index < len(self._arguments):
            return None
        word = self._arguments[index]
        return None if word is None else _Text(word)

    def _evaluate_text(self, node: ast.expr, depth: int = 0) -> str | None:
        """Return the text of a constant string or path expression."""
        value = self._evaluate(node, depth)
        if isinstance(value, _Text | _PathObject):
            return value.value
        return None

    def _evaluate_fstring(self, node: ast.JoinedStr, depth: int) -> _Value:
        parts: list[str] = []
        for part in node.values:
            if isinstance(part, ast.Constant) and isinstance(part.value, str):
                parts.append(part.value)
                continue
            if not isinstance(part, ast.FormattedValue):
                return None
            if part.conversion != -1 or part.format_spec is not None:
                return None
            inner = part.value
            if isinstance(inner, ast.Constant) and type(inner.value) is int:
                parts.append(str(inner.value))
                continue
            text = self._evaluate_text(inner, depth + 1)
            if text is None:
                return None
            parts.append(text)
        return _Text("".join(parts)) if _fits(*parts) else None

    def _evaluate_operator(self, node: ast.BinOp, depth: int) -> _Value:
        left = self._evaluate(node.left, depth + 1)
        if isinstance(node.op, ast.Mod) and isinstance(left, _Text):
            return self._evaluate_percent(left.value, node.right, depth)
        right = self._evaluate(node.right, depth + 1)
        if not isinstance(left, _Text | _PathObject) or not isinstance(right, _Text | _PathObject):
            return None
        if not _fits(left.value, right.value):
            return None
        if isinstance(node.op, ast.Add) and isinstance(left, _Text) and isinstance(right, _Text):
            return _Text(left.value + right.value)
        if isinstance(node.op, ast.Div) and _PathObject in (type(left), type(right)):
            return _PathObject(posixpath.join(left.value, right.value))
        return None

    def _evaluate_percent(self, template: str, operand: ast.expr, depth: int) -> _Value:
        items = operand.elts if isinstance(operand, ast.Tuple) else [operand]
        values: list[str] = []
        for item in items:
            text = self._evaluate_text(item, depth + 1)
            if text is None:
                return None
            values.append(text)
        if _PLAIN_PERCENT_TEMPLATE.fullmatch(template) is None or not _fits(template, *values):
            return None
        try:
            return _Text(template % tuple(values))
        except (TypeError, ValueError, KeyError):
            return None

    def _evaluate_attribute(self, node: ast.Attribute, depth: int) -> _Value:
        receiver = self._evaluate(node.value, depth + 1)
        if isinstance(receiver, _Object):
            is_inner_file = receiver.made is _FILE and node.attr in _INNER_FILE_ATTRIBUTES
            return receiver if is_inner_file else None
        if not isinstance(receiver, _PathObject):
            return None
        if node.attr == "parent":
            return _PathObject(posixpath.dirname(receiver.value.rstrip("/")) or _anchor(receiver))
        name = posixpath.basename(receiver.value.rstrip("/"))
        stem, suffix = posixpath.splitext(name)
        if node.attr == "name":
            return _Text(name)
        if node.attr == "stem":
            return _Text(stem)
        if node.attr == "suffix":
            return _Text(suffix)
        return None

    def _evaluate_call(self, call: ast.Call, depth: int) -> _Value:
        qualified = self._qualified_name(call.func)
        if qualified in _MAKERS:
            return _Object(_MAKERS[qualified])
        if _has_dynamic_arguments(call):
            return None
        if qualified is not None:
            return self._evaluate_function(qualified, call, depth)
        if isinstance(call.func, ast.Attribute):
            return self._evaluate_method(call.func, call, depth)
        return None

    def _evaluate_function(self, qualified: str, call: ast.Call, depth: int) -> _Value:
        if qualified == "urllib.request.Request":
            return _Request()
        if call.keywords:
            return None
        if qualified == "os.getcwd" and not call.args:
            return _Text(".")
        if qualified in _PATH_CWD_CALLS and not call.args:
            return _PathObject(".")
        texts: list[str] = []
        for argument in call.args:
            text = self._evaluate_text(argument, depth + 1)
            if text is None:
                return None
            texts.append(text)
        if not _fits(*texts):
            return None
        if qualified in _PATH_CLASSES:
            return _PathObject(posixpath.join(*texts) if texts else ".")
        if qualified == "os.path.join" and texts:
            return _Text(posixpath.join(*texts))
        if len(texts) != 1:
            return None
        (text,) = texts
        if qualified in {"str", "os.fspath"}:
            return _Text(text)
        if qualified in {"os.path.abspath", "os.path.normpath", "os.path.realpath"}:
            return _Text(posixpath.normpath(text))
        if qualified == "os.path.dirname":
            return _Text(posixpath.dirname(text))
        if qualified == "os.path.basename":
            return _Text(posixpath.basename(text))
        if qualified == "os.path.expanduser" and not text.startswith("~"):
            return _Text(text)
        return None

    def _evaluate_method(self, function: ast.Attribute, call: ast.Call, depth: int) -> _Value:
        receiver = self._evaluate(function.value, depth + 1)
        if isinstance(receiver, _Text):
            return self._evaluate_text_method(receiver.value, function.attr, call, depth)
        if isinstance(receiver, _Object):
            made = receiver.made.makes.get(function.attr)
            return None if made is None else _Object(made)
        if not isinstance(receiver, _PathObject):
            return None
        if function.attr == "open":
            return _Object(_FILE)
        if call.keywords:
            return None
        texts: list[str] = []
        for argument in call.args:
            text = self._evaluate_text(argument, depth + 1)
            if text is None:
                return None
            texts.append(text)
        if not _fits(receiver.value, *texts):
            return None
        method = function.attr
        if method == "joinpath":
            return _PathObject(posixpath.join(receiver.value, *texts))
        if method in {"resolve", "absolute"} and not texts:
            return receiver
        if method == "expanduser" and not texts and not receiver.value.startswith("~"):
            return receiver
        if method == "as_posix" and not texts:
            return _Text(receiver.value)
        if method == "with_name" and len(texts) == 1:
            return _PathObject(posixpath.join(posixpath.dirname(receiver.value), texts[0]))
        if method == "with_suffix" and len(texts) == 1:
            return _PathObject(posixpath.splitext(receiver.value)[0] + texts[0])
        return None

    def _evaluate_text_method(
        self, receiver: str, method: str, call: ast.Call, depth: int
    ) -> _Value:
        if method not in _TEXT_METHODS:
            return None
        positional: list[str] = []
        for argument in call.args:
            text = self._evaluate_text(argument, depth + 1)
            if text is None:
                return None
            positional.append(text)
        named: dict[str, str] = {}
        for keyword in call.keywords:
            text = self._evaluate_text(keyword.value, depth + 1)
            if text is None or keyword.arg is None:
                return None
            named[keyword.arg] = text
        if method == "format":
            fields = _plain_format_fields(receiver)
            longest = max(map(len, [*positional, *named.values()]), default=0)
            if fields is None or len(receiver) + fields * longest > _MAX_TEXT:
                return None
        if method == "replace" and len(positional) == 2:
            old, new = positional
            if len(receiver) + receiver.count(old) * len(new) > _MAX_TEXT:
                return None
        try:
            result = getattr(receiver, method)(*positional, **named)
        except (TypeError, ValueError, KeyError, IndexError, AttributeError):
            return None
        return _Text(result) if isinstance(result, str) else None

    # -- recording ----------------------------------------------------------------------

    def _add_opaque(self, reason: str, hides: Hides = Hides.CHANGES) -> None:
        self._opaque.add(reason, hides)

    def _add_effect(self, path: str, effect: Effect, rule: str, *, is_glob: bool = False) -> None:
        if path:
            self._effects.setdefault(PythonEffect(path, effect, rule, is_glob))

    def _path(self, node: ast.expr | None, effect: Effect) -> str | None:
        """Return the constant path of an argument and report an argument that is not one.

        `effect` is what the call does with the path. A path that is not known hides a read
        for `Effect.READ` and a change for any other effect.
        """
        if node is None:
            return None
        text = self._evaluate_text(node)
        if text is None:
            self._add_opaque(OPAQUE_DYNAMIC_PATH, hides_for(effect))
        return text

    def _can_be_path(self, node: ast.expr | None) -> bool:
        """True when an argument that takes a path or an open file can hold a path.

        It cannot when it is missing or None, or when it is a known object: the effect of an
        open file is at the call that opened it.
        """
        if node is None or _is_none(node):
            return False
        return not isinstance(self._evaluate(node), _Object)

    def _add_host(self, node: ast.expr | None) -> None:
        if node is None:
            return
        value = self._evaluate(node)
        if isinstance(value, _Request):
            return
        host = url_host(value.value) if isinstance(value, _Text) else None
        if host is None:
            self._add_opaque(OPAQUE_DYNAMIC_URL)
        else:
            self._hosts.setdefault(host)

    # -- calls --------------------------------------------------------------------------

    def _call(self, call: ast.Call) -> None:
        qualified = self._qualified_name(call.func)
        if qualified is not None:
            self._function_call(qualified, call)
        elif isinstance(call.func, ast.Attribute):
            self._method_call(call.func, call)

    def _function_call(self, qualified: str, call: ast.Call) -> None:
        qualified = _without_call_attributes(qualified)
        root, _, rest = qualified.partition(".")
        if qualified in _DYNAMIC_EXEC_CALLS:
            self._add_opaque(OPAQUE_DYNAMIC_EXEC)
        elif qualified == _COMPILE_CALL:
            if id(call) not in self._unused_results:
                self._add_opaque(OPAQUE_DYNAMIC_EXEC)
        elif qualified in _REFLECTION_CALLS:
            self._add_opaque(OPAQUE_REFLECTION)
        elif qualified in _COPY_ATTRIBUTE_CALLS:
            if self._names_attributes(call, _COPY_ATTRIBUTE_CALLS[qualified]):
                self._add_opaque(OPAQUE_REFLECTION)
        elif qualified in _OPEN_CALLS:
            self._builtin_open(call)
        elif qualified in _OPENERS:
            self._opener(_OPENERS[qualified], call)
        elif qualified in _FILE_READ_CALLS:
            index, name, rule = _FILE_READ_CALLS[qualified]
            self._file_call(call, index, name, Effect.READ, rule)
        elif qualified in _TEMPORARY_CALLS or qualified in _COMMAND_LINE_FILE_CALLS:
            self._add_opaque(OPAQUE_DYNAMIC_PATH)
        elif qualified in _CHANGE_DIRECTORY_CALLS:
            self._changes_directory = True
        elif qualified == "runpy.run_path":
            self._run_path(call)
        elif qualified in _SUBPROCESS_CALLS or qualified.startswith(_SUBPROCESS_PREFIXES):
            self._subprocess(qualified, call)
        elif qualified in _ONE_PATH_CALLS:
            self._one_path_call(qualified, call)
        elif qualified in _TWO_PATH_CALLS:
            self._two_path_call(qualified, call)
        elif qualified in {"glob.glob", "glob.iglob"}:
            self._glob(call)
        elif qualified in {"urllib.request.urlopen", "urllib.request.Request"}:
            self._add_host(_argument(call, 0, "url"))
        elif qualified == "urllib.request.urlretrieve":
            self._add_host(_argument(call, 0, "url"))
            filename = _argument(call, 1, "filename")
            if filename is None:
                self._add_opaque(OPAQUE_DYNAMIC_PATH)
            else:
                self._write(filename, "python.urllib.urlretrieve")
        elif root in _HTTP_CLIENTS and rest in _HTTP_VERBS:
            self._add_host(_argument(call, 0, "url"))
        elif root in _HTTP_CLIENTS and rest in {"request", "stream"}:
            self._add_host(_argument(call, 1, "url"))
        elif qualified in _HTTP_CONNECTIONS:
            self._add_host(_argument(call, 0, "host"))
        elif self._is_unbound_path_method(qualified):
            self._add_opaque(OPAQUE_DYNAMIC_PATH, _path_method_hides(qualified.rpartition(".")[2]))
        elif self._has_no_model(qualified):
            self._add_opaque(f"python:unmodelled-call:{qualified}")

    def _names_attributes(self, call: ast.Call, position: int) -> bool:
        """True when a call that copies attributes can name the attributes to copy."""
        if _has_dynamic_arguments(call) or len(call.args) > position:
            return True
        return any(keyword.arg in _COPY_ATTRIBUTE_NAMES for keyword in call.keywords)

    def _has_no_model(self, qualified: str) -> bool:
        """True for a name of a known module that can have an effect and has no model."""
        root = qualified.partition(".")[0]
        if root in _PURE_MODULES:
            return qualified in _UNMODELLED_CALLS or _reaches_other_module(qualified)
        return root in _MODELLED_MODULES and not self._is_pure(qualified)

    def _is_pure(self, qualified: str) -> bool:
        if qualified in _PURE_CALLS or qualified in _PATH_CLASSES:
            return True
        return qualified.startswith(_PURE_PREFIXES) and not _reaches_other_module(qualified)

    def _is_unbound_path_method(self, qualified: str) -> bool:
        """True for `Path.read_text(p)`, where the path is an argument, not the receiver."""
        owner, _, method = qualified.rpartition(".")
        return owner in _PATH_CLASSES and method in _FILE_METHOD_NAMES

    def _write(self, node: ast.expr, rule: str) -> None:
        path = self._path(node, Effect.WRITE)
        if path is not None:
            self._add_effect(path, Effect.WRITE, rule)

    def _builtin_open(self, call: ast.Call) -> None:
        if _has_dynamic_arguments(call):
            # The mode can be one of the arguments.
            self._add_opaque(OPAQUE_DYNAMIC_PATH)
            return
        target = _argument(call, 0, "file")
        if isinstance(target, ast.Constant) and isinstance(target.value, int):
            # An integer is an open file descriptor such as standard input, not a path.
            return
        self._open(call, target, mode_index=1, rule="python.open")

    def _opener(self, opener: _Opener, call: ast.Call) -> None:
        if _has_dynamic_arguments(call):
            self._add_opaque(OPAQUE_DYNAMIC_PATH)
            return
        if opener.file_object is not None:
            given = _argument(call, opener.file_object, "fileobj")
            if given is not None and isinstance(self._evaluate(given), _Object):
                return
        target = _argument(call, 0, opener.path)
        if self._can_be_path(target):
            self._open(
                call,
                target,
                mode_index=1,
                rule=opener.rule,
                effects_of=_archive_mode_effects if opener.is_archive else _mode_effects,
            )

    def _file_call(self, call: ast.Call, index: int, name: str, effect: Effect, rule: str) -> None:
        """Record the effect of a call on the file of one argument, which can be an open file."""
        if _has_dynamic_arguments(call):
            self._add_opaque(OPAQUE_DYNAMIC_PATH, hides_for(effect))
            return
        target = _argument(call, index, name)
        if self._can_be_path(target):
            path = self._path(target, effect)
            if path is not None:
                self._add_effect(path, effect, rule)

    def _open(
        self,
        call: ast.Call,
        target: ast.expr | str | None,
        *,
        mode_index: int,
        rule: str,
        effects_of: Callable[[str], tuple[bool, bool]] = _mode_effects,
    ) -> None:
        """Record the effect of opening a file with the mode argument of `call`.

        `target` is the argument that names the file, or its path when that is known. A path
        that is not known hides a read when the mode only reads.
        """
        mode_node = _argument(call, mode_index, "mode")
        if mode_node is None or _is_none(mode_node):
            mode: str | None = "r"
        elif isinstance(mode_node, ast.Constant) and isinstance(mode_node.value, str):
            mode = mode_node.value
        else:
            mode = None
        only_reads = mode is not None and effects_of(mode) == (True, False)
        if isinstance(target, str):
            path: str | None = target
        else:
            path = self._path(target, Effect.READ if only_reads else Effect.WRITE)
        if mode is None:
            self._add_opaque(OPAQUE_DYNAMIC_MODE)
            return
        if path is None:
            return
        reads, writes = effects_of(mode)
        if reads:
            self._add_effect(path, Effect.READ, f"{rule}.read")
        if writes:
            self._add_effect(path, Effect.WRITE, f"{rule}.write")

    def _one_path_call(self, qualified: str, call: ast.Call) -> None:
        effect, rule = _ONE_PATH_CALLS[qualified]
        if _has_dynamic_arguments(call):
            self._add_opaque(OPAQUE_DYNAMIC_PATH, hides_for(effect))
            return
        target = _argument(call, 0, "path") or _argument(call, 0, "top")
        if target is None and qualified in _DEFAULT_CURRENT_DIRECTORY:
            self._add_effect(".", effect, rule)
            return
        path = self._path(target, effect)
        if path is None:
            return
        if qualified in _PARENT_MAKING_CALLS:
            for parent in directories_above(path):
                self._add_effect(parent, effect, rule)
        self._add_effect(path, effect, rule)

    def _two_path_call(self, qualified: str, call: ast.Call) -> None:
        first_effect, second_effect, rule = _TWO_PATH_CALLS[qualified]
        if _has_dynamic_arguments(call):
            self._add_opaque(OPAQUE_DYNAMIC_PATH)
            return
        source = _argument(call, 0, "src")
        destination = _argument(call, 1, "dst")
        if source is None or destination is None:
            self._add_opaque(OPAQUE_DYNAMIC_PATH)
            return
        if first_effect is not None:
            source_path = self._path(source, first_effect)
            if source_path is not None:
                self._add_effect(source_path, first_effect, f"{rule}.source")
        destination_path = self._path(destination, second_effect)
        if destination_path is not None:
            self._add_effect(destination_path, second_effect, f"{rule}.dest")

    def _glob(self, call: ast.Call) -> None:
        if _has_dynamic_arguments(call) or any(
            keyword.arg not in {"pathname", "recursive"} for keyword in call.keywords
        ):
            # A search lists directories and does nothing else.
            self._add_opaque(OPAQUE_DYNAMIC_PATH, Hides.READS)
            return
        pattern = self._path(_argument(call, 0, "pathname"), Effect.READ)
        if pattern is not None:
            self._add_effect(pattern, Effect.READ, "python.glob", is_glob=True)

    def _subprocess(self, qualified: str, call: ast.Call) -> None:
        command: PythonCommand | None = None
        if qualified in _SHELL_CALLS:
            command = self._shell_call(call)
        elif qualified in _PROCESS_CALLS:
            command = self._process_call(call)
        if command is None:
            self._add_opaque(OPAQUE_SUBPROCESS)
        else:
            self._commands.setdefault(command)

    def _shell_call(self, call: ast.Call) -> PythonCommand | None:
        """Return the command of `os.system` and the like, or None when it is not constant."""
        if _has_dynamic_arguments(call):
            return None
        source = _argument(call, 0, "command") or _argument(call, 0, "cmd")
        text = None if source is None else self._constant_string(source)
        if text is None:
            return None
        return PythonCommand(
            CommandForm.SHELL, (text,), inherits_environment=not self._changes_environment
        )

    def _process_call(self, call: ast.Call) -> PythonCommand | None:
        """Return the command of `subprocess.run` and the like, or None when it is not known.

        The call is known when its program and arguments are constant and nothing else in
        the call can change which program starts.
        """
        if _has_dynamic_arguments(call) or len(call.args) > 1:
            return None
        keywords = {
            keyword.arg: keyword.value for keyword in call.keywords if keyword.arg is not None
        }
        if not keywords.keys() <= _PROCESS_COMMAND_KEYWORDS | _PROCESS_PLAIN_KEYWORDS:
            return None
        target = _argument(call, 0, "args")
        uses_shell = _flag(keywords.get("shell"))
        if target is None or uses_shell is None:
            return None
        words: tuple[str, ...] | None
        if uses_shell:
            text = self._constant_string(target)
            words = None if text is None else (text,)
        else:
            words = self._argv(target)
        if not words:
            return None
        directory = keywords.get("cwd")
        cwd = None if directory is None or _is_none(directory) else self._evaluate_text(directory)
        environment = keywords.get("env")
        return PythonCommand(
            CommandForm.SHELL if uses_shell else CommandForm.ARGV,
            words,
            cwd=cwd,
            has_unknown_cwd=cwd is None and directory is not None and not _is_none(directory),
            inherits_environment=not self._changes_environment
            and (environment is None or _is_none(environment)),
        )

    def _constant_string(self, node: ast.expr) -> str | None:
        value = self._evaluate(node)
        return value.value if isinstance(value, _Text) else None

    def _argv(self, node: ast.expr, depth: int = 0) -> tuple[str, ...] | None:
        """Return a constant argument vector: a list or tuple of words, or one word."""
        if depth > _MAX_DEPTH:
            return None
        if isinstance(node, ast.Name) and node.id in self._bindings.constants:
            bound = self._bindings.constants[node.id]
            if isinstance(bound, ast.List) and not self._is_command_only(node.id):
                return None
            return self._argv(bound, depth + 1)
        if not isinstance(node, ast.List | ast.Tuple):
            word = self._evaluate_text(node)
            return None if word is None else (word,)
        words: list[str] = []
        for index, element in enumerate(node.elts):
            word = self._program(element) if index == 0 else self._evaluate_text(element)
            if word is None:
                return None
            words.append(word)
        return tuple(words)

    def _is_command_only(self, name: str) -> bool:
        """True when a name is read only as the command of process calls.

        A list is mutable. Any other use of the name, such as `name.append(...)` or
        `other = name`, can change the list before the call.
        """
        return self._reads.get(name, set()) <= self._process_commands

    def _program(self, node: ast.expr) -> str | None:
        """Return the first word of an argument vector."""
        if self._qualified_name(node) == _INTERPRETER_NAME and not self._rebinds_interpreter:
            return _INTERPRETER_COMMAND
        return self._evaluate_text(node)

    def _run_path(self, call: ast.Call) -> None:
        target = None if _has_dynamic_arguments(call) else _argument(call, 0, "path_name")
        path = None if target is None else self._evaluate_text(target)
        if path:
            self._commands.setdefault(PythonCommand(CommandForm.SCRIPT, (path,)))
        else:
            self._add_opaque(OPAQUE_DYNAMIC_EXEC)

    def _method_call(self, function: ast.Attribute, call: ast.Call) -> None:
        method = function.attr
        receiver = self._evaluate(function.value)
        if isinstance(receiver, _PathObject):
            self._path_method(receiver.value, method, call)
        elif isinstance(receiver, _Object):
            self._object_method(receiver.made, method, call)
        elif receiver is None and self._is_file_method(method, call):
            self._add_opaque(OPAQUE_DYNAMIC_PATH, _path_method_hides(method))

    def _is_file_method(self, method: str, call: ast.Call) -> bool:
        if method == "replace":
            return len(call.args) == 1 and not call.keywords
        return method in self._file_methods

    def _object_method(self, made: _Class, method: str, call: ast.Call) -> None:
        if made.is_inert or method in made.pure or method in made.makes:
            return
        if method in made.files:
            effect, name, rule = made.files[method]
            self._file_call(call, 0, name, effect, rule)
        else:
            self._add_opaque(f"python:unmodelled-call:{made.name}.{method}")

    def _path_method(self, path: str, method: str, call: ast.Call) -> None:
        if method == "mkdir":
            self._path_mkdir(path, call)
        elif method in _PATH_METHODS:
            effect, rule = _PATH_METHODS[method]
            self._add_effect(path, effect, rule)
        elif method == "open":
            if _has_dynamic_arguments(call):
                self._add_opaque(OPAQUE_DYNAMIC_MODE)
            else:
                self._open(call, path, mode_index=0, rule="python.path.open")
        elif method in _PATH_MOVE_METHODS:
            self._add_effect(path, Effect.DELETE, f"python.path.{method}.source")
            target = _argument(call, 0, "target")
            if target is None or _has_dynamic_arguments(call):
                self._add_opaque(OPAQUE_DYNAMIC_PATH)
            else:
                self._write(target, f"python.path.{method}.dest")
        elif method not in _PATH_PURE_METHODS:
            self._add_opaque(f"python:unmodelled-call:Path.{method}")

    def _path_mkdir(self, path: str, call: ast.Call) -> None:
        """Record `Path.mkdir`, which with `parents` true makes each directory above as well.

        A `parents` that is not a constant leaves the directories that the call makes unknown.
        """
        effect, rule = _PATH_METHODS["mkdir"]
        parents = None if _has_dynamic_arguments(call) else _flag(_argument(call, 1, "parents"))
        if parents is None:
            self._add_opaque(OPAQUE_DYNAMIC_PATH)
        elif parents:
            for parent in directories_above(path):
                self._add_effect(parent, effect, rule)
        self._add_effect(path, effect, rule)


def _anchor(path: _PathObject) -> str:
    """Return what `Path.parent` gives when no directory part is left."""
    return "/" if path.value.startswith("/") else "."
