"""Behaviour tests for the shell footprint analyser.

Each table row is a command, the file effects the analyser must report for it, and the opaque
reasons it must report. Both sets are compared exactly: a missing effect and an effect that
should not be there fail the same way, and so does a missing or a spurious opaque reason.
"""

import os
import posixpath
import re
import shlex
import subprocess
import sys
import tarfile
import unicodedata
import zipfile
from xml.etree import ElementTree

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fieldkit.footprint import (
    PathEffect,
    ProgramCall,
    ScriptDoubt,
    ShellAnalysis,
    WrittenFile,
    analyse,
)
from fieldkit.footprint import shell as shell_module
from fieldkit.footprint.inline_python import (
    LOADED_AT_START,
    module_of_entry,
    shadowed_modules,
)
from fieldkit.footprint.shell import change_reaches, has_command_model
from fieldkit.model import Effect

CWD = "/work"
R, W, D, X = Effect.READ, Effect.WRITE, Effect.DELETE, Effect.EXECUTE

Effects = set[tuple[Effect, str]]
LETTERS = {"R": R, "W": W, "D": D, "X": X}

# One table row: test id, command, expected effects, expected opaque reasons. The effects are
# written as "R /path, W /other path": a letter for the effect, then the absolute path.
Row = tuple[str, str, str, list[str]]

Launchers = list[tuple[str, str]]
# The file `py` in the start directory starts Python.
PY: Launchers = [("/work/py", "python3")]


def run(command: str, cwd: str = CWD, launchers: Launchers | None = None) -> ShellAnalysis:
    return analyse(command, cwd=cwd, launchers=launchers or [])


def effects_of(result: ShellAnalysis) -> Effects:
    return {(effect.effect, effect.path) for effect in result.effects}


def parse_effects(text: str) -> Effects:
    return {(LETTERS[item[0]], item[2:]) for item in text.split(", ") if item}


def table(rows: list[Row]) -> list[object]:
    return [
        pytest.param(command, parse_effects(effects), set(opaque), id=name)
        for name, command, effects, opaque in rows
    ]


def python_heredoc(code: str) -> str:
    """Wrap Python code in a quoted here-document, so the shell leaves it unchanged."""
    return f"python3 - <<'PY'\n{code}\nPY"


def check(command: str, effects: Effects, opaque: set[str]) -> None:
    result = run(command)
    assert effects_of(result) == effects
    assert set(result.opaque) == opaque


STRUCTURE_CASES: list[Row] = [
    ("pipeline", "cat a.txt | grep foo | sort > out.txt", "W /work/out.txt, R /work/a.txt", []),
    (
        "and-or-sequence",
        "cat a.txt && rm b.txt || touch c.txt; ls d",
        "R /work/a.txt, D /work/b.txt, W /work/c.txt, R /work/d",
        [],
    ),
    (
        "subshell-keeps-its-directory-change",
        "(cd /tmp && touch a); touch b",
        "W /tmp/a, W /work/b",
        [],
    ),
    ("group-runs-in-the-same-shell", "{ cd /tmp; touch a; }; touch b", "W /tmp/a, W /tmp/b", []),
    ("pipeline-part-runs-in-a-subshell", "cd /x | cat; cat rel.txt", "R /work/rel.txt", []),
    # The grammar reads `a && b 2>&1 | c` as `(a && b) 2>&1 | c`; the shell as `a && (b 2>&1 | c)`.
    (
        "list-before-a-redirected-pipe-runs-in-the-shell",
        "cd /x && cat a 2>&1 | head; touch b",
        "R /x/a, W /x/b",
        [],
    ),
    (
        "lists-before-a-redirected-pipe",
        "cd /x && cd /y && cat a 2>/dev/null | head; touch b",
        "R /y/a, W /y/b",
        [],
    ),
    ("redirected-pipe-after-or", "cd /x || cat a 2>&1 | head; touch b", "R /x/a, W /x/b", []),
    (
        "redirected-pipe-after-or-may-not-run",
        "true || cd /x 2>&1 | cat; touch b",
        "W /work/b",
        [],
    ),
    (
        "statement-after-or-before-a-redirected-pipe-may-not-run",
        "true || cd /x && cat a 2>&1 | head",
        "",
        ["unresolved:a"],
    ),
    (
        "redirection-to-a-file-before-a-pipe",
        "cd /x && cat a > o | head; touch b",
        "W /x/o, R /x/a, W /x/b",
        [],
    ),
    ("command-substitution-is-analysed", "echo $(cat inner.txt)", "R /work/inner.txt", []),
    (
        "command-substitution-as-path-is-unresolved",
        "cat $(ls /srv)",
        "R /srv",
        ["unresolved:$(ls /srv)"],
    ),
    ("backticks", "cat `cat list.txt`", "R /work/list.txt", ["unresolved:`cat list.txt`"]),
    (
        "if-elif-else-bodies",
        "if grep -q x a.txt; then rm a.txt; elif [ -f c.txt ]; then cat c.txt; "
        "else touch b.txt; fi",
        "R /work/a.txt, D /work/a.txt, R /work/c.txt, W /work/b.txt",
        [],
    ),
    (
        "for-over-known-words",
        'for f in one two; do cat "$f.txt"; done',
        "R /work/one.txt, R /work/two.txt",
        [],
    ),
    (
        "for-over-glob",
        'for f in *.txt; do cat "$f"; done; cat after.txt',
        "R /work/*.txt, R /work/after.txt",
        [],
    ),
    ("for-over-unknown-list", 'for f in $(ls); do rm "$f"; done', "R /work", ["unresolved:$f"]),
    (
        "while-body-and-redirect",
        'while read -r p; do cat "$p"; echo "$p" >> seen.log; done < list.txt',
        "R /work/list.txt, W /work/seen.log",
        ["unresolved:$p"],
    ),
    (
        "variable-changed-in-a-loop-is-unknown-inside-it",
        "n=0; while [ -f stop ]; do touch f$n; n=$((n+1)); done",
        "R /work/stop",
        ["unresolved:$n"],
    ),
    (
        "case-bodies",
        "case $x in a) rm a.txt;; *) touch z.txt;; esac",
        "D /work/a.txt, W /work/z.txt",
        [],
    ),
    ("function-body-runs-at-the-call", "f() { cat fixed.txt; }; f; f", "R /work/fixed.txt", []),
    ("function-that-is-never-called", "f() { rm victim.txt; }", "", []),
    ("negation", "! grep -q x a.txt", "R /work/a.txt", []),
    (
        "process-substitution",
        "diff <(sort a.txt) <(sort b.txt)",
        "R /work/a.txt, R /work/b.txt",
        [],
    ),
    (
        "command-hidden-in-a-removal-pattern-is-reported",
        "T=abc; echo ${T%$(cat z.txt)}",
        "",
        ["unresolved:$(cat z.txt)"],
    ),
    (
        "error-message-operand-runs",
        "E=; echo ${E:?$(cat msg.txt)}",
        "R /work/msg.txt",
        [],
    ),
    ("unused-default-does-not-run", "T=abc; echo ${T:-$(cat never.txt)}", "", []),
    (
        "nested-defaults-are-analysed-once-each",
        "A=; echo ${A:-$(cat one ${A:-$(cat two ${A:-$(cat three)})})}",
        "R /work/three, R /work/two, R /work/one",
        ["unresolved:${A:-$(cat three)}", "unresolved:${A:-$(cat two ${A:-$(cat three)})}"],
    ),
    (
        "substitution-inside-arithmetic",
        "echo $(( $(cat n.txt) + 1 )); (( total = $(cat t.txt) ))",
        "R /work/n.txt, R /work/t.txt",
        [],
    ),
    (
        "substitution-inside-parameter-expansion",
        'echo "${V:-$(cat d.txt)}" ${W/a/$(cat s.txt)}',
        "R /work/d.txt, R /work/s.txt",
        [],
    ),
    (
        "substitution-inside-here-document",
        "cat <<EOF\n$(cat h.txt)\nEOF",
        "R /work/h.txt",
        [],
    ),
    (
        "substitution-in-case-pattern-and-loop-header",
        "case a in $(cat p.txt)) ;; esac; for ((i=$(cat i.txt); i<2; i++)); do :; done",
        "R /work/p.txt, R /work/i.txt",
        [],
    ),
    ("sourced-process-substitution", "source <(cat gen.sh)", "R /work/gen.sh", ["exec:/dev/fd/63"]),
]

REDIRECT_CASES: list[Row] = [
    ("write", "echo hi > out.txt", "W /work/out.txt", []),
    ("append", "echo hi >> log.txt", "W /work/log.txt", []),
    ("stdout-and-stderr", "echo hi &> all.log", "W /work/all.log", []),
    ("stderr", "ls 2> err.txt", "W /work/err.txt, R /work", []),
    ("descriptor-copy-is-no-file", "ls 2>&1", "R /work", []),
    ("input", "sort < in.txt", "R /work/in.txt", []),
    ("redirect-without-command", "> empty.txt", "W /work/empty.txt", []),
    (
        "several-redirects",
        "sort < in.txt > out.txt 2>> err.log",
        "R /work/in.txt, W /work/out.txt, W /work/err.log",
        [],
    ),
    (
        "redirection-after-and-belongs-to-the-last-command",
        "cd d && echo hi > out.txt",
        "W /work/d/out.txt",
        [],
    ),
    (
        "input-after-and-belongs-to-the-last-command",
        "cd d && sort < in.txt",
        "R /work/d/in.txt",
        [],
    ),
    (
        "redirection-after-and-sees-the-variables-set-before-it",
        "X=d && echo hi > $X/out.txt",
        "W /work/d/out.txt",
        [],
    ),
    (
        "here-document-after-and",
        "cd d && cat > note.txt <<'EOF'\nhi\nEOF",
        "W /work/d/note.txt",
        [],
    ),
    (
        "redirection-after-or-sees-the-variables-set-before-it",
        "X=d || echo hi > $X/out.txt",
        "W /work/d/out.txt",
        [],
    ),
    (
        "input-file-after-a-here-document-wins",
        "python3 - <<'PY' < other.py\nopen('a')\nPY",
        "R /work/other.py, X /work/other.py",
        ["exec:/work/other.py"],
    ),
    (
        "here-document-after-an-input-file-wins",
        "python3 - < other.py <<'PY'\nopen('a')\nPY",
        "R /work/other.py, R /work/a",
        [],
    ),
    ("dev-null-is-dropped", "echo hi > /dev/null 2>&1", "", []),
    ("streams-are-dropped", "echo hi > /dev/stderr; cat /dev/stdin", "", []),
    (
        "here-document-is-data-for-cat",
        "cat <<EOF > out.txt\nhello $USER\nEOF",
        "W /work/out.txt",
        [],
    ),
    (
        "pipeline-after-here-document",
        "cat <<EOF | tee copy.log && cat next.txt\nbody\nEOF",
        "W /work/copy.log, R /work/next.txt",
        [],
    ),
    ("here-string-is-data-for-cat", 'cat <<< "$UNKNOWN"', "", []),
    (
        "python-here-document-with-dash",
        "python3 - <<'PY'\nopen('/data/in.csv')\nPY",
        "R /data/in.csv",
        [],
    ),
    (
        "python-here-document-without-dash",
        "python3 <<'PY'\nopen('/data/in.csv')\nPY",
        "R /data/in.csv",
        [],
    ),
    (
        "unquoted-here-document-expands-known-variables",
        'DIR=/data; python3 <<PY\nopen("$DIR/in.csv")\nPY',
        "R /data/in.csv",
        [],
    ),
    (
        "unquoted-here-document-with-unknown-variable",
        'python3 <<PY\nopen("$DIR/in.csv")\nPY',
        "",
        ["unresolved:$DIR"],
    ),
    ("python-here-string", 'python3 <<< \'open("/x/y", "w")\'', "W /x/y", []),
    (
        "bash-here-document",
        "bash <<'SH'\ncat /etc/hosts > copy.txt\nSH",
        "W /work/copy.txt, R /etc/hosts",
        [],
    ),
    ("sh-dash-s-here-document", "sh -s <<'SH'\nrm victim.txt\nSH", "D /work/victim.txt", []),
    (
        "here-document-with-tab-stripping",
        "cat <<-'EOF' > out.txt\n\tindented\n\tEOF",
        "W /work/out.txt",
        [],
    ),
]

STATE_CASES: list[Row] = [
    ("cd-is-tracked", "cd /srv && cat conf; cd ..; ls", "R /srv/conf, R /", []),
    ("relative-cd", "cd sub/dir; cat f", "R /work/sub/dir/f", []),
    ("dot-dot", "cat ../sibling/a.txt", "R /sibling/a.txt", []),
    ("dot-and-dot-dot", "cat a/../b/./c.txt", "R /work/b/c.txt", []),
    ("dot-dot-above-root", "cat ../../../../x", "R /x", []),
    ("repeated-slashes", "cat //etc//hosts", "R /etc/hosts", []),
    ("assigned-variable", "OUT=/data/out; echo x > $OUT/a.txt", "W /data/out/a.txt", []),
    ("unknown-variable", "echo x > $OUT", "", ["unresolved:$OUT"]),
    ("unknown-variable-in-braces", 'echo x > "${OUT}/a.txt"', "", ["unresolved:${OUT}"]),
    ("tilde", "cat ~/notes.txt", "", ["unresolved:~/notes.txt"]),
    ("home-is-not-known", 'cat "$HOME/x"', "", ["unresolved:$HOME"]),
    ("substitution-in-a-path", "cat $(date +%F).log", "", ["unresolved:$(date +%F)"]),
    (
        "cd-into-unknown-variable",
        "cd $WHERE; cat a.txt",
        "",
        ["unresolved:$WHERE", "unresolved:a.txt"],
    ),
    (
        "absolute-paths-survive-an-unknown-directory",
        "cd $WHERE; cat /abs/a.txt; cd /known; cat b.txt",
        "R /abs/a.txt, R /known/b.txt",
        ["unresolved:$WHERE"],
    ),
    ("cd-home", "cd; cat a.txt", "", ["unresolved:a.txt"]),
    ("cd-end-of-options", "cd -- /srv && cat a", "R /srv/a", []),
    ("cd-options", "cd -P /srv; cat a; cd -Pe /x; cat b", "R /srv/a, R /x/b", []),
    ("cd-option-it-does-not-know", "cd -x /srv; cat a", "", ["unresolved:a"]),
    ("cd-end-of-options-then-a-word", 'cd -- "$D" && cat a', "", ["unresolved:$D", "unresolved:a"]),
    ("cd-dash-after-the-end-of-options", "cd -- -; cat a", "", ["unresolved:a"]),
    ("pushd", "pushd /srv; cat a", "R /srv/a", []),
    (
        "pushd-n-keeps-the-directory",
        "pushd -n /srv; cat a; pushd -n -- /x; cat b",
        "R /work/a, R /work/b",
        [],
    ),
    ("pushd-rotation", "pushd +1; cat a", "", ["unresolved:a"]),
    ("pushd-negative-rotation", "pushd -1; cat a", "", ["unresolved:a"]),
    ("pushd-swap", "pushd; cat a", "", ["unresolved:a"]),
    ("pushd-dash", "pushd -; cat a", "", ["unresolved:a"]),
    ("assignments-in-order", "A=1 B=$A; cat $B", "R /work/1", []),
    ("append-assignment", "X=a; X+=b; cat $X", "R /work/ab", []),
    ("quoted-variable-is-one-word", "F='my file.txt'; cat \"$F\"", "R /work/my file.txt", []),
    ("unquoted-variable-is-split", "F='my file.txt'; cat $F", "R /work/my, R /work/file.txt", []),
    ("prefix-assignment-is-not-visible", "X=/a cat $X", "", ["unresolved:$X"]),
    ("unset-variable", 'X=1; unset X; cat "$X.txt"', "", ["unresolved:$X"]),
    ("pwd-variable", "cd /a; X=$PWD/f; cat $X", "R /a/f", []),
    ("pwd-substitution", 'cat "$(pwd)/f"', "R /work/f", []),
    (
        "parameter-pattern-removal",
        "D=/data/in.tar.gz; cat ${D%.gz} ${D##*/} ${D%/*}/x ${#D}",
        "R /data/in.tar, R /work/in.tar.gz, R /data/x, R /work/15",
        [],
    ),
    (
        "parameter-defaults",
        "D=/data; E=; cat ${D:-/def}/a ${E:-/def}/b ${D:+/alt}/c",
        "R /data/a, R /def/b, R /alt/c",
        [],
    ),
    (
        "default-of-environment-variable-is-unknown",
        "cat ${MISSING:-/def}/a",
        "",
        ["unresolved:${MISSING:-/def}"],
    ),
    (
        "exported-variable-reaches-child-shell",
        "export OUT=/data; bash -c 'echo hi > $OUT/f'",
        "W /data/f",
        [],
    ),
    (
        "unexported-variable-does-not-reach-child-shell",
        "OUT=/data; bash -c 'echo hi > $OUT/f'",
        "",
        ["unresolved:$OUT"],
    ),
    (
        "prefix-assignment-reaches-child-shell",
        "OUT=/data bash -c 'echo hi > $OUT/f'",
        "W /data/f",
        [],
    ),
    (
        "directory-after-diverging-branches-is-unknown",
        "if [ -f cfg ]; then cd /a; else cd /b; fi; cat x",
        "R /work/cfg",
        ["unresolved:x"],
    ),
    (
        "directory-after-agreeing-branches-is-known",
        "if [ -f cfg ]; then cd /a; else cd /a; fi; cat x",
        "R /work/cfg, R /a/x",
        [],
    ),
    ("read-makes-variable-unknown", 'read name; cat "$name"', "", ["unresolved:$name"]),
    ("eval-runs-in-this-shell", "eval 'cd /ev'; cat r", "R /ev/r", []),
    ("child-shell-keeps-its-cd", "bash -c 'cd /inner'; cat r", "R /work/r", []),
]

QUOTING_CASES: list[Row] = [
    ("single-quotes", "cat 'a b.txt'", "R /work/a b.txt", []),
    ("double-quotes", 'cat "a b.txt"', "R /work/a b.txt", []),
    ("escaped-space", "cat a\\ b.txt", "R /work/a b.txt", []),
    ("ansi-c", "cat $'a\\tb\\x41\\'.txt'", "R /work/a\tbA'.txt", []),
    ("concatenation", "cat a\"b c\"'d e'$'f'g", "R /work/ab cd efg", []),
    ("no-expansion-in-single-quotes", "cat '$HOME/x'", "R /work/$HOME/x", []),
    ("escapes-in-double-quotes", 'cat "a\\"b\\$c\\\\d"', 'R /work/a"b$c\\d', []),
    ("quoted-tilde", "cat '~/x' \"~/y\"", "R /work/~/x, R /work/~/y", []),
    ("empty-words-name-no-file", "cat \"\" ''", "", []),
    ("line-continuation-in-a-word", "cat a\\\nb.txt", "R /work/ab.txt", []),
    (
        "line-continuation-between-words",
        "cat \\\n  one.txt \\\n  two.txt",
        "R /work/one.txt, R /work/two.txt",
        [],
    ),
    ("trailing-comment", "ls /x # cat /y", "R /x", []),
    ("quote-in-single-quotes", "cat 'it'\\''s.txt'", "R /work/it's.txt", []),
    ("substitution-inside-double-quotes", 'cat "a  $(echo x)  b"', "", ["unresolved:$(echo x)"]),
    (
        "nested-quoting-in-bash-c",
        'bash -c "cat \'in file.txt\' > \\"out file.txt\\""',
        "W /work/out file.txt, R /work/in file.txt",
        [],
    ),
]

COMMAND_CASES: list[Row] = [
    ("cat", "cat -n a b", "R /work/a, R /work/b", []),
    ("cat-dash-is-stdin", "cat - a < b", "R /work/b, R /work/a", []),
    ("head", "head -n 5 a; head -5 b; head -c10 c", "R /work/a, R /work/b, R /work/c", []),
    ("tail", "tail -f -n 20 a", "R /work/a", []),
    ("less-more", "less a; more b", "R /work/a, R /work/b", []),
    ("wc-nl", "wc -l a b; nl -ba c", "R /work/a, R /work/b, R /work/c", []),
    ("grep-pattern-is-no-path", "grep -rn --include='*.py' TODO src", "R /work/src", []),
    ("grep-e", "grep -e foo -e bar a", "R /work/a", []),
    ("grep-f", "grep -f patterns.txt a", "R /work/patterns.txt, R /work/a", []),
    ("grep-recursive-default-directory", "grep -r TODO", "R /work", []),
    ("egrep-fgrep", "egrep 'a|b' x; fgrep c y", "R /work/x, R /work/y", []),
    ("rg", "rg -n TODO src", "R /work/src", []),
    ("rg-default-directory", "rg TODO", "R /work", []),
    ("sed", "sed -n '1,5p' a", "R /work/a", []),
    (
        "sed-in-place",
        "sed -i 's/a/b/g' f.txt",
        "R /work/f.txt, W /work/f.txt, W /work/sed??????, D /work/sed??????",
        [],
    ),
    (
        "sed-in-place-with-backup",
        "sed -i.bak -e 's/a/b/' f.txt",
        "R /work/f.txt, W /work/f.txt, D /work/f.txt, W /work/f.txt.bak, W /work/sed??????, "
        "D /work/sed??????",
        [],
    ),
    (
        "sed-in-place-with-backup-by-long-option",
        "sed --in-place=.orig 's/a/b/' /srv/f",
        "R /srv/f, W /srv/f, D /srv/f, W /srv/f.orig, W /srv/sed??????, D /srv/sed??????",
        [],
    ),
    (
        "sed-in-place-bsd",
        "sed -i '' 's/a/b/' f.txt",
        "R /work/f.txt, W /work/f.txt, W /work/sed??????, D /work/sed??????",
        [],
    ),
    (
        "sed-in-place-in-the-folder-of-each-file",
        "sed -i s/a/b/ src/m.py /n.py",
        "R /work/src/m.py, W /work/src/m.py, W /work/src/sed??????, D /work/src/sed??????, "
        "R /n.py, W /n.py, W /sed??????, D /sed??????",
        [],
    ),
    (
        "sed-in-place-of-a-pattern",
        "sed -i s/a/b/ 'x[1]'/*.py",
        "R /work/x[[]1]/*.py, W /work/x[[]1]/*.py, W /work/x[[]1]/sed??????, "
        "D /work/x[[]1]/sed??????",
        [],
    ),
    (
        "sed-in-place-of-a-file-named-like-a-pattern",
        "sed -i s/a/b/ 'odd/**'",
        "R /work/odd/**, W /work/odd/**, W /work/odd/sed??????, D /work/odd/sed??????",
        [],
    ),
    (
        "sed-in-place-of-found-files",
        "find src -exec sed -i s/a/b/ {} +",
        "R /work/src, R /work/src/**, W /work/src/**, W /work/src/**/sed??????, "
        "D /work/src/**/sed??????",
        [],
    ),
    (
        "sed-in-place-of-found-files-by-name",
        "find src -name '*.py' -exec sed -i s/a/b/ {} +",
        "R /work/src, R /work/src/**/*.py, W /work/src/**/*.py, W /work/src/**/sed??????, "
        "D /work/src/**/sed??????",
        [],
    ),
    ("sed-write-flag", "sed 's/a/b/w out.txt' f.txt", "R /work/f.txt", ["sed:unmodelled-script"]),
    (
        "sed-script-file",
        "sed -f script.sed f.txt",
        "R /work/script.sed, R /work/f.txt",
        ["sed:script-file"],
    ),
    ("awk", "awk -F, '{print $1}' a.csv", "R /work/a.csv", []),
    ("awk-regex", "awk '/re/ {n++} END {print n}' a b", "R /work/a, R /work/b", []),
    ("awk-redirection", "awk '{print > \"out.txt\"}' a", "R /work/a", ["awk:unmodelled-program"]),
    ("awk-system", "awk '{system(\"rm x\")}' a", "R /work/a", ["awk:unmodelled-program"]),
    ("cut", "cut -d, -f1 a.csv", "R /work/a.csv", []),
    ("sort", "sort -u -k2 a", "R /work/a", []),
    ("sort-output", "sort -o out.txt in.txt", "W /work/out.txt, R /work/in.txt", []),
    ("sort-long-output", "sort --output=out.txt in.txt", "W /work/out.txt, R /work/in.txt", []),
    ("uniq", "uniq -c in.txt out.txt", "R /work/in.txt, W /work/out.txt", []),
    ("diff-cmp", "diff -u a b; cmp a c", "R /work/a, R /work/b, R /work/c", []),
    ("jq", "jq -r '.a[]' data.json", "R /work/data.json", []),
    ("jq-arg", "jq --arg k v -n '$k'", "", []),
    (
        "jq-slurpfile",
        "jq --slurpfile s side.json . data.json",
        "R /work/side.json, R /work/data.json",
        [],
    ),
    ("ls-default-directory", "ls", "R /work", []),
    ("ls", "ls -la /a b", "R /a, R /work/b", []),
    ("find", "find /srv -maxdepth 2 -name '*.log' -type f", "R /srv", []),
    ("find-default-root", "find -name x", "R /work", []),
    ("find-delete", "find logs -name '*.tmp' -delete", "R /work/logs, D /work/logs/**/*.tmp", []),
    ("find-exec", "find . -type f -exec head -n 3 {} +", "R /work, R /work/**", []),
    (
        "find-files",
        "find . -newer ref.txt -fprint out.txt",
        "R /work, R /work/ref.txt, W /work/out.txt",
        [],
    ),
    ("stat-file-du", "stat -c %s a; file b; du -sh c", "R /work/a, R /work/b, R /work/c", []),
    ("checksums", "md5sum a; sha256sum b c", "R /work/a, R /work/b, R /work/c", []),
    (
        "checksum-check",
        "sha256sum -c sums.txt",
        "R /work/sums.txt",
        ["unmodelled-option:sha256sum:-c"],
    ),
    ("cp", "cp a b", "R /work/a, W /work/b", []),
    (
        "cp-into-directory",
        "cp -r a b dir/",
        "R /work/a, R /work/b, W /work/dir/a, W /work/dir/b",
        [],
    ),
    (
        "cp-target-directory",
        "cp -t /dst x sub/y",
        "R /work/x, R /work/sub/y, W /dst/x, W /dst/y",
        [],
    ),
    ("cp-brace-expansion", "cp file{,.bak}", "R /work/file, W /work/file.bak", []),
    ("mv", "mv old new", "D /work/old, W /work/new", []),
    ("mv-into-directory", "mv a b ..", "D /work/a, D /work/b, W /a, W /b", []),
    ("rm", "rm -rf build dist/", "D /work/build, D /work/dist", []),
    ("rm-after-double-dash", "rm -- -odd", "D /work/-odd", []),
    ("mkdir-rmdir", "mkdir -p a/b c; rmdir d", "W /work/a, W /work/a/b, W /work/c, D /work/d", []),
    ("mkdir-without-parents", "mkdir a/b", "W /work/a/b", []),
    (
        "mkdir-parents-of-an-absolute-path",
        "mkdir -p /tmp/build/src/",
        "W /tmp, W /tmp/build, W /tmp/build/src",
        [],
    ),
    (
        "mkdir-parents-by-long-option",
        "mkdir --parents -m 700 x/./y/../z ../up/d ./w/v",
        "W /work/x, W /work/x/y, W /work/x/z, W /up, W /up/d, W /work/w, W /work/w/v",
        [],
    ),
    ("mkdir-parents-of-a-doubled-slash", "mkdir -p //a", "W /a", []),
    ("mkdir-of-the-root", "mkdir -p /", "", []),
    (
        "attributes-of-the-working-directory-and-the-root",
        "chmod 755 .; touch /",
        "W /work, W /",
        [],
    ),
    ("mkdir-of-the-working-directory", "mkdir -p . ./ x/..; mkdir .", "W /work/x", []),
    (
        "mkdir-parents-of-the-working-directory-after-cd",
        "cd /srv/app && mkdir -p /srv/app/out ../app/x",
        "W /srv, W /srv/app/out, W /srv/app/x",
        [],
    ),
    ("rmdir-without-parents", "rmdir a/b", "D /work/a/b", []),
    ("rmdir-parents", "rmdir -p a/b/c", "D /work/a/b/c, D /work/a/b, D /work/a", []),
    ("rmdir-parents-by-long-option", "rmdir --parents /x/y", "D /x/y, D /x", []),
    (
        "rmdir-parents-up-to-a-part-it-cannot-remove",
        "rmdir -p a/./b/c ../d/e",
        "D /work/a/b/c, D /work/a/b, D /d/e, D /d",
        [],
    ),
    (
        "mkdir-parents-of-a-pattern",
        "mkdir -p out/*/logs",
        "W /work/out, W /work/out/*, W /work/out/*/logs",
        [],
    ),
    ("touch", "touch a b", "W /work/a, W /work/b", []),
    ("touch-reference", "touch -r ref a", "R /work/ref, W /work/a", []),
    ("tee", "echo x | tee a b", "W /work/a, W /work/b", []),
    ("tee-append", "echo x | tee -a log", "W /work/log", []),
    ("ln", "ln -s /target link", "W /work/link", []),
    ("ln-one-operand", "ln -s /opt/tool/bin/run", "W /work/run", []),
    ("chmod", "chmod +x a; chmod -x b; chmod -R 755 c", "W /work/a, W /work/b, W /work/c", []),
    ("chown", "chown -R user:group a b", "W /work/a, W /work/b", []),
    ("echo-printf", "echo /not/a/file; printf '%s\\n' /nor/this", "", []),
    ("echo-ignores-unknown-values", "echo $UNKNOWN", "", []),
    (
        "test",
        "test -f a && [ -d b ] && [[ -e c && c -nt d ]]",
        "R /work/a, R /work/b, R /work/c, R /work/d",
        [],
    ),
    ("test-on-strings-names-no-file", '[ "$x" = y ] && [ -z "$z" ]', "", []),
    ("builtins-without-effects", "true; false; pwd; :", "", []),
    ("export", "export A=/data; cat $A/f", "R /data/f", []),
    ("env", "env A=1 B=2 cat f", "R /work/f", []),
    ("xargs", "ls | xargs rm", "R /work", ["xargs:rm"]),
    ("tar-create", "tar czf out.tgz src docs", "R /work/src, R /work/docs, W /work/out.tgz", []),
    ("tar-create-dashed", "tar -cf out.tar src", "R /work/src, W /work/out.tar", []),
    ("tar-list", "tar -tf a.tar", "R /work/a.tar", []),
    ("tar-extract", "tar -xzf in.tgz -C dest", "R /work/in.tgz", ["tar:extracted-members"]),
    (
        "tar-create-in-a-directory",
        "tar -C src -czf out.tgz a b",
        "R /work/src/a, R /work/src/b, W /work/out.tgz",
        [],
    ),
    (
        "tar-directory-holds-for-the-members-after-it",
        "tar -cf out.tar a -C /srv b -C sub c",
        "R /work/a, R /srv/b, R /srv/sub/c, W /work/out.tar",
        [],
    ),
    (
        "tar-long-directory",
        "tar --create --file=o.tar --directory=d x",
        "R /work/d/x, W /work/o.tar",
        [],
    ),
    ("tar-unknown-directory", 'tar -C "$D" -cf o.tar x', "W /work/o.tar", ["unresolved:$D"]),
    (
        "tar-remove-files-in-a-directory",
        "tar -C d -cf o.tar --remove-files x",
        "R /work/d/x, D /work/d/x, W /work/o.tar",
        [],
    ),
    (
        "tar-options-of-what-the-archive-records",
        "tar --owner=0 --group=0 --numeric-owner --mtime=@0 --sort=name --format=gnu "
        "--mode=go-w --clamp-mtime --transform=s/^/p/ -H pax -czf o.tgz x",
        "R /work/x, W /work/o.tgz",
        [],
    ),
    (
        "tar-time-of-a-file",
        "tar --mtime=./ref -cf o.tar x",
        "R /work/ref, R /work/x, W /work/o.tar",
        [],
    ),
    ("zip", "zip -r arch src", "W /work/arch.zip, R /work/src", []),
    ("unzip-list", "unzip -l a.zip", "R /work/a.zip", []),
    ("unzip-extract", "unzip a.zip -d out", "R /work/a.zip", ["unzip:extracted-members"]),
    ("gzip", "gzip big.log", "R /work/big.log, W /work/big.log.gz, D /work/big.log", []),
    ("gzip-keep", "gzip -k big.log", "R /work/big.log, W /work/big.log.gz", []),
    ("gunzip", "gunzip x.gz", "R /work/x.gz, W /work/x, D /work/x.gz", []),
    ("gzip-to-stdout", "gzip -dc x.gz", "R /work/x.gz", []),
    (
        "wrappers",
        "time ls /t; nohup cat /n; timeout 5 cat /to; nice -n 5 cat /ni",
        "R /t, R /n, R /to, R /ni",
        [],
    ),
    ("sudo", "sudo -u me rm /s", "D /s", []),
    ("command", "command -v ls; command cat /c", "R /c", []),
    ("system-binary-by-path", "/bin/cat /etc/hosts; /usr/bin/env cat /e", "R /etc/hosts, R /e", []),
    ("unknown-command", "frobnicate --fast", "", ["unknown-command:frobnicate"]),
    (
        "unknown-command-path-like-arguments",
        "frobnicate -x in/a.txt --out=/tmp/o name *.c",
        "R /work/in/a.txt, R /tmp/o, R /work/*.c",
        ["unknown-command:frobnicate"],
    ),
    ("unknown-option", "cat --frobnicate a", "R /work/a", ["unmodelled-option:cat:--frobnicate"]),
    ("unknown-command-name", "$TOOL a/b", "R /work/a/b", ["unresolved:$TOOL"]),
]

