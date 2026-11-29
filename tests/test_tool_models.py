"""Behaviour tests for the models of tools that read, inspect processes, send signals or
make temporary files.

Each row is a command, the file effects the analyser must report for it, the reasons that can
stand for a change and the reasons that stand only for reads. All three are compared exactly.
"""

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fieldkit.footprint import analyse, commands
from fieldkit.footprint.commands import DIRECTORY_RULES
from fieldkit.model import Effect

CWD = "/work"
LETTERS = {"R": Effect.READ, "W": Effect.WRITE, "D": Effect.DELETE, "X": Effect.EXECUTE}

# (test id, command, effects as "R /path, W /path", reasons for a change, reasons for reads)
Row = tuple[str, str, str, list[str], list[str]]

CASES: list[Row] = [
    ("paste", "paste -d, a b - c", "R /work/a, R /work/b, R /work/c", [], []),
    ("paste-long-options", "paste --serial --delimiters=: a", "R /work/a", [], []),
    (
        "paste-option-not-in-its-table",
        "paste -q a",
        "R /work/a",
        [],
        ["unmodelled-option:paste:-q"],
    ),
    ("strings", "strings -n 8 bin/ffmpeg", "R /work/bin/ffmpeg", [], []),
    ("strings-length-as-digits", "strings -8 -t x a", "R /work/a", [], []),
    # `-` is `--all`.
    ("strings-dash-is-an-option", "strings - a", "R /work/a", [], []),
    (
        "strings-options-from-a-file",
        "strings @opts a",
        "R /work/opts, R /work/@opts, R /work/a",
        [],
        ["unmodelled-option:strings:@file"],
    ),
    ("strings-unknown-file", 'strings "$f"', "", [], ["unresolved:$f"]),
    ("ps-bsd-words-name-no-file", "ps aux", "", [], []),
    ("ps-options-with-values", "ps -ef --sort=-pcpu -o pid,cmd -p 1", "", [], []),
    ("ps-option-not-in-its-table", "ps -X", "", [], ["unmodelled-option:ps:-X"]),
    ("pgrep-pattern-is-no-file", "pgrep -f server.py", "", [], []),
    ("pgrep-pid-file", "pgrep -F run/pid", "R /work/run/pid", [], []),
    ("netstat-sockets", "netstat -tulpn; netstat --listening --programs", "", [], []),
    ("netstat-protocol-value", "netstat -A inet -r; netstat --protocol=inet6", "", [], []),
    ("netstat-words-name-no-file", "netstat -i eth0", "", [], []),
    ("netstat-option-not-in-its-table", "netstat -q", "", [], ["unmodelled-option:netstat:-q"]),
    ("ss-sockets", "ss -ltnp; ss --tcp --listening --processes", "", [], []),
    (
        "ss-filter-names-no-file",
        'ss -tn state established "( dport = :443 )" dst 10.0.0.1',
        "",
        [],
        [],
    ),
    ("ss-values-of-options", "ss -f inet -A tcp,udp -t", "", [], []),
    (
        "ss-filter-file",
        "ss -t -F rules.txt; ss --filter=more.txt",
        "R /work/rules.txt, R /work/more.txt",
        [],
        [],
    ),
    ("ss-filter-from-standard-input", "ss -t -F -", "", [], []),
    ("ss-dump", "ss -t -D dump.bin; ss --diag=d2", "W /work/dump.bin, W /work/d2", [], []),
    ("ss-dump-to-standard-output", "ss -t -D -", "", [], []),
    (
        "ss-kill",
        "ss -K dst 10.0.0.1; ss --kill",
        "",
        ["unmodelled-option:ss:-K", "unmodelled-option:ss:--kill"],
        [],
    ),
    ("ss-namespace", "ss -N blue -t", "", ["unmodelled-option:ss:-N"], []),
    ("ss-help-exits", "ss -h -K -D x; ss -V -K; ss -v -D y", "", [], []),
    ("ss-help-after-the-filter-file", "ss -F f -h", "R /work/f", [], []),
    ("ss-option-not-in-its-table", "ss -q", "", ["unmodelled-option:ss:-q"], []),
    ("od", "od -An -tx1 -N16 a", "R /work/a", [], []),
    ("od-standard-input", "od -c", "", [], []),
    ("od-width-with-a-value", "od -w16 a", "R /work/a", [], []),
    # The value of `-w` is optional and never the next word.
    ("od-width-without-a-value", "od -w a", "R /work/a", [], []),
    ("od-long-optional-values", "od --width a --strings=4 b", "R /work/a, R /work/b", [], []),
    ("od-second-operand-as-offset", "od a +16", "R /work/a", [], ["od:offset-or-file"]),
    ("od-second-operand-as-number", "od a 20", "R /work/a", [], ["od:offset-or-file"]),
    ("od-lone-offset", "od +8", "", [], ["od:offset-or-file"]),
    ("od-lone-number-is-a-file", "od 10", "R /work/10", [], []),
    ("od-traditional-offset", "od --traditional 10", "", [], ["od:offset-or-file"]),
    ("od-two-files", "od a b.txt", "R /work/a, R /work/b.txt", [], []),
    ("od-option-not-in-its-table", "od -Q a", "R /work/a", [], ["unmodelled-option:od:-Q"]),
    ("xxd", "xxd a", "R /work/a", [], []),
    ("xxd-standard-input", "xxd", "", [], []),
    ("xxd-values", "xxd -l 180 -s +16 a", "R /work/a", [], []),
    ("xxd-attached-values", "xxd -g1 -c16 a", "R /work/a", [], []),
    ("xxd-long-spelling", "xxd -cols 8 -ps a", "R /work/a", [], []),
    ("xxd-two-dashes", "xxd --len 4 a", "R /work/a", [], []),
    ("xxd-writes-its-second-operand", "xxd a out.hex", "R /work/a, W /work/out.hex", [], []),
    ("xxd-revert", "xxd -r -p in.hex out.bin", "R /work/in.hex, W /work/out.bin", [], []),
    ("xxd-from-standard-input", "xxd - out", "W /work/out", [], []),
    ("xxd-to-standard-output", "xxd -i a -", "R /work/a", [], []),
    ("xxd-end-of-options", "xxd -- -a b", "R /work/-a, W /work/b", [], []),
    ("xxd-version-opens-nothing", "xxd -v a b", "", [], []),
    ("xxd-option-not-in-its-tables", "xxd -Z a b", "", ["unmodelled-option:xxd:-Z"], []),
    ("xxd-three-operands-is-a-usage-error", "xxd a b c", "", [], []),
    ("xxd-word-that-can-split", "xxd $ARGS", "", ["unresolved:$ARGS"], []),
    ("xxd-unknown-input", 'xxd "$f"', "", [], ["unresolved:$f"]),
    ("xxd-unknown-output", 'xxd a "$out"', "R /work/a", ["unresolved:$out"], []),
    ("xxd-unknown-value", 'xxd -l "$n" a', "R /work/a", ["unresolved:$n"], []),
    ("kill", "kill 123", "", ["signal:kill"], []),
    ("kill-with-a-signal", "kill -9 $PID", "", ["signal:kill"], []),
    ("kill-signal-zero", "kill -0 123; kill -s 0 $PID", "", [], []),
    ("kill-lists-signals", "kill -l; kill -L", "", [], []),
    ("pkill", "pkill -f server", "", ["signal:pkill"], []),
    ("killall", "killall python3", "", ["signal:killall"], []),
    ("hostname-prints", "hostname; hostname -f; hostname -I", "", [], []),
    ("hostname-sets-the-name", "hostname box", "", ["hostname:set"], []),
    ("hostname-from-a-file", "hostname -F /etc/hostname", "R /etc/hostname", ["hostname:set"], []),
    ("hostname-unknown-name", 'hostname "$H"', "", ["unresolved:$H", "hostname:set"], []),
    # glibc ldconfig: `-p` prints the cache and exits before it builds anything.
    ("ldconfig-prints-the-cache", "ldconfig -p", "R /etc/ld.so.cache", [], []),
    ("ldconfig-prints-the-cache-long", "ldconfig --print-cache -v", "R /etc/ld.so.cache", [], []),
    ("ldconfig-prints-another-cache", "ldconfig -C a -p -C b", "R /work/b", [], []),
    (
        "ldconfig-prints-and-looks-at-directories",
        "ldconfig -p /usr/lib lib",
        "R /etc/ld.so.cache, R /usr/lib, R /work/lib",
        [],
        [],
    ),
    ("ldconfig-builds-the-cache", "ldconfig", "", ["ldconfig:cache"], []),
    ("ldconfig-builds-from-a-directory", "ldconfig -n /opt/lib", "", ["ldconfig:cache"], []),
    ("ldconfig-version", "ldconfig -V; ldconfig --help", "", [], []),
    ("ldconfig-root", "ldconfig -p -r /mnt", "", ["unmodelled-option:ldconfig:-r"], []),
    ("ldconfig-links", "ldconfig -l -p libx.so", "", ["unmodelled-option:ldconfig:-l"], []),
    (
        "ldconfig-option-not-in-its-table",
        "ldconfig -p -q",
        "R /etc/ld.so.cache",
        ["unmodelled-option:ldconfig:-q"],
        [],
    ),
    ("mktemp-file", "mktemp", "W /tmp/tmp.??????????", [], []),
    ("mktemp-directory", "mktemp -d /tmp/play.XXXXXX", "W /tmp/play.??????", [], []),
    ("mktemp-relative-template", "mktemp foo.XXXX.txt", "W /work/foo.????.txt", [], []),
    ("mktemp-suffix", "mktemp --suffix=.y4m", "W /tmp/tmp.??????????.y4m", [], []),
    ("mktemp-in-a-directory", "mktemp -p out x.XXX", "W /work/out/x.???", [], []),
    ("mktemp-t-in-a-directory", "mktemp --tmpdir=d -t foo.XXXXXX", "W /work/d/foo.??????", [], []),
    ("mktemp-t", "mktemp -t foo.XXXXXX", "W /tmp/foo.??????", [], []),
    ("mktemp-tmpdir-without-a-directory", "mktemp --tmpdir foo.XXX", "W /tmp/foo.???", [], []),
    ("mktemp-empty-directory", "mktemp -p '' foo.XXX", "W /tmp/foo.???", [], []),
    ("mktemp-last-run-of-x", "mktemp aXXXbXXXX", "W /work/aXXXb????", [], []),
    ("mktemp-dry-run", "mktemp -u", "", [], []),
    ("mktemp-too-few-x", "mktemp a.XX", "", [], []),
    ("mktemp-x-not-in-the-last-part", "mktemp XXX/a", "", [], []),
    ("mktemp-suffix-after-x-only", "mktemp --suffix=.c a.XXX.b", "", [], []),
    ("mktemp-suffix-without-a-slash", "mktemp --suffix=/c a.XXX", "", [], []),
    ("mktemp-absolute-template-in-a-directory", "mktemp -p d /abs.XXX", "", [], []),
    ("mktemp-t-with-a-slash", "mktemp -t a/b.XXX", "", [], []),
    ("mktemp-two-templates", "mktemp a.XXX b.XXX", "", [], []),
    ("mktemp-help", "mktemp --help", "", [], []),
    ("mktemp-quotes-glob-characters", "mktemp 'a*.XXX'", "W /work/a[*].???", [], []),
    ("mktemp-unknown-directory", 'mktemp -d "$D/x.XXXX"', "", ["unresolved:$D"], []),
    (
        "mktemp-option-not-in-its-table",
        "mktemp -Q",
        "W /tmp/tmp.??????????",
        ["unmodelled-option:mktemp:-Q"],
        [],
    ),
    (
        "mktemp-output-is-a-pattern",
        'T=$(mktemp -d); echo x > "$T/a"; rm -rf "$T"',
        "W /tmp/tmp.??????????, W /tmp/tmp.??????????/a, D /tmp/tmp.??????????",
        [],
        [],
    ),
    (
        "mktemp-output-in-a-word",
        'cp b "$(mktemp -d)/"',
        "R /work/b, W /tmp/tmp.??????????, W /tmp/tmp.??????????/b",
        [],
        [],
    ),
    (
        "mktemp-output-of-a-dry-run",
        'f=$(mktemp -u /tmp/s-XXXXXX); touch "$f"',
        "W /tmp/s-??????",
        [],
        [],
    ),
    (
        "mktemp-output-after-a-redirection-is-not-known",
        'touch "$(mktemp 2>/dev/null)"',
        "W /tmp/tmp.??????????",
        ["unresolved:$(mktemp 2>/dev/null)"],
        [],
    ),
    (
        "mktemp-output-of-two-commands-is-not-known",
        'touch "$(mktemp; echo)"',
        "W /tmp/tmp.??????????",
        ["unresolved:$(mktemp; echo)"],
        [],
    ),
    (
        "mktemp-output-through-a-wrapper-is-not-known",
        'touch "$(nice mktemp)"',
        "W /tmp/tmp.??????????",
        ["unresolved:$(nice mktemp)"],
        [],
    ),
    (
        "mktemp-output-of-an-earlier-command-is-not-known",
        'touch "$(mktemp; true)" "$(true)"',
        "W /tmp/tmp.??????????",
        ["unresolved:$(mktemp; true)", "unresolved:$(true)"],
        [],
    ),
    (
        "mktemp-output-after-another-command-is-not-known",
        'touch "$(true; mktemp)"',
        "W /tmp/tmp.??????????",
        ["unresolved:$(true; mktemp)"],
        [],
    ),
    (
        "output-of-an-empty-command-is-not-known",
        'E=; mktemp; touch "$($E)"',
        "W /tmp/tmp.??????????",
        ["unresolved:$($E)"],
        [],
    ),
    (
        "output-of-a-command-around-mktemp-is-not-known",
        'cat "$(touch "$(mktemp)")"',
        "W /tmp/tmp.??????????",
        [],
        ['unresolved:$(touch "$(mktemp)")'],
    ),
    (
        "gcc-link",
        "gcc -O2 -Wall -static -o bin/ffmpeg src/ffmpeg.c -lm",
        "R /work/src/ffmpeg.c, W /tmp/cc*, D /tmp/cc*, D /work/bin/ffmpeg, W /work/bin/ffmpeg",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-default-executable",
        "cc a.c",
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.out, W /work/a.out",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-compile-each-source",
        "gcc -c a.c src/b.c",
        "R /work/a.c, R /work/src/b.c, W /tmp/cc*, D /tmp/cc*, D /work/a.o, W /work/a.o, "
        "D /work/b.o, W /work/b.o",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-compile-to-a-file",
        "gcc -c -o x.o a.c",
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/x.o, W /work/x.o",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-one-output-for-two-sources-fails",
        "gcc -c -o x.o a.c b.c",
        "R /work/a.c, R /work/b.c",
        [],
        ["gcc:search-path"],
    ),
    ("gcc-assembly", "cc -S a.c", "R /work/a.c, W /work/a.s", [], ["gcc:search-path"]),
    ("gcc-preprocess", "gcc -E a.c", "R /work/a.c", [], ["gcc:search-path"]),
    (
        "gcc-preprocess-to-standard-output",
        "gcc -E -o - a.c",
        "R /work/a.c",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-dash-as-output-of-a-link",
        "gcc a.c -o -",
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*",
        ["unmodelled-option:gcc:-o -"],
        ["gcc:search-path"],
    ),
    (
        "gcc-unknown-directory-of-a-search-word",
        'gcc -isystem "$S" -c a.c',
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.o, W /work/a.o",
        [],
        ["unresolved:$S", "gcc:search-path"],
    ),
    (
        "gcc-preprocess-to-a-file",
        "gcc -E -o a.i a.c",
        "R /work/a.c, W /work/a.i",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-syntax-only",
        "cc -std=c17 -Wpedantic -Werror -fanalyzer -fsyntax-only -c a.c",
        "R /work/a.c",
        [],
        ["gcc:search-path"],
    ),
    ("gcc-first-stage-wins", "gcc -c -S a.c", "R /work/a.c, W /work/a.s", [], ["gcc:search-path"]),
    (
        "gcc-link-objects",
        "gcc a.o b.o -o prog",
        "R /work/a.o, R /work/b.o, W /tmp/cc*, D /tmp/cc*, D /work/prog, W /work/prog",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-compile-leaves-linker-inputs",
        "gcc -c a.c b.o",
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.o, W /work/a.o",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-source-on-standard-input",
        "cc -x c - -o t",
        "W /tmp/cc*, D /tmp/cc*, D /work/t, W /work/t",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-language-until-none",
        "gcc -x c a.txt -x none b.txt -c",
        "R /work/a.txt, W /tmp/cc*, D /tmp/cc*, D /work/a.o, W /work/a.o",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-language-it-does-not-know",
        "gcc -x fortran a.f",
        "",
        ["unmodelled-option:gcc:-x fortran"],
        [],
    ),
    (
        "gcc-attached-values",
        "gcc -xc -oout -Iinc -DX=1 -UY -Llib -lm a",
        "R /work/a, W /tmp/cc*, D /tmp/cc*, D /work/out, W /work/out",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-included-file",
        "gcc -include cfg.h -isystem sys -iquote q -c a.c",
        "R /work/cfg.h, R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.o, W /work/a.o",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-linker-options",
        "cc -Wl,-Bstatic -lx -Wl,-Bdynamic -Wl,-z,relro,-z,now -Wl,-rpath,/opt/lib a.c",
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.out, W /work/a.out",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-linker-option-it-does-not-know",
        "cc -Wl,-Map,out.map a.c",
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.out, W /work/a.out",
        ["unmodelled-option:gcc:-Wl,-Map"],
        ["gcc:search-path"],
    ),
    (
        "gcc-linker-keyword-it-does-not-know",
        "cc -Wl,-z,execstack a.c",
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.out, W /work/a.out",
        ["unmodelled-option:gcc:-Wl,-z"],
        ["gcc:search-path"],
    ),
    (
        "gcc-option-it-does-not-know",
        "gcc -save-temps a.c",
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.out, W /work/a.out",
        ["unmodelled-option:gcc:-save-temps"],
        ["gcc:search-path"],
    ),
    (
        "gcc-passes-to-the-assembler",
        "gcc -Wa,-adhln=a.lst a.c",
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.out, W /work/a.out",
        ["unmodelled-option:gcc:-Wa,-adhln=a.lst"],
        ["gcc:search-path"],
    ),
    ("gcc-prints", "gcc --version; cc -dumpmachine; gcc -print-file-name=libc.a a.c", "", [], []),
    ("gcc-without-input", "gcc -O2 -v", "", [], []),
    ("gcc-missing-value", "gcc a.c -o", "", [], []),
    ("gcc-missing-file-to-include", "gcc a.c -include", "", [], []),
    ("gcc-header", "gcc a.h", "R /work/a.h", ["gcc:precompiled-header"], ["gcc:search-path"]),
    (
        "gcc-header-by-language",
        "gcc -x c-header a",
        "R /work/a",
        ["gcc:precompiled-header"],
        ["gcc:search-path"],
    ),
    ("gcc-preprocess-a-header", "gcc -E a.h", "R /work/a.h", [], ["gcc:search-path"]),
    (
        "gcc-unknown-input",
        'gcc "$SRC" -o out',
        "W /tmp/cc*, D /tmp/cc*, D /work/out, W /work/out",
        ["unresolved:$SRC"],
        ["gcc:search-path"],
    ),
    (
        "gcc-unknown-output",
        'gcc a.c -o "$OUT"',
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*",
        ["unresolved:$OUT"],
        ["gcc:search-path"],
    ),
    (
        "gcc-unknown-directory-to-search",
        'gcc -I "$INC" -c a.c',
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.o, W /work/a.o",
        [],
        ["unresolved:$INC", "gcc:search-path"],
    ),
    (
        "gcc-unknown-value-that-can-split",
        "gcc -D $DEFS -c a.c",
        "R /work/a.c, W /tmp/cc*, D /tmp/cc*, D /work/a.o, W /work/a.o",
        ["unresolved:$DEFS"],
        ["gcc:search-path"],
    ),
    (
        "gcc-unknown-language",
        'gcc -x "$L" a',
        "R /work/a, W /tmp/cc*, D /tmp/cc*, D /work/a.out, W /work/a.out",
        ["unresolved:$L"],
        ["gcc:search-path"],
    ),
    ("gcc-response-file", "gcc @args", "", ["unmodelled-option:gcc:@file"], []),
    (
        "gcc-object-of-standard-input",
        "gcc -x c -c -",
        "W /tmp/cc*, D /tmp/cc*",
        ["gcc:output-of-standard-input"],
        ["gcc:search-path"],
    ),
    (
        "gcc-pattern-of-sources",
        "gcc -c src/*.c",
        "R /work/src/*.c, W /tmp/cc*, D /tmp/cc*, D /work/*.o, W /work/*.o",
        [],
        ["gcc:search-path"],
    ),
    (
        "gcc-cxx",
        "g++ -o p a.cpp; c++ -c b.cc",
        "R /work/a.cpp, R /work/b.cc, W /tmp/cc*, D /tmp/cc*, D /work/p, W /work/p, "
        "D /work/b.o, W /work/b.o",
        [],
        ["gcc:search-path"],
    ),
]


