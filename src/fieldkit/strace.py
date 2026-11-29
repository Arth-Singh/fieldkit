"""File and socket operations of the processes in one strace log.

The log is the output of

    strace -f -ttt --relative-timestamps=ns -yy -xx -o LOG COMMAND

Each line starts with the process, the wall-clock time and the time since the line
before: `PID  SECONDS.MICROS (+  S.NNNNNNNNN) BODY`. A body is one of

- a call: `name(arguments) = result`;
- the start of a call that another process cut: `name(arguments <unfinished ...>`, and
  later, with the same process, its end: `<... name resumed>arguments) = result`;
- the end of a process: `+++ exited with N +++` or `+++ killed by SIGNAL +++`;
- a signal: `--- SIGNAL {...} ---`.

Every string is printed in hexadecimal (`"\\x2f\\x74\\x6d\\x70"`), paths too, so a string
holds no quote and no bracket. A descriptor carries what it is open on: `3<PATH>` for a
file (`3<PATH>(deleted)` when the file has no name any more),
`3<UNIX-STREAM:[INODE->PEER,"PATH"]>` or `3<TCP:[LOCAL->REMOTE]>` for a socket, and a
hexadecimal text such as `pipe:[INODE]` for anything else. `AT_FDCWD<PATH>` carries the
working directory.

`operations` reads such a log in blocks and gives one `Operation` for each thing a call
did to a file or a socket. It keeps no content. The memory it needs is one line, the state
of the processes that live, and one address for each socket.

What an operation states, and what it does not:

- A read or a write is a data call. `size` is what the call returned, so a read at the end
  of a file is a read of 0 bytes.
- A `probe` tells the process whether a path is there, and reads no content of a file: a
  call of the `stat`, `access` and `readlink` families, and an open without `O_CREAT`,
  `O_TMPFILE` and `O_TRUNC`. A probe that failed has its `error`. So a successful
  read-only open is a probe, and the reads after it are reads. A process that tests a
  file that another process makes sees it without a read. A call on a descriptor that is
  open already (`fstat`, or one of these calls with an empty path) is no probe.
- The log does not say whether an open with `O_CREAT` made the file. `create` means that
  the open asked for it and succeeded; it is certain only with `O_EXCL` in `flags`.
  `truncate` means that the file is empty after the open, whether it was there or not.
- A path that the kernel printed (a descriptor, or the result of an open) is the real
  path. A path that only the call names (`stat`, `rename`, `unlink`, `mkdir`, `execve`,
  `chmod`, an open that failed) is made absolute with the working directory that the
  process had when the call started, and normalized by its text, so symbolic links are
  not followed there.
- A mapping is reported when it is made. A later `mprotect` has no descriptor and is not
  seen.
"""

from __future__ import annotations

import posixpath
import re
from collections import Counter
from collections.abc import Callable, Iterable, Iterator, Sequence
from dataclasses import dataclass, field
from enum import StrEnum

__all__ = ["Kind", "Operation", "Stats", "operations"]


class Kind(StrEnum):
    READ = "read"
    WRITE = "write"
    PROBE = "probe"
    CREATE = "create"
    TRUNCATE = "truncate"
    DELETE = "delete"
    RENAME = "rename"
    MAKE_DIRECTORY = "make_directory"
    REMOVE_DIRECTORY = "remove_directory"
    LINK = "link"
    METADATA = "metadata"
    EXECUTE = "execute"
    MAP_READ = "map_read"
    MAP_WRITE = "map_write"
    CONNECT = "connect"
    BIND = "bind"
    ACCEPT = "accept"
    SEND = "send"
    RECEIVE = "receive"


@dataclass(frozen=True, slots=True)
class Operation:
    """One thing that one call did to one file or socket.

    `line` is the line of the log where the call starts, counted from 1. `start_us` and
    `end_us` are microseconds since the epoch: the time of the line that starts the call
    and of the line that ends it. A call on one line has both equal.

    `path` is absolute and normal for a file. For a socket it is the path of the socket
    file, or an address that does not start with `/`: `tcp:10.0.0.2:8080`, `unix:@NAME`,
    `socket:[INODE]`. `target` is the other path of a call with two: the new name of a
    rename or a link, and the other file of a copy.

    `size` is the number of bytes that a data call returned or moved, and the length of a
    mapping. `flags` are the flags of an open, or the protection and the flags of a
    mapping. `error` is the errno name of a call that failed. `finished` is False when
    the process ended, or the log ended, before the call returned.
    """

    line: int
    pid: int
    start_us: int
    end_us: int
    call: str
    kind: Kind
    path: str
    target: str | None
    size: int | None
    flags: tuple[str, ...]
    error: str | None
    finished: bool