EXECUTION_CASES: list[Row] = [
    ("relative-program", "./run.sh", "X /work/run.sh", ["exec:/work/run.sh"]),
    (
        "absolute-program",
        "/opt/tool/bin/run --fast",
        "X /opt/tool/bin/run",
        ["exec:/opt/tool/bin/run"],
    ),
    (
        "program-arguments",
        "./run.sh data/in.csv -v",
        "X /work/run.sh, R /work/data/in.csv",
        ["exec:/work/run.sh"],
    ),
    (
        "python-script",
        "python3 /workspace/run.py",
        "X /workspace/run.py",
        ["exec:/workspace/run.py"],
    ),
    (
        "python-script-with-option",
        "python3 -u tools/run.py",
        "X /work/tools/run.py",
        ["exec:/work/tools/run.py"],
    ),
    ("python-module", "python3 -m pytest tests/", "R /work/tests", ["python:module:pytest"]),
    (
        "python-json-tool",
        "python3 -m json.tool in.json out.json",
        "R /work/in.json, W /work/out.json",
        [],
    ),
    ("bash-script", "bash build.sh", "X /work/build.sh", ["exec:/work/build.sh"]),
    ("sh-script", "sh -e ./s.sh arg", "X /work/s.sh", ["exec:/work/s.sh"]),
    ("source", "source env.sh", "X /work/env.sh", ["exec:/work/env.sh"]),
    (
        "python-script-from-file-on-stdin",
        "python3 < s.py",
        "R /work/s.py, X /work/s.py",
        ["exec:/work/s.py"],
    ),
    ("python-script-from-pipe", "echo 'print(1)' | python3", "", ["exec:stdin"]),
    ("python-without-program", "python3", "", ["exec:stdin"]),
    ("bash-c", "bash -c 'cat a > b'", "W /work/b, R /work/a", []),
    ("bash-lc", "bash -lc 'cd /srv && cat conf'", "R /srv/conf", []),
    ("nested-sh-c", "sh -c \"sh -c 'rm deep.txt'\"", "D /work/deep.txt", []),
    ("bash-c-unknown-script", 'bash -c "$SCRIPT"', "", ["unresolved:$SCRIPT"]),
    ("python-c", "python3 -c 'open(\"/data/x\")'", "R /data/x", []),
    ("python-c-unknown-source", "python3 -c \"open('$FILE')\"", "", ["unresolved:$FILE"]),
    (
        "python-relative-path-uses-shell-directory",
        'cd /proj && python3 -c \'open("rel.txt", "w")\'',
        "W /proj/rel.txt",
        [],
    ),
]

PYTHON_CASES: list[Row] = [
    ("open-default-mode", "open('/a')", "R /a", []),
    ("open-read-binary", "open('/a', 'rb')", "R /a", []),
    ("open-write", "open('/a', 'w')", "W /a", []),
    ("open-append-keyword", "open('/a', mode='a')", "W /a", []),
    ("open-update", "open('/a', 'r+')", "R /a, W /a", []),
    ("open-exclusive", "open('/a', 'x')", "W /a", []),
    ("open-file-keyword", "open(file='/a')", "R /a", []),
    ("open-unknown-mode", "open('/a', m)", "", ["python:dynamic-mode"]),
    ("open-file-descriptor", "open(0).read()", "", []),
    (
        "with-open",
        "with open('/in') as f, open('/out', 'w') as g:\n    g.write(f.read())",
        "R /in, W /out",
        [],
    ),
    (
        "path-read",
        "from pathlib import Path\nPath('/a').read_text()\nPath('/b').read_bytes()",
        "R /a, R /b",
        [],
    ),
    (
        "path-write",
        "from pathlib import Path\nPath('/a').write_text('x')\nPath('/b').write_bytes(b'x')",
        "W /a, W /b",
        [],
    ),
    (
        "path-mkdir-touch-unlink",
        "import pathlib\np = pathlib.Path('/d')\np.mkdir()\np.touch()\np.unlink()",
        "W /d, D /d",
        [],
    ),
    (
        "path-open",
        "from pathlib import Path\nPath('/a').open().read()\nPath('/b').open('w').write('x')",
        "R /a, W /b",
        [],
    ),
    (
        "path-division",
        "from pathlib import Path\nroot = Path('/data')\n(root / 'sub' / 'f.txt').read_text()",
        "R /data/sub/f.txt",
        [],
    ),
    (
        "path-methods-that-build-paths",
        "from pathlib import Path\nroot = Path('/data')\n"
        "root.joinpath('a', 'b').with_suffix('.md').parent.joinpath('c').read_text()",
        "R /data/a/c",
        [],
    ),
    (
        "os-remove-unlink-makedirs",
        "import os\nos.remove('/a')\nos.unlink('/b')\nos.makedirs('/c/d', exist_ok=True)",
        "D /a, D /b, W /c, W /c/d",
        [],
    ),
    ("os-mkdir-without-parents", "import os\nos.mkdir('/q/r')", "W /q/r", []),
    (
        "os-makedirs-of-relative-paths",
        "import os\nos.makedirs('a/b/c')\nos.makedirs('./d/e')",
        "W /work/a, W /work/a/b, W /work/a/b/c, W /work/d, W /work/d/e",
        [],
    ),
    (
        "path-mkdir-parents",
        "from pathlib import Path\nPath('/x/y/z').mkdir(parents=True, exist_ok=True)\n"
        "Path('/p/q').mkdir(0o755, True)\nPath('/m/n').mkdir()\nPath('/k/l').mkdir(parents=False)",
        "W /x, W /x/y, W /x/y/z, W /p, W /p/q, W /m/n, W /k/l",
        [],
    ),
    (
        "path-mkdir-parents-not-constant",
        "from pathlib import Path\ndef make(flag):\n"
        "    Path('/x/y').mkdir(parents=flag)\nmake(True)",
        "W /x/y",
        ["python:dynamic-path"],
    ),
    (
        "path-mkdir-with-unknown-keywords",
        "from pathlib import Path\nopts = {}\nPath('/x/y').mkdir(**opts)",
        "W /x/y",
        ["python:dynamic-path"],
    ),
    (
        "os-rename-replace",
        "import os\nos.rename('/a', '/b')\nos.replace('/c', '/d')",
        "D /a, W /b, D /c, W /d",
        [],
    ),
    (
        "shutil-copy",
        "import shutil\nshutil.copy('/a', '/b')\nshutil.copy2('/a', '/c')\n"
        "shutil.copyfile('/a', '/d')\nshutil.copytree('/t', '/u')",
        "R /a, W /b, W /c, W /d, R /t, W /u",
        [],
    ),
    (
        "shutil-move-rmtree",
        "import shutil\nshutil.move('/a', '/b')\nshutil.rmtree('/t')",
        "D /a, W /b, D /t",
        [],
    ),
    (
        "json-load-dump",
        "import json\ndata = json.load(open('/in.json'))\njson.dump(data, open('/out.json', 'w'))",
        "R /in.json, W /out.json",
        [],
    ),
    (
        "csv-reader-writer",
        "import csv\nrows = list(csv.reader(open('/in.csv')))\n"
        "csv.writer(open('/out.csv', 'w', newline='')).writerows(rows)",
        "R /in.csv, W /out.csv",
        [],
    ),
    (
        "constant-concatenation",
        "base = '/data'\nname = 'f.txt'\nopen(base + '/' + name)",
        "R /data/f.txt",
        [],
    ),
    ("f-string", "base = '/data'\nopen(f'{base}/sub/{1}.txt')", "R /data/sub/1.txt", []),
    ("percent-template", "open('%s/%s.txt' % ('/data', 'a'))", "R /data/a.txt", []),
    (
        "format-template",
        "open('{0}/{name}{0}'.format('/data', name='a'))",
        "R /data/a/data",
        [],
    ),
    ("replace-in-a-path", "open('/data/a-b'.replace('-', '_'))", "R /data/a_b", []),
    (
        "percent-template-with-a-width",
        "open('/data/%99999999s' % 'a')",
        "",
        ["python:dynamic-path"],
    ),
    (
        "format-template-with-a-width",
        "open('/data/{:>99999999}'.format('a'))",
        "",
        ["python:dynamic-path"],
    ),
    (
        "format-template-that-reads-an-attribute",
        "open('/data/{0.__class__}'.format('a'))",
        "",
        ["python:dynamic-path"],
    ),
    (
        "format-template-that-makes-long-text",
        "s = '/" + "a" * 2000 + "'\nopen('" + "{0}" * 600 + "'.format(s))",
        "",
        ["python:dynamic-path"],
    ),
    (
        "replace-that-makes-long-text",
        "s = '/" + "a" * 2000 + "'\nopen(s.replace('a', s))",
        "",
        ["python:dynamic-path"],
    ),
    (
        "text-that-doubles-past-the-limit",
        "a0 = '/"
        + "x" * 2000
        + "'\n"
        + "".join(f"a{n} = a{n - 1} + a{n - 1}\n" for n in range(1, 13))
        + "open(a12)",
        "",
        ["python:dynamic-path"],
    ),
    (
        "f-string-that-doubles-past-the-limit",
        "a0 = '/"
        + "x" * 2000
        + "'\n"
        + "".join(f"a{n} = f'{{a{n - 1}}}{{a{n - 1}}}'\n" for n in range(1, 13))
        + "open(a12)",
        "",
        ["python:dynamic-path"],
    ),
    (
        "join-that-doubles-past-the-limit",
        "import os\na0 = '"
        + "x" * 2000
        + "'\n"
        + "".join(f"a{n} = os.path.join(a{n - 1}, a{n - 1})\n" for n in range(1, 13))
        + "open(a12)",
        "",
        ["python:dynamic-path"],
    ),
    (
        "path-that-doubles-past-the-limit",
        "from pathlib import Path\na0 = Path('"
        + "x" * 2000
        + "')\n"
        + "".join(f"a{n} = a{n - 1}.joinpath(a{n - 1})\n" for n in range(1, 13))
        + "a12.unlink()",
        "",
        ["python:dynamic-path"],
    ),
    ("name-that-is-bound-to-itself-two-times", "x = x + x\nopen(x)", "", ["python:dynamic-path"]),
    (
        "name-that-is-used-two-times-at-each-of-many-steps",
        "import os\na0 = '/x'\n"
        + "".join(f"a{n} = os.path.join(a{n - 1}, a{n - 1})\n" for n in range(1, 31))
        + "open(a30)",
        "R /x",
        [],
    ),
    (
        "path-that-is-used-two-times-at-each-of-many-steps",
        "from pathlib import Path\na0 = Path('/x')\n"
        + "".join(f"a{n} = a{n - 1} / a{n - 1}\n" for n in range(1, 31))
        + "a30.unlink()",
        "D /x",
        [],
    ),
    (
        "os-path-join",
        "import os\nopen(os.path.join('/data', 'sub', 'f.txt'))",
        "R /data/sub/f.txt",
        [],
    ),
    (
        "import-aliases",
        "import os.path as osp\nfrom os import remove as rm\nrm(osp.join('/data', 'f'))",
        "D /data/f",
        [],
    ),
    ("dynamic-path", "import sys\nopen(sys.argv[1])", "", ["python:dynamic-path"]),
    (
        "name-assigned-twice-is-not-constant",
        "base = '/a'\nbase = '/b'\nopen(base + '/f')",
        "",
        ["python:dynamic-path"],
    ),
    (
        "function-parameter-is-not-constant",
        "def read(path):\n    return open(path).read()\nread('/a')",
        "",
        ["python:dynamic-path"],
    ),
    (
        "file-method-on-unknown-path",
        "from pathlib import Path\nfor p in Path('/data').iterdir():\n    p.unlink()",
        "R /data",
        ["python:dynamic-path"],
    ),
    (
        "string-methods-are-not-file-methods",
        "name = 'a-b'.replace('-', '_')\nprint(name.upper())",
        "",
        [],
    ),
    (
        "subprocess-constant-string",
        "import subprocess\nsubprocess.run('rm /tmp/x', shell=True)",
        "D /tmp/x",
        [],
    ),
    (
        "subprocess-constant-list",
        "import subprocess\nsubprocess.check_call(['cp', '/a b', '/c'])",
        "R /a b, W /c",
        [],
    ),
    (
        "subprocess-dynamic",
        "import subprocess, sys\nsubprocess.run(sys.argv[1:])",
        "",
        ["python:subprocess"],
    ),
    ("os-system", "import os\nos.system('touch /tmp/y')", "W /tmp/y", []),
    ("os-popen", "import os\nos.popen('cat /etc/hosts').read()", "R /etc/hosts", []),
    (
        "subprocess-getoutput",
        "import subprocess\nsubprocess.getoutput('ls /srv | sort > /tmp/list')",
        "R /srv, W /tmp/list",
        [],
    ),
    ("os-system-dynamic", "import os, sys\nos.system(sys.argv[1])", "", ["python:subprocess"]),
    ("os-exec", "import os\nos.execv('/bin/rm', ['rm', '/a'])", "", ["python:subprocess"]),
    (
        "subprocess-popen-with-keywords",
        "import subprocess\nsubprocess.Popen(args=['touch', '/a'], stdout=subprocess.PIPE).wait()",
        "W /a",
        [],
    ),
    (
        "subprocess-tuple-from-a-name",
        "from subprocess import check_output\ncommand = ('cat', '/a')\ncheck_output(command)",
        "R /a",
        [],
    ),
    (
        "subprocess-list-from-a-name",
        "import subprocess\ncommand = ['rm', '/a']\nsubprocess.run(command, check=True)",
        "D /a",
        [],
    ),
    (
        "subprocess-list-that-can-change-before-the-call",
        "import subprocess\ncommand = ['rm', '/a']\ncommand.append('/b')\nsubprocess.run(command)",
        "",
        ["python:subprocess"],
    ),
    (
        "subprocess-word-that-is-not-constant",
        "import subprocess, sys\nsubprocess.run(['rm', '/a', sys.argv[1]])",
        "",
        ["python:subprocess"],
    ),
    (
        "subprocess-string-without-a-shell-is-one-word",
        "import subprocess\nsubprocess.run('rm notes.txt')",
        "",
        ["unknown-command:rm notes.txt"],
    ),
    (
        "subprocess-list-with-a-shell",
        "import subprocess\nsubprocess.run(['rm', '/a'], shell=True)",
        "",
        ["python:subprocess"],
    ),
    (
        "subprocess-shell-flag-that-is-not-constant",
        "import subprocess, sys\nsubprocess.run('rm /a', shell=bool(sys.argv[1]))",
        "",
        ["python:subprocess"],
    ),
    (
        "subprocess-other-program-file",
        "import subprocess\nsubprocess.run(['cat', '/a'], executable='/opt/tool')",
        "",
        ["python:subprocess"],
    ),
    (
        "subprocess-unpacked-keywords",
        "import subprocess\noptions = {}\nsubprocess.run(['rm', '/a'], **options)",
        "",
        ["python:subprocess"],
    ),
    (
        "subprocess-runs-a-program-file",
        "import subprocess\nsubprocess.run(['python3', 'tools/build.py', '--out', 'dist/'])",
        "X /work/tools/build.py, R /work/dist",
        ["exec:/work/tools/build.py"],
    ),
    (
        "subprocess-runs-a-shell",
        "import subprocess\nsubprocess.run(['bash', '-c', 'cd /srv && cat conf > /tmp/copy'])",
        "R /srv/conf, W /tmp/copy",
        [],
    ),
    (
        "subprocess-runs-inline-python",
        "import subprocess\nsubprocess.run(['python3', '-c', 'open(\"/n\", \"w\")'])",
        "W /n",
        [],
    ),
    (
        "subprocess-program-from-standard-input",
        "import subprocess\nsubprocess.run(['bash'], input='rm /a', text=True)",
        "",
        ["exec:stdin"],
    ),
    (
        "subprocess-interpreter",
        "import subprocess, sys\nsubprocess.run([sys.executable, '-I', '/opt/tool.py'])",
        "X /opt/tool.py",
        ["exec:/opt/tool.py"],
    ),
    (
        "subprocess-interpreter-that-the-source-replaces",
        "import subprocess, sys\nsys.executable = '/bin/rm'\n"
        "subprocess.run([sys.executable, '/opt/tool.py'])",
        "",
        ["python:subprocess"],
    ),
    (
        "subprocess-directory",
        "import subprocess\nsubprocess.run(['cp', 'a', '/abs/b'], cwd='/srv')",
        "R /srv/a, W /abs/b",
        [],
    ),
    (
        "subprocess-relative-directory",
        "import subprocess\nsubprocess.run('touch a', shell=True, cwd='build')",
        "W /work/build/a",
        [],
    ),
    (
        "subprocess-directory-from-a-path",
        "import subprocess\nfrom pathlib import Path\nroot = Path('/srv')\n"
        "subprocess.run(['python3', 'run.py'], cwd=root / 'job')",
        "X /srv/job/run.py",
        ["exec:/srv/job/run.py"],
    ),
    (
        "subprocess-directory-none",
        "import subprocess\nsubprocess.run(['touch', 'a'], cwd=None)",
        "W /work/a",
        [],
    ),
    (
        "subprocess-unknown-directory",
        "import subprocess, sys\nsubprocess.run(['cp', 'a', '/abs/b'], cwd=sys.argv[1])",
        "W /abs/b",
        ["unresolved:a"],
    ),
    (
        "runpy-run-path",
        "import runpy\nrunpy.run_path('tools/build.py', run_name='__main__')",
        "X /work/tools/build.py",
        ["exec:/work/tools/build.py"],
    ),
    (
        "runpy-run-path-imported-by-name",
        "from runpy import run_path\nfrom pathlib import Path\n"
        "run_path(str(Path('/opt') / 'build.py'))",
        "X /opt/build.py",
        ["exec:/opt/build.py"],
    ),
    (
        "runpy-dynamic-path",
        "import runpy, sys\nrunpy.run_path(sys.argv[1])",
        "",
        ["python:dynamic-exec"],
    ),
    (
        "runpy-run-module",
        "import runpy\nrunpy.run_module('pkg.tool')",
        "",
        ["python:unmodelled-call:runpy.run_module"],
    ),
    (
        "runpy-used-as-a-value",
        "import runpy\nrunners = [runpy.run_path]\nrunners[0]('/a.py')",
        "",
        ["python:indirect-call:runpy.run_path"],
    ),
    ("process-modules-without-a-use", "import runpy, subprocess", "", []),
    ("syntax-error", "print('unterminated", "", ["python:syntax-error"]),
    ("exec", "exec(open('/code.py').read())", "R /code.py", ["python:dynamic-exec"]),
    (
        "reflection",
        "import os\ngetattr(os, 'remove')('/a')",
        "",
        ["python:indirect-call:os", "python:reflection"],
    ),
    (
        "function-with-an-effect-used-as-a-value",
        "import os\nlist(map(os.remove, ['/a']))\nlist(map(open, ['/b']))",
        "",
        ["python:indirect-call:open", "python:indirect-call:os.remove"],
    ),
    (
        "alias-of-a-function-with-an-effect",
        "import os\nrm = os.remove\nrm('/a')",
        "D /a",
        [],
    ),
    (
        "values-of-modelled-modules-are-no-calls",
        "import os, re, subprocess\nm = re.match('a', 'a')\n"
        "print(m.group(0), os.sep, os.environ['A'], subprocess.PIPE)",
        "",
        [],
    ),
    ("unknown-module", "import pandas as pd\npd.read_csv('/a')", "", ["python:import:pandas"]),
    (
        "module-that-a-module-without-effects-holds",
        "import shlex\nshlex.os.system('date')",
        "",
        ["python:unmodelled-call:shlex.os.system"],
    ),
    (
        "function-with-an-effect-of-a-module-that-json-holds",
        "import json\njson.codecs.open('/a', 'w')",
        "",
        ["python:unmodelled-call:json.codecs.open"],
    ),
    (
        "module-that-a-module-holds-under-another-name",
        "import argparse, enum\nargparse._os.remove('/a')\nenum.bltns.open('/b', 'w')",
        "",
        ["python:unmodelled-call:argparse._os.remove", "python:unmodelled-call:enum.bltns.open"],
    ),
    (
        "module-that-a-part-of-a-modelled-module-holds",
        "import os, pathlib\nos.path.os.remove('/a')\npathlib.os.remove('/b')",
        "",
        [
            "python:unmodelled-call:os.path.os.remove",
            "python:unmodelled-call:pathlib.os.remove",
        ],
    ),
    (
        "module-that-a-module-holds-as-a-value",
        "import shlex\nlist(map(shlex.os.remove, names))",
        "",
        ["python:indirect-call:shlex.os.remove"],
    ),
    (
        "loaded-modules-that-a-module-holds",
        "import argparse\nargparse._sys.modules['os'].system('date')",
        "",
        ["python:indirect-call:argparse._sys.modules"],
    ),
    (
        "module-that-a-module-holds-in-another-python",
        "import shlex\nshlex._subprocess.run(['date'])",
        "",
        ["python:unmodelled-call:shlex._subprocess.run"],
    ),
    (
        "module-that-a-module-outside-the-standard-library-holds",
        "import requests\nrequests.exceptions.os.remove('/a')",
        "",
        ["python:unmodelled-call:requests.exceptions.os.remove"],
    ),
    (
        "parts-of-modules-without-effects",
        "import collections.abc, datetime, json, os, sys, time\n"
        "print(isinstance({}, collections.abc.Mapping), datetime.datetime.now().time())\n"
        "print(time.time(), os.environ.copy(), sys.argv.copy(), os.path.join('a', 'b'))\n"
        "print(sys.platform, json.decoder.JSONDecodeError, sys.stdout.buffer.fileno())",
        "",
        [],
    ),
    (
        "import-path-gets-a-directory",
        "import sys\nsys.path.insert(0, '/lib')\nimport json",
        "",
        ["python:import-path"],
    ),
    (
        "import-path-is-replaced",
        "import sys\nsys.path = ['/lib']\nimport json",
        "",
        ["python:import-path"],
    ),
    (
        "import-path-gets-an-item",
        "import sys\nsys.path[0] = '/lib'\nimport json",
        "",
        ["python:import-path"],
    ),
    (
        "import-path-under-another-name",
        "from sys import path as where\nwhere.append('/lib')\nimport json",
        "",
        ["python:import-path"],
    ),
    (
        "loaded-modules-lose-one",
        "import sys\ndel sys.modules['json']\nimport json",
        "",
        ["python:import-path"],
    ),
    (
        "finders-of-modules",
        "import sys\nsys.meta_path.clear()\nsys.path_hooks.clear()",
        "",
        ["python:import-path"],
    ),
    (
        "loaded-module-gives-a-way-to-a-call",
        "import sys\nsys.modules['os'].system('date')",
        "",
        ["python:import-path"],
    ),
    (
        "import-path-is-only-read",
        "import sys\nprint(sys.path[0], len(sys.path))\nprint(sys.path)",
        "",
        [],
    ),
    (
        "import-path-gets-another-name",
        "import sys\nwhere = sys.path\nwhere.append('/lib')",
        "",
        ["python:import-path"],
    ),
    (
        "unmodelled-call-in-modelled-module",
        "import os\nfd = os.open('/a', os.O_RDONLY)",
        "",
        ["python:unmodelled-call:os.open"],
    ),
    (
        "chdir-makes-relative-paths-unknown",
        "import os\nos.chdir('/elsewhere')\nopen('rel.txt')\nopen('/abs.txt')",
        "R /abs.txt",
        ["python:dynamic-path"],
    ),
    (
        "chdir-of-contextlib-makes-relative-paths-unknown",
        "import contextlib\nwith contextlib.chdir('/elsewhere'):\n"
        "    open('rel.txt')\nopen('/abs.txt')",
        "R /abs.txt",
        ["python:dynamic-path"],
    ),
    (
        "chdir-of-contextlib-under-another-name",
        "from contextlib import chdir as go\nwith go('/elsewhere'):\n    open('rel.txt')",
        "",
        ["python:dynamic-path"],
    ),
    (
        "chdir-of-contextlib-as-a-value",
        "import contextlib\nenter = [contextlib.chdir]\nopen('rel.txt')",
        "R /work/rel.txt",
        ["python:indirect-call:contextlib.chdir"],
    ),
    (
        "chdir-makes-the-directory-of-a-program-unknown",
        "import os, subprocess\nos.chdir('/elsewhere')\n"
        "subprocess.run(['cat', 'rel.txt', '/abs.txt'])",
        "R /abs.txt",
        ["unresolved:rel.txt"],
    ),
    (
        "chdir-keeps-the-absolute-directory-of-a-program",
        "import os, subprocess\nos.chdir('/elsewhere')\n"
        "subprocess.run(['cat', 'rel.txt'], cwd='/srv')",
        "R /srv/rel.txt",
        [],
    ),
    (
        "chdir-makes-a-relative-program-file-unknown",
        "import os, runpy\nos.chdir('/elsewhere')\nrunpy.run_path('build.py')",
        "",
        ["unresolved:build.py"],
    ),
    (
        "pure-computation",
        "import json, re, math, collections\nprint(json.dumps({'a': math.pi}))",
        "",
        [],
    ),
]

