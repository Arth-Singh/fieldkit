"""Behaviour tests for the shell footprint analyser.

Each table row is a command, the file effects the analyser must report for it, and the opaque
reasons it must report. Both sets are compared exactly: a missing effect and an effect that
should not be there fail the same way, and so does a missing or a spurious opaque reason.
"""

import posixpath

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fieldkit.footprint import PathEffect, ShellAnalysis, analyse
from fieldkit.footprint.shell import has_command_model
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
        "R /work/after.txt",
        ["unresolved:$f"],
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
    ("sed-in-place", "sed -i 's/a/b/g' f.txt", "R /work/f.txt, W /work/f.txt", []),
    (
        "sed-in-place-with-backup",
        "sed -i.bak -e 's/a/b/' f.txt",
        "R /work/f.txt, W /work/f.txt, W /work/f.txt.bak",
        [],
    ),
    ("sed-in-place-bsd", "sed -i '' 's/a/b/' f.txt", "R /work/f.txt, W /work/f.txt", []),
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
    ("find-delete", "find logs -name '*.tmp' -delete", "R /work/logs, D /work/logs/**", []),
    ("find-exec", "find . -type f -exec head -n 3 {} +", "R /work", ["find:-exec"]),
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
    ("mkdir-rmdir", "mkdir -p a/b c; rmdir d", "W /work/a/b, W /work/c, D /work/d", []),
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
        "D /a, D /b, W /c/d",
        [],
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


@pytest.mark.parametrize(("code", "effects", "opaque"), table(PYTHON_CASES))
def test_inline_python_from_here_document(code: str, effects: Effects, opaque: set[str]) -> None:
    check(python_heredoc(code), effects, opaque)


@pytest.mark.parametrize(("code", "effects", "opaque"), table(PYTHON_CASES))
def test_inline_python_from_dash_c(code: str, effects: Effects, opaque: set[str]) -> None:
    quoted = "'" + code.replace("'", "'\\''") + "'"
    check(f"python3 -c {quoted}", effects, opaque)


@pytest.mark.parametrize(("command", "effects", "opaque"), table(EDGE_CASES))
def test_edge_cases(command: str, effects: Effects, opaque: set[str]) -> None:
    check(command, effects, opaque)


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


def test_brace_expansion() -> None:
    result = run("mkdir -p out/{logs,data/{raw,clean}} tmp{1..3} x{01..03}")
    assert [effect.path for effect in result.effects] == [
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
    assert result.executed == (BUILD_SCRIPT,)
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
    assert result.executed == ()


def test_launcher_passes_its_arguments_to_the_command() -> None:
    result = run("/lab/all/py -u tools/run.py data/in.csv", launchers=[("/lab/all/py", "python3")])
    assert effects_of(result) == {
        (X, "/lab/all/py"),
        (X, "/work/tools/run.py"),
        (R, "/work/data/in.csv"),
    }
    assert result.executed == ("/work/tools/run.py",)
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
    assert result.executed == ()


def test_launcher_does_not_change_the_state_of_the_shell() -> None:
    result = run("./go /tmp; touch a", launchers=[("/work/go", "cd")])
    assert effects_of(result) == {(X, "/work/go"), (W, "/work/a")}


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


def check_invariants(command: str, cwd: str, launchers: Launchers | None = None) -> None:
    result = analyse(command, cwd=cwd, launchers=launchers or [])
    assert not [reason for reason in result.opaque if reason.startswith("internal-error")]
    for effect in result.effects:
        assert effect.path.startswith("/")
        assert not effect.path.startswith("//")
        assert posixpath.normpath(effect.path) == effect.path
        assert effect.effect in {R, W, D, X}
        assert effect.rule
    assert len(set(result.effects)) == len(result.effects)
    assert len(set(result.opaque)) == len(result.opaque)
    for path in result.executed:
        assert f"exec:{path}" in result.opaque
    assert analyse(command, cwd=cwd, launchers=launchers or []) == result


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
