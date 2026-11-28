"""Random strace logs against a model of what their calls mean.

Each example is a list of steps. The model takes them one by one. For each call it decides
first what the call means: the operations it stands for by the rules that `fieldkit.strace`
states, and what it does to the working directory of its process or to the address of a
socket. Then it prints the call as strace does, on one line or cut by another process. The
log goes to `operations` in random blocks; the operations and the counts must be those of
the model.

The model leaves out what a log does not decide: two processes inside `clone` at the same
time, and a process number that is used again. A process that is cut inside `clone` by its
child is followed at once by a line of that child, as strace prints it.
"""

from __future__ import annotations

import posixpath
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from itertools import pairwise
from typing import TypeVar

from hypothesis import given, settings
from hypothesis import strategies as st
from strace_lines import cwd, log, on, quoted, time_of

from fieldkit.strace import Kind, Operation, Stats, operations

T = TypeVar("T")

ROOT = 10
FILES = ("/workspace/a.txt", "/workspace/sub/b.bin", "/var/tmp/exports/report.md", "/tmp/x/y.c")
DIRECTORIES = ("/workspace", "/workspace/sub", "/var/tmp/exports", "/tmp/x", "/")
NAMES = (
    "a.txt",
    "sub/b.bin",
    "../exports/r.md",
    "./c",
    "d/../e",
    "/tmp/x/abs",
    "/var/tmp/exports/report.md",
)
MOVES = ("sub", "..", "x/..", "../tmp")
SOCKET_NAMES = ("/var/tmp/exports/hub.sock", "hub.sock", "../run/s")
INODES = (41, 42, 43)
PIPE = "pipe:[77]"
ELSEWHERE = "/mnt/real/file"
OPEN_FLAGS = (
    "O_RDONLY",
    "O_RDONLY|O_CLOEXEC",
    "O_WRONLY|O_CREAT|O_EXCL",
    "O_WRONLY|O_CREAT|O_TRUNC|O_CLOEXEC",
    "O_RDWR|O_TRUNC",
    "O_WRONLY|O_CREAT|O_APPEND",
    "O_RDONLY|O_NONBLOCK|O_CLOEXEC|O_DIRECTORY",
)
PROBES = (
    "stat",
    "lstat",
    "access",
    "readlink",
    "newfstatat",
    "fstatat",
    "statx",
    "faccessat",
    "faccessat2",
    "readlinkat",
)
# The probes whose first argument is a directory descriptor.
PROBES_IN_A_DIRECTORY = PROBES[4:]
STAT = "{st_mode=S_IFREG|0644, st_size=5, ...}"
STATX = "{stx_mask=STATX_BASIC_STATS, stx_mode=S_IFREG|0644, stx_size=5, ...}"
PROTECTIONS = (
    "PROT_READ",
    "PROT_READ|PROT_WRITE",
    "PROT_NONE",
    "PROT_READ|PROT_EXEC",
    "PROT_WRITE",
)
MAPPINGS = ("MAP_PRIVATE", "MAP_SHARED", "MAP_PRIVATE|MAP_ANONYMOUS")
SIZES = (0, 1, 5, 4096, 70_000)
PROCESS_FLAGS = "CLONE_CHILD_CLEARTID|CLONE_CHILD_SETTID|SIGCHLD"
THREAD_FLAGS = "CLONE_VM|CLONE_FS|CLONE_FILES|CLONE_SIGHAND|CLONE_THREAD"
WHAT = (
    "data",
    "open",
    "probe",
    "probe",
    "name",
    "name",
    "two",
    "move",
    "move",
    "clone",
    "clone",
    "map",
    "copy",
    "socket",
    "socket",
    "noise",
    "signal",
    "exit",
)

# One thing that a call did: kind, path, target, size, flags, error.
Fact = tuple[Kind, str, str | None, int | None, tuple[str, ...], str | None]


def pick(options: Sequence[T], number: int) -> T:
    return options[number % len(options)]


def under(base: str, name: str) -> str:
    return posixpath.normpath(posixpath.join(base, name))


def failure(error: str) -> str:
    return f"-1 {error} (some words)"