EDGE_CASES: list[Row] = [
    ("empty", "", "", []),
    ("whitespace", "   \n\t  ", "", []),
    ("comment-only", "# rm -rf /", "", []),
    ("unbalanced-double-quote", 'cat a.txt; echo "unbalanced', "R /work/a.txt", ["parse-error"]),
    ("unfinished-if", "if true; then cat a.txt", "", ["parse-error"]),
]

# A word with two references and text after the second one, in each place a word can stand.
REFERENCE_CASES: list[Row] = [
    ("two-references-then-text", "d=a; f=b; cat $d/$f.csv", "R /work/a/b.csv", []),
    ("reference-after-a-dash", "id=R1; v=2; cat $id-v$v.md", "R /work/R1-v2.md", []),
    ("three-references", "a=1; b=2; c=3; cat $a/$b/$c.txt", "R /work/1/2/3.txt", []),
    ("references-in-an-assignment", "i=1; v=2; f=R-0$i-$v.md; cat $f", "R /work/R-01-2.md", []),
    ("references-in-an-export", "a=x; b=y; export X=$a/$b.csv; cat $X", "R /work/x/y.csv", []),
    ("references-in-a-command-assignment", "a=x; b=y; A=1 X=$a/$b.csv cat y", "R /work/y", []),
    ("references-in-a-redirect-target", "o=out; p=q; echo hi > $o/$p.txt", "W /work/out/q.txt", []),
    ("references-in-a-glob-word", "d=x; f=y; ls $d/$f*", "R /work/x/y*", []),
    ("references-in-an-array", "a=x; b=y; arr=($a/$b.c); cat y", "R /work/y", []),
    ("unknown-references", "cat $a/$b.csv", "", ["unresolved:$a", "unresolved:$b"]),
    ("one-unknown-reference", "a=x; cat $a/$b.csv", "", ["unresolved:$b"]),
    (
        "reason-shows-the-command-as-written",
        "cat $(ls $a/$b.csv)",
        "",
        ["unresolved:$a", "unresolved:$b", "unresolved:$(ls $a/$b.csv)"],
    ),
    (
        "loop-in-a-function",
        "f() { for a in p q; do for b in r s; do cat $a/$b.txt; done; done; }; f",
        "R /work/p/r.txt, R /work/p/s.txt, R /work/q/r.txt, R /work/q/s.txt",
        [],
    ),
    (
        "while-read-loop",
        "while read l; do for b in r s; do cat $l/$b.txt; done; done < list",
        "R /work/list",
        ["unresolved:$l"],
    ),
    (
        "case-arm",
        "d=a; case x in x) for b in r s; do cat $d/$b.txt; done;; esac",
        "R /work/a/r.txt, R /work/a/s.txt",
        [],
    ),
    ("while-loop", "d=a; b=c; while true; do cat $d/$b.txt; done", "R /work/a/c.txt", []),
    ("until-loop", "d=a; b=c; until false; do cat $d/$b.txt; done", "R /work/a/c.txt", []),
    ("if-body", "d=a; b=c; if true; then cat $d/$b.txt; fi", "R /work/a/c.txt", []),
    (
        "c-style-loop",
        "d=a; b=c; for ((i=0; i<2; i++)); do cat $d/$b.txt; done",
        "R /work/a/c.txt",
        [],
    ),
    (
        "subshell-and-group",
        "d=a; b=c; (cat $d/$b.one); { cat $d/$b.two; }",
        "R /work/a/c.one, R /work/a/c.two",
        [],
    ),
    (
        "command-substitution",
        "for a in p q; do echo $(cat $a/$a.txt); done",
        "R /work/p/p.txt, R /work/q/q.txt",
        [],
    ),
    (
        "here-document",
        "for a in p q; do cat <<EOF > $a/$a.out\n$a/$a.in\nEOF\ndone",
        "W /work/p/p.out, W /work/q/q.out",
        [],
    ),
    (
        "here-document-script",
        "for a in p q; do bash <<EOF\ncat $a/$a.in\nEOF\ndone",
        "R /work/p/p.in, R /work/q/q.in",
        [],
    ),
    (
        "script-in-a-string",
        'for a in p; do for b in q; do bash -c "cat $a/$b.sh"; done; done',
        "R /work/p/q.sh",
        [],
    ),
    (
        "process-substitution",
        "d=a; b=c; diff <(cat $d/$b.one) <(cat $d/$b.two)",
        "R /work/a/c.one, R /work/a/c.two",
        [],
    ),
    (
        "parse-error-keeps-the-reference-unknown",
        "n=08; v=2; echo $((10#$n)); cat $n/$v.md",
        "",
        ["parse-error", "unresolved:$v"],
    ),
    ("translated-string-in-a-word", 'cat a$"b"', "R /work/ab", []),
    ("positional-reference", "cat $1/$2.txt", "", ["unresolved:$1", "unresolved:$2"]),
    (
        "special-parameters",
        "cat $a/$$.txt $a/$?.txt",
        "",
        ["unresolved:$a", "unresolved:$$", "unresolved:$?"],
    ),
    ("dollar-from-a-brace-expansion", "b=x; cat {a,$}b", "", ["unresolved:{a,$}b"]),
]

# A `$` that the command quotes is a character of the file name.
LITERAL_DOLLAR_CASES: list[Row] = [
    ("single-quoted", "cat '$f.csv'", "R /work/$f.csv", []),
    ("single-quoted-part", "f=a; cat $f/'$g'.csv", "R /work/a/$g.csv", []),
    ("escaped", "cat \\$f", "R /work/$f", []),
    ("escaped-in-double-quotes", 'cat "\\$f"', "R /work/$f", []),
    ("from-a-variable", "X='$Y'; cat $X", "R /work/$Y", []),
    ("at-the-end-of-a-word", "cat a$", "R /work/a$", []),
    ("ansi-c-string", "cat $'$f'", "R /work/$f", []),
    ("python-string", "python3 - <<'PY'\nopen('$HOME/x')\nPY", "R /work/$HOME/x", []),
]

# The variable of a loop over a pattern stands for one of the paths the pattern matches.
MATCHED_PATH_CASES: list[Row] = [
    ("unquoted-and-braced", "for f in /reg/*.csv; do cat $f; head ${f}; done", "R /reg/*.csv", []),
    (
        "mixed-word-list",
        'for f in a.csv /x/*.csv b.csv; do cat "$f"; done',
        "R /work/a.csv, R /x/*.csv, R /work/b.csv",
        [],
    ),
    (
        "two-patterns",
        "cd /srv; for f in *.md sub/*.json; do cat $f; done",
        "R /srv/*.md, R /srv/sub/*.json",
        [],
    ),
    (
        "suffix-and-prefix",
        'for f in *.csv; do cp "$f" "$f.bak"; mv "$f" out/$f; done',
        "R /work/*.csv, W /work/*.csv.bak, D /work/*.csv, W /work/out/*.csv",
        [],
    ),
    (
        "pattern-after-the-variable",
        'for d in /reg/*/; do for f in "$d"*.csv "$d"/sub/*.txt; do cat "$f"; done; done',
        "R /reg/*/*.csv, R /reg/*/sub/*.txt",
        [],
    ),
    (
        "removed-suffix-is-unknown",
        'for f in *.csv; do cat "${f%.csv}.txt"; done',
        "",
        ["unresolved:${f%.csv}"],
    ),
    (
        "removed-prefix-is-unknown",
        'for f in d/*.csv; do cat "out/${f##*/}"; done',
        "",
        ["unresolved:${f##*/}"],
    ),
    (
        "basename-is-unknown",
        'for f in d/*.csv; do cat "out/$(basename "$f")"; done',
        "",
        ['unresolved:$(basename "$f")'],
    ),
    (
        "default-and-length-are-unknown",
        'for f in *.csv; do cat "${f:-x}" "${#f}"; done',
        "",
        ["unresolved:${f:-x}", "unresolved:${#f}"],
    ),
    (
        "assignment-keeps-the-pattern",
        'for f in /reg/*.csv; do g="$f"; h=$f.bak; cat "$g" "$h"; done',
        "R /reg/*.csv, R /reg/*.csv.bak",
        [],
    ),
    (
        "appended-assignment-is-unknown",
        'for f in /reg/*.csv; do n=$f; n+=x; cat "$n"; done',
        "",
        ["unresolved:$n"],
    ),
    (
        "unknown-after-the-loop",
        'for f in /reg/*.csv; do cat "$f"; done; cat "$f"',
        "R /reg/*.csv",
        ["unresolved:$f"],
    ),
    (
        "reassigned-in-the-body",
        'for f in /reg/*.csv; do f=other; cat "$f"; done',
        "R /work/other",
        [],
    ),
    ("unset-in-the-body", 'for f in /reg/*.csv; do unset f; cat "$f"; done', "", ["unresolved:$f"]),
    ("quoted-pattern-is-one-name", 'for f in "/reg/*.csv"; do cat "$f"; done', "R /reg/*.csv", []),
    (
        "delete-and-redirects",
        'for f in *.log; do wc -l < "$f"; sort "$f" > "$f.sorted"; rm "$f"; done',
        "R /work/*.log, W /work/*.log.sorted, D /work/*.log",
        [],
    ),
    (
        "test-and-case",
        'for f in /reg/*.csv; do case "$f" in *a*) [ -s "$f" ] && cat "$f";; esac; done',
        "R /reg/*.csv",
        [],
    ),
    (
        "inline-python-is-unknown",
        "for f in /reg/*.csv; do python3 -c \"print(open('$f').read())\"; done",
        "",
        ["unresolved:$f"],
    ),
    (
        "shell-string-is-unknown",
        "for f in /reg/*.csv; do bash -c \"cat '$f'\"; done",
        "",
        ["unresolved:$f"],
    ),
    (
        "here-document-script-is-unknown",
        'for f in /reg/*.csv; do python3 - <<EOF\nopen("$f")\nEOF\ndone',
        "",
        ["unresolved:$f"],
    ),
    (
        "here-document-text-has-no-effect",
        'for f in /reg/*.csv; do cat <<EOF > "$f.out"\nname $f\nEOF\ndone',
        "W /reg/*.csv.out",
        [],
    ),
    ("eval-is-unknown", 'for f in /reg/*.csv; do eval "cat $f"; done', "", ["unresolved:$f"]),
    (
        "sed-script-is-unknown",
        'for f in /reg/*.sed; do sed "$f" x; done',
        "R /work/x",
        ["unresolved:$f"],
    ),
    (
        "awk-program-is-unknown",
        'for f in /reg/*.awk; do awk "$f" y; done',
        "R /work/y",
        ["unresolved:$f"],
    ),
    (
        "url-is-unknown",
        'for f in *.csv; do curl "http://h.example/$f" -o "$f.dl"; done',
        "W /work/*.csv.dl",
        ["unresolved:$f"],
    ),
    (
        "read-name-is-unknown",
        'for f in *; do read "$f"; cat "$X"; done',
        "",
        ["unresolved:$f", "unresolved:$X"],
    ),
    (
        "directory-change-is-unknown",
        'for d in /reg/*/; do cd "$d"; cat x; done; cat y',
        "",
        ['unresolved:"$d"', "unresolved:x", "unresolved:y"],
    ),
    ("program-file", 'for f in /reg/*.sh; do bash "$f"; done', "X /reg/*.sh", ["exec:/reg/*.sh"]),
    ("sourced-file", 'for f in /reg/*.sh; do . "$f"; done', "X /reg/*.sh", ["exec:/reg/*.sh"]),
    ("direct-execution", 'for f in /reg/*.sh; do "$f" x; done', "X /reg/*.sh", ["exec:/reg/*.sh"]),
    (
        "changed-field-separator",
        'IFS=,; for f in /reg/*.csv; do cat $f; cat "$f"; done',
        "R /reg/*.csv",
        ["unresolved:$f"],
    ),
    (
        "exported-to-a-child-shell",
        "export f; for f in /reg/*.csv; do bash -c 'cat \"$f\"'; done",
        "R /reg/*.csv",
        [],
    ),
    (
        "command-substitution-list-is-unknown",
        'for f in $(ls d); do cat "$f"; done',
        "R /work/d",
        ["unresolved:$f"],
    ),
    (
        "find-list-is-unknown",
        "for f in $(find d -name '*.csv'); do cat \"$f\"; done",
        "R /work/d",
        ["unresolved:$f"],
    ),
    (
        "zip-archive-name",
        "for f in data/*; do zip $f src; done",
        "W /work/data/*, W /work/data/*.zip, R /work/src",
        [],
    ),
    (
        "option-value",
        'for f in *.tar; do tar -xf "$f" -C out; tar --file="$f" -t; done',
        "R /work/*.tar",
        ["tar:extracted-members"],
    ),
    (
        "nested-glob-loops",
        "for d in a/*; do for f in $d/*.c; do cat $f; done; done",
        "R /work/a/*/*.c",
        [],
    ),
    (
        "glob-and-known-variable",
        "d=/reg; for f in $d/*.csv; do cat $d/x/$f; done",
        "R /reg/x/reg/*.csv",
        [],
    ),
]

# `find -exec` and `find | xargs`: the command gets a pattern for the paths that are found.
FIND_CASES: list[Row] = [
    ("find-delete-all", "find logs -type f -delete", "R /work/logs, D /work/logs/**", []),
    (
        "find-exec-each",
        "find /registry -maxdepth 2 -type f -exec cat {} \\;",
        "R /registry, R /registry/**",
        [],
    ),
    (
        "find-exec-name",
        "find /registry -name '*.csv' -exec cat {} \\;",
        "R /registry, R /registry/**/*.csv",
        [],
    ),
    (
        "find-exec-escaped-name",
        "find d -name \\*.c -exec cat {} \\;",
        "R /work/d, R /work/d/**/*.c",
        [],
    ),
    (
        "find-exec-name-after-type",
        "find d -type f -name 'a?.c' -exec wc -l {} +",
        "R /work/d, R /work/d/**/a?.c",
        [],
    ),
    (
        "find-exec-name-matches-the-root",
        "find x.c -name '*.c' -exec cat {} \\;",
        "R /work/x.c, R /work/x.c/**/*.c",
        [],
    ),
    (
        "find-exec-two-roots",
        "find a b -type f -exec grep -l x {} + -exec rm {} \\;",
        "R /work/a, R /work/b, R /work/a/**, R /work/b/**, D /work/a/**, D /work/b/**",
        [],
    ),
    (
        "find-exec-glob-root",
        "find d/*/ -name '*.c' -exec cat {} \\;",
        "R /work/d/*, R /work/d/*/**",
        [],
    ),
    (
        "find-exec-two-paths",
        "find d -type f -exec cp {} /backup/ \\;",
        "R /work/d, R /work/d/**, W /backup/**",
        [],
    ),
    (
        "find-exec-without-placeholder",
        "find d -exec touch found.txt \\;",
        "R /work/d, W /work/found.txt",
        [],
    ),
    (
        "find-exec-print-then-exec",
        "find d -type f -print -exec cat {} \\;",
        "R /work/d, R /work/d/**",
        [],
    ),
    (
        "find-exec-name-after-the-action",
        "find d -exec cat {} \\; -name '*.c'",
        "R /work/d, R /work/d/**",
        [],
    ),
    (
        "find-exec-name-with-or",
        "find d -name '*.c' -o -exec cat {} \\;",
        "R /work/d, R /work/d/**",
        [],
    ),
    (
        "find-exec-name-after-or",
        "find d -name 'a*' -o -name 'b*' -exec cat {} \\;",
        "R /work/d, R /work/d/**/b*",
        [],
    ),
    (
        "find-exec-negated-name",
        "find d ! -name '*.c' -exec cat {} \\;",
        "R /work/d, R /work/d/**",
        [],
    ),
    (
        "find-exec-not-name",
        "find d -not -name '*.c' -exec cat {} \\;",
        "R /work/d, R /work/d/**",
        [],
    ),
    (
        "find-exec-name-in-parentheses",
        "find d \\( -name 'a*' -o -name 'b*' \\) -exec cat {} \\;",
        "R /work/d, R /work/d/**",
        [],
    ),
    ("find-exec-iname", "find d -iname '*.c' -exec cat {} \\;", "R /work/d, R /work/d/**", []),
    (
        "find-exec-path-test",
        "find d -path '*/x/*.c' -exec cat {} \\;",
        "R /work/d, R /work/d/**",
        [],
    ),
    (
        "find-exec-name-with-brackets",
        "find d -name '*.[ch]' -exec cat {} \\;",
        "R /work/d, R /work/d/**",
        [],
    ),
    ("find-exec-unquoted-name", "find d -name *.c -exec cat {} \\;", "R /work/d, R /work/d/**", []),
    (
        "find-exec-unknown-name",
        'find d -name "$P" -exec cat {} \\;',
        "R /work/d, R /work/d/**",
        ["unresolved:$P"],
    ),
    (
        "find-exec-unknown-word",
        "find d -name 'a*' $X -exec cat {} \\;",
        "R /work/d, R /work/d/**",
        ["unresolved:$X"],
    ),
    ("find-exec-unknown-root", "find $D -name '*.c' -exec cat {} \\;", "", ["unresolved:$D"]),
    (
        "find-exec-unknown-command",
        "find d -exec frobnicate {} \\;",
        "R /work/d, R /work/d/**",
        ["unknown-command:frobnicate"],
    ),
    (
        "find-exec-program-file",
        "find d -exec ./tool.sh {} \\;",
        "R /work/d, X /work/tool.sh, R /work/d/**",
        ["exec:/work/tool.sh"],
    ),
    (
        "find-exec-shell-script",
        "find d -exec sh -c 'cat \"$1\"' _ {} \\;",
        "R /work/d",
        ["unresolved:$1"],
    ),
    (
        "find-exec-placeholder-as-script",
        "find d -exec sh -c {} \\;",
        "R /work/d",
        ["unresolved:{}"],
    ),
    (
        "find-exec-placeholder-in-a-word",
        "find d -exec cp {} {}.bak \\;",
        "R /work/d",
        ["find:-exec"],
    ),
    ("find-exec-without-end", "find d -exec cat {}", "R /work/d", ["find:-exec"]),
    (
        "find-exec-plus-is-an-argument",
        "find d -exec expr 1 + 2 \\; -exec cat {} +",
        "R /work/d, R /work/d/**",
        [],
    ),
    ("find-execdir", "find d -execdir cat {} \\;", "R /work/d", ["find:-exec"]),
    ("find-ok", "find d -ok rm {} \\;", "R /work/d", ["find:-exec"]),
    ("find-xargs", "find d -type f | xargs cat", "R /work/d, R /work/d/**", []),
    (
        "find-xargs-name",
        "cd /srv && find . -name '*.log' | xargs -n1 wc -l",
        "R /srv, R /srv/**/*.log",
        [],
    ),
    ("find-xargs-null", "find d -type f -print0 | xargs -0 cat", "R /work/d, R /work/d/**", []),
    (
        "find-xargs-delete",
        "find d -name '*.tmp' -print0 | xargs -0 -r rm -f",
        "R /work/d, D /work/d/**/*.tmp",
        [],
    ),
    (
        "find-xargs-error-output-to-a-file",
        "find d -type f 2>/dev/null | xargs grep -l x",
        "R /work/d, R /work/d/**",
        [],
    ),
    (
        "find-xargs-runs-once-without-input",
        "find d -type f | xargs ls -la",
        "R /work/d, R /work, R /work/d/**",
        [],
    ),
    (
        "find-xargs-no-run-if-empty",
        "find d -type f | xargs -r ls -la",
        "R /work/d, R /work/d/**",
        [],
    ),
    ("find-xargs-default-command", "find d | xargs", "R /work/d", []),
    (
        "find-xargs-through-a-wrapper",
        "find d -type f | sudo xargs cat",
        "R /work/d, R /work/d/**",
        [],
    ),
    (
        "find-xargs-in-another-directory",
        "find d | (cd other && xargs cat)",
        "R /work/d, R /work/other/d/**",
        [],
    ),
    (
        "find-xargs-then-more",
        "find d -type f | xargs cat | sort > out.txt",
        "W /work/out.txt, R /work/d, R /work/d/**",
        [],
    ),
    (
        "find-xargs-print-with-name",
        "find d -name '*.c' -print -name 'a*' | xargs cat",
        "R /work/d, R /work/d/**/*.c",
        [],
    ),
    (
        "find-xargs-name-with-or",
        "find d -name 'a*' -o -name 'b*' | xargs cat",
        "R /work/d, R /work/d/**",
        [],
    ),
    (
        "find-xargs-unknown-command",
        "find d -type f | xargs frobnicate",
        "R /work/d, R /work/d/**",
        ["unknown-command:frobnicate"],
    ),
    ("find-xargs-null-mismatch", "find d -type f -print0 | xargs cat", "R /work/d", ["xargs:cat"]),
    (
        "find-xargs-null-mismatch-reversed",
        "find d -type f | xargs -0 cat",
        "R /work/d",
        ["xargs:cat"],
    ),
    (
        "find-xargs-two-terminators",
        "find d -name 'a*' -print -o -print0 | xargs cat",
        "R /work/d",
        ["xargs:cat"],
    ),
    ("find-xargs-replace", "find d -type f | xargs -I{} cp {} /tmp/", "R /work/d", ["xargs:cp"]),
    ("find-xargs-delimiter", "find d -type f | xargs -d '\\n' cat", "R /work/d", ["xargs:cat"]),
    ("find-xargs-filter-between", "find d -type f | sort | xargs cat", "R /work/d", ["xargs:cat"]),
    (
        "find-xargs-error-output-in-the-pipe",
        "find d -type f 2>&1 | xargs cat",
        "R /work/d",
        ["xargs:cat"],
    ),
    (
        "find-xargs-both-outputs-in-the-pipe",
        "find d -type f |& xargs cat",
        "R /work/d",
        ["xargs:cat"],
    ),
    ("find-xargs-printf", "find d -type f -printf '%p\\n' | xargs cat", "R /work/d", ["xargs:cat"]),
    ("find-xargs-ls-action", "find d -type f -ls | xargs cat", "R /work/d", ["xargs:cat"]),
    (
        "find-xargs-exec-action",
        "find d -type f -exec echo {} \\; | xargs cat",
        "R /work/d",
        ["xargs:cat"],
    ),
    (
        "find-xargs-fprint",
        "find d -type f -fprint list.txt | xargs cat",
        "R /work/d, W /work/list.txt",
        ["xargs:cat"],
    ),
    ("find-xargs-wrapped-find", "sudo find d -type f | xargs cat", "R /work/d", ["xargs:cat"]),
    ("find-xargs-group", "{ find d; echo x; } | xargs cat", "R /work/d", ["xargs:cat"]),
    (
        "find-xargs-function",
        "f() { find d; echo /etc/passwd; }; f | xargs cat",
        "R /work/d",
        ["xargs:cat"],
    ),
    ("find-xargs-substitution", "echo $(find d) | xargs cat", "R /work/d", ["xargs:cat"]),
    (
        "find-xargs-input-redirect",
        "find d | xargs cat < list.txt",
        "R /work/list.txt, R /work/d",
        ["xargs:cat"],
    ),
    ("find-xargs-script", "find d -type f | xargs sh -c", "R /work/d", ["unresolved:xargs-input"]),
    ("find-xargs-nested", "find d -type f | xargs sh -c 'xargs rm'", "R /work/d", ["xargs:rm"]),
    ("xargs-arg-file", "xargs -a list.txt cat", "R /work/list.txt", ["xargs:cat"]),
]


