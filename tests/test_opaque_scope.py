"""What the opaque reasons of a command can stand for: reads only, or a change as well.

Each row is a command, the reasons that can stand for a change, and the reasons that stand
only for reads. Both sets are compared exactly.
"""

import pytest

from fieldkit.footprint import analyse, commands, inline_python
from fieldkit.footprint.scope import Hides, Reasons
from fieldkit.model import Effect

# (test id, command, reasons that can stand for a change, reasons that stand only for reads)
Row = tuple[str, str, list[str], list[str]]

SHELL_CASES: list[Row] = [
    ("read-of-an-unknown-path", 'cat "$f"', [], ["unresolved:$f"]),
    ("unquoted-word-of-a-tool-that-only-reads", "cat $f | wc -l", [], ["unresolved:$f"]),
    ("redirection-from-an-unknown-path", 'wc -l < "$f"', [], ["unresolved:$f"]),
    ("redirection-to-an-unknown-path", 'echo x > "$f"', ["unresolved:$f"], []),
    ("delete-of-an-unknown-path", 'rm -f "$f"', ["unresolved:$f"], []),
    # A word of `sort` can be `-o FILE`.
    ("unknown-word-of-a-tool-that-can-write", 'sort "$f"', ["unresolved:$f"], []),
    ("unknown-count-of-a-tool-that-only-reads", 'head -n "$N" a.txt', [], ["unresolved:$N"]),
    ("unknown-value-of-a-tool-that-can-write", 'sort -k "$K" a.txt', ["unresolved:$K"], []),
    (
        "option-of-a-tool-that-only-reads-not-in-its-table",
        "head --frobnicate a.txt",
        [],
        ["unmodelled-option:head:--frobnicate"],
    ),
    (
        "option-of-a-tool-that-can-write-not-in-its-table",
        "sort --frobnicate a.txt",
        ["unmodelled-option:sort:--frobnicate"],
        [],
    ),
    (
        "unknown-option-of-a-tool-that-only-reads",
        "sha256sum -c sums.txt",
        [],
        ["unmodelled-option:sha256sum:-c"],
    ),
    (
        "unknown-option-of-a-tool-that-can-write",
        "file -C -m magic",
        ["unmodelled-option:file:-C"],
        [],
    ),
    ("grep-only-reads", 'grep -rn "$p" "$d"', [], ["unresolved:$p", "unresolved:$d"]),
    # `rg --pre COMMAND` runs a program.
    ("rg-can-run-a-program", 'rg foo "$d"', ["unresolved:$d"], []),
    ("jq-only-reads", 'jq -f "$f" data.json', [], ["unresolved:$f", "jq:filter-file"]),
    ("cmp-only-reads", 'cmp "$a" b', [], ["unresolved:$a"]),
    (
        "an-unknown-directory-hides-nothing-by-itself",
        'cd "$d" && cat x',
        [],
        ["unresolved:$d", "unresolved:x"],
    ),
    ("a-change-after-an-unknown-directory", 'cd "$d" && rm x', ["unresolved:x"], ["unresolved:$d"]),
    ("the-widest-scope-wins", 'cat "$f"; rm "$f"', ["unresolved:$f"], []),
    ("unknown-program", 'frobnicate "$f"', ["unknown-command:frobnicate", "unresolved:$f"], []),
    ("program-file", "./build.sh", ["exec:/work/build.sh"], []),
    ("program-file-that-is-not-known", 'source "$f"', ["unresolved:$f"], []),
    ("setting-the-clock", "date -s 2020-01-01", ["unmodelled-option:date:-s"], []),
    ("xargs-with-an-unknown-list", "cat list | xargs cat", ["xargs:cat"], []),
]