@dataclass
class Made:
    """One call: how strace prints it, and what it means."""

    name: str
    arguments: list[str]
    result: str
    # The arguments, from the left, that the rule of the call reads. A call that never
    # returned gives its operations only when the cut came after them.
    needs: int
    # What the call did, given that it returned (True) or never did (False). It runs when
    # the call ends, and it changes the state of the model.
    done: Callable[[bool], list[Fact]]
    has_rule: bool = True
    # The process that the call makes and that cuts it with a line of its own.
    child_first: int | None = None


def nothing(returned: bool) -> list[Fact]:
    return []


class World:
    def __init__(self) -> None:
        self.lines: list[tuple[int, str]] = []
        self.expected: list[Operation] = []
        self.stats = Stats()
        # The working directory of each process that lives. Threads share one list.
        self.directories: dict[int, list[str]] = {ROOT: ["/workspace"]}
        # The call that each process is inside: its line, the call, the arguments printed.
        self.waiting: dict[int, tuple[int, Made, int]] = {}
        self.sockets: dict[int, str] = {}
        self.next_pid = ROOT + 1

    def emit(self, pid: int, body: str) -> int:
        self.lines.append((pid, body))
        number = self.stats.lines = len(self.lines)
        self.stats.first_us = time_of(1)
        self.stats.last_us = time_of(number)
        return number

    def step(self, who: int, what: str, a: int, b: int, c: int, cut: int) -> None:
        if not self.directories:
            return
        pid = pick(sorted(self.directories), who)
        if what == "exit":
            if pid not in self.waiting and a % 4 == 0:
                # The process dies inside a call that nothing cut.
                kind = pick(("data", "open", "probe", "name", "two", "map", "copy", "noise"), c)
                dying: Made = getattr(self, kind)(pid, b, c, a)
                head, printed = self.head(dying, max(cut, 0))
                line = self.emit(pid, f"{head}) = ?")
                self.never(pid, line, line, dying, printed)
            elif pid in self.waiting and a % 3:
                self.resume(pid)
            elif pid in self.waiting and b % 2:
                # strace says in a line of its own that the process died inside the call.
                name = self.waiting[pid][1].name
                self.abandon(pid, self.emit(pid, f"<... {name} resumed> <unfinished ...>) = ?"))
            line = self.emit(pid, pick(("+++ exited with 0 +++", "+++ killed by SIGKILL +++"), b))
            self.stats.exits += 1
            if pid in self.waiting:
                self.abandon(pid, line)
            del self.directories[pid]
            return
        if what == "signal":
            self.emit(pid, "--- SIGCHLD {si_signo=SIGCHLD, si_code=CLD_EXITED, si_pid=9} ---")
            self.stats.signals += 1
            return
        if pid in self.waiting:
            self.resume(pid)
        made: Made = getattr(self, what)(pid, a, b, c)
        if what == "clone" and (cut < 0 or self.is_cloning()):
            cut, made.child_first = -1, None
        if cut < 0:
            line = self.emit(pid, f"{made.name}({', '.join(made.arguments)}) = {made.result}")
            self.finish(pid, line, line, made)
            return
        head, printed = self.head(made, 2 if what == "clone" else cut)
        self.waiting[pid] = (self.emit(pid, head), made, printed)
        if made.child_first is not None:
            self.born(pid, made.child_first, shares=THREAD_FLAGS in head)
            self.emit(made.child_first, f"close({on(3, PIPE)}) = 0")
            self.stats.calls["close"] += 1

    def head(self, made: Made, cut: int) -> tuple[str, int]:
        """The call as strace prints it when it is cut after `cut` arguments."""
        printed = min(cut, len(made.arguments))
        comma = ", " if 0 < printed < len(made.arguments) else ""
        text = f"{made.name}({', '.join(made.arguments[:printed])}{comma} <unfinished ...>"
        return text, printed

    def is_cloning(self) -> bool:
        return any(made.name in ("clone", "vfork") for _, made, _ in self.waiting.values())

    def resume(self, pid: int) -> None:
        start, made, printed = self.waiting.pop(pid)
        rest = ", ".join(made.arguments[printed:])
        line = self.emit(pid, f"<... {made.name} resumed>{rest}) = {made.result}")
        self.finish(pid, start, line, made)

    def finish(self, pid: int, start: int, end: int, made: Made) -> None:
        self.stats.calls[made.name] += 1
        if made.has_rule:
            self.record(pid, start, end, made, made.done(True), finished=True)

    def abandon(self, pid: int, end: int) -> None:
        start, made, printed = self.waiting.pop(pid)
        self.never(pid, start, end, made, printed)

    def never(self, pid: int, start: int, end: int, made: Made, printed: int) -> None:
        """The call never returned. `printed` of its arguments are in the log."""
        self.stats.never_returned[made.name] += 1
        if made.has_rule and printed >= made.needs:
            self.record(pid, start, end, made, made.done(False), finished=False)

    def record(
        self, pid: int, start: int, end: int, made: Made, facts: list[Fact], *, finished: bool
    ) -> None:
        for kind, path, target, size, flags, error in facts:
            self.expected.append(
                Operation(
                    line=start,
                    pid=pid,
                    start_us=time_of(start),
                    end_us=time_of(end),
                    call=made.name,
                    kind=kind,
                    path=path,
                    target=target,
                    size=size,
                    flags=flags,
                    error=error,
                    finished=finished,
                )
            )

    def end(self) -> None:
        """The log ends. The calls in flight never returned."""
        for _, pid in sorted((start, pid) for pid, (start, _, _) in self.waiting.items()):
            self.abandon(pid, len(self.lines))

    def born(self, parent: int, child: int, *, shares: bool) -> None:
        directory = self.directories[parent]
        self.directories[child] = directory if shares else [directory[0]]

    def place(self, number: int) -> tuple[str, str]:
        """A descriptor argument and what it is open on: a file path, `pipe` or a socket."""
        places = (*FILES, "deleted", "pipe", *(f"socket {inode}" for inode in INODES))
        chosen = pick(places, number)
        if chosen == "deleted":
            return on(3, FILES[0]) + "(deleted)", FILES[0]
        if chosen == "pipe":
            return on(3, PIPE), "pipe"
        if chosen.startswith("socket"):
            return f"4<UNIX-STREAM:[{chosen.split()[1]}->900]>", chosen
        return on(3, chosen), chosen

    def located(self, where: str, on_file: Kind, on_socket: Kind) -> tuple[Kind, str] | None:
        """The kind and the path of a data call on a place, or None for a pipe."""
        if where == "pipe":
            self.stats.other_descriptors["pipe"] += 1
            return None
        if where.startswith("socket"):
            inode = int(where.split()[1])
            return on_socket, self.sockets.get(inode, f"socket:[{inode}]")
        return on_file, where

    def data(self, pid: int, a: int, b: int, c: int) -> Made:
        call = pick(("read", "pread64", "getdents64", "write", "pwrite64", "writev"), a)
        descriptor, where = self.place(b)
        size = pick(SIZES, c)
        failed = c % 6 == 5
        reads = call in ("read", "pread64", "getdents64")
        content = quoted("ab"[:size]) + ("..." if size > 2 else "")
        if failed and reads:
            content = "0x7ffd10"
        arguments = {
            "read": [descriptor, content, "8192"],
            "pread64": [descriptor, content, "8192", "10"],
            "getdents64": [
                descriptor,
                f"[{{d_ino=1, d_off=2, d_reclen=24, d_type=DT_REG, d_name={quoted('a, b')}}}]",
                "32768",
            ],
            "write": [descriptor, content, str(size)],
            "pwrite64": [descriptor, content, str(size), "10"],
            "writev": [descriptor, f"[{{iov_base={quoted('ab')}, iov_len=2}}]", "1"],
        }[call]

        def done(returned: bool) -> list[Fact]:
            kinds = (Kind.READ, Kind.RECEIVE) if reads else (Kind.WRITE, Kind.SEND)
            found = self.located(where, *kinds)
            if found is None:
                return []
            moved = size if returned and not failed else None
            return [(*found, None, moved, (), "EIO" if returned and failed else None)]

        return Made(call, arguments, failure("EIO") if failed else str(size), 1, done)

    def open(self, pid: int, a: int, b: int, c: int) -> Made:
        form = pick(("openat", "openat", "openat in a directory", "open"), a)
        name = pick(NAMES, a // 4)
        flags = pick(OPEN_FLAGS, b)
        outcome = pick(("same", "elsewhere", "failed", "same"), c)
        base = self.directories[pid][0]
        if form == "openat":
            arguments, needs = [cwd(base), quoted(name), flags, "0644"], 3
        elif form == "open":
            arguments, needs = [quoted(name), flags, "0644"], 2
        else:
            base = pick(DIRECTORIES, c // 4)
            arguments, needs = [on(5, base), quoted(name), flags], 3
        named = under(base, name)
        opened = ELSEWHERE if outcome == "elsewhere" else named
        names = tuple(flags.split("|"))
        kinds = [
            kind
            for kind, flag in ((Kind.CREATE, "O_CREAT"), (Kind.TRUNCATE, "O_TRUNC"))
            if flag in names
        ] or [Kind.PROBE]

        def done(returned: bool) -> list[Fact]:
            if returned and outcome != "failed":
                return [(kind, opened, None, None, names, None) for kind in kinds]
            error = "EACCES" if returned else None
            return [(kind, named, None, None, names, error) for kind in kinds[:1]]

        result = failure("EACCES") if outcome == "failed" else on(3, opened)
        return Made(form.split()[0], arguments, result, needs, done)

    def probe(self, pid: int, a: int, b: int, c: int) -> Made:
        call = pick(PROBES, a)
        name = pick(NAMES, b)
        failed = c % 4 == 3
        base = self.directories[pid][0]
        directory = cwd(base)
        if c % 2 and call in PROBES_IN_A_DIRECTORY:
            base = pick(DIRECTORIES, c // 2)
            directory = on(5, base)
        said, flag = quoted(name), "AT_SYMLINK_NOFOLLOW"
        # An empty path asks about the descriptor itself: no probe.
        itself = call in PROBES_IN_A_DIRECTORY and b % 7 == 6
        if itself:
            directory, said, flag = on(3, FILES[0]), '""', "AT_EMPTY_PATH"
        status, extended, link = ("0x7ffd10",) * 3 if failed else (STAT, STATX, quoted("v2"))
        arguments, needs = {
            "stat": ([said, status], 1),
            "lstat": ([said, status], 1),
            "access": ([said, "R_OK"], 1),
            "readlink": ([said, link, "4096"], 1),
            "newfstatat": ([directory, said, status, flag], 2),
            "fstatat": ([directory, said, status, "0"], 2),
            "statx": ([directory, said, f"AT_STATX_SYNC_AS_STAT|{flag}", "STATX_ALL", extended], 2),
            "faccessat": ([directory, said, "F_OK"], 2),
            "faccessat2": ([directory, said, "X_OK", "AT_EACCESS"], 2),
            "readlinkat": ([directory, said, link, "4096"], 2),
        }[call]
        path = under(base, name)

        def done(returned: bool) -> list[Fact]:
            if itself:
                return []
            return [(Kind.PROBE, path, None, None, (), "ENOENT" if returned and failed else None)]

        answer = "2" if call.startswith("readlink") else "0"
        return Made(call, arguments, failure("ENOENT") if failed else answer, needs, done)

    def name(self, pid: int, a: int, b: int, c: int) -> Made:
        call = pick(
            (
                "mkdir",
                "unlink",
                "rmdir",
                "chmod",
                "truncate",
                "execve",
                "unlinkat",
                "mkdirat",
                "fchmodat",
            ),
            a,
        )
        name = pick(NAMES, b)
        failed = c % 4 == 3
        base = self.directories[pid][0]
        directory = cwd(base)
        if c % 2 and call.endswith("at"):
            base = pick(DIRECTORIES, c // 2)
            directory = on(5, base)
        removes_directory = c % 3 == 0
        said = quoted(name)
        arguments, needs, kind = {
            "mkdir": ([said, "0777"], 1, Kind.MAKE_DIRECTORY),
            "unlink": ([said], 1, Kind.DELETE),
            "rmdir": ([said], 1, Kind.REMOVE_DIRECTORY),
            "chmod": ([said, "0644"], 1, Kind.METADATA),
            "truncate": ([said, "0"], 1, Kind.TRUNCATE),
            "execve": (
                [said, f"[{quoted('tool')}, {quoted('a, b')}]", "0x7ffd10 /* 3 vars */"],
                1,
                Kind.EXECUTE,
            ),
            "unlinkat": (
                [directory, said, "AT_REMOVEDIR" if removes_directory else "0"],
                3,
                Kind.REMOVE_DIRECTORY if removes_directory else Kind.DELETE,
            ),
            "mkdirat": ([directory, said, "0755"], 2, Kind.MAKE_DIRECTORY),
            "fchmodat": ([directory, said, "0644"], 2, Kind.METADATA),
        }[call]
        path = under(base, name)

        def done(returned: bool) -> list[Fact]:
            return [(kind, path, None, None, (), "ENOENT" if returned and failed else None)]

        return Made(call, arguments, failure("ENOENT") if failed else "0", needs, done)

    def two(self, pid: int, a: int, b: int, c: int) -> Made:
        call = pick(("rename", "link", "renameat", "linkat"), a)
        old, new = pick(NAMES, b), pick(NAMES, c)
        failed = (b + c) % 5 == 0
        base = self.directories[pid][0]
        other = pick(DIRECTORIES, b + c)
        kind = Kind.RENAME if call.startswith("rename") else Kind.LINK
        if call in ("rename", "link"):
            arguments, needs = [quoted(old), quoted(new)], 2
            target = under(base, new)
        else:
            arguments, needs = [cwd(base), quoted(old), on(6, other), quoted(new)], 4
            target = under(other, new)
            if call == "linkat":
                arguments.append("0")
        path = under(base, old)

        def done(returned: bool) -> list[Fact]:
            return [(kind, path, target, None, (), "EEXIST" if returned and failed else None)]

        return Made(call, arguments, failure("EEXIST") if failed else "0", needs, done)

    def move(self, pid: int, a: int, b: int, c: int) -> Made:
        form = pick(("chdir to a path", "chdir to a name", "fchdir"), a)
        failed = c % 4 == 3
        directory = self.directories[pid]
        if form == "chdir to a name":
            name = pick(MOVES, b)
            arguments, target = [quoted(name)], under(directory[0], name)
        else:
            target = pick(DIRECTORIES, b)
            arguments = [quoted(target) if form.startswith("chdir") else on(4, target)]

        def done(returned: bool) -> list[Fact]:
            if returned and not failed:
                directory[0] = target
            return []

        return Made(form.split()[0], arguments, failure("ENOENT") if failed else "0", 1, done)

    def clone(self, pid: int, a: int, b: int, c: int) -> Made:
        form = pick(("process", "thread", "vfork"), a)
        failed = c % 9 == 8
        child = self.next_pid
        self.next_pid += 1
        flags = THREAD_FLAGS if form == "thread" else PROCESS_FLAGS
        arguments = (
            [] if form == "vfork" else ["child_stack=NULL", f"flags={flags}", "child_tidptr=0x7f"]
        )

        def done(returned: bool) -> list[Fact]:
            # A child that cut the call with a line of its own is there already, or was.
            if returned and not failed and made.child_first is None:
                self.born(pid, child, shares=form == "thread")
            return []

        made = Made("vfork" if form == "vfork" else "clone", arguments, str(child), 0, done)
        if failed:
            made.result = failure("EAGAIN")
        elif b % 2:
            made.child_first = child
        return made

    def map(self, pid: int, a: int, b: int, c: int) -> Made:
        protection, mapping = pick(PROTECTIONS, a), pick(MAPPINGS, b)
        descriptor, where = self.place(c)
        failed = c % 5 == 4
        length = 4096 * (1 + c % 3)
        anonymous = "MAP_ANONYMOUS" in mapping
        if anonymous:
            descriptor = "-1"
        flags = (*protection.split("|"), *mapping.split("|"))

        def done(returned: bool) -> list[Fact]:
            if anonymous or where not in FILES:
                return []
            kinds = []
            if "PROT_READ" in flags or "PROT_EXEC" in flags:
                kinds.append(Kind.MAP_READ)
            if "PROT_WRITE" in flags and "MAP_SHARED" in flags:
                kinds.append(Kind.MAP_WRITE)
            if not kinds:
                self.stats.mappings_without_access += 1
            size = length if returned and not failed else None
            error = "EACCES" if returned and failed else None
            return [(kind, where, None, size, flags, error) for kind in kinds]

        arguments = ["NULL", str(length), protection, mapping, descriptor, "0"]
        result = failure("EACCES") if failed else "0x7f0000001000"
        return Made("mmap", arguments, result, 5, done)

    def copy(self, pid: int, a: int, b: int, c: int) -> Made:
        (source, read_from), (sink, written_to) = self.place(a), self.place(b)
        outcome = pick((0, 120, "failed"), c)
        failed = outcome == "failed"

        def done(returned: bool) -> list[Fact]:
            ends = [
                self.located(read_from, Kind.READ, Kind.RECEIVE),
                self.located(written_to, Kind.WRITE, Kind.SEND),
            ]
            size = outcome if returned and isinstance(outcome, int) else None
            error = "EXDEV" if returned and failed else None
            facts: list[Fact] = []
            for this, other in (ends, ends[::-1]):
                if this is not None:
                    facts.append((*this, other[1] if other is not None else None, size, (), error))
            return facts

        arguments = [source, "NULL", sink, "NULL", "65536", "0"]
        result = failure("EXDEV") if failed else str(outcome)
        return Made("copy_file_range", arguments, result, 3, done)

    def socket(self, pid: int, a: int, b: int, c: int) -> Made:
        inode = pick(INODES, b)
        socket = f"3<UNIX-STREAM:[{inode}]>"
        if a % 3 == 0:

            def fresh(returned: bool) -> list[Fact]:
                if returned:
                    self.sockets.pop(inode, None)
                return []

            return Made("socket", ["AF_UNIX", "SOCK_STREAM|SOCK_CLOEXEC", "0"], socket, 0, fresh)
        name = pick(SOCKET_NAMES, c)
        failed = c % 5 == 4
        address = under(self.directories[pid][0], name)

        def done(returned: bool) -> list[Fact]:
            if returned and not failed:
                self.sockets[inode] = address
            error = "ECONNREFUSED" if returned and failed else None
            return [(Kind.CONNECT, address, None, None, (), error)]

        arguments = [socket, f"{{sa_family=AF_UNIX, sun_path={quoted(name)}}}", "110"]
        return Made("connect", arguments, failure("ECONNREFUSED") if failed else "0", 2, done)

    def noise(self, pid: int, a: int, b: int, c: int) -> Made:
        name, arguments, result = pick(
            (
                ("fstat", [on(3, FILES[0]), STAT], "0"),
                ("close", [on(3, PIPE)], "0"),
                ("brk", ["NULL"], "0x5560"),
                ("wait4", ["-1", "[{WIFEXITED(s) && WEXITSTATUS(s) == 0}]", "0", "NULL"], "9"),
                ("lseek", [on(3, FILES[0]), "0", "SEEK_CUR"], "0"),
                ("poll", ["[{fd=3, events=POLLIN}]", "1", "-1"], "1 ([{fd=3, revents=POLLIN}])"),
            ),
            a,
        )
        return Made(name, arguments, result, 0, nothing, has_rule=False)


STEPS = st.lists(
    st.tuples(
        st.integers(0, 5),
        st.sampled_from(WHAT),
        st.integers(0, 60),
        st.integers(0, 60),
        st.integers(0, 60),
        st.one_of(st.just(-1), st.integers(0, 6)),
    ),
    max_size=60,
)


def blocks_of(data: bytes, cuts: list[int]) -> list[bytes]:
    edges = [0, *sorted(min(cut, len(data)) for cut in cuts), len(data)]
    return [data[start:end] for start, end in pairwise(edges)]


def play(steps: list[tuple[int, str, int, int, int, int]]) -> World:
    world = World()
    for step in steps:
        world.step(*step)
    world.end()
    return world


@settings(max_examples=1500, deadline=None)
@given(steps=STEPS, cuts=st.lists(st.integers(0, 8000), max_size=5))
def test_random_logs_give_the_operations_and_the_counts_of_the_model(
    steps: list[tuple[int, str, int, int, int, int]], cuts: list[int]
) -> None:
    world = play(steps)
    stats = Stats()
    found = list(operations(blocks_of(log(*world.lines), cuts), stats=stats))
    assert found == world.expected
    assert stats == world.stats