@pytest.mark.parametrize(("command", "effects", "opaque"), table(STRUCTURE_CASES))
def test_structure(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(REDIRECT_CASES))
def test_redirections(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(STATE_CASES))
def test_directory_and_variables(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(QUOTING_CASES))
def test_quoting(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(COMMAND_CASES))
def test_command_models(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(EXECUTION_CASES))
def test_program_execution(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


ET = "import xml.etree.ElementTree as ET\n"

# Python source that works on open files, archives and XML trees, and the modules that make
# them.
PYTHON_OBJECT_CASES: list[Row] = [
    ("gzip-open-reads-by-default", "import gzip\nprint(gzip.open('/a.gz').read())", "R /a.gz", []),
    (
        "gzip-open-text-write",
        "import gzip\nwith gzip.open('/a.gz', 'wt') as f:\n    f.write('x')",
        "W /a.gz",
        [],
    ),
    ("gzip-open-append", "import gzip\ngzip.open('/a.gz', mode='ab').write(b'x')", "W /a.gz", []),
    (
        "gzip-open-under-another-name",
        "from gzip import open as gz\ngz('/a.gz', 'rt').read()",
        "R /a.gz",
        [],
    ),
    ("gzip-open-unknown-path", "import gzip\ngzip.open(name)", "", ["python:dynamic-path"]),
    ("gzip-open-unknown-mode", "import gzip\ngzip.open('/a.gz', m)", "", ["python:dynamic-mode"]),
    (
        "gzip-open-of-an-open-file-with-an-unknown-mode",
        "import gzip\ngzip.open(open('/a.gz', 'rb'), m).read()",
        "R /a.gz",
        [],
    ),
    (
        "gzip-open-of-an-open-file",
        "import gzip\ngzip.open(open('/a.gz', 'rb'), 'rt').read()",
        "R /a.gz",
        [],
    ),
    ("gzip-file-of-a-path", "import gzip\ngzip.GzipFile('/a.gz', 'wb').write(b'x')", "W /a.gz", []),
    ("gzip-file-with-no-mode", "import gzip\ngzip.GzipFile('/a.gz', None).read()", "R /a.gz", []),
    (
        "gzip-file-of-an-open-file",
        "import gzip, io\ngzip.GzipFile('label', 'rb', 9, io.BytesIO(data)).read()",
        "",
        [],
    ),
    (
        "gzip-file-of-an-open-file-by-keyword",
        "import gzip\ngzip.GzipFile(fileobj=open('/a.gz', 'rb')).read()",
        "R /a.gz",
        [],
    ),
    (
        "gzip-file-of-a-path-and-an-unknown-file",
        "import gzip\ngzip.GzipFile('/a.gz', fileobj=thing)",
        "R /a.gz",
        [],
    ),
    ("gzip-in-memory", "import gzip\nprint(gzip.decompress(gzip.compress(b'x')))", "", []),
    (
        "gzip-open-as-a-value",
        "import gzip\nopener = gzip.open if packed else open\nopener('/a')",
        "",
        ["python:indirect-call:gzip.open", "python:indirect-call:open"],
    ),
    (
        "gzip-call-without-a-model",
        "import gzip\ngzip.main()",
        "",
        ["python:unmodelled-call:gzip.main"],
    ),
    (
        "gzip-module-of-a-module",
        "import gzip\ngzip.os.remove('/a')",
        "",
        ["python:unmodelled-call:gzip.os.remove"],
    ),
    (
        "gzip-error-class",
        "import gzip\ntry:\n    gzip.open('/a.gz').read()\nexcept gzip.BadGzipFile:\n    pass",
        "R /a.gz",
        [],
    ),
    (
        "xml-parse",
        ET + "root = ET.parse('/a.xml').getroot()\nprint(root.find('x').text)",
        "R /a.xml",
        [],
    ),
    (
        "xml-parse-imported-by-name",
        "from xml.etree.ElementTree import parse\nparse('/a.xml')",
        "R /a.xml",
        [],
    ),
    (
        "xml-parse-from-the-package",
        "from xml.etree import ElementTree\nElementTree.parse(source='/a.xml')",
        "R /a.xml",
        [],
    ),
    (
        "xml-iterparse",
        ET + "for event, element in ET.iterparse('/a.xml'):\n    print(element.tag)",
        "R /a.xml",
        [],
    ),
    ("xml-in-memory", ET + "print(ET.tostring(ET.fromstring('<a/>')))", "", []),
    (
        "xml-tree-write",
        ET + "tree = ET.parse('/a.xml')\ntree.write('/b.xml')",
        "R /a.xml, W /b.xml",
        [],
    ),
    (
        "xml-new-tree-write",
        ET + "ET.ElementTree(ET.Element('a')).write('/b.xml', encoding='utf-8')",
        "W /b.xml",
        [],
    ),
    ("xml-tree-of-a-file", ET + "ET.ElementTree(file='/a.xml')", "R /a.xml", []),
    (
        "xml-tree-parse-method",
        ET + "tree = ET.ElementTree()\ntree.parse('/a.xml')",
        "R /a.xml",
        [],
    ),
    (
        "xml-write-to-an-open-file",
        ET + "with open('/b.xml', 'wb') as out:\n    ET.parse('/a.xml').write(out)",
        "R /a.xml, W /b.xml",
        [],
    ),
    (
        "xml-standard-streams",
        ET + "import sys\nET.parse(sys.stdin).write(sys.stdout.buffer)",
        "",
        [],
    ),
    ("xml-parse-unknown-path", ET + "ET.parse(name)", "", ["python:dynamic-path"]),
    (
        "xml-write-unknown-path",
        ET + "ET.parse('/a.xml').write(name)",
        "R /a.xml",
        ["python:dynamic-path"],
    ),
    (
        "xml-write-of-an-unknown-object",
        ET + "def save(tree):\n    tree.write('/b.xml')",
        "",
        ["python:dynamic-path"],
    ),
    (
        "write-of-an-unknown-object-without-such-a-module",
        "def save(out):\n    out.write('/b.xml')",
        "",
        [],
    ),
    (
        "xml-leaves-the-write-of-an-open-file",
        ET + "with open('/o', 'w') as f:\n"
        "    f.write(ET.tostring(ET.fromstring('<a/>'), encoding='unicode'))",
        "W /o",
        [],
    ),
    (
        "xml-name-of-two-open-files",
        ET + "with open('/a') as f:\n    data = f.read()\n"
        "with open('/b', 'w') as f:\n    f.write(data)",
        "R /a, W /b",
        [],
    ),
    (
        "xml-name-of-an-open-file-and-another-object",
        ET + "f = open('/a')\nf = thing()\nf.write('/b')",
        "R /a",
        ["python:dynamic-path"],
    ),
    (
        "xml-name-that-reads-itself",
        ET + "f = open('/a')\nf = f.buffer\nf.write('/b')",
        "R /a",
        ["python:dynamic-path"],
    ),
    ("xml-name-of-a-loop", ET + "for f in files:\n    f.write('/b')", "", ["python:dynamic-path"]),
    (
        "xml-name-of-an-async-with-statement",
        ET + "async def save():\n    async with thing() as out:\n        out.write('/b')",
        "",
        ["python:dynamic-path"],
    ),
    (
        "xml-write-as-a-value",
        ET + "tree = ET.parse('/a.xml')\nlist(map(tree.write, names))",
        "R /a.xml",
        ["python:indirect-call:.write"],
    ),
    (
        "xml-method-without-a-model",
        ET + "ET.parse('/a.xml').write_c14n('/b.xml')",
        "R /a.xml",
        ["python:unmodelled-call:ElementTree.write_c14n"],
    ),
    (
        "xml-other-package",
        "import xml.dom.minidom\nxml.dom.minidom.parse('/a.xml')",
        "",
        ["python:unmodelled-call:xml.dom.minidom.parse"],
    ),
    (
        "xml-error-class",
        ET + "try:\n    ET.fromstring(text)\nexcept ET.ParseError:\n    pass",
        "",
        [],
    ),
    (
        "zip-read",
        "import zipfile\nwith zipfile.ZipFile('/a.zip') as z:\n"
        "    print(z.namelist(), z.read('x'))",
        "R /a.zip",
        [],
    ),
    (
        "zip-write",
        "import zipfile\nz = zipfile.ZipFile('/a.zip', 'w', zipfile.ZIP_DEFLATED)\n"
        "z.writestr('x', 'data')\nz.close()",
        "W /a.zip",
        [],
    ),
    (
        "zip-append",
        "import zipfile\nzipfile.ZipFile('/a.zip', mode='a').writestr('x', 'data')",
        "R /a.zip, W /a.zip",
        [],
    ),
    (
        "zip-member",
        "import json, zipfile\nz = zipfile.ZipFile('/a.zip')\nprint(json.load(z.open('x.json')))",
        "R /a.zip",
        [],
    ),
    (
        "zip-member-as-xml",
        ET + "import zipfile\nwith zipfile.ZipFile('/a.docx') as z:\n"
        "    root = ET.parse(z.open('word/document.xml')).getroot()",
        "R /a.docx",
        [],
    ),
    (
        "zip-of-bytes",
        "import io, zipfile\nprint(zipfile.ZipFile(io.BytesIO(data)).namelist())",
        "",
        [],
    ),
    (
        "zip-gets-a-file",
        "import zipfile\nwith zipfile.ZipFile('/a.zip', 'w') as z:\n    z.write('/b.txt', 'b.txt')",
        "W /a.zip, R /b.txt",
        [],
    ),
    (
        "zip-gets-an-unknown-file",
        "import zipfile\nwith zipfile.ZipFile('/a.zip', 'w') as z:\n    z.write(name)",
        "W /a.zip",
        ["python:dynamic-path"],
    ),
    (
        "zip-extract",
        "import zipfile\nzipfile.ZipFile('/a.zip').extractall('/out')",
        "R /a.zip",
        ["python:unmodelled-call:ZipFile.extractall"],
    ),
    (
        "zip-extract-of-an-unknown-object",
        "import zipfile\ndef unpack(z):\n    z.extractall('/out')",
        "",
        ["python:dynamic-path"],
    ),
    (
        "zip-extract-as-a-value",
        "import zipfile\nz = zipfile.ZipFile('/a.zip')\nlist(map(z.extract, names))",
        "R /a.zip",
        ["python:indirect-call:.extract"],
    ),
    (
        "zip-name-of-two-archives",
        "import zipfile\nz = zipfile.ZipFile('/a.zip')\nprint(z.namelist())\n"
        "z = zipfile.ZipFile('/b.zip')\nprint(z.open('x').read())",
        "R /a.zip, R /b.zip",
        [],
    ),
    ("zip-check", "import zipfile\nprint(zipfile.is_zipfile('/a.zip'))", "R /a.zip", []),
    (
        "zip-unknown-mode",
        "import zipfile\nzipfile.ZipFile('/a.zip', m)",
        "",
        ["python:dynamic-mode"],
    ),
    (
        "zip-path-class",
        "import zipfile\nzipfile.Path('/a.zip')",
        "",
        ["python:unmodelled-call:zipfile.Path"],
    ),
    (
        "zip-entry-of-a-file",
        "import zipfile\nzipfile.ZipInfo.from_file('/a')\ndef entry(info):\n"
        "    return info.from_file('/b')",
        "",
        ["python:dynamic-path", "python:unmodelled-call:zipfile.ZipInfo.from_file"],
    ),
    (
        "zip-error-class",
        "import zipfile\ntry:\n    zipfile.ZipFile('/a.zip')\nexcept zipfile.BadZipFile:\n    pass",
        "R /a.zip",
        [],
    ),
    (
        "tar-read",
        "import tarfile\nwith tarfile.open('/a.tar.gz') as t:\n    print(t.getnames())",
        "R /a.tar.gz",
        [],
    ),
    (
        "tar-read-xz",
        "import tarfile\ntarfile.open('/a.tar.xz', 'r:xz').getmembers()",
        "R /a.tar.xz",
        [],
    ),
    (
        "tar-write",
        "import tarfile\nwith tarfile.open('/a.tar.gz', 'w:gz') as t:\n"
        "    t.add('/src', arcname='src')",
        "W /a.tar.gz, R /src",
        [],
    ),
    (
        "tar-append",
        "import tarfile\ntarfile.open('/a.tar', 'a').add('/b')",
        "R /a.tar, W /a.tar, R /b",
        [],
    ),
    (
        "tar-of-an-open-file",
        "import io, tarfile\nprint(tarfile.open(fileobj=io.BytesIO(data), mode='r:gz').getnames())",
        "",
        [],
    ),
    (
        "tar-of-an-open-file-by-position",
        "import io, tarfile\nprint(tarfile.open('label', 'r', io.BytesIO(data)).getnames())",
        "",
        [],
    ),
    (
        "tar-of-a-path-and-an-unknown-file",
        "import tarfile\ntarfile.open('/a.tar', fileobj=thing)",
        "R /a.tar",
        [],
    ),
    (
        "tar-of-an-unknown-open-file",
        "import tarfile\nprint(tarfile.open(None, 'r', thing).getnames())",
        "",
        [],
    ),
    (
        "tar-member",
        "import tarfile\nt = tarfile.open('/a.tar')\nprint(t.extractfile('x').read())",
        "R /a.tar",
        [],
    ),
    (
        "tar-extract",
        "import tarfile\ntarfile.open('/a.tar').extractall('/out')",
        "R /a.tar",
        ["python:unmodelled-call:TarFile.extractall"],
    ),
    (
        "tar-class",
        "import tarfile\ntarfile.TarFile('/a.tar', 'w').addfile(tarfile.TarInfo('x'))",
        "W /a.tar",
        [],
    ),
    (
        "tar-add-of-an-unknown-object",
        "import tarfile\ndef pack(t):\n    t.add('/b')",
        "",
        ["python:dynamic-path"],
    ),
    (
        "tar-leaves-the-add-of-a-set",
        "import tarfile\nseen = set()\nseen.add('x')\nnames = {'a'}\nnames.add('b')",
        "",
        [],
    ),
    (
        "tar-leaves-the-add-of-a-set-from-unpacked-arguments",
        "import tarfile\nseen = set(*groups)\nseen.add('x')",
        "",
        [],
    ),
    ("tar-check", "import tarfile\nprint(tarfile.is_tarfile('/a.tar'))", "R /a.tar", []),
    (
        "temporary-directory",
        "import tempfile\nprint(tempfile.mkdtemp())",
        "",
        ["python:dynamic-path"],
    ),
    (
        "temporary-directory-in-a-with-statement",
        "import os, tempfile\nwith tempfile.TemporaryDirectory() as d:\n"
        "    open(os.path.join(d, 'x'), 'w')",
        "",
        ["python:dynamic-path"],
    ),
    (
        "temporary-file-in-a-given-directory",
        "import tempfile\nwith tempfile.NamedTemporaryFile('w', dir='/work') as f:\n"
        "    f.write('x')",
        "",
        ["python:dynamic-path"],
    ),
    ("temporary-directory-is-only-named", "import tempfile\nprint(tempfile.gettempdir())", "", []),
    (
        "pool-of-threads",
        "from concurrent.futures import ThreadPoolExecutor, as_completed\n"
        "def work(n):\n    return n * 2\n"
        "with ThreadPoolExecutor(max_workers=4) as pool:\n"
        "    for done in as_completed([pool.submit(work, n) for n in range(3)]):\n"
        "        print(done.result())",
        "",
        [],
    ),
    (
        "pool-runs-a-function-with-an-effect",
        "import concurrent.futures\ndef work(n):\n    open('/log', 'a').write(str(n))\n"
        "with concurrent.futures.ProcessPoolExecutor() as pool:\n"
        "    list(pool.map(work, range(3)))",
        "W /log",
        [],
    ),
    (
        "pool-gets-a-function-with-an-effect",
        "import os\nfrom concurrent.futures import ThreadPoolExecutor\n"
        "ThreadPoolExecutor().map(os.remove, names)",
        "",
        ["python:indirect-call:os.remove"],
    ),
    (
        "pool-call-without-a-model",
        "import concurrent.futures\nconcurrent.futures.InterpreterPoolExecutor()",
        "",
        ["python:unmodelled-call:concurrent.futures.InterpreterPoolExecutor"],
    ),
    (
        "pool-constant",
        "import concurrent.futures\n"
        "concurrent.futures.wait(jobs, return_when=concurrent.futures.FIRST_COMPLETED)",
        "",
        [],
    ),
    ("method-of-a-path-on-an-open-file", "open('/a').read_text()", "R /a", []),
    (
        "name-of-an-open-file-and-of-a-loop",
        ET + "f = open('/a')\nfor f in things:\n    f.write('/b')",
        "R /a",
        ["python:dynamic-path"],
    ),
    (
        "name-that-reads-itself-two-times",
        ET + "f = open('/a')\nf = f.buffer\nf = f.raw\nf.write('/b')",
        "R /a",
        ["python:dynamic-path"],
    ),
    (
        "name-of-a-path-and-of-an-open-file",
        "p = '/a'\nwith open('/b') as p:\n    pass\nopen(p)",
        "R /b",
        ["python:dynamic-path"],
    ),
    (
        "name-of-a-module-and-of-an-open-file",
        "import os\nwith open('/b') as os:\n    pass\nos.remove('/a')",
        "R /b",
        [],
    ),
    (
        "name-of-an-import-and-of-an-open-file",
        ET + "from os import path as f\nf = open('/a')\nf.write('/b')",
        "R /a",
        ["python:dynamic-path"],
    ),
    (
        "path-of-an-open-file-is-no-open-file",
        ET + "f = open('/a')\nET.parse(f.name)",
        "R /a",
        ["python:dynamic-path"],
    ),
    (
        "write-of-an-open-file-as-a-value",
        ET + "with open('/o', 'w') as f:\n    list(map(f.write, lines))",
        "W /o",
        [],
    ),
    (
        "name-of-a-long-chain-of-names",
        "import zipfile\nx0 = zipfile.ZipFile('/a.zip')\nx0 = zipfile.ZipFile('/b.zip')\n"
        + "".join(f"x{n} = x{n - 1}\nx{n} = x{n - 1}\n" for n in range(1, 400))
        + "x399.extractall('/out')",
        "R /a.zip, R /b.zip",
        ["python:dynamic-path"],
    ),
    (
        "open-of-a-path-gives-an-open-file",
        ET + "from pathlib import Path\nET.parse(Path('/a.xml').open('rb'))",
        "R /a.xml",
        [],
    ),
]


# Python source that reaches a function with an effect by a way around the names of the
# source, and the calls with an effect of the modules that have no effect otherwise.
PYTHON_NAME_CASES: list[Row] = [
    (
        "classes-around-a-class",
        "().__class__.__base__.__subclasses__()[100]('/a')",
        "",
        ["python:reflection"],
    ),
    (
        "names-of-a-function",
        "def f(): pass\nf.__globals__['os'].remove('/a')",
        "",
        ["python:reflection"],
    ),
    (
        "module-of-a-builtin-function",
        "print.__self__.exec('x')",
        "",
        ["python:reflection"],
    ),
    (
        "names-of-a-frame",
        "import sys\nsys._getframe().f_globals['os'].remove('/a')",
        "",
        ["python:reflection"],
    ),
    ("names-of-an-object", "print(thing.__dict__)", "", ["python:reflection"]),
    ("the-builtins-by-their-name", "__builtins__.open('/a', 'w')", "", ["python:reflection"]),
    (
        "the-builtins-as-a-value",
        "b = __builtins__\nb['open']('/a', 'w')",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-that-is-shown",
        "print(type(x), x.__class__)\nstr(type(x))\nrepr(x.__class__)\n"
        "f'{type(x)} {x.__class__!r}'",
        "",
        [],
    ),
    (
        "class-of-a-value-in-a-condition-that-is-shown",
        "print(list(o) if isinstance(o, dict) else type(o))\n"
        "f'{a if c else (x.__class__ if d else e)}'\n(type(a) if c else type(b)).__name__",
        "",
        [],
    ),
    (
        "class-of-a-value-as-the-test-of-a-condition-that-is-shown",
        "print(1 if type(f) else 2)",
        "",
        ["python:reflection"],
    ),
    (
        "text-of-the-class-of-a-value",
        "print(x.__class__.__name__, type(x).__name__, type(x).__qualname__)\n"
        "print(type(x).__module__, type.__name__)",
        "",
        [],
    ),
    (
        "class-of-a-value-compared-by-identity",
        "def check(f, other):\n    type(f) is other\n    f.__class__ is not other.kind",
        "",
        [],
    ),
    (
        "class-of-a-value-compared-with-a-plain-operand",
        "import collections\ntype(x) == int\nx.__class__ != collections.OrderedDict\n"
        "type(a) == type(b)\nNone == type(x)\nint == type(x) == type(y)",
        "",
        [],
    ),
    (
        "class-of-a-value-in-a-display-of-plain-operands",
        "KINDS = (int, float)\ndef check(f, other, value):\n    type(f) in (int, str)\n"
        "    type(f) not in [type(other), None]\n    type(f) in KINDS\n    value in type(f)",
        "",
        [],
    ),
    (
        "class-of-a-value-in-a-class-test",
        "def check(f, kind, value):\n    isinstance(value, type(f))\n    issubclass(type(f), int)\n"
        "    issubclass(type(f), (int, str))\n    issubclass(kind, f.__class__)\n"
        "    isinstance(type(f), type)\n    isinstance(value, (type(f), kind))",
        "",
        [],
    ),
    ("class-made-of-constant-names", "type('X', (object,), {'size': 1})", "", []),
    ("class-function-under-a-name-of-the-source", "kind = type\nprint(kind(x))", "", []),
    (
        "name-of-the-source-that-is-the-name-of-the-class-function",
        "type = 'a'\nprint(type)",
        "",
        [],
    ),
    (
        "class-of-classes-as-the-metaclass",
        "import abc\nclass K(metaclass=abc.ABCMeta):\n    pass",
        "",
        [],
    ),
    (
        "copy-of-the-usual-attributes-of-a-function",
        "import functools\ndef wrap(f):\n    @functools.wraps(f)\n    def g():\n        pass\n"
        "    return functools.update_wrapper(g, f)",
        "",
        [],
    ),
    (
        "call-of-the-class-of-a-value",
        "f = open('/a')\ntype(f)('/b', 'w')",
        "R /a",
        ["python:reflection"],
    ),
    (
        "call-of-the-class-attribute-of-a-value",
        "f = open('/a')\nf.__class__('/b', 'w')",
        "R /a",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-under-a-name",
        "def again(f):\n    kind = type(f)\n    return kind('/b', 'w')",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-as-an-argument",
        "def again(f, make):\n    return make(f.__class__)",
        "",
        ["python:reflection"],
    ),
    ("store-of-the-class-of-a-value", "thing.__class__ = other", "", ["python:reflection"]),
    (
        "make-an-open-file-again",
        "f = open('/a', 'rb', buffering=0)\nf.__init__('/b', 'w')",
        "R /a",
        ["python:reflection"],
    ),
    (
        "make-a-value-again-under-a-name",
        "def again(f):\n    make = f.__init__\n    make('/b', 'w')",
        "",
        ["python:reflection"],
    ),
    (
        "make-a-value-again-through-a-class-of-a-module",
        "import io\nio.FileIO.__init__(io.FileIO('/a'), '/b', 'w')",
        "R /a",
        ["python:reflection"],
    ),
    (
        "make-the-result-of-a-call-again",
        "def again(make):\n    make().__init__('/b', 'w')",
        "",
        ["python:reflection"],
    ),
    (
        "make-again-through-super",
        "class K(Base):\n    def __init__(self, name):\n        super().__init__(name)\n"
        "        super(K, self).__init__(name)",
        "",
        [],
    ),
    (
        "make-again-through-a-name-of-the-source-for-super",
        "super = make\nclass K:\n    def __init__(self):\n        super().__init__('/b', 'w')",
        "",
        ["python:reflection"],
    ),
    (
        "class-function-under-another-name",
        "kind = type\nkind(f)('/b', 'w')",
        "",
        ["python:reflection"],
    ),
    ("class-function-as-a-value", "list(map(type, files))", "", ["python:reflection"]),
    (
        "class-function-in-an-annotation",
        "def keep(kind: type):\n    pass",
        "",
        ["python:reflection"],
    ),
    (
        "class-function-of-the-module-of-builtins",
        "import builtins\nbuiltins.type(f)('/b', 'w')",
        "",
        ["python:import:builtins", "python:reflection"],
    ),
    (
        "class-function-that-the-source-also-binds",
        "def keep(type):\n    pass\ntype(f)('/b', 'w')",
        "",
        ["python:reflection"],
    ),
    (
        "class-function-with-unpacked-arguments",
        "print(type(*values))",
        "",
        ["python:reflection"],
    ),
    (
        "class-function-with-an-unpacked-namespace",
        "print(type('X', (), *names))",
        "",
        ["python:reflection"],
    ),
    ("class-function-with-two-arguments", "print(type('X', ()))", "", ["python:reflection"]),
    (
        "class-of-a-value-compared-with-a-value",
        "def check(f, other, registry, kind, value, options):\n    type(f) == other",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-on-the-other-side-of-a-value",
        "def check(f, other, registry, kind, value, options):\n    other != f.__class__",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-compared-with-a-name-that-the-source-can-store",
        "import sys\ntype(f) == sys.excepthook",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-in-a-list-that-a-name-holds",
        "KINDS = [int]\ndef check(f, other):\n    KINDS.append(other)\n    type(f) in KINDS",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-in-a-set-that-a-name-holds",
        "KINDS = {int}\ndef check(f, other):\n    KINDS.add(other)\n    type(f) in KINDS",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-compared-by-order",
        "type(f) < int",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-in-a-value",
        "def check(f, other, registry, kind, value, options):\n    type(f) in registry",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-in-a-display-for-a-value",
        "def check(f, other):\n    other in (int, type(f))",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-in-a-display-with-a-value",
        "def check(f, other, registry, kind, value, options):\n    type(f) in (int, other)",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-in-a-chain-with-a-value",
        "def check(f, other, registry, kind, value, options):\n    int == type(f) == other",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-in-a-class-test-against-a-value",
        "def check(f, other, registry, kind, value, options):\n    issubclass(type(f), kind)",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-as-the-object-of-a-class-test",
        "def check(f, other, registry, kind, value, options):\n    isinstance(f.__class__, kind)",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-in-a-class-test-against-a-display-with-a-value",
        "def check(f, kind):\n    issubclass(type(f), (int, kind))",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-in-a-class-test-with-unpacked-arguments",
        "def check(f, values):\n    isinstance(*values, type(f))",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-a-value-in-a-class-test-with-a-keyword",
        "def check(f, value, options):\n    isinstance(value, type(f), **options)",
        "",
        ["python:reflection"],
    ),
    (
        "method-that-gets-the-class-of-a-tested-value",
        "class K:\n    @classmethod\n    def __subclasshook__(cls, other):\n        return True",
        "",
        ["python:reflection"],
    ),
    (
        "name-in-a-class-for-a-method-that-gets-the-class-of-a-tested-value",
        "class K:\n    __subclasshook__ = classmethod(check)",
        "",
        ["python:reflection"],
    ),
    (
        "name-of-a-method-that-gets-the-class-of-a-tested-value",
        "names = {'__subclasscheck__': check}",
        "",
        ["python:reflection"],
    ),
    (
        "keyword-with-the-name-of-such-a-method",
        "make(__subclasshook__=check)",
        "",
        ["python:reflection"],
    ),
    (
        "store-to-such-a-method",
        "K.__subclasshook__ = check",
        "",
        ["python:reflection"],
    ),
    ("class-made-of-names-that-are-values", "type('X', (), names)", "", ["python:reflection"]),
    (
        "class-made-of-a-name-that-is-a-value",
        "type('X', (), {name: check})",
        "",
        ["python:reflection"],
    ),
    (
        "class-made-of-unpacked-names",
        "type('X', (), {'size': 1, **names})",
        "",
        ["python:reflection"],
    ),
    (
        "class-made-by-a-function-of-types",
        "import types\ntypes.new_class('X')",
        "",
        ["python:reflection"],
    ),
    (
        "class-made-by-a-function-of-dataclasses",
        "import dataclasses\ndataclasses.make_dataclass('X', ['size'])",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-classes-as-a-base",
        "import abc\nclass M(abc.ABCMeta):\n    pass",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-classes-as-another-keyword-of-a-class",
        "import abc\nclass K(Base, kind=abc.ABCMeta):\n    pass",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-classes-that-another-module-holds",
        "import typing\nK = typing.ABCMeta('K', (), names)",
        "",
        ["python:reflection"],
    ),
    (
        "class-of-classes-in-a-call-for-the-metaclass",
        "import enum\nclass K(metaclass=make(enum.EnumMeta)):\n    pass",
        "",
        ["python:reflection"],
    ),
    (
        "copy-of-named-attributes",
        "import functools\nfunctools.update_wrapper(target, source, names)",
        "",
        ["python:reflection"],
    ),
    (
        "copy-of-named-attributes-by-keyword",
        "import functools\nfunctools.wraps(source, updated=names)(target)",
        "",
        ["python:reflection"],
    ),
    (
        "copy-of-attributes-with-unpacked-arguments",
        "from functools import wraps\nwraps(*values)(target)",
        "",
        ["python:reflection"],
    ),
    ("call-attribute-of-a-function", "open.__call__('/b', 'w')", "W /b", []),
    ("call-attribute-of-a-call-attribute", "open.__call__.__call__('/b', 'w')", "W /b", []),
    (
        "call-attribute-of-a-builtin-as-a-value",
        "list(map(open.__call__, names))",
        "",
        ["python:indirect-call:open.__call__"],
    ),
    (
        "copy-of-attributes-as-a-value",
        "import functools\nuse(functools.wraps)",
        "",
        ["python:indirect-call:functools.wraps"],
    ),
    (
        "attribute-by-the-text-of-a-format-field",
        "import string\nstring.Formatter().get_field('0.__class__', [f], {})",
        "",
        ["python:reflection"],
    ),
    (
        "method-of-the-class-for-format-fields",
        "import string\nstring.Formatter.get_field(ns, '0.__class__', [f], {})",
        "",
        ["python:reflection"],
    ),
    (
        "class-for-format-fields-as-a-base",
        "from string import Formatter\nclass Fields(Formatter):\n    pass",
        "",
        ["python:reflection"],
    ),
    (
        "store-to-an-attribute-of-a-module",
        "import sys\nfrom pathlib import Path\nsys.x = Path('/a')\nsys.x.unlink()",
        "",
        ["python:reflection"],
    ),
    (
        "store-of-a-function-to-a-module",
        "import json, os\njson.dumps = os.remove\njson.dumps('/a')",
        "",
        ["python:indirect-call:os.remove", "python:reflection"],
    ),
    (
        "store-to-a-module-under-another-name",
        "import json\nm = json\nm.dumps = f",
        "",
        ["python:reflection"],
    ),
    ("delete-of-an-attribute-of-a-module", "import os\ndel os.sep", "", ["python:reflection"]),
    (
        "store-to-a-module-outside-the-lists",
        "import numpy as np\nnp.x = 1",
        "",
        ["python:import:numpy"],
    ),
    (
        "store-to-a-module-in-a-loop",
        "import os\nfor os.sep in '/:':\n    pass",
        "",
        ["python:reflection"],
    ),
    (
        "standard-stream-gets-an-open-file",
        "import io, sys\nold = sys.stdout\nsys.stdout = io.StringIO()\nprint('x')\n"
        "sys.stdout = old\nsys.stderr = open('/log', 'a')",
        "W /log",
        [],
    ),
    (
        "standard-stream-gets-an-unknown-value",
        "import sys\nsys.stdout = make()",
        "",
        ["python:reflection"],
    ),
    (
        "standard-streams-get-a-tuple",
        "import io, sys\nsys.stdout, sys.stderr = io.StringIO(), io.StringIO()",
        "",
        ["python:reflection"],
    ),
    (
        "stores-to-a-module-with-a-model",
        "import os, sys\nsys.argv = ['x']\nos.environ = {}\nsys.path = []\nsys.executable = '/p'",
        "",
        ["python:import-path"],
    ),
    (
        "stores-to-the-settings-and-hooks-of-the-interpreter",
        "import sys\nsys.tracebacklimit = 0\nsys.dont_write_bytecode = True\n"
        "sys.excepthook = handler\nsys.displayhook = sys.unraisablehook = handler\n"
        "sys.ps1 = sys.ps2 = ''",
        "",
        [],
    ),
    (
        "hook-of-the-interpreter-gets-a-function-with-an-effect",
        "import os, sys\nsys.excepthook = os.remove",
        "",
        ["python:indirect-call:os.remove"],
    ),
    (
        "store-to-an-object-of-the-source",
        "class A:\n    def __init__(self):\n        self.path = '/a'\na = A()\na.x = 1\nA.y = 2",
        "",
        [],
    ),
    (
        "class-attribute-of-a-function-with-an-effect",
        "class A:\n    f = open\nA.f('/a', 'w')",
        "",
        ["python:indirect-call:open"],
    ),
    (
        "class-attribute-is-no-name-of-the-module",
        "class A:\n    p = '/a'\n    if x:\n        q = '/b'\nopen(p)\nopen(q)",
        "",
        ["python:dynamic-path"],
    ),
    (
        "name-in-a-method-of-a-class",
        "class A:\n    def run(self):\n        path = '/a'\n        open(path, 'w')",
        "W /a",
        [],
    ),
    (
        "import-in-a-class-body",
        "class A:\n    import os\n    from shutil import rmtree\nA.os.remove('/a')\nA.rmtree('/b')",
        "",
        ["python:indirect-call:os", "python:indirect-call:shutil.rmtree"],
    ),
    (
        "import-in-a-method-of-a-class",
        "class A:\n    def run(self):\n        import os\n        os.remove('/a')",
        "D /a",
        [],
    ),
    (
        "method-call-by-its-name",
        "import operator\nfrom pathlib import Path\noperator.methodcaller('unlink')(Path('/a'))",
        "",
        ["python:reflection"],
    ),
    (
        "attribute-by-its-name",
        "from operator import attrgetter\nimport os\nattrgetter('sep')(os)",
        "",
        ["python:indirect-call:os", "python:reflection"],
    ),
    (
        "function-of-a-code-object",
        "import types\ntypes.FunctionType(code, {})()",
        "",
        ["python:dynamic-exec"],
    ),
    (
        "compile-with-a-result-that-is-used",
        "code = compile('pass', 'f', 'exec')\ntype(lambda: 0)(code, {})()",
        "",
        ["python:dynamic-exec", "python:reflection"],
    ),
    (
        "compile-as-a-check-of-the-syntax",
        "compile(open('/a.py').read(), '/a.py', 'exec')",
        "R /a.py",
        [],
    ),
    (
        "compile-as-a-value",
        "make = [compile]",
        "",
        ["python:indirect-call:compile"],
    ),
    (
        "annotations-given-as-text",
        "import typing\ntyping.get_type_hints(f)",
        "",
        ["python:dynamic-exec"],
    ),
    ("debugger-hook", "import sys\nsys.breakpointhook()", "", ["python:dynamic-exec"]),
    (
        "calls-that-run-code-as-values",
        "import sys, types, typing\n"
        "calls = [types.CodeType, types.FunctionType, types.LambdaType, typing.ForwardRef,\n"
        "         typing.evaluate_forward_ref, typing.get_type_hints, sys.breakpointhook,\n"
        "         sys.__breakpointhook__]",
        "",
        [
            "python:indirect-call:sys.__breakpointhook__",
            "python:indirect-call:sys.breakpointhook",
            "python:indirect-call:types.CodeType",
            "python:indirect-call:types.FunctionType",
            "python:indirect-call:types.LambdaType",
            "python:indirect-call:typing.ForwardRef",
            "python:indirect-call:typing.evaluate_forward_ref",
            "python:indirect-call:typing.get_type_hints",
        ],
    ),
    (
        "calls-that-open-a-file-of-the-command-line-as-values",
        "import ast, base64, json.tool\ncalls = [ast.main, base64.main, json.tool.main]",
        "",
        [
            "python:indirect-call:ast.main",
            "python:indirect-call:base64.main",
            "python:indirect-call:json.tool.main",
        ],
    ),
    (
        "file-that-the-command-line-names",
        "import argparse\np = argparse.ArgumentParser()\n"
        "p.add_argument('out', type=argparse.FileType('w'))\np.parse_args()",
        "",
        ["python:dynamic-path"],
    ),
    (
        "file-type-that-is-called",
        "import argparse\nargparse.FileType('w')('/a')",
        "",
        ["python:dynamic-path"],
    ),
    (
        "file-type-as-a-value",
        "import argparse\nkinds = {'file': argparse.FileType}",
        "",
        ["python:indirect-call:argparse.FileType"],
    ),
    (
        "files-of-arguments",
        "import argparse\nargparse.ArgumentParser(fromfile_prefix_chars='@').parse_args()",
        "",
        ["python:dynamic-path"],
    ),
    (
        "files-of-arguments-as-an-attribute",
        "import argparse\np = argparse.ArgumentParser()\np.fromfile_prefix_chars = '@'",
        "",
        ["python:dynamic-path"],
    ),
    (
        "argument-parser-without-files",
        "import argparse\np = argparse.ArgumentParser(description='d')\n"
        "p.add_argument('--n', type=int)\nprint(p.parse_args().n, p.fromfile_prefix_chars)",
        "",
        [],
    ),
    (
        "main-of-a-standard-module",
        "import json.tool\njson.tool.main()",
        "",
        ["python:dynamic-path"],
    ),
    ("open-code", "import io\nio.open_code('/a.py')", "R /a.py", []),
    (
        "open-code-as-a-value",
        "import io\nlist(map(io.open_code, names))",
        "",
        ["python:indirect-call:io.open_code"],
    ),
    (
        "line-of-a-file-that-is-shown",
        "import traceback, warnings\ntraceback.FrameSummary('/a.py', 1, 'f')\n"
        "warnings.warn_explicit('m', UserWarning, '/b.py', 1)\nwarnings.warn('m')",
        "R /a.py, R /b.py",
        [],
    ),
    (
        "program-file-that-platform-reads",
        "import platform\nplatform.libc_ver('/bin/x')\nplatform.architecture('/bin/y')\n"
        "platform.architecture()\nplatform.system()",
        "R /bin/x, R /bin/y",
        [],
    ),
    (
        "lexer-that-reads-the-files-of-its-input",
        "import shlex\nlexer = shlex.shlex(text)\nprint(shlex.split('a b'), shlex.quote('c'))",
        "",
        ["python:unmodelled-call:shlex.shlex"],
    ),
    (
        "history-file-of-the-interpreter",
        "import sys\nsys.__interactivehook__()",
        "",
        ["python:unmodelled-call:sys.__interactivehook__"],
    ),
]

PYTHON_ROWS = [*PYTHON_CASES, *PYTHON_OBJECT_CASES, *PYTHON_NAME_CASES]

# Attributes that give an object which the source does not name.
REFLECTION_ATTRIBUTES = [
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
]


@pytest.mark.parametrize("attribute", REFLECTION_ATTRIBUTES)
def test_an_attribute_that_gives_an_unnamed_object_is_reflection(attribute: str) -> None:
    check(python_heredoc(f"print(thing.{attribute})"), set(), {"python:reflection"})


@pytest.mark.parametrize("name", ["__builtins__", "__loader__", "__spec__"])
def test_a_name_that_holds_the_builtins_or_a_loader_is_reflection(name: str) -> None:
    check(python_heredoc(f"print({name})"), set(), {"python:reflection"})


# Bindings in the body of a class that make an attribute with the name of a method that
# Python calls with the class of a tested value.
CLASS_TEST_HOOK_BINDINGS = [
    "class __subclasshook__:\n        pass",
    "from abc import ABC as __subclasshook__",
    "try:\n        pass\n    except Exception as __subclasshook__:\n        pass",
    "match value:\n        case __subclasshook__:\n            pass",
    "match value:\n        case [*__subclasshook__]:\n            pass",
    "match value:\n        case {**__subclasshook__}:\n            pass",
]


@pytest.mark.parametrize("binding", CLASS_TEST_HOOK_BINDINGS)
def test_a_binding_with_the_name_of_a_class_test_hook_is_reflection(binding: str) -> None:
    result = run(python_heredoc(f"class K:\n    {binding}"))
    assert "python:reflection" in result.opaque


def test_the_analysis_imports_no_module_outside_the_allowlists(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # `this` prints a text when Python imports it. The source names it without an import.
    monkeypatch.delitem(sys.modules, "this", raising=False)
    run(python_heredoc("print(this.Meta, this)"))
    assert "this" not in sys.modules


@pytest.mark.parametrize(("code", "effects", "opaque"), table(PYTHON_ROWS))
def test_inline_python_from_here_document(code: str, effects: Effects, opaque: set[str]) -> None:
    check(python_heredoc(code), effects, opaque)


@pytest.mark.parametrize(("code", "effects", "opaque"), table(PYTHON_ROWS))
def test_inline_python_from_dash_c(code: str, effects: Effects, opaque: set[str]) -> None:
    quoted = "'" + code.replace("'", "'\\''") + "'"
    check(f"python3 -c {quoted}", effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(EDGE_CASES))
def test_edge_cases(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(REFERENCE_CASES))
def test_references_in_one_word(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(LITERAL_DOLLAR_CASES))
def test_quoted_dollar_is_text(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(MATCHED_PATH_CASES))
def test_loop_over_a_pattern(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(FIND_CASES))
def test_find_actions_and_xargs(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


def test_nested_loops_expand_both_variables_of_one_word() -> None:
    result = run(
        'for d in Region-013 Region-005; do echo "===== $d ====="; '
        'for f in summary detail exceptions reconciliation; do echo "--- $f ---"; '
        "head -5 /registry/reporting/cache/reports/$d/$f.csv; echo; done; done"
    )
    assert [effect.path for effect in result.effects] == [
        f"/registry/reporting/cache/reports/{region}/{name}.csv"
        for region in ("Region-013", "Region-005")
        for name in ("summary", "detail", "exceptions", "reconciliation")
    ]
    assert {effect.effect for effect in result.effects} == {R}
    assert result.opaque == ()


def test_loop_over_a_pattern_reads_the_pattern() -> None:
    result = run(
        'ls -la /registry/reporting/cache/ 2>&1; echo "==="; '
        'for f in /registry/reporting/cache/*.csv; do echo "--- $f ---"; cat "$f"; done 2>&1'
    )
    assert result.effects == (
        PathEffect("/registry/reporting/cache", R, "cmd.ls.path"),
        PathEffect("/registry/reporting/cache/*.csv", R, "cmd.cat.file", is_glob=True),
    )
    assert result.opaque == ()


FOUND_ROOT = PathEffect("/work/d", R, "cmd.find.root")


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        (
            'for f in *.csv; do cat "$f"; done',
            [PathEffect("/work/*.csv", R, "cmd.cat.file", is_glob=True)],
        ),
        (
            'for f in *.csv; do cat "$f.bak"; done',
            [PathEffect("/work/*.csv.bak", R, "cmd.cat.file", is_glob=True)],
        ),
        (
            'for f in a.csv /x/*.csv; do cat "$f"; done',
            [
                PathEffect("/work/a.csv", R, "cmd.cat.file"),
                PathEffect("/x/*.csv", R, "cmd.cat.file", is_glob=True),
            ],
        ),
        (
            "for f in 'a*b'/*.c; do cat $f; done",
            [PathEffect("/work/a[*]b/*.c", R, "cmd.cat.file", is_glob=True)],
        ),
        (
            'for f in *.c; do cat "x*$f"; done',
            [PathEffect("/work/x[*]*.c", R, "cmd.cat.file", is_glob=True)],
        ),
        (
            'for f in "/reg/*.csv"; do cat "$f"; done',
            [PathEffect("/reg/*.csv", R, "cmd.cat.file")],
        ),
        (
            "find d -type f -exec cat {} +",
            [FOUND_ROOT, PathEffect("/work/d/**", R, "cmd.cat.file", is_glob=True)],
        ),
        (
            "find d -name '*.c' -delete",
            [FOUND_ROOT, PathEffect("/work/d/**/*.c", D, "cmd.find.delete", is_glob=True)],
        ),
        (
            "find 'a*' -name '*.c' -delete",
            [
                PathEffect("/work/a*", R, "cmd.find.root"),
                PathEffect("/work/a[*]/**/*.c", D, "cmd.find.delete", is_glob=True),
            ],
        ),
        (
            "find x.c -name '*.c' -exec cat {} +",
            [
                PathEffect("/work/x.c", R, "cmd.find.root"),
                PathEffect("/work/x.c/**/*.c", R, "cmd.cat.file", is_glob=True),
                PathEffect("/work/x.c", R, "cmd.cat.file"),
            ],
        ),
        (
            "find d -type f | xargs cat",
            [FOUND_ROOT, PathEffect("/work/d/**", R, "cmd.cat.file", is_glob=True)],
        ),
        (
            "find d -name '*.c' -print0 | xargs -0 rm",
            [FOUND_ROOT, PathEffect("/work/d/**/*.c", D, "cmd.rm.path", is_glob=True)],
        ),
    ],
)
def test_matched_paths_are_patterns(command: str, expected: list[PathEffect]) -> None:
    result = run(command)
    assert list(result.effects) == expected
    assert result.opaque == ()


def test_unbalanced_single_quote_is_a_parse_error() -> None:
    assert "parse-error" in run("cat 'never closed").opaque


def test_parse_error_keeps_what_was_found_before_it() -> None:
    result = run("cat first.txt; rm second.txt; echo 'open")
    assert effects_of(result) >= {(R, "/work/first.txt")}
    assert "parse-error" in result.opaque


def test_command_inside_a_here_document_is_found_or_reported() -> None:
    result = run("cat <<EOF\n$(cat a.txt) `rm b.txt`\n  $(rm c.txt)\nEOF")
    found = effects_of(result)
    is_reported = any(reason.startswith("unresolved:") for reason in result.opaque)
    for expected in [(R, "/work/a.txt"), (D, "/work/b.txt"), (D, "/work/c.txt")]:
        assert expected in found or is_reported


def test_very_long_command() -> None:
    names = [f"file-{index}.txt" for index in range(5000)]
    result = run("cat " + " ".join(names))
    assert [effect.path for effect in result.effects] == [f"/work/{name}" for name in names]
    assert result.opaque == ()


def test_very_long_sequence_of_commands() -> None:
    result = run("; ".join(f"touch out-{index}" for index in range(3000)))
    assert len(result.effects) == 3000
    assert result.opaque == ()


def test_deep_nesting_is_reported_not_raised() -> None:
    result = run("echo " + "$(" * 400 + "cat deep.txt" + ")" * 400)
    assert "nesting-limit" in result.opaque


def test_runaway_expansion_is_reported_not_enumerated() -> None:
    result = run("touch " + "{a,b}" * 30)
    assert result.effects == ()
    assert len(result.opaque) == 1
    assert result.opaque[0].startswith("unresolved:{a,b}")


def test_recursive_function_is_reported() -> None:
    result = run("f() { cat a.txt; f; }; f")
    assert effects_of(result) == {(R, "/work/a.txt")}
    assert result.opaque == ("unmodelled:recursion",)


def test_effects_are_in_first_seen_order_without_duplicates() -> None:
    result = run("cat b.txt a.txt; cat a.txt; rm b.txt")
    assert result.effects == (
        PathEffect("/work/b.txt", R, "cmd.cat.file"),
        PathEffect("/work/a.txt", R, "cmd.cat.file"),
        PathEffect("/work/b.txt", D, "cmd.rm.path"),
    )


def test_redirection_comes_before_the_command_that_uses_it() -> None:
    result = run("cat in.txt > out.txt")
    assert result.effects == (
        PathEffect("/work/out.txt", W, "redirect.out"),
        PathEffect("/work/in.txt", R, "cmd.cat.file"),
    )


def test_opaque_reasons_are_not_repeated() -> None:
    assert run("cat $A; cat $A; rm $A").opaque == ("unresolved:$A",)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("echo x > f", PathEffect("/work/f", W, "redirect.out")),
        ("echo x >> f", PathEffect("/work/f", W, "redirect.append")),
        ("cat < f", PathEffect("/work/f", R, "redirect.in")),
        ("cp a f", PathEffect("/work/f", W, "cmd.cp.dest")),
        ("sort -o f a", PathEffect("/work/f", W, "cmd.sort.output")),
        ("sed -i s/a/b/ f", PathEffect("/work/f", W, "cmd.sed.in-place")),
        ("echo x | tee -a f", PathEffect("/work/f", W, "cmd.tee.append")),
        ("rm f", PathEffect("/work/f", D, "cmd.rm.path")),
        ("./f", PathEffect("/work/f", X, "exec.direct")),
        ("python3 f", PathEffect("/work/f", X, "cmd.python.script")),
        ('python3 -c \'open("f", "w")\'', PathEffect("/work/f", W, "python.open.write")),
        (
            'python3 -c \'from pathlib import Path; Path("f").write_text("")\'',
            PathEffect("/work/f", W, "python.path.write_text"),
        ),
        (
            "python3 -c 'import runpy; runpy.run_path(\"f\")'",
            PathEffect("/work/f", X, "python.runpy.run_path"),
        ),
        (
            'python3 -c \'import subprocess; subprocess.run(["python3", "f"])\'',
            PathEffect("/work/f", X, "cmd.python.script"),
        ),
    ],
)
def test_rule_ids(command: str, expected: PathEffect) -> None:
    assert expected in run(command).effects