PYTHON_CASES: list[Row] = [
    ("open-to-read", "open(input()).read()", [], ["python:dynamic-path"]),
    ("open-to-read-with-a-mode", "open(input(), 'rb').read()", [], ["python:dynamic-path"]),
    ("open-to-write", "open(input(), 'w')", ["python:dynamic-path"], []),
    ("open-to-append", "open(input(), 'a')", ["python:dynamic-path"], []),
    ("open-to-read-and-write", "open(input(), 'r+')", ["python:dynamic-path"], []),
    ("open-with-a-mode-that-is-not-known", "open('a', input())", ["python:dynamic-mode"], []),
    ("open-with-arguments-that-are-not-known", "open(*sys.argv)", ["python:dynamic-path"], []),
    (
        "path-method-that-reads",
        "import pathlib; pathlib.Path(input()).read_text()",
        [],
        ["python:dynamic-path"],
    ),
    (
        "path-method-that-deletes",
        "import pathlib; pathlib.Path(input()).unlink()",
        ["python:dynamic-path"],
        [],
    ),
    (
        "read-method-of-a-value-that-is-not-known",
        "def f(p):\n    p.read_bytes()",
        [],
        ["python:dynamic-path"],
    ),
    (
        "open-method-of-a-value-that-is-not-known",
        "def f(p):\n    p.open()",
        ["python:dynamic-path"],
        [],
    ),
    (
        "archive-method-of-a-value-that-is-not-known",
        "import tarfile\ndef f(p):\n    p.extractall()",
        ["python:dynamic-path"],
        [],
    ),
    ("search", "import glob; glob.glob(input())", [], ["python:dynamic-path"]),
    (
        "search-with-arguments-that-are-not-known",
        "import glob; glob.glob(*sys.argv)",
        [],
        ["python:dynamic-path"],
    ),
    (
        "parse-of-a-file",
        "import xml.etree.ElementTree as E; E.parse(input())",
        [],
        ["python:dynamic-path"],
    ),
    ("listing", "import os; os.listdir(input())", [], ["python:dynamic-path"]),
    ("delete", "import os; os.remove(input())", ["python:dynamic-path"], []),
    (
        "copy-from-a-path-that-is-not-known",
        "import shutil; shutil.copy(input(), '/tmp/x')",
        [],
        ["python:dynamic-path"],
    ),
    (
        "copy-to-a-path-that-is-not-known",
        "import shutil; shutil.copy('/tmp/x', input())",
        ["python:dynamic-path"],
        [],
    ),
    (
        "read-of-a-whole-file",
        "import hashlib; hashlib.file_digest(open(input(), 'rb'), 'sha256')",
        [],
        ["python:dynamic-path"],
    ),
    ("temporary-file", "import tempfile; tempfile.mkstemp()", ["python:dynamic-path"], []),
    (
        "relative-read-after-a-change-of-directory",
        "import os; os.chdir('/a'); open('rel').read()",
        [],
        ["python:dynamic-path"],
    ),
    (
        "relative-write-after-a-change-of-directory",
        "import os; os.chdir('/a'); open('rel', 'w')",
        ["python:dynamic-path"],
        [],
    ),
    ("program-that-is-not-known", "import os; os.system(input())", ["python:subprocess"], []),
    (
        "url-that-is-not-known",
        "import urllib.request; urllib.request.urlopen(input())",
        ["python:dynamic-url"],
        [],
    ),
]


def python_heredoc(code: str) -> str:
    return f"python3 - <<'PY'\nimport sys\n{code}\nPY"


def scopes(command: str) -> tuple[set[str], set[str]]:
    result = analyse(command, cwd="/work")
    return set(result.hidden_changes), set(result.opaque_reads)


@pytest.mark.parametrize(
    ("command", "changes", "reads"),
    [
        pytest.param(command, changes, reads, id=name)
        for name, command, changes, reads in SHELL_CASES
    ],
)
def test_each_reason_of_a_command_has_its_scope(
    command: str, changes: list[str], reads: list[str]
) -> None:
    assert scopes(command) == (set(changes), set(reads))