@dataclass
class Stats:
    """What `operations` met in a log. It is complete when the iterator has ended.

    `calls` counts every call that returned, by name. `unknown_calls` are the calls that
    this module has no rule for: they gave no operation. `unparsed` counts the lines that
    do not have the form their rule expects, by call name, and under `(no call)` the lines
    that are no call at all; `unparsed_lines` holds the first line numbers.
    `never_returned` are the calls that did not return before their process or the log
    ended; `exit` and `exit_group` never return and are not among them.
    `unmatched_resumed` are ends of calls without a start. `unresolved_paths` are
    relative paths of a process whose working directory is not known, by call name.
    `other_descriptors` counts the data calls on a descriptor that is no file and no
    socket, by what it is. `mappings_without_access` are mappings of a file with neither
    read nor write access. `first_us` and `last_us` are the times of the first and the last
    line that has a time, whatever the line is, and None in a log without such a line.
    """

    lines: int = 0
    first_us: int | None = None
    last_us: int | None = None
    exits: int = 0
    signals: int = 0
    calls: Counter[str] = field(default_factory=Counter)
    unknown_calls: Counter[str] = field(default_factory=Counter)
    unparsed: Counter[str] = field(default_factory=Counter)
    unparsed_lines: list[int] = field(default_factory=list)
    never_returned: Counter[str] = field(default_factory=Counter)
    unmatched_resumed: Counter[str] = field(default_factory=Counter)
    unresolved_paths: Counter[str] = field(default_factory=Counter)
    other_descriptors: Counter[str] = field(default_factory=Counter)
    mappings_without_access: int = 0


def operations(
    blocks: Iterable[bytes], *, cwd: str = "/workspace", stats: Stats | None = None
) -> Iterator[Operation]:
    """The operations of one strace log, given as its bytes in blocks of any size.

    An operation comes out when the line that ends its call is read. A call that another
    process cut comes out at its `resumed` line, so the operations are in the order of
    their `end_us`, not of their `line`. A call that never returned has `finished` False.
    It comes out at the line where strace says so (the result `?`), or else at the line
    that ends its process, or at the end of the log.

    `cwd` is the working directory of the first process. `stats`, when given, is filled
    while the iterator runs.
    """
    parser = _Parser(cwd, Stats() if stats is None else stats)
    for number, line in enumerate(_lines(blocks), 1):
        yield from parser.feed(number, line)
    yield from parser.finish()


# The calls that rename a path. A rename of a folder moves every path below it at once.
RENAME_CALLS = frozenset({"rename", "renameat", "renameat2"})
_UNPARSED_LINES_KEPT = 20
_NO_CALL = "(no call)"
_HEAD = re.compile(rb"(\d+) +(\d+)\.(\d{6}) \(\+ *\d+\.\d+\) ")
_CALL = re.compile(rb"([a-z_][a-z0-9_]*)\(")
_RESUMED = re.compile(rb"<\.\.\. ([a-z_][a-z0-9_]*) resumed>")
_UNFINISHED = b"<unfinished ...>"
_RESULT = re.compile(
    rb"(\?|-?\d+|0x[0-9a-f]+)(?:<(.*)>(?:\(deleted\))?)?(?: ([A-Z][A-Z0-9_]*) \(.*\)| \(.*\))?",
    re.DOTALL,
)
# A path has at most 4,096 bytes, and each byte is printed with four characters. A longer
# string in the start of a call is content.
_LONGEST_PATH_PRINTED = 4 * 4096
_BREAK = re.compile(rb'[",()\[\]{}]')
_QUOTE, _COMMA = b'"'[0], b","[0]
_OPENING = frozenset(b"([{")
_SOCKET = re.compile(rb"([A-Za-z0-9_-]+):\[(.*)\]", re.DOTALL)
_UNIX_SOCKET = re.compile(rb'(\d+)(?:->(\d+))?(?:,(@?)"((?:\\x[0-9a-f]{2})*)")?')
_UNIX_ADDRESS = re.compile(rb'sa_family=AF_UNIX, sun_path=(@?)"((?:\\x[0-9a-f]{2})*)"')
_INET_ADDRESS = re.compile(
    rb'sa_family=AF_INET, sin_port=htons\((\d+)\), sin_addr=inet_addr\("([^"]*)"\)'
)
_INET6_ADDRESS = re.compile(
    rb"sa_family=AF_INET6, sin6_port=htons\((\d+)\), sin6_flowinfo=htonl\(\d+\),"
    rb' inet_pton\(AF_INET6, "([^"]*)", &sin6_addr\)'
)
_SOCKET_OF_PAIR = re.compile(rb"<[A-Za-z0-9_-]+:\[(\d+)")
_MESSAGE_NAME = re.compile(rb"msg_name=(\{[^}]*\})")
_OPEN_HOW = re.compile(rb"flags=([A-Za-z0-9_|]+)")
_DELETED = b"(deleted)"
_ESCAPE = b"\\"

_FILE, _SOCKET_PLACE, _OTHER = 0, 1, 2

_CLONES = frozenset((b"clone", b"clone3", b"fork", b"vfork"))
# These calls end their process. They never return, and that says nothing.
_ENDS_THE_PROCESS = frozenset((b"exit", b"exit_group"))
_NO_RESULT = b") = ?"
# The probes whose first argument is the directory that a relative path starts from.
_PROBES_IN_A_DIRECTORY = frozenset(
    ("newfstatat", "fstatat", "statx", "faccessat", "faccessat2", "readlinkat")
)
# Calls of the traced classes that touch no content of a file and no socket address.
_SILENT = frozenset(
    b"""
    close close_range dup dup2 dup3 fcntl flock ioctl lseek pipe pipe2
    fstat statfs fstatfs getxattr lgetxattr fgetxattr listxattr llistxattr flistxattr
    fadvise64 readahead fsync fdatasync sync_file_range syncfs
    poll ppoll select pselect6 epoll_create epoll_create1 epoll_ctl epoll_wait epoll_pwait
    epoll_pwait2 eventfd eventfd2 timerfd_create timerfd_settime timerfd_gettime signalfd
    signalfd4 inotify_init inotify_init1 inotify_add_watch inotify_rm_watch memfd_create
    pidfd_open pidfd_send_signal
    exit exit_group wait4 waitid kill tkill tgkill
    brk munmap mprotect pkey_mprotect mremap madvise msync mincore mlock mlock2 munlock
    mlockall munlockall
    listen shutdown getsockname getpeername setsockopt getsockopt
    """.split()
)