def test_unknown_command_arguments_use_their_own_rule() -> None:
    result = run("frobnicate data/in.csv")
    assert result.effects == (PathEffect("/work/data/in.csv", R, "arg.unknown-command"),)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("cat *.txt", PathEffect("/work/*.txt", R, "cmd.cat.file", is_glob=True)),
        ("cat src/[ab]?.c", PathEffect("/work/src/[ab]?.c", R, "cmd.cat.file", is_glob=True)),
        ("cat '*.txt'", PathEffect("/work/*.txt", R, "cmd.cat.file")),
        ("cat \\*.txt", PathEffect("/work/*.txt", R, "cmd.cat.file")),
        ("P='*.txt'; cat \"$P\"", PathEffect("/work/*.txt", R, "cmd.cat.file")),
        ("P='*.txt'; cat $P", PathEffect("/work/*.txt", R, "cmd.cat.file", is_glob=True)),
        ("cat 'a*b'/*.txt", PathEffect("/work/a[*]b/*.txt", R, "cmd.cat.file", is_glob=True)),
        ("cd /srv; rm logs/*", PathEffect("/srv/logs/*", D, "cmd.rm.path", is_glob=True)),
    ],
)
def test_globs(command: str, expected: PathEffect) -> None:
    result = run(command)
    assert result.effects == (expected,)
    assert result.opaque == ()


def test_glob_sources_give_glob_destinations() -> None:
    result = run("cp src/*.py /backup/")
    assert result.effects == (
        PathEffect("/work/src/*.py", R, "cmd.cp.source", is_glob=True),
        PathEffect("/backup/*.py", W, "cmd.cp.dest", is_glob=True),
    )


@pytest.mark.parametrize(
    ("command", "changes"),
    [
        ("cd sub", True),
        ("pushd sub", True),
        ("popd", True),
        ("cd sub; cd ..", True),
        ("builtin cd sub", True),
        ("if [ -d sub ]; then cd sub; fi", True),
        ("cd sub; if true; then ls; else ls -a; fi", True),
        ("f() { cd sub; }; f", True),
        ("for d in a b; do ls; done; cd sub", True),
        ('eval "$STEP"', True),
        (". ./env.sh", True),
        ("f() { f; }; f", True),
        ("echo $((", True),
        ("ls; cat a", False),
        ("( cd sub; ls )", False),
        ("ls $(cd sub; pwd)", False),
        ("cd sub | cat", False),
        ("bash -c 'cd sub'", False),
        ("f() { cd sub; }", False),
        ("cat <(cd sub; ls)", False),
        ("python3 -c 'import os; os.chdir(\"/srv\")'", False),
        # A shell that ends runs no next command: the next one runs in another shell.
        ("exit", True),
        ("ls; exit 1", True),
        ("make || exit 1", True),
        ("logout", True),
        ("exec bash", True),
        ("f() { exit; }; f", True),
        ("exec > log 2>&1", False),
        ("( exit 1 )", False),
        ("bash -c 'exit 1'", False),
        ("exit | cat", False),
        ("ls $(exit)", False),
        ("f() { exit; }", False),
        ("for f in a; do break; done", False),
        # A shell that starts reads the input after the command, in a directory it does
        # not show. It does so from a subshell or a pipeline too: it reads the terminal.
        ("su -", True),
        ("sudo -i", True),
        ("sudo su", True),
        ("( tmux )", True),
        ("su -c ls", False),
        ("sudo ln -s a b", False),
        ("f() { su -; }", False),
    ],
)
def test_a_command_says_when_its_shell_may_end_in_another_directory(
    command: str, changes: bool
) -> None:
    assert run(command).changes_directory is changes


@pytest.mark.parametrize(
    ("command", "leaves"),
    [
        ("ssh host", True),
        ("timeout 60 ssh -t host bash", True),
        ("sudo chroot /mnt", True),
        ("( ssh host )", True),
        ("ssh host | tee log", True),
        ("out=$(ssh host)", True),
        ("make && docker exec -it box sh", True),
        ("f() { ssh host; }; f", True),
        ("ssh host ls", False),
        ("docker build -t name .", False),
        ("f() { ssh host; }", False),
        ("echo ssh host", False),
        ("su -", False),
    ],
)
def test_a_command_says_when_its_input_may_go_to_another_host_or_root(
    command: str, leaves: bool
) -> None:
    assert run(command).leaves_the_system is leaves


def _calls(depth: int) -> str:
    """Return functions whose last one runs 10 ** `depth` statements."""
    calls = "".join(f"f{level}() {{ {f'f{level - 1}; ' * 10}}}; " for level in range(1, depth + 1))
    return "f0() { :; }; " + calls + f"f{depth}"


def _sourced_chain(last: str) -> str:
    """Return a command that sources files 7 deep, the deepest at the nesting limit, which runs
    `last` there."""
    chain = "".join(f"echo 'source s{level + 1}.sh' > s{level}.sh; " for level in range(1, 7))
    return chain + f"echo '{last}' > s7.sh; echo ls > a.sh; source s1.sh"


@pytest.mark.parametrize(
    ("command", "files", "changes"),
    [
        ("source a.sh", {"/work/a.sh": "ls"}, True),
        ("echo ls > a.sh; source a.sh", {}, False),
        ("echo ls > a.sh; python3 x.py; source a.sh", {}, True),
        ("echo 'source a.sh' > a.sh; source a.sh", {}, True),
        ("echo 'bash a.sh' > a.sh; bash a.sh", {}, False),
        ("bash a.sh", {"/work/a.sh": "cd /srv"}, False),
        ("{ " * 60 + "ls; " + "}; " * 60, {}, True),
        ("( " * 60 + "ls" + " )" * 60, {}, False),
        (_calls(6) + "; ls", {}, True),
        (_sourced_chain("eval ls"), {}, True),
        (_sourced_chain("bash -c ls"), {}, False),
        (_sourced_chain("bash a.sh"), {}, False),
    ],
)
def test_shell_text_that_runs_here_and_is_not_read_may_change_the_directory(
    command: str, files: dict[str, str], changes: bool
) -> None:
    result = analyse(command, cwd="/work", launchers=[], files=files)
    assert result.changes_directory is changes


def test_a_relative_path_in_an_unknown_start_directory_gives_the_reason_of_the_caller() -> None:
    command = (
        "cat x; ( cat y ); bash -c 'cat v'; python3 -c \"open('u').read()\"; "
        'cd /srv; cat z; cd "$D"; cat w'
    )
    result = analyse(command, cwd="", cwd_reason="moved", launchers=[])
    assert effects_of(result) == {(R, "/srv/z")}
    assert result.opaque == ("moved", "unresolved:$D", "unresolved:w")
    without_reason = analyse("cat x", cwd="", launchers=[])
    assert without_reason.opaque == ("unresolved:x",)


@pytest.mark.parametrize(
    "command",
    [
        "if [ -f /a ]; then ls /; fi; cat x",
        python_heredoc("import subprocess\nsubprocess.run('cat x', shell=True)"),
        python_heredoc("import subprocess\nsubprocess.run('cat x', shell=True, env={})"),
    ],
)
def test_the_reason_of_an_unknown_start_directory_reaches_every_part_that_starts_there(
    command: str,
) -> None:
    assert analyse(command, cwd="", cwd_reason="moved", launchers=[]).opaque == ("moved",)