@pytest.mark.parametrize(
    ("code", "changes", "reads"),
    [pytest.param(code, changes, reads, id=name) for name, code, changes, reads in PYTHON_CASES],
)
def test_each_reason_of_inline_python_has_its_scope(
    code: str, changes: list[str], reads: list[str]
) -> None:
    assert scopes(python_heredoc(code)) == (set(changes), set(reads))


SCRIPT = "cat > s.sh <<'EOF'\ncat \"$1\" > out.txt\nEOF\n"


def test_a_read_between_the_write_and_the_run_of_a_file_is_no_doubt() -> None:
    result = analyse(SCRIPT + 'cat "$f"\nbash s.sh a.txt', cwd="/work")
    assert set(result.opaque) == {"unresolved:$f"}
    assert result.doubts == ()


def test_a_change_between_the_write_and_the_run_of_a_file_is_a_doubt() -> None:
    result = analyse(SCRIPT + 'rm "$f"\nbash s.sh a.txt', cwd="/work")
    assert set(result.hidden_changes) == {"unresolved:$f", "script-may-have-changed:/work/s.sh"}


def test_a_read_after_a_write_leaves_the_content_without_doubt() -> None:
    result = analyse('echo hi > note.txt; cat "$f"', cwd="/work")
    assert result.files["/work/note.txt"].doubts == ()


def test_a_known_program_whose_content_only_reads_its_words_hides_no_change() -> None:
    result = analyse(SCRIPT.replace(" > out.txt", "") + 'bash s.sh "$X" b/c', cwd="/work")
    assert (result.hidden_changes, result.opaque_reads) == ((), ("unresolved:$1", "unresolved:$X"))
    # A word of the call that looks like a path is a read of the program.
    assert ("/work/b/c", "arg.exec") in {(e.path, e.rule) for e in result.effects}


def test_a_known_program_whose_content_can_change_a_file_hides_a_change_in_its_words() -> None:
    script = "cat > s.sh <<'EOF'\nrm \"$1\"\nEOF\n"
    result = analyse(script + 'bash s.sh "$X"', cwd="/work")
    assert set(result.hidden_changes) == {"unresolved:$1", "unresolved:$X"}


def test_a_known_program_in_doubt_reads_the_words_that_look_like_paths() -> None:
    # The content has no reason, but another content can run in its place.
    script = "cat > s.sh <<'EOF'\necho hi\nEOF\n"
    result = analyse(script + 'rm "$f"\nbash s.sh b/c', cwd="/work")
    assert set(result.hidden_changes) == {"unresolved:$f", "script-may-have-changed:/work/s.sh"}
    assert ("/work/b/c", "arg.exec") in {(e.path, e.rule) for e in result.effects}


def test_the_reasons_keep_their_order_and_the_widest_scope() -> None:
    reasons = Reasons()
    reasons.add("a", Hides.READS)
    reasons.add("b", Hides.CHANGES)
    reasons.add("a", Hides.CHANGES)
    reasons.add("b", Hides.READS)
    reasons.add("c", Hides.READS)
    assert reasons.all() == ("a", "b", "c")
    assert reasons.reads() == ("c",)


def test_a_tool_that_only_reads_cannot_have_a_write() -> None:
    options = commands._options("o", "w")
    with pytest.raises(ValueError, match="only reads"):
        commands._Simple(options, writes={"-w": "output"}, reads_only=True)
    with pytest.raises(ValueError, match="only reads"):
        commands._Simple(options, effect=Effect.DELETE, reads_only=True)


def test_no_object_of_a_modelled_module_has_a_method_named_as_a_path_method_that_reads() -> None:
    # A file method on a receiver that is not known hides only a read when it is one of
    # these. An object of a modelled module with a method of that name could change a file.
    reads = {
        name for name, (effect, _) in inline_python._PATH_METHODS.items() if effect is Effect.READ
    }
    assert reads
    for methods in inline_python._EFFECT_METHODS.values():
        assert not reads & methods