class _Malformed(Exception):
    """The line does not have the form that the rule of its call expects."""


class _Directory:
    """The working directory of a process. Processes made with CLONE_FS share one."""

    __slots__ = ("path",)

    def __init__(self, path: str | None) -> None:
        self.path = path


@dataclass(slots=True)
class _Waiting:
    """The start of a call that has not returned yet."""

    line: int
    start_us: int
    name: bytes
    # The text up to the cut, without content. None for a call that gives nothing.
    head: bytes | None
    # The working directory of the process when the call started.
    directory: str | None


@dataclass(slots=True)
class _Process:
    directory: _Directory
    waiting: _Waiting | None = None


@dataclass(slots=True)
class _Call:
    line: int
    pid: int
    process: _Process
    start_us: int
    end_us: int
    name: str
    # The working directory of the process when the call started.
    directory: str | None
    # False for a call that another process cut.
    one_line: bool = False
    text: bytes = b""
    # The arguments are text[begin:end].
    begin: int = 0
    end: int = 0
    # The result, when the call returned without an error.
    value: int | None = None
    # What a returned descriptor is open on.
    opened: bytes | None = None
    error: str | None = None
    finished: bool = False

    def arguments(self, count: int) -> list[bytes]:
        """The first `count` arguments. Fewer make the line malformed."""
        found = _arguments(self.text, self.begin, self.end, count)
        if len(found) < count:
            raise _Malformed
        return found

    def has(self, word: bytes) -> bool:
        return self.text.find(word, self.begin, self.end) >= 0


_Rule = Callable[[_Call], Sequence[Operation]]


def _lines(blocks: Iterable[bytes]) -> Iterator[bytes]:
    pieces: list[bytes] = []
    for block in blocks:
        first, newline, rest = block.partition(b"\n")
        if not newline:
            pieces.append(block)
            continue
        pieces.append(first)
        yield b"".join(pieces)
        pieces.clear()
        *whole, last = rest.split(b"\n")
        yield from whole
        if last:
            pieces.append(last)
    if any(pieces):
        yield b"".join(pieces)


def _without_content(text: bytes, begin: int, end: int) -> bytes:
    """text[begin:end] with each string that is too long for a path made empty."""
    if end - begin <= _LONGEST_PATH_PRINTED:
        return text[begin:end]
    kept = []
    position = begin
    while True:
        opening = text.find(b'"', position, end)
        closing = text.find(b'"', opening + 1, end) if opening >= 0 else -1
        if closing < 0:
            break
        if closing - opening - 1 > _LONGEST_PATH_PRINTED:
            kept.append(text[begin : opening + 1])
            begin = closing
        position = closing + 1
    kept.append(text[begin:end])
    return b"".join(kept)


def _arguments(text: bytes, begin: int, end: int, count: int) -> list[bytes]:
    """The first `count` arguments of the call whose arguments are text[begin:end]."""
    found: list[bytes] = []
    depth = 0
    start = position = begin
    while len(found) < count:
        match = _BREAK.search(text, position, end)
        if match is None:
            last = text[start:end].strip()
            if last:
                found.append(last)
            break
        position = match.end()
        character = text[match.start()]
        if character == _QUOTE:
            closing = text.find(b'"', position, end)
            if closing < 0:
                raise _Malformed
            position = closing + 1
        elif character == _COMMA:
            if depth == 0:
                found.append(text[start : match.start()].strip())
                start = position
        elif character in _OPENING:
            depth += 1
        else:
            depth -= 1
    return found


def _text(escaped: bytes) -> str:
    """The text of a string that strace printed in hexadecimal."""
    try:
        return bytes.fromhex(escaped.replace(b"\\x", b"").decode("ascii")).decode(
            "utf-8", "surrogateescape"
        )
    except ValueError as error:
        raise _Malformed from error


def _string(argument: bytes) -> str:
    """The text of a string argument. A null pointer or an address is malformed."""
    closing = argument.rfind(b'"')
    if not argument.startswith(b'"') or closing < 1:
        raise _Malformed
    return _text(argument[1:closing])


def _annotation(argument: bytes) -> bytes | None:
    """What strace printed between `<` and `>` after a descriptor."""
    if argument.endswith(_DELETED):
        argument = argument[: -len(_DELETED)]
    opening = argument.find(b"<")
    if opening < 0 or not argument.endswith(b">"):
        return None
    return argument[opening + 1 : -1]


def _normal(path: str) -> str:
    normal = posixpath.normpath(path)
    return normal[1:] if normal.startswith("//") else normal


def _names(argument: bytes) -> tuple[str, ...]:
    return tuple(argument.decode("ascii", "replace").split("|"))


def _number(argument: bytes) -> int:
    try:
        return int(argument, 0)
    except ValueError as error:
        raise _Malformed from error