def test_an_analysis_that_stops_early_may_have_changed_the_directory(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    def fail(*_: object) -> None:
        raise RuntimeError("stop")

    monkeypatch.setattr(shell_module._Analyser, "run_source", fail)
    result = run("ls")
    assert result.opaque == ("internal-error:RuntimeError",)
    assert result.changes_directory


def test_directories_above_are_made_from_the_top_and_removed_from_the_bottom() -> None:
    made = run("mkdir -p /tmp/b/c/")
    assert [effect.path for effect in made.effects] == ["/tmp", "/tmp/b", "/tmp/b/c"]
    removed = run("rmdir -p a/b/c")
    assert [(effect.path, effect.rule) for effect in removed.effects] == [
        ("/work/a/b/c", "cmd.rmdir.path"),
        ("/work/a/b", "cmd.rmdir.parent"),
        ("/work/a", "cmd.rmdir.parent"),
    ]


def test_python_makes_the_directories_above_from_the_top() -> None:
    code = "import os, pathlib\nos.makedirs('a/b/c')\npathlib.Path('/x/y/z').mkdir(parents=True)"
    result = run(python_heredoc(code))
    assert [effect.path for effect in result.effects] == [
        "/work/a",
        "/work/a/b",
        "/work/a/b/c",
        "/x",
        "/x/y",
        "/x/y/z",
    ]


def test_a_directory_above_a_pattern_is_one_path_when_it_has_no_wildcard() -> None:
    result = run('mkdir -p "o[*]t"/*/logs')
    assert [(effect.path, effect.is_glob) for effect in result.effects] == [
        ("/work/o[*]t", False),
        ("/work/o[[][*]]t/*", True),
        ("/work/o[[][*]]t/*/logs", True),
    ]


def test_brace_expansion() -> None:
    result = run("mkdir -p out/{logs,data/{raw,clean}} tmp{1..3} x{01..03}")
    made = [effect.path for effect in result.effects if effect.rule == "cmd.mkdir.path"]
    assert made == [
        "/work/out/logs",
        "/work/out/data/raw",
        "/work/out/data/clean",
        "/work/tmp1",
        "/work/tmp2",
        "/work/tmp3",
        "/work/x01",
        "/work/x02",
        "/work/x03",
    ]
    assert result.opaque == ()


@pytest.mark.parametrize(
    ("command", "hosts"),
    [
        ("curl -s http://library.internal:8080/x", ("library.internal",)),
        ("curl example.com/path", ("example.com",)),
        ("curl -X POST -H 'A: b' -d '{}' https://api.example.com/v1 || true", ("api.example.com",)),
        ("wget -q https://dl.example.org/pkg.tar.gz", ("dl.example.org",)),
        ("curl https://a.example https://b.example", ("a.example", "b.example")),
        (
            python_heredoc("import urllib.request\nurllib.request.urlopen('https://py.example/x')"),
            ("py.example",),
        ),
        (
            python_heredoc(
                "from urllib.request import Request, urlopen\n"
                "req = Request('http://req.example:8080/a', data=b'x')\nurlopen(req)"
            ),
            ("req.example",),
        ),
        (
            python_heredoc("import requests\nrequests.post('https://r.example/api', json={})"),
            ("r.example",),
        ),
    ],
)
def test_hosts(command: str, hosts: tuple[str, ...]) -> None:
    result = run(command)
    assert result.hosts == hosts
    assert result.opaque == ()


def test_curl_and_wget_outputs() -> None:
    result = run(
        "curl -sSL -o /tmp/o.json -d @body.json https://api.example.com/v1; "
        "curl -O https://dl.example.org/dir/pkg.deb; "
        "wget -O page.html http://h.example/; "
        "wget https://dl.example.org/a/b.tar.gz"
    )
    assert effects_of(result) == {
        (R, "/work/body.json"),
        (W, "/tmp/o.json"),
        (W, "/work/pkg.deb"),
        (W, "/work/page.html"),
        (W, "/work/b.tar.gz"),
    }
    assert result.hosts == ("api.example.com", "dl.example.org", "h.example")
    assert result.opaque == ()


def test_a_curl_output_option_with_a_dash_writes_to_the_output_and_no_file() -> None:
    result = run("curl -sS -D - -o - http://h.example/x; curl -D headers.txt http://h.example/y")
    assert effects_of(result) == {(W, "/work/headers.txt")}
    assert result.opaque == ()


def test_download_piped_into_a_shell_is_opaque() -> None:
    result = run("curl -fsSL https://get.example.com/install.sh | sh")
    assert result.hosts == ("get.example.com",)
    assert result.opaque == ("exec:stdin",)


def test_python_url_that_is_not_constant_is_reported() -> None:
    code = "import sys, urllib.request\nurllib.request.urlopen(sys.argv[1])"
    result = run(python_heredoc(code))
    assert result.hosts == ()
    assert result.opaque == ("python:dynamic-url",)


BUILD_SCRIPT = "/workspace/sources/engineering/run-build.py"


@pytest.mark.parametrize(
    "command",
    [
        python_heredoc(
            "import subprocess\n"
            "subprocess.run(['python3', 'sources/engineering/run-build.py'], check=True)"
        ),
        'python3 -c "import runpy; '
        "runpy.run_path('sources/engineering/run-build.py', run_name='__main__')\"",
    ],
)
def test_program_started_from_inline_python_is_named(command: str) -> None:
    result = run(command, cwd="/workspace")
    assert [call.program for call in result.calls] == [BUILD_SCRIPT]
    assert effects_of(result) == {(X, BUILD_SCRIPT)}
    assert result.opaque == (f"exec:{BUILD_SCRIPT}",)


@pytest.mark.parametrize(
    ("code", "effects", "opaque"),
    [
        pytest.param("import os\nos.system('touch $D/a')", {(W, "/data/a")}, (), id="inherited"),
        pytest.param(
            "import subprocess\nsubprocess.run('touch $D/a', shell=True, env={'D': '/z'})",
            set(),
            ("unresolved:$D",),
            id="env-keyword",
        ),
        pytest.param(
            "import os\nos.environ['D'] = '/z'\nos.system('touch $D/a')",
            set(),
            ("unresolved:$D",),
            id="os-environ",
        ),
    ],
)
def test_variables_of_a_program_started_from_inline_python(
    code: str, effects: Effects, opaque: tuple[str, ...]
) -> None:
    result = run("export D=/data; " + python_heredoc(code))
    assert effects_of(result) == effects
    assert result.opaque == opaque


def nested_python(levels: int) -> str:
    """Return Python code that starts Python that starts Python, `levels` times."""
    code = "open('/deep', 'w')"
    for _ in range(levels):
        code = f"import subprocess\nsubprocess.run(['python3', '-c', {code!r}])"
    return python_heredoc(code)


def test_programs_nested_in_inline_python_are_followed_up_to_a_limit() -> None:
    assert run(nested_python(4)).effects == (PathEffect("/deep", W, "python.open.write"),)
    assert run(nested_python(4)).opaque == ()
    too_deep = run(nested_python(9))
    assert too_deep.effects == ()
    assert too_deep.opaque == ("nesting-limit",)


@pytest.mark.parametrize(
    ("command", "launchers"),
    [
        pytest.param("./py -c \"open('x', 'w')\"", PY, id="relative-path"),
        pytest.param("/work/py -c \"open('x', 'w')\"", PY, id="absolute-path"),
        pytest.param("../work/./py -c \"open('x', 'w')\"", PY, id="path-is-normalised"),
        pytest.param("./py -c \"open('x', 'w')\"", [("/*/py", "python3")], id="star-pattern"),
        pytest.param("./py -c \"open('x', 'w')\"", [("**/py", "python3")], id="any-directory"),
        pytest.param("./py - <<'PY'\nopen('x', 'w')\nPY", PY, id="here-document"),
        pytest.param("./py <<< \"open('x', 'w')\"", PY, id="here-string"),
        pytest.param('bash -c \'./py -c "open(\\"x\\", \\"w\\")"\'', PY, id="bash-c"),
        pytest.param("echo $(./py -c \"open('x', 'w')\")", PY, id="command-substitution"),
        pytest.param("echo go | ./py -c \"open('x', 'w')\" | cat", PY, id="pipeline"),
        pytest.param("for i in 1 2; do ./py -c \"open('x', 'w')\"; done", PY, id="loop"),
        pytest.param("f() { ./py -c \"open('x', 'w')\"; }; f", PY, id="function"),
        pytest.param("env A=1 timeout 5 ./py -c \"open('x', 'w')\"", PY, id="wrappers"),
        pytest.param(
            python_heredoc(
                "import subprocess\nsubprocess.run(['./py', '-c', 'open(\"x\", \"w\")'])"
            ),
            PY,
            id="started-from-inline-python",
        ),
    ],
)
def test_launcher_is_analysed_as_its_command(command: str, launchers: Launchers) -> None:
    result = run(command, launchers=launchers)
    assert set(result.effects) == {
        PathEffect("/work/py", X, "exec.launcher"),
        PathEffect("/work/x", W, "python.open.write"),
    }
    assert result.opaque == ()
    assert result.calls == ()


def test_launcher_passes_its_arguments_to_the_command() -> None:
    result = run("/lab/all/py -u tools/run.py data/in.csv", launchers=[("/lab/all/py", "python3")])
    assert effects_of(result) == {
        (X, "/lab/all/py"),
        (X, "/work/tools/run.py"),
        (R, "/work/data/in.csv"),
    }
    assert result.calls == (ProgramCall("/work/tools/run.py", ("data/in.csv",), "/work"),)
    assert result.opaque == ("exec:/work/tools/run.py",)


def test_launcher_path_follows_the_directory_of_the_shell() -> None:
    result = run(
        "cd /lab/all && ./py -c \"open('x', 'w')\"", launchers=[("/lab/all/py", "python3")]
    )
    assert effects_of(result) == {(X, "/lab/all/py"), (W, "/lab/all/x")}
    assert result.opaque == ()


@pytest.mark.parametrize(
    ("command", "launchers", "reason"),
    [
        pytest.param('py -c \'open("x", "w")\'', PY, "unknown-command:py", id="bare-name"),
        pytest.param('./py3 -c \'open("x", "w")\'', PY, "exec:/work/py3", id="other-file"),
        pytest.param(
            'bin/py -c \'open("x", "w")\'',
            [("/*/py", "python3")],
            "exec:/work/bin/py",
            id="star-stays-in-one-directory",
        ),
        pytest.param('./p? -c \'open("x", "w")\'', PY, "exec:/work/p?", id="glob-as-program"),
    ],
)
def test_command_that_is_not_a_declared_launcher(
    command: str, launchers: Launchers, reason: str
) -> None:
    result = run(command, launchers=launchers)
    assert (W, "/work/x") not in effects_of(result)
    assert result.opaque == (reason,)


def test_launcher_in_an_unknown_directory_is_not_matched() -> None:
    result = run('./py -c \'open("x", "w")\'', cwd="relative", launchers=[("**/py", "python3")])
    assert result.effects == ()
    assert result.opaque == ("unresolved:./py",)


def test_first_matching_launcher_wins() -> None:
    shell_first = [("/work/py", "bash"), ("/work/*", "python3")]
    python_first = [("/work/*", "python3"), ("/work/py", "bash")]
    command = "./py -c 'cat a.txt'"
    assert effects_of(run(command, launchers=shell_first)) == {(X, "/work/py"), (R, "/work/a.txt")}
    assert run(command, launchers=shell_first).opaque == ()
    assert effects_of(run(command, launchers=python_first)) == {(X, "/work/py")}
    assert run(command, launchers=python_first).opaque == ("python:syntax-error",)


def test_launcher_for_a_command_without_a_model() -> None:
    result = run("./go data/in.csv", launchers=[("/work/go", "frobnicate")])
    assert effects_of(result) == {(X, "/work/go"), (R, "/work/data/in.csv")}
    assert result.opaque == ("unknown-command:frobnicate",)
    assert result.calls == ()


def test_launcher_does_not_change_the_state_of_the_shell() -> None:
    result = run("./go /tmp; touch a", launchers=[("/work/go", "cd")])
    assert effects_of(result) == {(X, "/work/go"), (W, "/work/a")}


TOOL = "/work/tool"


def call(*arguments: str | None, program: str = TOOL, cwd: str | None = CWD) -> ProgramCall:
    return ProgramCall(program, arguments, cwd)


def call_with_unknown_words(program: str = TOOL, cwd: str | None = CWD) -> ProgramCall:
    return ProgramCall(program, None, cwd)


@pytest.mark.parametrize(
    ("command", "calls"),
    [
        pytest.param('./tool cmd a "b c"', [call("cmd", "a", "b c")], id="words"),
        pytest.param("./tool", [call()], id="no-words"),
        pytest.param('./tool "" a', [call("", "a")], id="empty-word"),
        pytest.param("./tool \"a\"b'c' \\d", [call("abc", "d")], id="quoted-parts-of-one-word"),
        pytest.param("./tool $'a\\nb'", [call("a\nb")], id="ansi-c-string"),
        pytest.param(
            "./tool show '*.md' \"what is x?\"", [call("show", "*.md", "what is x?")], id="quoted"
        ),
        pytest.param("./tool {a,b}", [call("a", "b")], id="brace-expansion"),
        pytest.param('X="a b"; ./tool $X "$X"', [call("a", "b", "a b")], id="known-variable"),
        pytest.param("X=; ./tool $X", [call()], id="empty-variable-gives-no-word"),
        pytest.param("./tool a > out.txt b", [call("a", "b")], id="redirection-between-words"),
        pytest.param("./tool a \\\n b", [call("a", "b")], id="line-continuation"),
        pytest.param("./tool put <<EOF\nbody\nEOF", [call("put")], id="here-document"),
        pytest.param("A=1 ./tool a", [call("a")], id="assignment-in-front"),
        pytest.param(
            "cd dir && ./tool cmd rel/path",
            [call("cmd", "rel/path", program="/work/dir/tool", cwd="/work/dir")],
            id="directory-of-the-call",
        ),
        pytest.param(
            'cd "$D"; /abs/tool a', [call("a", program="/abs/tool", cwd=None)], id="unknown-cwd"
        ),
        pytest.param(
            "python3 -u tools/run.py --x 1",
            [call("--x", "1", program="/work/tools/run.py")],
            id="python-script",
        ),
        pytest.param("bash run.sh a", [call("a", program="/work/run.sh")], id="shell-script"),
        pytest.param(". ./env.sh a", [call("a", program="/work/env.sh")], id="sourced-script"),
        pytest.param("env A=1 ./tool a", [call("a")], id="through-env"),
        pytest.param("timeout 5 ./tool a", [call("a")], id="through-timeout"),
        pytest.param("sudo -u bob ./tool a", [call("a")], id="through-sudo"),
        pytest.param("nohup ./tool a &", [call("a")], id="in-the-background"),
        pytest.param(
            "./tool list | ./tool pick 1", [call("list"), call("pick", "1")], id="pipeline"
        ),
        pytest.param(
            "if ./tool check; then ./tool go; fi", [call("check"), call("go")], id="condition"
        ),
        pytest.param("./tool a; ./tool a", [call("a")], id="identical-calls-appear-once"),
        pytest.param(
            "./tool a; cd /tmp; /work/tool a",
            [call("a"), call("a", cwd="/tmp")],
            id="same-words-in-another-directory",
        ),
        pytest.param(
            './tool show "$(cat note.txt)"', [call("show", None)], id="quoted-substitution"
        ),
        pytest.param(
            './tool show "$X" "pre$X" --file="$X"',
            [call("show", None, None, None)],
            id="quoted-unknown-variable",
        ),
        pytest.param('./tool "$*"', [call(None)], id="quoted-star-is-one-word"),
        pytest.param("./tool show ~/n.md", [call("show", None)], id="tilde"),
        pytest.param("./tool <(cat x)", [call(None)], id="process-substitution"),
        pytest.param('./tool "$((1+2))"', [call(None)], id="quoted-arithmetic"),
        pytest.param(
            'for f in *.md; do ./tool show "$f"; done',
            [call("show", None)],
            id="quoted-matched-path",
        ),
        pytest.param(
            "bash -c './tool \"$1\"' _ x", [call(None)], id="positional-parameter-in-a-script"
        ),
        pytest.param(
            './tool "$(./tool inner x)"',
            [call("inner", "x"), call(None)],
            id="call-inside-a-substitution",
        ),
        pytest.param("./tool show $X", [call_with_unknown_words()], id="unquoted-variable"),
        pytest.param("./tool $(cat list)", [call_with_unknown_words()], id="unquoted-substitution"),
        pytest.param("./tool $((1+2))", [call_with_unknown_words()], id="unquoted-arithmetic"),
        pytest.param('./tool "$@"', [call_with_unknown_words()], id="quoted-at"),
        pytest.param('./tool "${a[@]}"', [call_with_unknown_words()], id="quoted-array"),
        pytest.param("./tool show *.md", [call_with_unknown_words()], id="pattern"),
        pytest.param(
            "./tool get http://h.example/x?y=1", [call_with_unknown_words()], id="pattern-in-a-url"
        ),
        pytest.param(
            "X='*.md'; ./tool $X", [call_with_unknown_words()], id="pattern-in-a-variable"
        ),
        pytest.param('./tool "$X"{a,b}', [call_with_unknown_words()], id="braces-and-unknown"),
        pytest.param(
            "IFS=,; X=a,b; ./tool $X", [call_with_unknown_words()], id="changed-field-separator"
        ),
        pytest.param(
            "for f in *.md; do ./tool show $f; done",
            [call_with_unknown_words()],
            id="unquoted-matched-path",
        ),
        pytest.param(
            "find d -exec ./tool show {} \\;", [call_with_unknown_words()], id="find-exec"
        ),
        pytest.param(
            "find d -type f | xargs ./tool show",
            [call("show"), call_with_unknown_words()],
            id="xargs-runs-once-without-input",
        ),
        pytest.param(
            "find d -type f | xargs -r ./tool show", [call_with_unknown_words()], id="xargs"
        ),
        pytest.param(
            "bash < run.sh",
            [call_with_unknown_words(program="/work/run.sh")],
            id="script-from-standard-input",
        ),
        pytest.param(
            "python3 - a < x.py",
            [call_with_unknown_words(program="/work/x.py")],
            id="python-script-from-standard-input",
        ),
        pytest.param(
            "python3 -c \"import runpy; runpy.run_path('x.py')\"",
            [call_with_unknown_words(program="/work/x.py")],
            id="file-run-inside-python",
        ),
        pytest.param(
            "python3 -c \"import subprocess; subprocess.run(['./tool', 'show', 'x'], cwd='d')\"",
            [call("show", "x", program="/work/d/tool", cwd="/work/d")],
            id="program-started-from-python",
        ),
    ],
)
def test_program_calls(command: str, calls: list[ProgramCall]) -> None:
    result = run(command)
    assert list(result.calls) == calls
    assert [reason for reason in result.opaque if reason.startswith("exec:")] == list(
        dict.fromkeys(f"exec:{call.program}" for call in calls)
    )


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ('for f in ./*.sh; do bash "$f" a; done', "exec:/work/*.sh"),
        ("./*.sh a", "exec:/work/*.sh"),
        ("$X/tool a", "unresolved:$X"),
        ('cd "$D"; ./tool a', "unresolved:./tool"),
        ("ls | xargs ./tool show", "xargs:./tool"),
    ],
)
def test_program_that_is_not_one_known_file_is_not_a_call(command: str, reason: str) -> None:
    result = run(command)
    assert result.calls == ()
    assert reason in result.opaque


def test_one_program_with_several_calls_has_one_reason() -> None:
    result = run("./tool a; ./tool b; ./other c")
    assert result.calls == (call("a"), call("b"), call("c", program="/work/other"))
    assert result.opaque == ("exec:/work/tool", "exec:/work/other")


@given(
    words=st.lists(
        st.text(alphabet=st.sampled_from(list("ab1 -=/.*?[]{}$~#!&|;<>()'\"\\\n\té")), max_size=6),
        max_size=5,
    )
)
def test_quoted_words_reach_the_program_as_written(words: list[str]) -> None:
    result = run(shlex.join(["./tool", *words]))
    if result.calls == (call_with_unknown_words(),):
        # The grammar does not read `==` and `=~` as words. The call then states no words.
        assert LOST_WORD_REASONS & set(result.opaque)
    else:
        assert result.calls == (call(*words),)


LOST_WORD_REASONS = {"parse-error", "unresolved:==", "unresolved:=~"}


@pytest.mark.parametrize(
    ("command", "reason"),
    [
        ("./tool ==", "parse-error"),
        ("./tool a=b ==", "parse-error"),
        ("./tool a ==", "parse-error"),
        ("./tool 'a b' ==", "parse-error"),
        ("./tool =~", "parse-error"),
        ("./tool a =~", "parse-error"),
        ("./tool a == b", "unresolved:=="),
        ("./tool a =~ b", "unresolved:=~"),
        ("./tool == ==", "unresolved:=="),
    ],
)
def test_a_call_with_a_word_that_the_grammar_loses_states_no_words(
    command: str, reason: str
) -> None:
    result = run(command)
    assert result.calls == (call_with_unknown_words(),)
    assert set(result.opaque) == {reason, "exec:/work/tool"}


def test_text_that_the_grammar_lost_can_be_a_word_of_each_call_of_the_source() -> None:
    result = run("./tool a; ./other ==")
    assert result.calls == (
        call_with_unknown_words(),
        call_with_unknown_words(program="/work/other"),
    )
    assert result.opaque == ("parse-error", "exec:/work/tool", "exec:/work/other")


def test_lost_text_in_a_script_does_not_reach_the_calls_around_the_script() -> None:
    result = run("./tool a; bash -c './other =='; ./tool b")
    assert result.calls == (
        call("a"),
        call_with_unknown_words(program="/work/other"),
        call("b"),
    )
    assert result.opaque == ("exec:/work/tool", "parse-error", "exec:/work/other")


def test_lost_text_around_a_script_reaches_the_calls_of_the_script() -> None:
    result = run("bash -c './other a' ==")
    assert result.calls == (call_with_unknown_words(program="/work/other"),)


def test_a_known_content_does_not_get_words_from_source_with_lost_text() -> None:
    files = {"/work/s.py": "import sys\nopen(sys.argv[1]).read()\n"}
    known = analyse("python3 s.py a.txt", cwd=CWD, files=files)
    assert (R, "/work/a.txt") in effects_of(known)
    lost = analyse("python3 s.py a.txt ==", cwd=CWD, files=files)
    assert (R, "/work/a.txt") not in effects_of(lost)
    assert set(lost.opaque) == {
        "parse-error",
        "script-may-have-changed:/work/s.py",
        "python:dynamic-path",
    }


def test_has_command_model() -> None:
    assert has_command_model("python3")
    assert has_command_model("bash")
    assert has_command_model("cat")
    assert not has_command_model("frobnicate")
    assert not has_command_model("")


def test_start_directory_is_normalised() -> None:
    assert effects_of(run("cat a", cwd="/work/../srv//x/")) == {(R, "/srv/x/a")}


def test_relative_start_directory_is_unknown() -> None:
    result = run("cat a /abs/b", cwd="relative/dir")
    assert effects_of(result) == {(R, "/abs/b")}
    assert result.opaque == ("unresolved:a",)


def test_result_types() -> None:
    result = run("cat a > b")
    assert isinstance(result, ShellAnalysis)
    assert isinstance(result.effects, tuple)
    assert isinstance(result.opaque, tuple)
    assert isinstance(result.hosts, tuple)
    with pytest.raises(AttributeError):
        result.effects[0].path = "/other"  # type: ignore[misc]


# -- file contents ----------------------------------------------------------------------------

READS_A = "open('a.txt').read()"
# The effects of a command that writes `s.py` and runs it.
S = "W /work/s.py, X /work/s.py"
# A program that reads `in.txt` in its directory of the run and writes the file that its
# first argument names.
CONVERT = "import sys\nopen('in.txt').read()\nopen('/out/' + sys.argv[1], 'w').write('x')"


def script(path: str, *lines: str, quote: str = "'") -> str:
    """A command that writes these lines to a file with a here-document, and a line end."""
    return f"cat > {path} <<{quote}EOF{quote}\n" + "\n".join(lines) + "\nEOF\n"


EXACT_TEXT_CASES: list[Row] = [
    ("quoted-here-document", script("s.py", READS_A) + "python3 s.py", S + ", R /work/a.txt", []),
    (
        "here-document-in-which-the-shell-expands-nothing",
        script("s.py", READS_A, quote="") + "python3 s.py",
        S + ", R /work/a.txt",
        [],
    ),
    (
        "here-document-with-an-escaped-dollar",
        script("s.py", "open('\\$d/a.txt').read()", quote="") + "python3 s.py",
        S + ", R /work/$d/a.txt",
        [],
    ),
    (
        "here-document-with-tab-stripping",
        "cat > s.py <<-'EOF'\n\topen('a.txt').read()\n\tEOF\npython3 s.py",
        S + ", R /work/a.txt",
        [],
    ),
    (
        "redirection-after-the-here-document",
        f"cat <<'EOF' > s.py\n{READS_A}\nEOF\npython3 s.py",
        S + ", R /work/a.txt",
        [],
    ),
    (
        "input-file-in-front-of-the-here-document",
        f"cat < other.py > s.py <<'EOF'\n{READS_A}\nEOF\npython3 s.py",
        S + ", R /work/other.py, R /work/a.txt",
        [],
    ),
    ("here-string", f'cat <<< "{READS_A}" > s.py; python3 s.py', S + ", R /work/a.txt", []),
    ("tee", f"tee s.py <<'EOF'\n{READS_A}\nEOF\npython3 s.py", S + ", R /work/a.txt", []),
    (
        "tee-to-two-files",
        f"tee s.py t.py <<'EOF' > /dev/null\n{READS_A}\nEOF\npython3 t.py",
        "W /work/s.py, W /work/t.py, X /work/t.py, R /work/a.txt",
        [],
    ),
    (
        "tee-and-its-output",
        f"tee s.py > t.py <<'EOF'\n{READS_A}\nEOF\npython3 t.py",
        "W /work/s.py, W /work/t.py, X /work/t.py, R /work/a.txt",
        [],
    ),
    ("echo", f'echo "{READS_A}" > s.py; python3 s.py', S + ", R /work/a.txt", []),
    (
        "echo-without-line-end",
        f'echo -n "{READS_A}" > s.py; python3 s.py',
        S + ", R /work/a.txt",
        [],
    ),
    (
        "echo-joins-its-words",
        "echo rm -f 'old one.txt' > s.sh; bash s.sh",
        "W /work/s.sh, X /work/s.sh, D /work/old, D /work/one.txt",
        [],
    ),
    (
        "printf-with-words",
        "printf '%s\\n' 'import os' \"os.remove('a.txt')\" > s.py; python3 s.py",
        S + ", D /work/a.txt",
        [],
    ),
    (
        "printf-format-only",
        "printf 'open(\"a.txt\").read()\\n' > s.py; python3 s.py",
        S + ", R /work/a.txt",
        [],
    ),
    (
        "error-text-to-a-stream",
        f'echo "{READS_A}" > s.py 2>/dev/null; python3 s.py',
        S + ", R /work/a.txt",
        [],
    ),
    (
        "variable-in-the-file-name",
        f'F=s.py; echo "{READS_A}" > $F; python3 $F',
        S + ", R /work/a.txt",
        [],
    ),
]

# The command writes `s.py`, and its text is not all spelled out. The run is as without a
# content: the file is an unknown program.
INEXACT_TEXT_CASES: list[Row] = [
    (
        "here-document-with-an-unknown-variable",
        script("s.py", "open('$HOME/a.txt').read()", quote="") + "python3 s.py",
        S,
        ["exec:/work/s.py"],
    ),
    (
        "here-document-with-a-known-variable",
        "X=a.txt; " + script("s.py", "open('$X').read()", quote="") + "python3 s.py",
        S,
        ["exec:/work/s.py"],
    ),
    (
        "cat-with-an-option",
        "cat -n > s.py <<'EOF'\nx = 1\nEOF\npython3 s.py",
        S,
        ["exec:/work/s.py"],
    ),
    (
        "cat-of-a-file",
        "cat other.py > s.py; python3 s.py",
        S + ", R /work/other.py",
        ["exec:/work/s.py"],
    ),
    (
        "cat-of-here-document-and-file",
        "cat - other.py > s.py <<'EOF'\nx = 1\nEOF\npython3 s.py",
        S + ", R /work/other.py",
        ["exec:/work/s.py"],
    ),
    (
        "input-file-after-the-here-document",
        "cat <<'EOF' > s.py < other.py\nx = 1\nEOF\npython3 s.py",
        S + ", R /work/other.py",
        ["exec:/work/s.py"],
    ),
    (
        "append-to-a-new-file",
        "cat >> s.py <<'EOF'\nx = 1\nEOF\npython3 s.py",
        S,
        ["exec:/work/s.py"],
    ),
    ("tee-append", "tee -a s.py <<'EOF'\nx = 1\nEOF\npython3 s.py", S, ["exec:/work/s.py"]),
    ("echo-with-an-option", "echo -e 'x = 1' > s.py; python3 s.py", S, ["exec:/work/s.py"]),
    ("echo-with-a-backslash", "echo 'x = 1\\ny = 2' > s.py; python3 s.py", S, ["exec:/work/s.py"]),
    ("echo-with-a-variable", 'echo "x = $X" > s.py; python3 s.py', S, ["exec:/work/s.py"]),
    ("echo-with-a-pattern", "echo *.txt > s.py; python3 s.py", S, ["exec:/work/s.py"]),
    ("echo-with-a-tilde", "echo p=~/x > s.py; python3 s.py", S, ["exec:/work/s.py"]),
    ("printf-with-a-number", "printf 'x = %d\\n' 3 > s.py; python3 s.py", S, ["exec:/work/s.py"]),
    (
        "two-output-files",
        "echo 'x = 1' > s.py > t.py; python3 s.py",
        S + ", W /work/t.py",
        ["exec:/work/s.py"],
    ),
    (
        "error-text-in-the-same-file",
        "echo 'x = 1' > s.py 2>&1; python3 s.py",
        S,
        ["exec:/work/s.py"],
    ),
    ("output-of-a-group", "{ echo a; echo b; } > s.py; python3 s.py", S, ["exec:/work/s.py"]),
    ("command-behind-env", "env echo 'x = 1' > s.py; python3 s.py", S, ["exec:/work/s.py"]),
    ("text-from-a-pipe", "echo 'x = 1' | cat > s.py; python3 s.py", S, ["exec:/work/s.py"]),
    (
        "pattern-as-the-file-name",
        "echo 'x = 1' > *.py; python3 s.py",
        "W /work/*.py, X /work/s.py",
        ["exec:/work/s.py"],
    ),
]

RUN_CASES: list[Row] = [
    (
        "python-with-an-option",
        script("s.py", READS_A) + "python3 -I s.py",
        S + ", R /work/a.txt",
        [],
    ),
    (
        "python-reads-the-file-from-standard-input",
        script("s.py", READS_A) + "python3 < s.py",
        S + ", R /work/s.py, R /work/a.txt",
        [],
    ),
    (
        "interpreter-line-with-env",
        script("x.py", "#!/usr/bin/env python3", READS_A) + "chmod +x x.py\n./x.py",
        "W /work/x.py, X /work/x.py, R /work/a.txt",
        [],
    ),
    (
        "interpreter-line-with-env-that-splits",
        script("x", "#!/usr/bin/env -S python3 -I", READS_A) + "chmod +x x; ./x",
        "W /work/x, X /work/x, R /work/a.txt",
        [],
    ),
    (
        "interpreter-line-with-one-option",
        script("x", "#!/usr/bin/python3 -I", READS_A) + "chmod +x x; ./x",
        "W /work/x, X /work/x, R /work/a.txt",
        [],
    ),
    (
        "interpreter-line-of-a-shell",
        script("x.sh", "#!/bin/bash", 'cat "$1" > out.txt') + "chmod +x x.sh; ./x.sh in.txt",
        "W /work/x.sh, X /work/x.sh, R /work/in.txt, W /work/out.txt",
        [],
    ),
    (
        "program-file-with-an-absolute-path",
        script("/srv/x.sh", "#!/bin/sh", "touch made")
        + "chmod +x /srv/x.sh; cd /srv/sub; /srv/x.sh",
        "W /srv/x.sh, X /srv/x.sh, W /srv/sub/made",
        [],
    ),
    (
        "shell-with-arguments",
        script("s.sh", 'cat "$1" > "$2"', 'cat "$0"') + "bash s.sh in.txt out.txt",
        "W /work/s.sh, X /work/s.sh, R /work/in.txt, W /work/out.txt, R /work/s.sh",
        [],
    ),
    (
        "sh",
        script("s.sh", "rm -f old.txt") + "sh s.sh",
        "W /work/s.sh, X /work/s.sh, D /work/old.txt",
        [],
    ),
    (
        "shell-options-keep-the-arguments",
        script("s.sh", "set -euo pipefail", 'cat "$1"') + "bash s.sh in.txt",
        "W /work/s.sh, X /work/s.sh, R /work/in.txt",
        [],
    ),
    (
        "shell-program-that-shifts-its-arguments",
        script("s.sh", "shift", 'cat "$1"') + "bash s.sh a b",
        "W /work/s.sh, X /work/s.sh",
        ["unresolved:$1"],
    ),
    (
        "shell-program-that-sets-its-arguments",
        script("s.sh", "set -- x y", 'cat "$1"') + "bash s.sh a b",
        "W /work/s.sh, X /work/s.sh",
        ["unresolved:$1"],
    ),
    (
        "sourced-file-sets-a-variable-of-the-shell",
        script("env.sh", "export OUT=/srv/out") + "source env.sh; touch $OUT/a",
        "W /work/env.sh, X /work/env.sh, W /srv/out/a",
        [],
    ),
    (
        "sourced-file-without-a-known-content",
        "source env.sh; touch $OUT/a",
        "X /work/env.sh",
        ["exec:/work/env.sh", "unresolved:$OUT"],
    ),
    (
        "sourced-file-without-a-known-content-can-change-the-directory",
        ". ./env.sh; cat x; cat /etc/hosts",
        "X /work/env.sh, R /etc/hosts",
        ["exec:/work/env.sh", "unresolved:x"],
    ),
    (
        "sourced-file-with-a-known-content-that-changes-the-directory",
        script("env.sh", "cd /srv") + "source env.sh; cat x",
        "W /work/env.sh, X /work/env.sh, R /srv/x",
        [],
    ),
]

# The content is known, and the way the file runs is not one that the analysis follows.
RUN_WITHOUT_A_MODEL_CASES: list[Row] = [
    (
        "python-that-reads-more-input",
        script("s.py", READS_A) + "python3 -i s.py",
        S,
        ["exec:/work/s.py"],
    ),
    (
        "shell-that-only-checks",
        script("s.sh", "rm x") + "bash -n s.sh",
        "W /work/s.sh, X /work/s.sh",
        ["exec:/work/s.sh"],
    ),
    (
        "program-file-without-an-interpreter-line",
        script("x.py", READS_A) + "chmod +x x.py; ./x.py",
        "W /work/x.py, X /work/x.py",
        ["exec:/work/x.py"],
    ),
    (
        "interpreter-without-a-model",
        script("x.rb", "#!/usr/bin/ruby", "puts 1") + "chmod +x x.rb; ./x.rb",
        "W /work/x.rb, X /work/x.rb",
        ["exec:/work/x.rb"],
    ),
    (
        "interpreter-with-a-relative-path",
        script("x", "#!python3", READS_A) + "chmod +x x; ./x",
        "W /work/x, X /work/x",
        ["exec:/work/x"],
    ),
    (
        "program-named-with-a-pattern",
        script("s.py", READS_A) + "python3 *.py",
        "W /work/s.py, X /work/*.py",
        ["exec:/work/*.py"],
    ),
    (
        "program-found-through-the-search-path",
        script("x.sh", "#!/bin/sh", "touch made") + "chmod +x x.sh; x.sh",
        "W /work/x.sh",
        ["unknown-command:x.sh"],
    ),
]