def table(rows: list[Row]) -> list[object]:
    return [
        pytest.param(
            command,
            {(LETTERS[item[0]], item[2:]) for item in effects.split(", ") if item},
            set(changes),
            set(reads),
            id=name,
        )
        for name, command, effects, changes, reads in rows
    ]


@pytest.mark.parametrize(("command", "effects", "changes", "reads"), table(CASES))
def test_tool_models(
    command: str, effects: set[tuple[Effect, str]], changes: set[str], reads: set[str]
) -> None:
    result = analyse(command, cwd=CWD)
    assert {(effect.effect, effect.path) for effect in result.effects} == effects
    assert (set(result.hidden_changes), set(result.opaque_reads)) == (changes, reads)


def test_a_directory_that_mktemp_makes_is_empty() -> None:
    made = {effect.rule for effect in analyse("mktemp -d; mktemp", cwd=CWD).effects}
    assert made == {"cmd.mktemp.directory", "cmd.mktemp.file"}
    assert made & DIRECTORY_RULES == {"cmd.mktemp.directory"}


READ_ONLY_TOOLS = sorted(
    {name for name, spec in commands._SIMPLE_MODELS.items() if spec.reads_only}
    | {"cat", "grep", "jq", "cmp", "od"}
)
# Words without a redirection, a substitution or a control operator: what a tool gets.
WORDS = [
    "-a",
    "-n",
    "-c",
    "-w",
    "-F",
    "-f",
    "-s",
    "-o",
    "-t",
    "5",
    "+8",
    "-",
    "--",
    "--x",
    "--x=1",
    "--file=f",
    "a",
    "b/c",
    "/abs",
    "@f",
    "$X",
    '"$Y"',
    "*.txt",
    "'.[] | .a'",
]


@settings(max_examples=600, deadline=None)
@given(tool=st.sampled_from(READ_ONLY_TOOLS), words=st.lists(st.sampled_from(WORDS), max_size=6))
def test_a_tool_that_only_reads_hides_no_change_whatever_its_words(
    tool: str, words: list[str]
) -> None:
    result = analyse(" ".join([tool, *words]), cwd=CWD)
    assert result.hidden_changes == ()
    assert {effect.effect for effect in result.effects} <= {Effect.READ}