class _Parser:
    def __init__(self, cwd: str, stats: Stats) -> None:
        self.cwd = cwd
        self.stats = stats
        self.processes: dict[int, _Process] = {}
        # The processes inside a call that makes a process, and whether the new process
        # shares their working directory.
        self.cloning: dict[int, bool] = {}
        # The address of each unix socket that a call named, by inode.
        self.sockets: dict[int, str] = {}
        # The addresses that a process of this log connected to.
        self.connected: set[str] = set()
        # The processes that ended while a process was inside a call that makes one. The
        # call of their parent can still return their number.
        self.ended_early: set[int] = set()
        self.rules: dict[bytes, _Rule | None] = dict.fromkeys(_SILENT)
        for names, rule in (
            ("read pread64 readv preadv preadv2 getdents getdents64", self._read),
            ("write pwrite64 writev pwritev pwritev2", self._write),
            ("recvfrom recvmsg", self._receive),
            ("sendto sendmsg", self._send),
            ("recvmmsg", self._receive_many),
            ("sendmmsg", self._send_many),
            ("open openat openat2 creat", self._open),
            (
                "stat lstat access readlink newfstatat fstatat statx faccessat faccessat2"
                " readlinkat",
                self._probe,
            ),
            ("mmap", self._map),
            ("copy_file_range sendfile splice", self._copy),
            ("truncate ftruncate", self._truncate),
            ("unlink unlinkat rmdir", self._delete),
            ("mkdir mkdirat", self._make_directory),
            (" ".join(sorted(RENAME_CALLS)), self._rename),
            ("link linkat symlink symlinkat", self._link),
            (
                "chmod fchmod fchmodat fchmodat2 chown lchown fchown fchownat setxattr"
                " lsetxattr fsetxattr removexattr lremovexattr fremovexattr utime utimes"
                " utimensat futimesat",
                self._metadata,
            ),
            ("execve execveat", self._execute),
            ("connect", self._connect),
            ("bind", self._bind),
            ("accept accept4", self._accept),
            ("socket socketpair", self._new_socket),
            ("clone clone3 fork vfork", self._clone),
            ("chdir", self._change_directory),
            ("fchdir", self._change_directory_by_descriptor),
            ("getcwd", self._working_directory),
        ):
            for name in names.split():
                self.rules[name.encode()] = rule

    def feed(self, number: int, line: bytes) -> Sequence[Operation]:
        stats = self.stats
        stats.lines += 1
        head = _HEAD.match(line)
        if head is None:
            return self._unparsed(number, _NO_CALL)
        pid = int(head[1])
        at = int(head[2]) * 1_000_000 + int(head[3])
        if stats.first_us is None:
            stats.first_us = at
        stats.last_us = at
        start = head.end()
        mark = line[start : start + 4]
        if mark == b"+++ ":
            stats.exits += 1
            return self._ended(pid, at)
        if mark == b"--- ":
            stats.signals += 1
            return ()
        process = self.processes.get(pid)
        if process is None:
            process = self.processes[pid] = _Process(self._inherited())
        if mark == b"<...":
            resumed = _RESUMED.match(line, start)
            if resumed is None:
                return self._unparsed(number, _NO_CALL)
            name = resumed[1]
            waiting = process.waiting
            if waiting is None or waiting.name != name:
                stats.unmatched_resumed[name.decode()] += 1
                return ()
            process.waiting = None
            self.cloning.pop(pid, None)
            rule = self.rules.get(name)
            if rule is None or waiting.head is None:
                return self._returned(name, line)
            call = _Call(
                waiting.line, pid, process, waiting.start_us, at, name.decode(), waiting.directory
            )
            return self._run(rule, call, waiting.head + line[resumed.end() :], 0)
        named = _CALL.match(line, start)
        if named is None:
            return self._unparsed(number, _NO_CALL)
        name = named[1]
        rule = self.rules.get(name)
        if line.endswith(_UNFINISHED):
            if process.waiting is not None:
                self._never_returned(process.waiting.name)
            kept = None
            if rule is not None:
                kept = _without_content(line, start, len(line) - len(_UNFINISHED))
            process.waiting = _Waiting(number, at, name, kept, process.directory.path)
            if name in _CLONES:
                self.cloning[pid] = b"CLONE_FS" in line
            return ()
        if rule is None:
            return self._returned(name, line)
        call = _Call(
            number, pid, process, at, at, name.decode(), process.directory.path, one_line=True
        )
        return self._run(rule, call, line, start)

    def finish(self) -> Iterator[Operation]:
        """The calls that the log ended in. They end at the time of its last line."""
        last_us = self.stats.last_us
        if last_us is None:
            return
        waiting = [
            (process.waiting.line, pid)
            for pid, process in self.processes.items()
            if process.waiting is not None
        ]
        for _, pid in sorted(waiting):
            yield from self._ended(pid, last_us)

    def _returned(self, name: bytes, line: bytes) -> Sequence[Operation]:
        """A call that gives nothing has its last line."""
        if line.endswith(_NO_RESULT) and name not in _ENDS_THE_PROCESS:
            self._never_returned(name)
            return ()
        title = name.decode()
        self.stats.calls[title] += 1
        if name not in self.rules:
            self.stats.unknown_calls[title] += 1
        return ()

    def _never_returned(self, name: bytes) -> None:
        if name not in _ENDS_THE_PROCESS:
            self.stats.never_returned[name.decode()] += 1

    def _run(self, rule: _Rule, call: _Call, text: bytes, offset: int) -> Sequence[Operation]:
        """Apply the rule of a call that has its last line. The call starts at text[offset].

        The result `?` without an error says that the process died inside the call. strace
        then prints the call as cut, `name(arguments <unfinished ...>) = ?`, in one line or
        in two.
        """
        cut = text.rfind(b") = ", offset)
        result = _RESULT.fullmatch(text, cut + 4) if cut >= 0 else None
        if result is None:
            return self._unparsed(call.line, call.name)
        call.text = text
        call.begin = offset + len(call.name) + 1
        call.end = cut - len(_UNFINISHED) if text.endswith(_UNFINISHED, 0, cut) else cut
        call.opened = result[2]
        if result[3] is not None:
            call.error = result[3].decode()
        elif result[1] != b"?":
            call.value = int(result[1], 0)
        call.finished = call.error is not None or call.value is not None
        if call.finished:
            self.stats.calls[call.name] += 1
        else:
            self.stats.never_returned[call.name] += 1
        try:
            return rule(call)
        except _Malformed:
            # In a call that never returned, the cut came before the arguments that the
            # rule needs.
            return self._unparsed(call.line, call.name) if call.finished else ()

    def _ended(self, pid: int, at: int) -> Sequence[Operation]:
        """The process ended, or the log did. Its call in flight never returned."""
        process = self.processes.pop(pid, None)
        self.cloning.pop(pid, None)
        if process is not None and self.cloning:
            self.ended_early.add(pid)
        if process is None or process.waiting is None:
            return ()
        waiting = process.waiting
        title = waiting.name.decode()
        self._never_returned(waiting.name)
        rule = self.rules.get(waiting.name)
        if rule is None or waiting.head is None:
            return ()
        call = _Call(waiting.line, pid, process, waiting.start_us, at, title, waiting.directory)
        call.text = waiting.head
        call.begin = len(waiting.name) + 1
        call.end = len(waiting.head)
        try:
            return rule(call)
        except _Malformed:
            # The cut came before the arguments that the rule needs.
            return ()

    def _unparsed(self, number: int, name: str) -> Sequence[Operation]:
        self.stats.unparsed[name] += 1
        if len(self.stats.unparsed_lines) < _UNPARSED_LINES_KEPT:
            self.stats.unparsed_lines.append(number)
        return ()

    def _inherited(self) -> _Directory:
        """The working directory of a process that appears before any call returned it.

        Such a process is the first of the log, or the child of a process that is still
        inside its `clone`. With several such processes the parent is not known yet.
        """
        if not self.cloning:
            return _Directory(self.cwd)
        if len(self.cloning) == 1:
            ((parent, shares),) = self.cloning.items()
            directory = self.processes[parent].directory
            return directory if shares else _Directory(directory.path)
        paths = {self.processes[parent].directory.path for parent in self.cloning}
        return _Directory(paths.pop() if len(paths) == 1 else None)

    def _operation(
        self,
        call: _Call,
        kind: Kind,
        path: str,
        *,
        target: str | None = None,
        size: int | None = None,
        flags: tuple[str, ...] = (),
    ) -> Operation:
        return Operation(
            line=call.line,
            pid=call.pid,
            start_us=call.start_us,
            end_us=call.end_us,
            call=call.name,
            kind=kind,
            path=path,
            target=target,
            size=size,
            flags=flags,
            error=call.error,
            finished=call.finished,
        )

    def _place(self, annotation: bytes | None) -> tuple[int, str]:
        """What a descriptor is open on: a file and its path, a socket and its address,
        or something else and its kind."""
        if annotation is None:
            return _OTHER, "(no path)"
        if annotation.startswith(_ESCAPE):
            device = annotation.find(b"<")
            text = _text(annotation if device < 0 else annotation[:device])
            if text.startswith("/"):
                return _FILE, text
            if text.startswith("socket:["):
                return _SOCKET_PLACE, self._socket_address(annotation, text)
            return _OTHER, text.partition(":")[0]
        return _SOCKET_PLACE, self._socket_address(annotation, annotation.decode("latin-1"))

    def _socket_address(self, annotation: bytes, text: str) -> str:
        """The address of the socket that a descriptor is open on.

        A socket that a call of this log gave an address has that one. Else a unix socket
        has the path that strace printed with it, and a socket with two ends has the end
        that a process of this log connected to, or else its own end.
        """
        inode = self._socket_inode(annotation)
        if inode is not None and inode in self.sockets:
            return self.sockets[inode]
        form = _SOCKET.fullmatch(annotation)
        if form is None:
            return text
        protocol, inner = form[1].decode().lower(), form[2]
        if inode is not None and inner.isdigit():
            return f"socket:[{inode}]"
        if protocol.startswith("unix"):
            unix = _UNIX_SOCKET.fullmatch(inner)
            if unix is None:
                raise _Malformed
            if unix[4] is None:
                return f"socket:[{unix[1].decode()}]"
            name = _text(unix[4])
            if unix[3]:
                return f"unix:@{name}"
            return _normal(name) if name.startswith("/") else name
        local, arrow, remote = inner.decode("latin-1").partition("->")
        if arrow and f"{protocol}:{remote}" in self.connected:
            return f"{protocol}:{remote}"
        return f"{protocol}:{local}"

    def _socket_inode(self, annotation: bytes | None) -> int | None:
        """The inode of a socket whose descriptor shows it."""
        if annotation is None:
            return None
        if annotation.startswith(_ESCAPE):
            inode = _text(annotation).removeprefix("socket:[").removesuffix("]")
            return int(inode) if inode.isdigit() else None
        form = _SOCKET.fullmatch(annotation)
        if form is None:
            raise _Malformed
        if form[1].startswith(b"UNIX"):
            unix = _UNIX_SOCKET.fullmatch(form[2])
            return int(unix[1]) if unix is not None else None
        return int(form[2]) if form[2].isdigit() else None

    def _address(self, call: _Call, descriptor: bytes, address: bytes) -> str | None:
        """The address that a call names for its socket, or else that of the socket.

        None when the call names no address that this module reads and the descriptor is
        no socket.
        """
        unix = _UNIX_ADDRESS.search(address)
        if unix is not None:
            name = _text(unix[2])
            return f"unix:@{name}" if unix[1] else self._resolved(call, None, name)
        annotation = _annotation(descriptor)
        form = _SOCKET.fullmatch(annotation) if annotation is not None else None
        protocol = form[1].decode().lower() if form is not None else "inet"
        inet = _INET_ADDRESS.search(address)
        if inet is not None:
            return f"{protocol}:{self._host(inet[2])}:{inet[1].decode()}"
        inet6 = _INET6_ADDRESS.search(address)
        if inet6 is not None:
            return f"{protocol}:[{self._host(inet6[2])}]:{inet6[1].decode()}"
        place, text = self._place(annotation)
        if place != _SOCKET_PLACE:
            self.stats.other_descriptors[text if place == _OTHER else "file"] += 1
            return None
        return text

    def _host(self, printed: bytes) -> str:
        if printed.startswith(_ESCAPE):
            return _text(printed)
        return printed.decode("ascii", "replace")

    def _base(self, call: _Call, directory: bytes | None) -> str | None:
        """The directory that a relative path of the call starts from.

        Without a directory descriptor it is the working directory that the process had
        when the call started. `AT_FDCWD<PATH>` is that directory in the words of the
        kernel. It also corrects what is known of the process, unless the call was cut:
        then another thread can have changed the directory since.
        """
        process = call.process
        known = call.directory if call.directory is not None else process.directory.path
        if directory is None:
            return known
        place, path = self._place(_annotation(directory))
        if not directory.startswith(b"AT_FDCWD"):
            return path if place == _FILE else None
        if place != _FILE:
            return known
        if call.one_line:
            process.directory.path = path
        return path

    def _resolved(self, call: _Call, directory: bytes | None, path: str) -> str:
        """The absolute path that a path argument names.

        `directory` is the descriptor argument that a relative path starts from, or None
        when the call has none and the working directory counts.
        """
        if path.startswith("/"):
            return _normal(path)
        base = self._base(call, directory)
        if base is None:
            self.stats.unresolved_paths[call.name] += 1
            return path
        return _normal(f"{base}/{path}")

    def _transfer(
        self, call: _Call, on_file: Kind, on_socket: Kind, *, counts_bytes: bool = True
    ) -> Sequence[Operation]:
        (descriptor,) = call.arguments(1)
        place, text = self._place(_annotation(descriptor))
        if place == _OTHER:
            self.stats.other_descriptors[text] += 1
            return ()
        kind = on_file if place == _FILE else on_socket
        return (self._operation(call, kind, text, size=call.value if counts_bytes else None),)

    def _read(self, call: _Call) -> Sequence[Operation]:
        return self._transfer(call, Kind.READ, Kind.RECEIVE)

    def _write(self, call: _Call) -> Sequence[Operation]:
        return self._transfer(call, Kind.WRITE, Kind.SEND)

    def _receive_many(self, call: _Call) -> Sequence[Operation]:
        return self._transfer(call, Kind.READ, Kind.RECEIVE, counts_bytes=False)

    def _send_many(self, call: _Call) -> Sequence[Operation]:
        return self._transfer(call, Kind.WRITE, Kind.SEND, counts_bytes=False)

    def _receive(self, call: _Call) -> Sequence[Operation]:
        return self._message(call, Kind.READ, Kind.RECEIVE)

    def _send(self, call: _Call) -> Sequence[Operation]:
        return self._message(call, Kind.WRITE, Kind.SEND)

    def _message(self, call: _Call, on_file: Kind, on_socket: Kind) -> Sequence[Operation]:
        """A call that can name the other end itself, for a socket without connection."""
        named: bytes | None = None
        if call.name in ("sendto", "recvfrom"):
            arguments = _arguments(call.text, call.begin, call.end, 5)
            if len(arguments) == 5 and arguments[4].startswith(b"{"):
                named = arguments[4]
        else:
            # strace prints the name first, before the content.
            name = _MESSAGE_NAME.search(call.text, call.begin, min(call.end, call.begin + 1024))
            named = name[1] if name is not None else None
        (descriptor,) = call.arguments(1)
        place, text = self._place(_annotation(descriptor))
        if place == _OTHER:
            self.stats.other_descriptors[text] += 1
            return ()
        if place == _FILE:
            return (self._operation(call, on_file, text, size=call.value),)
        if named is not None:
            text = self._address(call, descriptor, named) or text
        return (self._operation(call, on_socket, text, size=call.value),)

    def _open(self, call: _Call) -> Sequence[Operation]:
        flags: tuple[str, ...]
        if call.name == "creat":
            path_at, flags = 0, ("O_WRONLY", "O_CREAT", "O_TRUNC")
            arguments = call.arguments(1)
        elif call.name == "open":
            arguments = call.arguments(2)
            path_at, flags = 0, _names(arguments[1])
        elif call.name == "openat":
            arguments = call.arguments(3)
            path_at, flags = 1, _names(arguments[2])
        else:
            arguments = call.arguments(3)
            how = _OPEN_HOW.search(arguments[2])
            if how is None:
                raise _Malformed
            path_at, flags = 1, _names(how[1])
        if call.process.directory.path is None and path_at == 1:
            self._base(call, arguments[0])
        kinds = [
            kind
            for kind, asked in (
                (Kind.CREATE, "O_CREAT" in flags or "O_TMPFILE" in flags),
                (Kind.TRUNCATE, "O_TRUNC" in flags),
            )
            if asked
        ] or [Kind.PROBE]
        place, path = self._place(call.opened)
        if place != _FILE:
            directory = arguments[0] if path_at == 1 else None
            path = self._resolved(call, directory, _string(arguments[path_at]))
        if call.error is not None or not call.finished:
            del kinds[1:]
        return [self._operation(call, kind, path, flags=flags) for kind in kinds]

    def _probe(self, call: _Call) -> Sequence[Operation]:
        if call.name in _PROBES_IN_A_DIRECTORY:
            directory, name = call.arguments(2)
        else:
            directory, (name,) = None, call.arguments(1)
        # An empty path names the descriptor itself, which is open already.
        relative = "" if name == b"NULL" else _string(name)
        if not relative:
            return ()
        return (self._operation(call, Kind.PROBE, self._resolved(call, directory, relative)),)

    def _map(self, call: _Call) -> Sequence[Operation]:
        if call.has(b"MAP_ANONYMOUS"):
            return ()
        _, length, protection, mapping, descriptor = call.arguments(5)
        place, path = self._place(_annotation(descriptor))
        if place != _FILE:
            return ()
        access, how = _names(protection), _names(mapping)
        kinds = []
        if "PROT_READ" in access or "PROT_EXEC" in access:
            kinds.append(Kind.MAP_READ)
        if "PROT_WRITE" in access and ("MAP_SHARED" in how or "MAP_SHARED_VALIDATE" in how):
            kinds.append(Kind.MAP_WRITE)
        if not kinds:
            self.stats.mappings_without_access += 1
        size = _number(length) if call.value is not None else None
        return [self._operation(call, kind, path, size=size, flags=access + how) for kind in kinds]

    def _copy(self, call: _Call) -> Sequence[Operation]:
        if call.name == "sendfile":
            sink, source = call.arguments(2)
        else:
            source, _, sink = call.arguments(3)
        places = [self._place(_annotation(argument)) for argument in (source, sink)]
        paths = [text if place != _OTHER else None for place, text in places]
        found = []
        for (place, text), other, on_file, on_socket in (
            (places[0], paths[1], Kind.READ, Kind.RECEIVE),
            (places[1], paths[0], Kind.WRITE, Kind.SEND),
        ):
            if place == _OTHER:
                self.stats.other_descriptors[text] += 1
                continue
            kind = on_file if place == _FILE else on_socket
            found.append(self._operation(call, kind, text, target=other, size=call.value))
        return found

    def _truncate(self, call: _Call) -> Sequence[Operation]:
        (first,) = call.arguments(1)
        if call.name == "truncate":
            path = self._resolved(call, None, _string(first))
        else:
            place, path = self._place(_annotation(first))
            if place != _FILE:
                self.stats.other_descriptors[path] += 1
                return ()
        return (self._operation(call, Kind.TRUNCATE, path),)

    def _delete(self, call: _Call) -> Sequence[Operation]:
        kind = Kind.DELETE
        if call.name == "unlinkat":
            directory, name, flags = call.arguments(3)
            path = self._resolved(call, directory, _string(name))
            if b"AT_REMOVEDIR" in flags:
                kind = Kind.REMOVE_DIRECTORY
        else:
            (name,) = call.arguments(1)
            path = self._resolved(call, None, _string(name))
            if call.name == "rmdir":
                kind = Kind.REMOVE_DIRECTORY
        return (self._operation(call, kind, path),)

    def _make_directory(self, call: _Call) -> Sequence[Operation]:
        return (self._operation(call, Kind.MAKE_DIRECTORY, self._named(call, "mkdirat")),)

    def _named(self, call: _Call, with_directory: str) -> str:
        """The path of a call whose first argument is the path, or, in the form with a
        directory descriptor, whose first two arguments are the directory and the path."""
        if call.name == with_directory:
            directory, name = call.arguments(2)
            return self._resolved(call, directory, _string(name))
        (name,) = call.arguments(1)
        return self._resolved(call, None, _string(name))

    def _two_paths(self, call: _Call, plain: str) -> tuple[str, str]:
        if call.name == plain:
            old, new = call.arguments(2)
            return self._resolved(call, None, _string(old)), self._resolved(
                call, None, _string(new)
            )
        old_directory, old, new_directory, new = call.arguments(4)
        return (
            self._resolved(call, old_directory, _string(old)),
            self._resolved(call, new_directory, _string(new)),
        )

    def _rename(self, call: _Call) -> Sequence[Operation]:
        old, new = self._two_paths(call, "rename")
        return (self._operation(call, Kind.RENAME, old, target=new),)

    def _link(self, call: _Call) -> Sequence[Operation]:
        """`path` is the file that the new name leads to, `target` is the new name."""
        if call.name in ("link", "linkat"):
            old, new = self._two_paths(call, "link")
            return (self._operation(call, Kind.LINK, old, target=new),)
        if call.name == "symlink":
            content, name = call.arguments(2)
            new = self._resolved(call, None, _string(name))
        else:
            content, directory, name = call.arguments(3)
            new = self._resolved(call, directory, _string(name))
        # A relative link leads from the directory that holds it.
        leads_to = _string(content)
        if not leads_to.startswith("/") and new.startswith("/"):
            leads_to = f"{posixpath.dirname(new)}/{leads_to}"
        old = _normal(leads_to) if leads_to.startswith("/") else leads_to
        return (self._operation(call, Kind.LINK, old, target=new),)

    def _metadata(self, call: _Call) -> Sequence[Operation]:
        if call.name in ("fchmod", "fchown", "fsetxattr", "fremovexattr"):
            (descriptor,) = call.arguments(1)
            place, path = self._place(_annotation(descriptor))
            if place != _FILE:
                self.stats.other_descriptors[path] += 1
                return ()
        elif call.name in ("fchmodat", "fchmodat2", "fchownat", "utimensat", "futimesat"):
            directory, name = call.arguments(2)
            # Without a path the descriptor itself is the file.
            relative = "" if name == b"NULL" else _string(name)
            path = self._resolved(call, directory, relative)
        else:
            (name,) = call.arguments(1)
            path = self._resolved(call, None, _string(name))
        return (self._operation(call, Kind.METADATA, path),)

    def _execute(self, call: _Call) -> Sequence[Operation]:
        return (self._operation(call, Kind.EXECUTE, self._named(call, "execveat")),)

    def _connect(self, call: _Call) -> Sequence[Operation]:
        descriptor, address = call.arguments(2)
        name = self._address(call, descriptor, address)
        if name is None:
            return ()
        # A connection that is in progress can still come about.
        if call.error in (None, "EINPROGRESS") and call.finished:
            self._remember(descriptor, name)
            self.connected.add(name)
        return (self._operation(call, Kind.CONNECT, name),)

    def _bind(self, call: _Call) -> Sequence[Operation]:
        descriptor, address = call.arguments(2)
        name = self._address(call, descriptor, address)
        if name is None:
            return ()
        if call.value is not None:
            self._remember(descriptor, name)
        return (self._operation(call, Kind.BIND, name),)

    def _accept(self, call: _Call) -> Sequence[Operation]:
        (descriptor,) = call.arguments(1)
        place, name = self._place(_annotation(descriptor))
        if place != _SOCKET_PLACE:
            self.stats.other_descriptors[name] += 1
            return ()
        inode = self._socket_inode(call.opened)
        if inode is not None:
            self.sockets[inode] = name
        return (self._operation(call, Kind.ACCEPT, name),)

    def _remember(self, descriptor: bytes, address: str) -> None:
        inode = self._socket_inode(_annotation(descriptor))
        if inode is not None:
            self.sockets[inode] = address

    def _new_socket(self, call: _Call) -> Sequence[Operation]:
        """A new socket has no address, whatever an older socket with its inode had."""
        if call.name == "socket":
            inode = self._socket_inode(call.opened)
            if inode is not None:
                self.sockets.pop(inode, None)
        else:
            for pair in _SOCKET_OF_PAIR.finditer(call.text, call.begin, call.end):
                self.sockets.pop(int(pair[1]), None)
        return ()

    def _clone(self, call: _Call) -> Sequence[Operation]:
        ended_early = call.value in self.ended_early
        if not self.cloning:
            # No call can return the number of a process that ended before now.
            self.ended_early.clear()
        if call.value is None or call.value <= 0 or ended_early:
            return ()
        parent = call.process.directory
        shares = call.has(b"CLONE_FS")
        child = self.processes.get(call.value)
        if child is None:
            directory = parent if shares else _Directory(parent.path)
            self.processes[call.value] = _Process(directory)
        elif shares:
            # The child appeared first. What it learned about the directory holds for both.
            if child.directory.path is not None:
                parent.path = child.directory.path
            child.directory = parent
        elif child.directory.path is None:
            child.directory.path = parent.path
        return ()

    def _change_directory(self, call: _Call) -> Sequence[Operation]:
        if call.value is None:
            return ()
        (name,) = call.arguments(1)
        path = _string(name)
        base = self._base(call, None)
        if path.startswith("/"):
            call.process.directory.path = _normal(path)
        elif base is not None:
            call.process.directory.path = _normal(f"{base}/{path}")
        return ()

    def _change_directory_by_descriptor(self, call: _Call) -> Sequence[Operation]:
        if call.value is None:
            return ()
        (descriptor,) = call.arguments(1)
        place, path = self._place(_annotation(descriptor))
        call.process.directory.path = path if place == _FILE else None
        return ()

    def _working_directory(self, call: _Call) -> Sequence[Operation]:
        if call.value is not None:
            (name,) = call.arguments(1)
            call.process.directory.path = _string(name)
        return ()