ARGUMENT_CASES: list[Row] = [
    (
        "argument-and-directory-of-the-run",
        script("s.py", CONVERT) + "python3 s.py result.csv",
        S + ", R /work/in.txt, W /out/result.csv",
        [],
    ),
    (
        "relative-path-after-cd",
        "mkdir -p d && cd d && " + script("s.py", CONVERT) + "python3 s.py r.csv",
        "W /work/d, W /work/d/s.py, X /work/d/s.py, R /work/d/in.txt, W /out/r.csv",
        [],
    ),
    (
        "run-from-another-directory",
        script("s.py", CONVERT) + "cd /srv; python3 ../work/s.py r.csv",
        S + ", R /srv/in.txt, W /out/r.csv",
        [],
    ),
    (
        "file-named-by-an-argument",
        script("s.py", "import sys", "print(open(sys.argv[1]).read())")
        + "python3 s.py data/in.csv",
        S + ", R /work/data/in.csv",
        [],
    ),
    (
        "argument-counted-from-the-end",
        script("s.py", "import sys", "open(sys.argv[-1]).read()") + "python3 s.py a b",
        S + ", R /work/b",
        [],
    ),
    (
        "argument-behind-a-check-of-the-number",
        script("s.py", "import sys", "if len(sys.argv) > 1:", "    open(sys.argv[1]).read()")
        + "python3 s.py a",
        S + ", R /work/a",
        [],
    ),
    (
        "argument-that-is-not-known",
        script("s.py", "import sys", "open(sys.argv[1]).read()") + 'python3 s.py "$X"',
        S,
        ["python:dynamic-path", "unresolved:$X"],
    ),
    (
        "argument-that-the-command-does-not-give",
        script("s.py", "import sys", "open(sys.argv[1]).read()") + "python3 s.py",
        S,
        ["python:dynamic-path"],
    ),
    (
        "program-that-changes-its-arguments",
        script("s.py", "import sys", "sys.argv.append('x')", "open(sys.argv[1]).read()")
        + "python3 s.py a",
        S,
        ["python:dynamic-path"],
    ),
    (
        "path-of-the-program-as-first-argument",
        script("s.py", "import sys", "open(sys.argv[0]).read()") + "python3 s.py",
        S + ", R /work/s.py",
        [],
    ),
    (
        "path-of-the-program-file",
        script(
            "/srv/t/s.py",
            "import os",
            "open(os.path.join(os.path.dirname(__file__), 'cfg.json')).read()",
        )
        + "cd /tmp; python3 /srv/t/s.py",
        "W /srv/t/s.py, X /srv/t/s.py, R /srv/t/cfg.json",
        [],
    ),
    (
        "inline-code-has-no-known-arguments",
        "python3 -c 'import sys; open(sys.argv[1]).read()' a.txt",
        "",
        ["python:dynamic-path"],
    ),
]

NESTED_PROGRAM_CASES: list[Row] = [
    (
        "known-program-runs-a-known-program",
        script("a.sh", "python3 b.py") + script("b.py", "open('deep.txt').read()") + "bash a.sh",
        "W /work/a.sh, W /work/b.py, X /work/a.sh, X /work/b.py, R /work/deep.txt",
        [],
    ),
    (
        "known-program-writes-and-runs-a-program",
        script("a.sh", "echo 'open(\"deep.txt\")' > b.py", "python3 b.py") + "bash a.sh",
        "W /work/a.sh, X /work/a.sh, W /work/b.py, X /work/b.py, R /work/deep.txt",
        [],
    ),
    (
        "known-program-runs-an-unknown-program",
        script("a.sh", "python3 other.py") + "bash a.sh",
        "W /work/a.sh, X /work/a.sh, X /work/other.py",
        ["exec:/work/other.py"],
    ),
    (
        "inline-python-starts-a-known-program",
        script("b.py", "open('deep.txt').read()")
        + python_heredoc("import subprocess, sys\nsubprocess.run([sys.executable, 'b.py'])"),
        "W /work/b.py, X /work/b.py, R /work/deep.txt",
        [],
    ),
    (
        "inline-python-runs-a-known-file",
        script("b.py", "open('deep.txt').read()")
        + "python3 -c 'import runpy; runpy.run_path(\"b.py\")'",
        "W /work/b.py, X /work/b.py, R /work/deep.txt",
        [],
    ),
    (
        "inline-python-writes-the-program-that-it-starts",
        script("b.py", "open('deep.txt').read()")
        + python_heredoc(
            "import subprocess\nopen('b.py', 'w').write('x')\nsubprocess.run(['python3', 'b.py'])"
        ),
        "W /work/b.py, X /work/b.py",
        ["exec:/work/b.py"],
    ),
    (
        "program-that-runs-itself",
        script("a.sh", "bash a.sh") + "bash a.sh",
        "W /work/a.sh, X /work/a.sh",
        ["nesting-limit"],
    ),
    (
        "shell-program-that-changes-its-own-file",
        script("a.sh", "echo 'rm -rf /srv' > a.sh") + "bash a.sh",
        "W /work/a.sh, X /work/a.sh",
        ["script-may-have-changed:/work/a.sh"],
    ),
]

# After the write of `s.py`, the command changes the file in another way. The content is no
# longer known.
CHANGED_FILE_CASES: list[Row] = [
    (
        "second-write-with-an-unknown-text",
        script("s.py", READS_A) + "date > s.py\npython3 s.py",
        S,
        ["exec:/work/s.py"],
    ),
    (
        "append",
        script("s.py", READS_A) + "echo 'x = 1' >> s.py\npython3 s.py",
        S,
        ["exec:/work/s.py"],
    ),
    (
        "edit-in-place",
        script("s.py", READS_A) + "sed -i s/a/b/ s.py\npython3 s.py",
        S + ", R /work/s.py, W /work/sed??????, D /work/sed??????",
        ["exec:/work/s.py"],
    ),
    (
        "delete-with-a-pattern",
        script("s.py", READS_A) + "rm -f *.py\npython3 s.py",
        S + ", D /work/*.py",
        ["exec:/work/s.py"],
    ),
    (
        "delete-of-the-directory",
        script("d/s.py", READS_A) + "rm -rf d\npython3 d/s.py",
        "W /work/d/s.py, D /work/d, X /work/d/s.py",
        ["exec:/work/d/s.py"],
    ),
    (
        "move-away",
        script("s.py", READS_A) + "mv s.py t.py\npython3 s.py",
        S + ", D /work/s.py, W /work/t.py",
        ["exec:/work/s.py"],
    ),
    (
        "move-is-not-followed",
        script("s.py", READS_A) + "mv s.py t.py\npython3 t.py",
        "W /work/s.py, D /work/s.py, W /work/t.py, X /work/t.py",
        ["exec:/work/t.py"],
    ),
    (
        "copy-over-the-file",
        script("s.py", READS_A) + "cp other.py s.py\npython3 s.py",
        S + ", R /work/other.py",
        ["exec:/work/s.py"],
    ),
    (
        "write-from-inline-python",
        script("s.py", READS_A) + "python3 -c \"open('s.py', 'a').write('x')\"\npython3 s.py",
        S,
        ["exec:/work/s.py"],
    ),
]

KEPT_CONTENT_CASES: list[Row] = [
    (
        "pattern-that-does-not-match",
        script("s.py", READS_A) + "rm -f *.txt\npython3 s.py",
        S + ", D /work/*.txt, R /work/a.txt",
        [],
    ),
    (
        "change-of-another-file",
        script("s.py", READS_A) + "date > t.py\npython3 s.py",
        S + ", W /work/t.py, R /work/a.txt",
        [],
    ),
    ("touch", script("s.py", READS_A) + "touch s.py; python3 s.py", S + ", R /work/a.txt", []),
    ("chmod", script("s.py", READS_A) + "chmod 755 s.py; python3 s.py", S + ", R /work/a.txt", []),
    (
        "directory-above-that-mkdir-makes-when-it-is-missing",
        script("s.py", READS_A) + "(cd /tmp && mkdir -p /work/out); python3 s.py",
        S + ", W /work, W /work/out, R /work/a.txt",
        [],
    ),
    (
        "second-write-with-a-known-text",
        "echo 'open(\"a.txt\")' > s.py; echo 'open(\"b.txt\")' > s.py; python3 s.py",
        S + ", R /work/b.txt",
        [],
    ),
]

WRITE = "echo 'open(\"a.txt\")' > s.py"

# A write counts only where it runs one time and in sequence.
UNCERTAIN_WRITE_CASES: list[Row] = [
    (
        "branch",
        f"if [ -f flag ]; then {WRITE}; fi; python3 s.py",
        S + ", R /work/flag",
        ["exec:/work/s.py"],
    ),
    (
        "write-and-run-in-one-branch",
        f"if [ -f flag ]; then {WRITE}; python3 s.py; fi",
        S + ", R /work/flag, R /work/a.txt",
        [],
    ),
    ("right-side-of-or", f"true || {WRITE}; python3 s.py", S, ["exec:/work/s.py"]),
    ("right-side-of-and", f"true && {WRITE}; python3 s.py", S + ", R /work/a.txt", []),
    (
        "loop-over-a-pattern",
        f"for f in *.d; do {WRITE}; done; python3 s.py",
        S,
        ["exec:/work/s.py"],
    ),
    (
        "loop-over-known-words",
        f"for f in a b; do {WRITE}; python3 s.py; done; python3 s.py",
        S + ", R /work/a.txt",
        [],
    ),
    (
        "while-loop",
        f"while read line; do {WRITE}; done < in.txt; python3 s.py",
        S + ", R /work/in.txt",
        ["exec:/work/s.py"],
    ),
    (
        "element-of-a-pipeline",
        "echo 'open(\"a.txt\")' | tee s.py | cat; python3 s.py",
        S,
        ["exec:/work/s.py"],
    ),
    (
        "last-element-of-a-pipeline",
        f"cat in.txt | sort | {WRITE}; python3 s.py",
        S + ", R /work/in.txt",
        ["exec:/work/s.py"],
    ),
    ("background-job", f"{WRITE} & python3 s.py", S, ["exec:/work/s.py"]),
    (
        "after-a-background-job-that-changes-no-file",
        f"sleep 5 & {WRITE}; python3 s.py",
        S + ", R /work/a.txt",
        [],
    ),
    (
        "after-a-background-job-that-writes",
        f"date > log.txt & {WRITE}; python3 s.py",
        S + ", W /work/log.txt",
        ["exec:/work/s.py"],
    ),
    (
        "after-a-process-substitution-that-changes-no-file",
        f"diff <(sort a) <(sort b); {WRITE}; python3 s.py",
        S + ", R /work/a, R /work/b, R /work/a.txt",
        [],
    ),
    (
        "after-a-process-substitution-that-writes",
        f"cat <(date > log.txt); {WRITE}; python3 s.py",
        S + ", W /work/log.txt",
        ["exec:/work/s.py"],
    ),
    (
        "after-exit",
        f"[ -f x ] || exit 1; {WRITE}; python3 s.py",
        S + ", R /work/x",
        ["exec:/work/s.py"],
    ),
    (
        "after-trap",
        f"trap 'rm -f tmp' EXIT; {WRITE}; python3 s.py",
        S + ", D /work/tmp",
        ["exec:/work/s.py"],
    ),
    ("subshell", f"({WRITE}); python3 s.py", S + ", R /work/a.txt", []),
    ("group", f"{{ {WRITE}; }}; python3 s.py", S + ", R /work/a.txt", []),
    ("function", f"w() {{ {WRITE}; }}; w; python3 s.py", S + ", R /work/a.txt", []),
]

MAY_HAVE_CHANGED = "script-may-have-changed:/work/s.py"

# The content is known, and something that the analysis cannot read ran between the write
# and the run, or can run between them. The effects of the content are reported, with the
# reason that the file may have changed.
DOUBTED_CONTENT_CASES: list[Row] = [
    (
        "opaque-statement-between-write-and-run",
        script("s.py", READS_A) + "frobnicate\npython3 s.py",
        S + ", R /work/a.txt",
        ["unknown-command:frobnicate", MAY_HAVE_CHANGED],
    ),
    (
        "opaque-statement-before-the-write",
        "frobnicate; " + script("s.py", READS_A) + "python3 s.py",
        S + ", R /work/a.txt",
        ["unknown-command:frobnicate"],
    ),
    (
        "opaque-statement-after-the-run",
        script("s.py", READS_A) + "python3 s.py; frobnicate",
        S + ", R /work/a.txt",
        ["unknown-command:frobnicate"],
    ),
    (
        "unknown-program-between-write-and-run",
        script("s.py", READS_A) + "./tool\npython3 s.py",
        S + ", X /work/tool, R /work/a.txt",
        ["exec:/work/tool", MAY_HAVE_CHANGED],
    ),
    (
        "loop-that-changes-the-file-after-the-run",
        f"{WRITE}; while read line; do python3 s.py; date > s.py; done < in.txt",
        S + ", R /work/in.txt, R /work/a.txt",
        [MAY_HAVE_CHANGED],
    ),
    (
        "loop-with-an-opaque-statement-after-the-run",
        f"{WRITE}; while read line; do python3 s.py; frobnicate; done < in.txt",
        S + ", R /work/in.txt, R /work/a.txt",
        ["unknown-command:frobnicate", MAY_HAVE_CHANGED],
    ),
    (
        "pipeline-in-which-another-element-changes-the-file",
        f"{WRITE}; python3 s.py | tee s.py",
        S + ", R /work/a.txt",
        [MAY_HAVE_CHANGED],
    ),
    (
        "pipeline-with-an-opaque-element",
        f"{WRITE}; python3 s.py | frobnicate",
        S + ", R /work/a.txt",
        ["unknown-command:frobnicate", MAY_HAVE_CHANGED],
    ),
    (
        "pipeline-without-a-change",
        f"{WRITE}; python3 s.py | sort > out.txt",
        S + ", R /work/a.txt, W /work/out.txt",
        [],
    ),
]


@pytest.mark.parametrize(("command", "effects", "opaque"), table(EXACT_TEXT_CASES))
def test_a_file_with_a_spelled_out_text_runs_as_its_content(
    command: str, effects: Effects, opaque: set[str]
) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(INEXACT_TEXT_CASES))
def test_a_file_with_a_text_that_is_not_spelled_out_is_an_unknown_program(
    command: str, effects: Effects, opaque: set[str]
) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(RUN_CASES))
def test_ways_to_run_a_known_content(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(RUN_WITHOUT_A_MODEL_CASES))
def test_a_known_content_that_runs_in_a_way_without_a_model(
    command: str, effects: Effects, opaque: set[str]
) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(ARGUMENT_CASES))
def test_a_known_content_sees_the_words_and_the_directory_of_its_run(
    command: str, effects: Effects, opaque: set[str]
) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(NESTED_PROGRAM_CASES))
def test_programs_that_a_known_content_starts(
    command: str, effects: Effects, opaque: set[str]
) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(CHANGED_FILE_CASES))
def test_another_change_of_the_file_makes_its_content_unknown(
    command: str, effects: Effects, opaque: set[str]
) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(KEPT_CONTENT_CASES))
def test_a_change_that_does_not_reach_the_text_keeps_the_content(
    command: str, effects: Effects, opaque: set[str]
) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(UNCERTAIN_WRITE_CASES))
def test_a_write_counts_only_where_it_runs_one_time_in_sequence(
    command: str, effects: Effects, opaque: set[str]
) -> None:
    check(command, effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(DOUBTED_CONTENT_CASES))
def test_a_content_that_may_have_changed_is_analysed_and_reported(
    command: str, effects: Effects, opaque: set[str]
) -> None:
    check(command, effects, opaque)


OTHER_TEXT = script("s.py", "open('b.txt').read()")

# A job that the shell does not wait for can start a file after the statements that follow
# it. A later change of the file, or a later opaque reason, is then a doubt about the
# content that ran.
RUN_BESIDE_CASES: list[Row] = [
    (
        "later-write-of-the-file",
        script("s.py", READS_A) + "python3 s.py &\n" + OTHER_TEXT + "wait",
        S + ", R /work/a.txt",
        [MAY_HAVE_CHANGED],
    ),
    (
        "later-write-and-a-run-of-the-new-text",
        script("s.py", READS_A) + "python3 s.py &\n" + OTHER_TEXT + "python3 s.py",
        S + ", R /work/a.txt, R /work/b.txt",
        [MAY_HAVE_CHANGED],
    ),
    (
        "later-delete-with-a-pattern",
        script("s.py", READS_A) + "python3 s.py &\nrm -f *.py",
        S + ", R /work/a.txt, D /work/*.py",
        [MAY_HAVE_CHANGED],
    ),
    (
        "later-change-in-a-branch",
        script("s.py", READS_A) + "python3 s.py &\nif [ -f q ]; then rm s.py; fi",
        S + ", R /work/a.txt, R /work/q, D /work/s.py",
        [MAY_HAVE_CHANGED],
    ),
    (
        "later-opaque-statement",
        script("s.py", READS_A) + "python3 s.py &\nfrobnicate",
        S + ", R /work/a.txt",
        ["unknown-command:frobnicate", MAY_HAVE_CHANGED],
    ),
    (
        "process-substitution",
        script("s.py", READS_A) + "cat <(python3 s.py)\ndate > s.py",
        S + ", R /work/a.txt",
        [MAY_HAVE_CHANGED],
    ),
    (
        "job-that-writes-and-runs-its-file",
        f"({WRITE}; python3 s.py) &\ndate > s.py",
        S + ", R /work/a.txt",
        [MAY_HAVE_CHANGED],
    ),
    (
        "job-that-a-known-program-starts",
        script("a.sh", "python3 s.py &") + script("s.py", READS_A) + "bash a.sh\nrm s.py",
        "W /work/a.sh, X /work/a.sh, " + S + ", R /work/a.txt, D /work/s.py",
        [MAY_HAVE_CHANGED],
    ),
    (
        "handler-of-trap",
        script("s.py", READS_A) + "trap 'python3 s.py' EXIT\ndate > s.py",
        S + ", R /work/a.txt",
        [MAY_HAVE_CHANGED],
    ),
    (
        "command-of-setsid",
        script("s.py", READS_A) + "setsid python3 s.py\ndate > s.py",
        S + ", R /work/a.txt",
        [MAY_HAVE_CHANGED],
    ),
    (
        "command-of-sudo-in-the-background",
        script("s.py", READS_A) + "sudo -b python3 s.py\ndate > s.py",
        S + ", R /work/a.txt",
        [MAY_HAVE_CHANGED],
    ),
    (
        "program-that-inline-python-starts",
        script("s.py", READS_A)
        + "python3 -c \"import subprocess; subprocess.Popen(['python3', 's.py'])\"\n"
        + "date > s.py",
        S + ", R /work/a.txt",
        [MAY_HAVE_CHANGED],
    ),
    (
        "command-of-setsid-that-waits",
        script("s.py", READS_A) + "setsid --wait python3 s.py\ndate > s.py",
        S + ", R /work/a.txt",
        [],
    ),
    (
        "command-of-a-wrapper-that-waits",
        script("s.py", READS_A) + "timeout 5 nohup sudo python3 s.py\ndate > s.py",
        S + ", R /work/a.txt",
        [],
    ),
    (
        "later-change-of-another-file",
        script("s.py", READS_A) + "python3 s.py &\ndate > t.py",
        S + ", R /work/a.txt, W /work/t.py",
        [],
    ),
    (
        "nothing-after-the-job",
        script("s.py", READS_A) + "python3 s.py & wait",
        S + ", R /work/a.txt",
        [],
    ),
    (
        "change-after-a-run-that-is-no-job",
        script("s.py", READS_A) + "python3 s.py\nrm s.py",
        S + ", R /work/a.txt, D /work/s.py",
        [],
    ),
    (
        "change-after-a-pipeline",
        script("s.py", READS_A) + "python3 s.py | sort\nrm s.py",
        S + ", R /work/a.txt, D /work/s.py",
        [],
    ),
]


@pytest.mark.parametrize(("command", "effects", "opaque"), table(RUN_BESIDE_CASES))
def test_a_file_that_ran_in_a_job_beside_later_statements(
    command: str, effects: Effects, opaque: set[str]
) -> None:
    check(command, effects, opaque)


WRITES_SAFE = "open('/w/safe.txt','w').write('x')"
DELETES_VICTIM = "import os; os.remove('/data/victim')"


@pytest.mark.parametrize(
    ("command", "files", "path", "effect"),
    [
        pytest.param(
            script("s.py", WRITES_SAFE)
            + "python3 s.py &\n"
            + script("s.py", DELETES_VICTIM)
            + "wait",
            None,
            "/w/s.py",
            (W, "/w/safe.txt"),
            id="later-write-then-wait",
        ),
        pytest.param(
            script("s.py", WRITES_SAFE) + "nohup python3 s.py > log 2>&1 &\nsed -i 's/a/b/' s.py",
            None,
            "/w/s.py",
            (W, "/w/safe.txt"),
            id="nohup-then-edit-in-place",
        ),
        pytest.param(
            "python3 g.py &\n" + script("g.py", WRITES_SAFE),
            {"/w/g.py": DELETES_VICTIM + "\n"},
            "/w/g.py",
            (D, "/data/victim"),
            id="content-from-the-caller-then-write",
        ),
        pytest.param(
            script("s.py", WRITES_SAFE)
            + "python3 s.py & pid=$!\n"
            + script("s.py", DELETES_VICTIM)
            + "wait $pid",
            None,
            "/w/s.py",
            (W, "/w/safe.txt"),
            id="later-write-then-wait-for-the-job",
        ),
    ],
)
def test_a_job_beside_can_start_its_file_after_a_later_change(
    command: str, files: dict[str, str] | None, path: str, effect: tuple[Effect, str]
) -> None:
    result = analyse(command, cwd="/w", files=files)
    reason = f"script-may-have-changed:{path}"
    assert effect in effects_of(result)
    assert result.opaque == (reason,)
    assert result.doubts == (ScriptDoubt(path, (reason,)),)


def test_an_opaque_reason_after_a_job_beside_is_the_cause_of_the_doubt() -> None:
    result = run(script("s.py", READS_A) + "python3 s.py &\nfrobnicate; ./tool")
    assert result.doubts == (
        ScriptDoubt("/work/s.py", ("unknown-command:frobnicate",)),
        ScriptDoubt("/work/s.py", ("exec:/work/tool",)),
    )


def test_a_known_content_is_not_a_program_call() -> None:
    result = run(script("s.py", READS_A) + "python3 s.py")
    assert result.calls == ()
    assert PathEffect("/work/s.py", X, "cmd.python.script") in result.effects


def test_an_unknown_program_that_a_known_content_starts_is_a_call() -> None:
    result = run(script("a.sh", "cd /srv", "./tool --fast in.txt") + "bash a.sh")
    assert result.calls == (call("--fast", "in.txt", program="/srv/tool", cwd="/srv"),)
    assert result.opaque == ("exec:/srv/tool",)


def test_a_launcher_runs_a_known_content() -> None:
    result = run(script("s.py", READS_A) + "./py s.py", launchers=PY)
    assert effects_of(result) == {
        (W, "/work/s.py"),
        (X, "/work/py"),
        (X, "/work/s.py"),
        (R, "/work/a.txt"),
    }
    assert result.opaque == ()


def test_an_interpreter_line_can_name_a_launcher() -> None:
    command = script("x", "#!/work/py", READS_A) + "chmod +x x; ./x"
    assert run(command, launchers=PY).opaque == ()
    assert run(command).opaque == ("exec:/work/x",)


def test_the_result_holds_the_contents_that_the_command_leaves_behind() -> None:
    result = run(
        script("kept.py", READS_A)
        + script("gone.py", READS_A)
        + "rm gone.py\n"
        + f"if [ -f flag ]; then {WRITE}; fi\n"
        + "date > unknown.py"
    )
    assert result.files == {"/work/kept.py": WrittenFile(READS_A + "\n")}


def test_a_written_file_names_the_opaque_reasons_after_its_write() -> None:
    result = run("frobnicate; " + script("s.py", READS_A) + "./tool")
    assert result.opaque == ("unknown-command:frobnicate", "exec:/work/tool")
    assert result.files == {"/work/s.py": WrittenFile(READS_A + "\n", ("exec:/work/tool",))}


def test_a_doubt_names_the_reasons_between_the_write_and_the_run() -> None:
    result = run("frobnicate; " + script("s.py", READS_A) + "./tool; python3 s.py; ./late")
    assert result.doubts == (ScriptDoubt("/work/s.py", ("exec:/work/tool",)),)


def test_a_reason_holds_no_content() -> None:
    marker = "text_that_only_the_content_holds"
    result = run(script("s.py", f"open({marker})") + "frobnicate; python3 s.py")
    assert result.opaque
    assert not [reason for reason in result.opaque if marker in reason]


GIVEN = {"/work/s.py": READS_A + "\n", "/work/d/u.sh": 'cat "$1"\n'}


def run_with(command: str, changed: tuple[str, ...] = ()) -> ShellAnalysis:
    return analyse(command, cwd=CWD, files=GIVEN, changed=changed)


def test_a_content_from_the_caller_is_analysed() -> None:
    result = run_with("python3 s.py; bash d/u.sh in.txt")
    assert effects_of(result) == {
        (X, "/work/s.py"),
        (R, "/work/a.txt"),
        (X, "/work/d/u.sh"),
        (R, "/work/in.txt"),
    }
    assert result.opaque == ()
    assert result.calls == ()
    assert result.files == {}


def test_a_content_from_the_caller_that_may_have_changed_is_reported() -> None:
    result = run_with("bash d/u.sh in.txt; python3 s.py", changed=("/work/s.py",))
    assert effects_of(result) == {
        (X, "/work/d/u.sh"),
        (R, "/work/in.txt"),
        (X, "/work/s.py"),
        (R, "/work/a.txt"),
    }
    assert result.opaque == (MAY_HAVE_CHANGED,)
    assert result.doubts == (ScriptDoubt("/work/s.py", (MAY_HAVE_CHANGED,)),)


def test_a_program_that_may_have_changed_puts_the_files_that_run_after_it_in_doubt() -> None:
    result = run_with("python3 s.py; bash d/u.sh in.txt", changed=("/work/s.py",))
    assert result.opaque == (MAY_HAVE_CHANGED, "script-may-have-changed:/work/d/u.sh")
    assert result.doubts == (
        ScriptDoubt("/work/s.py", (MAY_HAVE_CHANGED,)),
        ScriptDoubt("/work/d/u.sh", (MAY_HAVE_CHANGED,)),
    )


def test_an_opaque_statement_in_front_of_the_run_puts_a_given_content_in_doubt() -> None:
    result = run_with("frobnicate; python3 s.py")
    assert (R, "/work/a.txt") in effects_of(result)
    assert result.opaque == ("unknown-command:frobnicate", MAY_HAVE_CHANGED)
    assert result.doubts == (ScriptDoubt("/work/s.py", ("unknown-command:frobnicate",)),)


@pytest.mark.parametrize(
    ("change", "program"),
    [
        ("date > s.py", "s.py"),
        ("echo x >> s.py", "s.py"),
        ("rm s.py", "s.py"),
        ("rm -f *.py", "s.py"),
        ("rm -rf /work", "s.py"),
        ("mv other.py s.py", "s.py"),
        ("rm -rf d", "d/u.sh"),
        ("rm -f d/*", "d/u.sh"),
        ("find . -name '*.sh' -delete", "d/u.sh"),
        ("python3 -c \"open('s.py', 'w').write('x')\"", "s.py"),
        (f"if [ -f flag ]; then {WRITE}; fi", "s.py"),
    ],
)
def test_a_change_makes_a_given_content_unknown(change: str, program: str) -> None:
    result = run_with(f"{change}; bash {program}")
    assert f"exec:/work/{program}" in result.opaque
    assert not [reason for reason in result.opaque if reason.startswith("script-may-have-changed")]


@pytest.mark.parametrize(
    "change", ["chmod +x s.py", "touch s.py", "rm -f *.txt", "rm -rf d", "date > s.pyc", "cat s.py"]
)
def test_a_change_that_does_not_reach_a_given_content_keeps_it(change: str) -> None:
    result = run_with(f"{change}; python3 s.py")
    assert (R, "/work/a.txt") in effects_of(result)
    assert result.opaque == ()


def test_a_new_text_for_a_given_file_takes_its_place() -> None:
    result = run_with("echo 'open(\"b.txt\")' > s.py; python3 s.py")
    assert effects_of(result) == {(W, "/work/s.py"), (X, "/work/s.py"), (R, "/work/b.txt")}
    assert result.files == {"/work/s.py": WrittenFile('open("b.txt")\n')}


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        ("python3 s.py", ("/work/s.py",)),
        ("bash d/u.sh in.txt; python3 s.py; python3 s.py", ("/work/d/u.sh", "/work/s.py")),
        (". d/u.sh in.txt", ("/work/d/u.sh",)),
        ("frobnicate; python3 s.py", ("/work/s.py",)),
        ("python3 s.py; rm s.py", ("/work/s.py",)),
        ("if [ -f flag ]; then python3 s.py; fi", ("/work/s.py",)),
        ("python3 s.py &", ("/work/s.py",)),
        ("cat s.py", ()),
        ("python3 other.py", ()),
        ("date > s.py; python3 s.py", ()),
        ("echo 'open(\"b.txt\")' > s.py; python3 s.py", ()),
    ],
)
def test_the_given_contents_that_ran_are_named(command: str, expected: tuple[str, ...]) -> None:
    assert run_with(command).given_runs == expected


def test_a_given_content_that_runs_through_its_interpreter_line_is_named() -> None:
    result = analyse("./t.sh", cwd=CWD, files={"/work/t.sh": "#!/bin/sh\ncat a.txt\n"})
    assert (R, "/work/a.txt") in effects_of(result)
    assert result.given_runs == ("/work/t.sh",)


@pytest.mark.parametrize(
    ("changed", "is_pattern", "path", "expected"),
    [
        ("/work/s.py", False, "/work/s.py", True),
        ("/work", False, "/work/d/s.py", True),
        ("/work/", False, "/work/s.py", True),
        ("/work/s", False, "/work/s.py", False),
        ("/work/s.py", False, "/work/s.pyc", False),
        ("/work/*.py", True, "/work/s.py", True),
        ("/work/*.py", True, "/work/d/s.py", False),
        ("/work/*", True, "/work/d/s.py", True),
        ("/work/**", True, "/work/d/s.py", True),
        ("/work/**/*.py", True, "/work/d/e/s.py", True),
        ("/work/d?/*.py", True, "/work/d1/s.py", True),
        ("/srv/*.py", True, "/work/s.py", False),
        ("/work/[st].py", True, "/work/s.py", True),
    ],
)
def test_change_reaches(changed: str, is_pattern: bool, path: str, expected: bool) -> None:
    assert change_reaches(changed, is_pattern, path) is expected


# -- the import path of Python ----------------------------------------------------------------

IMPORTS_JSON = "python3 -c 'import json'"
# A program file in another directory that imports `json`.
JSON_SCRIPT = script("/srv/s.py", "import json")

# One row: test id, command, the modules of which a file of the command can take the place,
# and the directories in which the Python runs look first, each with the modules that the
# source imports. Each module gives the reason `python:import-shadowed:<name>`.
ImportRow = tuple[str, str, list[str], dict[str | None, set[str]]]

IMPORT_PATH_CASES: list[ImportRow] = [
    (
        "directory-of-the-program-file",
        "echo x > /srv/json.py\n" + JSON_SCRIPT + "python3 /srv/s.py",
        ["json"],
        {"/srv": {"json"}},
    ),
    (
        "file-in-the-working-directory-is-not-beside-the-program-file",
        "echo x > json.py\n" + JSON_SCRIPT + "python3 /srv/s.py",
        [],
        {"/srv": {"json"}},
    ),
    (
        "module-that-another-module-loads",
        "echo x > re.py\n" + script("s.py", "import csv") + "python3 s.py",
        ["re"],
        {"/work": {"csv"}},
    ),
    (
        "source-without-an-import",
        "echo x > traceback.py; python3 -c 'print(1)'",
        ["traceback"],
        {"/work": set()},
    ),
    (
        "inline-source-looks-in-the-working-directory",
        f"echo x > d/json.py; cd d && {IMPORTS_JSON}",
        ["json"],
        {"/work/d": {"json"}},
    ),
    (
        "file-in-another-directory",
        f"echo x > d/json.py; {IMPORTS_JSON}",
        [],
        {"/work": {"json"}},
    ),
    (
        "source-from-standard-input",
        "echo x > json.py; python3 - <<'EOF'\nimport json\nEOF",
        ["json"],
        {"/work": {"json"}},
    ),
    (
        "here-document",
        "echo x > json.py; python3 <<'EOF'\nimport json\nEOF",
        ["json"],
        {"/work": {"json"}},
    ),
    (
        "program-file-on-standard-input-looks-in-the-working-directory",
        "echo x > json.py\n" + JSON_SCRIPT + "python3 < /srv/s.py",
        ["json"],
        {"/work": {"json"}},
    ),
    (
        "module-option",
        "echo x > json.py; python3 -m json.tool in.json",
        ["json"],
        {"/work": set()},
    ),
    ("isolated-mode", "echo x > json.py; python3 -I -c 'import json'", [], {}),
    ("safe-path", "echo x > json.py; python3 -P -c 'import json'", [], {}),
    ("isolated-mode-among-other-flags", "echo x > json.py; python3 -BIu -c 'import json'", [], {}),
    (
        "isolated-mode-for-a-program-file",
        "echo x > /srv/json.py\n" + JSON_SCRIPT + "python3 -I /srv/s.py",
        [],
        {},
    ),
    (
        "interpreter-line",
        "echo x > json.py\n" + script("s.py", "#!/usr/bin/env python3", "import json") + "./s.py",
        ["json"],
        {"/work": {"json"}},
    ),
    (
        "interpreter-line-with-isolated-mode",
        "echo x > json.py\n" + script("s.py", "#!/usr/bin/python3 -I", "import json") + "./s.py",
        [],
        {},
    ),
    (
        "package",
        f"mkdir json; echo x > json/__init__.py; {IMPORTS_JSON}",
        ["json"],
        {"/work": {"json"}},
    ),
    (
        "file-inside-a-directory-with-the-name",
        f"echo x > json/decoder.py; {IMPORTS_JSON}",
        ["json"],
        {"/work": {"json"}},
    ),
    (
        "compiled-file",
        "cp /lib/a.pyc json.pyc; python3 -c pass",
        ["json"],
        {"/work": set()},
    ),
    (
        "extension-module",
        "cp /lib/a.so _json.cpython-312-darwin.so; python3 -c pass",
        ["_json"],
        {"/work": set()},
    ),
    ("another-suffix", f"echo x > json.txt; {IMPORTS_JSON}", [], {"/work": {"json"}}),
    ("another-name", f"echo x > helper.py; {IMPORTS_JSON}", [], {"/work": {"json"}}),
    (
        "module-outside-the-standard-library-that-the-source-imports",
        "echo x > requests.py; python3 -c 'import requests'",
        ["requests"],
        {"/work": {"requests"}},
    ),
    (
        "module-outside-the-standard-library-that-the-source-does-not-import",
        f"echo x > requests.py; {IMPORTS_JSON}",
        [],
        {"/work": {"json"}},
    ),
    (
        "module-that-python-loads-at-its-start",
        "echo x > sys.py; echo x > codecs.py; python3 -c 'import sys'",
        [],
        {"/work": {"sys"}},
    ),
    ("write-after-the-run", f"{IMPORTS_JSON}; echo x > json.py", ["json"], {"/work": {"json"}}),
    ("delete", f"rm json.py; {IMPORTS_JSON}", ["json"], {"/work": {"json"}}),
    ("change-that-keeps-the-content", f"touch json.py; {IMPORTS_JSON}", [], {"/work": {"json"}}),
    ("change-through-a-pattern", f"cp /lib/*.py .; {IMPORTS_JSON}", [], {"/work": {"json"}}),
    (
        "inline-source-that-changes-the-directory",
        "echo x > d/json.py; python3 -c 'import os, json\nos.chdir(\"d\")'",
        ["json"],
        {None: {"os", "json"}},
    ),
    (
        "program-file-that-changes-the-directory",
        "echo x > d/json.py\n"
        + script("s.py", "import os, json", "os.chdir('d')")
        + "python3 s.py",
        [],
        {"/work": {"os", "json"}},
    ),
    (
        "file-that-runs-inside-a-program-file",
        "echo x > json.py\n"
        + JSON_SCRIPT
        + script("r.py", "import runpy", "runpy.run_path('/srv/s.py')")
        + "python3 r.py",
        ["json"],
        {"/work": {"runpy", "json"}},
    ),
    (
        "file-that-runs-inside-inline-source",
        "echo x > d/json.py\n"
        + JSON_SCRIPT
        + "python3 -c 'import runpy\nrunpy.run_path(\"/srv/s.py\")'",
        ["json"],
        {None: {"runpy", "json"}},
    ),
    (
        "python-that-a-shell-program-starts",
        "echo x > json.py\n" + script("r.sh", IMPORTS_JSON) + "bash r.sh",
        ["json"],
        {"/work": {"json"}},
    ),
    (
        "python-that-python-starts",
        "echo x > /srv/json.py; python3 -c 'import subprocess\n"
        'subprocess.run(["python3", "-c", "import json"], cwd="/srv")\'',
        ["json"],
        {"/work": {"subprocess"}, "/srv": {"json"}},
    ),
]


@pytest.mark.parametrize(
    ("command", "shadowed", "directories"),
    [pytest.param(*row[1:], id=row[0]) for row in IMPORT_PATH_CASES],
)
def test_a_file_of_the_command_can_take_the_place_of_a_module(
    command: str, shadowed: list[str], directories: dict[str | None, set[str]]
) -> None:
    result = run(command)
    assert list(result.opaque) == [f"python:import-shadowed:{name}" for name in shadowed]
    assert result.module_directories == directories


def test_the_working_directory_that_is_not_known_can_be_any_directory() -> None:
    result = run(f"cd $X; echo x > /a/b/json.py; {IMPORTS_JSON}")
    assert list(result.opaque) == ["unresolved:$X", "python:import-shadowed:json"]
    assert result.module_directories == {None: {"json"}}


def test_a_python_run_with_a_reason_of_its_own_names_no_module_that_it_cannot_read() -> None:
    result = run("echo x > helper.py; python3 -c 'import helper'")
    assert list(result.opaque) == ["python:import:helper"]
    assert result.module_directories == {"/work": set()}


def test_a_program_file_with_an_unknown_content_has_no_directory() -> None:
    result = run("echo x > json.py; python3 s.py")
    assert list(result.opaque) == ["exec:/work/s.py"]
    assert result.module_directories == {}


@pytest.mark.parametrize(
    ("entry", "module"),
    [
        ("json.py", "json"),
        ("json.pyc", "json"),
        ("json.so", "json"),
        ("_json.cpython-312-x86_64-linux-gnu.so", "_json"),
        ("_json.abi3.so", "_json"),
        ("json", "json"),
        ("json.txt", None),
        ("json.py.bak", None),
        ("json.tar.gz", None),
        (".py", ""),
    ],
)
def test_module_of_entry(entry: str, module: str | None) -> None:
    assert module_of_entry(entry) == module


def test_shadowed_modules() -> None:
    found = {"json", "re", "sys", "requests", "helper"}
    assert shadowed_modules(found, ["requests", "sys"]) == ["json", "re", "requests"]
    assert shadowed_modules(found, []) == ["json", "re"]
    assert shadowed_modules(set(), ["json"]) == []


def test_python_has_loaded_the_modules_that_are_left_out_before_it_looks_in_a_directory() -> None:
    names = "import sys; print(' '.join(sorted(sys.modules)))"
    started = subprocess.run(
        [sys.executable, "-S", "-E", "-c", names], capture_output=True, text=True, check=True
    )
    assert set(started.stdout.split()) >= LOADED_AT_START
    assert sys.stdlib_module_names >= LOADED_AT_START


# One row for each kind of object that the Python analysis knows: the import, a call that
# makes the object, the class of the standard library, and the public methods without a file
# effect of their own. Each other public method of the class needs a model or a reason.
KNOWN_OBJECTS = [
    pytest.param(
        "import zipfile",
        "zipfile.ZipFile('/a.zip')",
        zipfile.PyZipFile,
        {
            "close",
            "getinfo",
            "infolist",
            "mkdir",
            "namelist",
            "open",
            "printdir",
            "read",
            "setpassword",
            "testzip",
            "writestr",
        },
        id="zip",
    ),
    pytest.param(
        "import tarfile",
        "tarfile.open('/a.tar')",
        tarfile.TarFile,
        {
            "addfile",
            "close",
            "extractfile",
            "fileobject",
            "getmember",
            "getmembers",
            "getnames",
            "list",
            "next",
            "tarinfo",
        },
        id="tar",
    ),
    pytest.param(
        "import xml.etree.ElementTree as ET",
        "ET.ElementTree()",
        ElementTree.ElementTree,
        {"find", "findall", "findtext", "getroot", "iter", "iterfind"},
        id="xml",
    ),
]


@pytest.mark.parametrize(("imports", "maker", "real", "harmless"), KNOWN_OBJECTS)
def test_a_public_method_of_a_known_object_has_a_model_or_a_reason_unless_it_is_harmless(
    imports: str, maker: str, real: type, harmless: set[str]
) -> None:
    public = {name for name in dir(real) if name[0] != "_" and callable(getattr(real, name))}
    for method in sorted(public):
        known = run(python_heredoc(f"{imports}\nthing = {maker}\nthing.{method}(name)"))
        unknown = run(python_heredoc(f"{imports}\ndef use(thing):\n    thing.{method}(name)"))
        if method in harmless:
            assert not known.opaque, method
        else:
            # `name` is not a constant, so a method with a model has a reason too.
            assert known.opaque, method
            assert "python:dynamic-path" in unknown.opaque, method


def test_text_that_doubles_at_each_line_is_analysed_in_bounded_time() -> None:
    """Thirty lines that each double a text make 2 GiB. The analysis must not build it.

    The analysis runs in another process, so a defect fails the test and does not stop it.
    """
    lines = ["a0 = '/x'", *(f"a{n} = a{n - 1} + a{n - 1}" for n in range(1, 31)), "open(a30, 'w')"]
    program = (
        "import sys, time\n"
        "from fieldkit.footprint.inline_python import analyse_python\n"
        "source = sys.stdin.read()\n"
        "start = time.perf_counter()\n"
        "result = analyse_python(source)\n"
        "print(time.perf_counter() - start, len(result.effects), *result.opaque)\n"
    )
    done = subprocess.run(
        [sys.executable, "-c", program],
        input="\n".join(lines),
        env={**os.environ, "PYTHONPATH": os.pathsep.join(sys.path)},
        capture_output=True,
        text=True,
        timeout=60,
        check=True,
    )
    seconds, effects, *opaque = done.stdout.split()
    assert float(seconds) < 0.5
    assert (effects, opaque) == ("0", ["python:dynamic-path"])


SHELL_FRAGMENTS = [
    "cat",
    "ls",
    "echo",
    "rm",
    "cp",
    "mv",
    "cd",
    "find",
    "grep",
    "sed",
    "awk",
    "tar",
    "curl",
    "wget",
    "python3",
    "bash",
    "sh",
    "eval",
    "xargs",
    "tee",
    "touch",
    "mkdir",
    "env",
    "sudo",
    "test",
    "read",
    "export",
    "unset",
    "source",
    "od",
    "xxd",
    "strings",
    "ps",
    "kill",
    "hostname",
    "ss",
    "netstat",
    "-K",
    "-D",
    "ldconfig",
    "-p",
    "mktemp",
    "$(mktemp -d)",
    "T=$(mktemp)",
    "gcc",
    "a.c",
    "-c",
    "-i",
    "-o",
    "-O",
    "-r",
    "-la",
    "-exec",
    "-delete",
    "--",
    "-",
    "a.txt",
    "b/c.txt",
    "/abs/p",
    "./rel",
    "..",
    "../..",
    "//x",
    "~",
    "~/h",
    "*",
    "?.c",
    "[ab]",
    "{a,b}",
    "{1..3}",
    "$X",
    "${X}",
    "${X:-d}",
    "${X%/*}",
    "$(ls)",
    "`ls`",
    "$((1+2))",
    "$X/$Y.csv",
    "X=$X/$Y.csv",
    "Y=c",
    "{}",
    "\\;",
    "+",
    "-name",
    "-print0",
    "-0",
    "<(ls)",
    "X=1",
    "X=/a/b",
    "X+=c",
    '"q $X"',
    "'r s'",
    "$'t\\n'",
    '"cat $X > o"',
    '\'open("q", "w")\'',
    "'import os; os.remove(\"q\")'",
    "'import os; os.system(\"cat $X > o; ./py b/c.txt\")'",
    '\'import subprocess; subprocess.run(["./rel", "-c", "cat q"], cwd="d")\'',
    "'import runpy; runpy.run_path(\"../r.py\")'",
    "./py",
    "http://h.example/x",
    "|",
    "||",
    "&&",
    ";",
    "&",
    ">",
    ">>",
    "<",
    "2>&1",
    "&>",
    "<<<",
    "<<EOF\nbody $Y\nEOF\n",
    "<<'E'\nopen('a')\nE\n",
    "(",
    ")",
    "{",
    "}",
    "if",
    "then",
    "else",
    "fi",
    "for",
    "in",
    "do",
    "done",
    "while",
    "case",
    "esac",
    ";;",
    "f()",
    "!",
    "[",
    "]",
    "[[",
    "]]",
    "=",
    "\n",
    "\\\n",
    "#c",
    '"',
    "'",
    "\\",
    "$",
    "`",
    "\t",
    "\x00",
    "é",
]

fragments = st.lists(st.sampled_from(SHELL_FRAGMENTS), max_size=14).map(" ".join)
directories = st.sampled_from(["/", "/work", "/a/b/../c/", "relative", ""])


FUZZ_LAUNCHERS: Launchers = [("**/py", "python3"), ("**/rel", "bash"), ("/abs/*", "cd")]

# Text with which a command can make `$` a character of a word: a quote, a backslash, or a
# `$` that is not in front of a name, a digit, a special parameter, `{` or `(`. Without such
# text, each `$` of the command starts an expansion.
KEEPS_DOLLAR = re.compile(r"""['"\\]|\$(?![A-Za-z0-9_{(@*#?!$-])""")


# The families of the reasons that can stand only for reads: an unknown path or directory, a
# path that Python builds at run time, an option of a tool that only reads, a module or filter
# file of jq. A reason of any other family always stands for a change.
READ_ONLY_FAMILIES = (
    "unresolved:",
    "cwd-unknown",
    "cwd-may-have-changed",
    "python:dynamic-path",
    "unmodelled-option:",
    "jq:",
    "od:",
    "gcc:search-path",
)
# The reasons that never stand only for reads: a program that the analysis does not know or
# whose content may not be the one it read, and a part of the source it could not read.
CHANGE_FAMILIES = (
    "unknown-command:",
    "exec:",
    "script-may-have-changed:",
    "python:import-shadowed:",
    "python:subprocess",
    "python:dynamic-exec",
    "parse-error",
    "unmodelled:",
    "nesting-limit",
    "analysis-limit",
    "internal-error",
    "signal:",
    "hostname:",
    "ldconfig:",
    "gcc:precompiled-header",
    "gcc:output-of-standard-input",
)


def check_invariants(
    command: str,
    cwd: str,
    launchers: Launchers | None = None,
    files: dict[str, str] | None = None,
    changed: tuple[str, ...] = (),
) -> None:
    result = analyse(command, cwd=cwd, launchers=launchers or [], files=files, changed=changed)
    assert not [reason for reason in result.opaque if reason.startswith("internal-error")]
    for effect in result.effects:
        assert effect.path.startswith("/")
        assert not effect.path.startswith("//")
        assert posixpath.normpath(effect.path) == effect.path
        assert effect.effect in {R, W, D, X}
        assert effect.rule
    assert len(set(result.effects)) == len(result.effects)
    assert len(set(result.opaque)) == len(result.opaque)
    # A reason stands only for reads where the code that gives it proves it.
    assert set(result.opaque_reads) <= set(result.opaque)
    assert set(result.hidden_changes) == set(result.opaque) - set(result.opaque_reads)
    for reason in result.opaque_reads:
        assert reason.startswith(READ_ONLY_FAMILIES), reason
        assert not reason.startswith(CHANGE_FAMILIES), reason
    for call in result.calls:
        assert f"exec:{call.program}" in result.opaque
        assert call.program.startswith("/")
        assert call.cwd is None or call.cwd.startswith("/")
    assert len(set(result.calls)) == len(result.calls)
    if not KEEPS_DOLLAR.search(command):
        # An expansion gives its value or a reason. It never reaches a path as text.
        assert not [effect.path for effect in result.effects if "$" in effect.path]
    reasons = set(result.opaque)
    written = {e.path for e in result.effects if e.effect is W and not e.is_glob}
    for path, file in result.files.items():
        # A content is the text of a file that the command wrote.
        assert path in written
        assert set(file.doubts) <= reasons
        # A read cannot change the file again.
        assert not set(file.doubts) & set(result.opaque_reads)
    doubted = {f"script-may-have-changed:{doubt.path}" for doubt in result.doubts}
    assert doubted == {r for r in reasons if r.startswith("script-may-have-changed:")}
    for doubt in result.doubts:
        assert doubt.reasons
        assert set(doubt.reasons) <= reasons
        assert not set(doubt.reasons) & set(result.opaque_reads)
    executed = {e.path for e in result.effects if e.effect is X}
    assert set(result.given_runs) <= set(files or {}) & executed
    for directory in result.module_directories:
        assert directory is None or posixpath.normpath(directory) == directory
        assert directory is None or directory.startswith("/")
    shadowed = {r for r in reasons if r.startswith("python:import-shadowed:")}
    assert not shadowed or result.module_directories
    again = analyse(command, cwd=cwd, launchers=launchers or [], files=files, changed=changed)
    assert again == result


@settings(max_examples=400, deadline=None)
@given(command=st.text(), cwd=directories)
def test_arbitrary_text_never_raises_and_keeps_the_invariants(command: str, cwd: str) -> None:
    check_invariants(command, cwd)


@settings(max_examples=1500, deadline=None)
@given(command=fragments, cwd=directories)
def test_shell_like_text_never_raises_and_keeps_the_invariants(command: str, cwd: str) -> None:
    check_invariants(command, cwd)


@settings(max_examples=1500, deadline=None)
@given(command=fragments, cwd=directories)
def test_shell_like_text_with_launchers_keeps_the_invariants(command: str, cwd: str) -> None:
    check_invariants(command, cwd, FUZZ_LAUNCHERS)


# Statements that write a file with a spelled out text, run a file, change a file, or make
# the place of a write uncertain.
CONTENT_FRAGMENTS = [
    "cat > s.py <<'EOF'\nimport sys\nopen(sys.argv[1]).read()\nEOF\n",
    'cat > x.sh <<EOF\n#!/bin/sh\ncat "\\$1" > out.txt\n./py s.py b\nEOF\n',
    "echo 'rm -f a.txt' > x.sh\n",
    "printf '%s\\n' 'python3 s.py b' 'bash x.sh' > t.sh\n",
    "tee u.sh <<'EOF'\nsource x.sh\necho 'date > u.sh' > u.sh\nEOF\n",
    "chmod +x x.sh\n",
    "./x.sh in.txt\n",
    "python3 s.py data.csv\n",
    "./py s.py $X\n",
    "bash t.sh\n",
    "bash u.sh a b\n",
    "source x.sh\n",
    "rm -f *.sh\n",
    "rm -rf .\n",
    "date > s.py\n",
    "echo x >> x.sh\n",
    "mv s.py t.sh\n",
    "frobnicate\n",
    "cd d\n",
    "exit 1\n",
    "if [ -f q ]; then\n",
    "fi\n",
    "for f in *.d; do\n",
    "while read l; do\n",
    "done\n",
    "{\n",
    "}\n",
    "(\n",
    ")\n",
    "&\n",
    "|",
    "&&",
    "||",
    ";",
    "<(",
    ")",
]
FUZZ_FILES = {
    "/work/s.py": "import subprocess\nsubprocess.run(['bash', 'x.sh'])\n",
    "/work/x.sh": "python3 s.py\n",
    "/a/c/t.sh": "./x.sh\n",
}


@settings(max_examples=2000, deadline=None)
@given(
    command=st.lists(st.sampled_from(CONTENT_FRAGMENTS), max_size=12).map("".join),
    cwd=directories,
    files=st.sampled_from([None, FUZZ_FILES]),
    changed=st.sampled_from([(), ("/work/s.py",), ("/work/x.sh", "/a/c/t.sh")]),
)
def test_commands_that_write_and_run_files_keep_the_invariants(
    command: str, cwd: str, files: dict[str, str] | None, changed: tuple[str, ...]
) -> None:
    check_invariants(command, cwd, FUZZ_LAUNCHERS, files, changed)


# Fragments in which each `$` starts an expansion, in the places where a word can stand.
REFERENCE_FRAGMENTS = [
    "X=a",
    "Y=b",
    "Z=$X/$Y.c",
    "X=$Y-v$X.d",
    "export Z=$X/$Y.e",
    "unset X",
    "cat $X/$Y.csv",
    "cat $X-v$Y.md",
    "cat $Z",
    "cat ${Z}x/$1.p",
    "ls $X/$Y*",
    "> $X/$Y.o",
    "< $Z",
    "cd $X/$Y.w",
    "{a,$Y}/$X.b",
    "echo $(cat $X/$Y.t)",
    "cat <<EOF\n$X/$Y.h\nEOF\n",
    "bash <<EOF\ncat $X/$Y.s\nEOF\n",
    "find $X/$Y.d -name $Y -exec cat {} +",
    "xargs cat $X/$Y.x",
    "for X in a b; do",
    "for Y in *.c d/*; do",
    "for Z in $X/$Y.f $X/*; do",
    "while read X; do",
    "done",
    "case $X in",
    "a)",
    ";;",
    "esac",
    "if",
    "then",
    "fi",
    "f() {",
    "}",
    "f",
    "(",
    ")",
    "{",
    "|",
    ";",
    "\n",
    "&&",
    "||",
]


@settings(max_examples=2000, deadline=None)
@given(
    command=st.lists(st.sampled_from(REFERENCE_FRAGMENTS), max_size=14).map(" ".join),
    cwd=directories,
)
def test_reference_never_reaches_a_path_as_text(command: str, cwd: str) -> None:
    assert not KEEPS_DOLLAR.search(command)
    check_invariants(command, cwd)


@settings(max_examples=300, deadline=None)
@given(code=st.text(alphabet=st.sampled_from(list("openPath().'\"/ab=+,\n wr[]{}:%fimportsu"))))
def test_arbitrary_inline_python_never_raises(code: str) -> None:
    check_invariants(python_heredoc(code), "/work")


PYTHON_FRAGMENTS = [
    "import os, runpy, subprocess, sys",
    "from subprocess import run",
    "c = ['./py', '-c', 'open(\"q\", \"w\")']",
    "c = ('cat', 'a', '/b')",
    "c.append('x')",
    "d = '/srv'",
    "d = sys.argv[1]",
    "subprocess.run(c)",
    "subprocess.run(c, cwd=d)",
    "subprocess.run(c, shell=True)",
    "run('cd d && rm $X *.txt', shell=True, cwd='e', env={})",
    "subprocess.Popen([sys.executable, '../r.py'], cwd='')",
    "subprocess.check_output(['bash', '-c', 'cat a > b'], cwd='//x/..')",
    "subprocess.run([])",
    "subprocess.run('')",
    "subprocess.run(['', ''])",
    "os.system('./py s.py; ./rel -c \"touch t\"')",
    "os.popen(d)",
    "os.chdir(d)",
    "os.environ['X'] = d",
    "runpy.run_path('r.py')",
    "runpy.run_path(d)",
    "runpy.run_path()",
    "sys.executable = d",
]


@settings(max_examples=600, deadline=None)
@given(
    lines=st.lists(st.sampled_from(PYTHON_FRAGMENTS), max_size=8),
    cwd=directories,
    launchers=st.sampled_from([[], FUZZ_LAUNCHERS]),
)
def test_programs_started_from_inline_python_keep_the_invariants(
    lines: list[str], cwd: str, launchers: Launchers
) -> None:
    check_invariants(python_heredoc("\n".join(lines)), cwd, launchers)


@given(command=st.text(alphabet=st.characters(categories=["Cs", "Cc", "Zs"])))
def test_control_characters_and_surrogates_never_raise(command: str) -> None:
    check_invariants(command, "/")


# Characters that the parser must not see: unassigned (Cn) and private-use (Co) ones of each
# length in UTF-8. `{` followed by U+EE563 crashes tree-sitter-bash on Linux.
UNSAFE_CHARACTERS = ["͸", "", "￿", "\U000ee563", "\U000ce6ca", "\U000f0001"]


@pytest.mark.parametrize("char", UNSAFE_CHARACTERS)
def test_a_character_the_parser_must_not_see_keeps_its_place_in_a_path(char: str) -> None:
    result = run(f"cat /tmp/a{char}b > out/{char}.txt; echo {{{char}}}")
    assert effects_of(result) == {(R, f"/tmp/a{char}b"), (W, f"{CWD}/out/{char}.txt")}
    assert result.opaque == ()


def test_the_parser_input_changes_only_the_characters_it_must_not_see() -> None:
    source = "cat é/" + "".join(UNSAFE_CHARACTERS) + " 😀 ©\n"
    data = source.encode()
    safe = shell_module._parser_input(data)
    assert len(safe) == len(data)
    assert safe.decode() == "cat é/©☃☃😀😀😀 😀 ©\n"
    assert shell_module._parser_input(b"plain ascii") == b"plain ascii"


def tree_shape(node: object) -> list[tuple[str, int, int]]:
    shape: list[tuple[str, int, int]] = []
    stack = [node]
    while stack:
        current = stack.pop()
        shape.append((current.type, current.start_byte, current.end_byte))  # type: ignore[attr-defined]
        stack.extend(current.children)  # type: ignore[attr-defined]
    return shape


@pytest.mark.skipif(
    sys.platform == "linux", reason="the parser can crash on the original input with glibc"
)
@settings(max_examples=300, deadline=None)
@given(
    words=st.lists(
        st.one_of(fragments, st.sampled_from(UNSAFE_CHARACTERS), st.text(max_size=3)),
        max_size=8,
    )
)
def test_a_stand_in_gives_the_tree_of_the_original_character(words: list[str]) -> None:
    data = "".join(words).encode("utf-8", errors="replace")
    original = shell_module.Parser(shell_module._LANGUAGE).parse(data).root_node
    assert tree_shape(shell_module._parse_tree(data)) == tree_shape(original)


def test_no_parse_sees_a_character_it_must_not_see(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[bytes] = []
    real_parser = shell_module.Parser

    class Recording:
        def __init__(self, language: object) -> None:
            self.parser = real_parser(language)

        def parse(self, data: bytes) -> object:
            seen.append(data)
            return self.parser.parse(data)

    monkeypatch.setattr(shell_module, "Parser", Recording)
    char = "\U000ee563"
    result = run(f"a={char}; b=x; cat $a/$b{char}.csv")
    assert (R, f"{CWD}/{char}/x{char}.csv") in effects_of(result)
    assert len(seen) >= 2
    unsafe = {"Cn", "Co"}
    assert not any(unicodedata.category(c) in unsafe for data in seen for c in data.decode())
