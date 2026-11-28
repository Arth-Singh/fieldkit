from __future__ import annotations

import tracemalloc
from collections.abc import Iterator

import pytest
from strace_lines import cwd, hexed, line_at, log, on, operation, quoted, time_of

from fieldkit.strace import Kind, Operation, Stats, operations

NOTES = "/workspace/notes.txt"
REPORT = "/var/tmp/exports/report.md"
HUB = "/var/tmp/exports/hub.sock"
STAT = "{st_mode=S_IFREG|0644, st_size=5, ...}"
NEW_PROCESS = "child_stack=NULL, flags=CLONE_CHILD_CLEARTID|CLONE_CHILD_SETTID|SIGCHLD"
NEW_THREAD = "child_stack=0x7f00, flags=CLONE_VM|CLONE_FS|CLONE_FILES|CLONE_SIGHAND|CLONE_THREAD"


def found(*entries: tuple[int, str], cwd: str = "/workspace") -> list[Operation]:
    return list(operations([log(*entries)], cwd=cwd))


def counted(*entries: tuple[int, str]) -> tuple[list[Operation], Stats]:
    stats = Stats()
    return list(operations([log(*entries)], stats=stats)), stats


def facts(found: list[Operation]) -> list[tuple[str, str, str | None]]:
    return [(item.kind.value, item.path, item.target) for item in found]


def test_a_read_gives_the_path_of_its_descriptor_and_the_bytes_it_returned() -> None:
    assert found((7, f"read({on(3, NOTES)}, {quoted('hello')}, 4096) = 5")) == [
        Operation(
            line=1,
            pid=7,
            start_us=time_of(1),
            end_us=time_of(1),
            call="read",
            kind=Kind.READ,
            path=NOTES,
            target=None,
            size=5,
            flags=(),
            error=None,
            finished=True,
        )
    ]


@pytest.mark.parametrize(
    ("body", "call", "kind", "path", "size"),
    [
        (f"pread64({on(3, NOTES)}, {quoted('abc')}, 3, 10) = 3", "pread64", Kind.READ, NOTES, 3),
        (
            f"readv({on(3, NOTES)}, [{{iov_base={quoted('ab')}, iov_len=2}},"
            f" {{iov_base={quoted('c')}, iov_len=1}}], 2) = 3",
            "readv",
            Kind.READ,
            NOTES,
            3,
        ),
        (
            f"getdents64({on(3, '/workspace')}, [{{d_ino=1, d_off=2, d_reclen=24,"
            f" d_type=DT_REG, d_name={quoted('a, b')}}}], 32768) = 24",
            "getdents64",
            Kind.READ,
            "/workspace",
            24,
        ),
        (f"write({on(1, REPORT)}, {quoted('done')}, 4) = 4", "write", Kind.WRITE, REPORT, 4),
        (
            f"pwrite64({on(4, REPORT)}, {quoted('xy')}, 2, 100) = 2",
            "pwrite64",
            Kind.WRITE,
            REPORT,
            2,
        ),
        (
            f"writev({on(4, REPORT)}, [{{iov_base={quoted('a')}, iov_len=1}}], 1) = 1",
            "writev",
            Kind.WRITE,
            REPORT,
            1,
        ),
    ],
)
def test_each_data_call_is_a_read_or_a_write_of_the_file_of_its_descriptor(
    body: str, call: str, kind: Kind, path: str, size: int
) -> None:
    assert found((7, body)) == [operation(1, call, kind, path, size=size)]


def test_a_read_at_the_end_of_a_file_is_a_read_of_no_bytes() -> None:
    assert found((7, f'read({on(3, NOTES)}, "", 4096) = 0')) == [
        operation(1, "read", Kind.READ, NOTES, size=0)
    ]


def test_the_size_is_what_the_call_returned_when_strace_cut_the_content() -> None:
    assert found((7, f"read({on(3, NOTES)}, {quoted('ab')}..., 65536) = 65536")) == [
        operation(1, "read", Kind.READ, NOTES, size=65536)
    ]


def test_a_call_that_failed_has_the_errno_name_and_no_size() -> None:
    body = f"read({on(3, '/workspace')}, 0x7ffd10, 4096) = -1 EISDIR (Is a directory)"
    assert found((7, body)) == [operation(1, "read", Kind.READ, "/workspace", error="EISDIR")]


def test_a_call_that_another_process_cut_starts_on_its_first_line_and_ends_on_its_second() -> None:
    assert found(
        (7, f"read({on(3, NOTES)},  <unfinished ...>"),
        (8, f"write({on(1, REPORT)}, {quoted('x')}, 1) = 1"),
        (7, f"<... read resumed>{quoted('hello')}, 4096) = 5"),
    ) == [
        operation(2, "write", Kind.WRITE, REPORT, pid=8, size=1),
        operation(1, "read", Kind.READ, NOTES, ends=3, size=5),
    ]


def test_a_cut_can_come_at_any_place_of_the_arguments() -> None:
    whole = f"pread64({on(3, NOTES)}, {quoted('abc')}, 3, 10) = 3"
    for place in (whole.index("(") + 1, whole.index(", ") + 2, whole.index(", 3"), len(whole) - 5):
        assert found(
            (7, whole[:place] + " <unfinished ...>"),
            (7, "<... pread64 resumed>" + whole[place:]),
        ) == [operation(1, "pread64", Kind.READ, NOTES, ends=2, size=3)]


def test_the_end_of_another_call_does_not_end_the_call_in_flight() -> None:
    found_here, stats = counted(
        (7, f"read({on(3, NOTES)},  <unfinished ...>"),
        (7, f"<... write resumed>{quoted('x')}, 1) = 1"),
        (7, f"<... read resumed>{quoted('hello')}, 4096) = 5"),
    )
    assert found_here == [operation(1, "read", Kind.READ, NOTES, ends=3, size=5)]
    assert stats.unmatched_resumed == {"write": 1}


def test_a_process_that_starts_a_call_inside_a_call_never_returned_from_the_first() -> None:
    found_here, stats = counted(
        (7, f"read({on(3, NOTES)},  <unfinished ...>"),
        (7, f"write({on(1, REPORT)}, {quoted('x')}, 1 <unfinished ...>"),
        (7, "<... write resumed>) = 1"),
    )
    assert found_here == [operation(2, "write", Kind.WRITE, REPORT, ends=3, size=1)]
    assert stats.never_returned == {"read": 1}


def test_a_long_path_in_a_call_in_flight_is_kept() -> None:
    # The start of the call is longer than any path, and each name has 4,096 bytes.
    old, new = "/" + "a" * 4095, "/" + "b" * 4095
    assert facts(
        found(
            (7, f"rename({quoted(old)}, {quoted(new)} <unfinished ...>"),
            (7, "<... rename resumed>) = 0"),
        )
    ) == [("rename", old, new)]


@pytest.mark.parametrize(
    ("body", "call", "path"),
    [
        (f"stat({quoted('notes.txt')}, {STAT}) = 0", "stat", "/work/notes.txt"),
        (f"lstat({quoted('/tmp/lock')}, {STAT}) = 0", "lstat", "/tmp/lock"),
        (
            f"newfstatat({cwd('/work')}, {quoted('a/../notes.txt')}, {STAT}, 0) = 0",
            "newfstatat",
            "/work/notes.txt",
        ),
        (
            f"fstatat({on(4, '/var/tmp/exports')}, {quoted('lock')}, {STAT}, AT_SYMLINK_NOFOLLOW)"
            " = 0",
            "fstatat",
            "/var/tmp/exports/lock",
        ),
        (
            f"statx({cwd('/work')}, {quoted('/tmp/lock')}, AT_STATX_SYNC_AS_STAT, STATX_ALL,"
            " {stx_mask=STATX_BASIC_STATS, stx_mode=S_IFREG|0644, stx_size=5, ...}) = 0",
            "statx",
            "/tmp/lock",
        ),
        (f"access({quoted('run.sh')}, X_OK) = 0", "access", "/work/run.sh"),
        (f"faccessat({on(4, '/tmp')}, {quoted('lock')}, F_OK) = 0", "faccessat", "/tmp/lock"),
        (
            f"faccessat2({cwd('/work')}, {quoted('bin/cc')}, X_OK, AT_EACCESS) = 0",
            "faccessat2",
            "/work/bin/cc",
        ),
        (
            f"readlink({quoted('/usr/bin/python')}, {quoted('python3')}, 4096) = 7",
            "readlink",
            "/usr/bin/python",
        ),
        (
            f"readlinkat({cwd('/work')}, {quoted('current')}, {quoted('v2')}, 4096) = 2",
            "readlinkat",
            "/work/current",
        ),
    ],
)
def test_each_call_that_tests_a_path_is_a_probe_of_the_path_that_it_names(
    body: str, call: str, path: str
) -> None:
    assert found((7, body), cwd="/work") == [operation(1, call, Kind.PROBE, path)]


def test_a_probe_that_failed_has_the_errno_name() -> None:
    assert found(
        (7, f"access({quoted('/tmp/lock')}, F_OK) = -1 ENOENT (No such file or directory)"),
        (7, f"newfstatat({cwd('/workspace')}, {quoted('lock')}, 0x7ffd10, 0) = -1 ENOENT (None)"),
        (7, f"readlink({quoted(NOTES)}, 0x7ffd10, 4096) = -1 EINVAL (Invalid argument)"),
    ) == [
        operation(1, "access", Kind.PROBE, "/tmp/lock", error="ENOENT"),
        operation(2, "newfstatat", Kind.PROBE, "/workspace/lock", error="ENOENT"),
        operation(3, "readlink", Kind.PROBE, NOTES, error="EINVAL"),
    ]


def test_a_probe_that_another_process_cut_or_that_never_returned_keeps_its_path() -> None:
    assert found(
        (7, f"access({quoted('/tmp/lock')}, F_OK <unfinished ...>"),
        (8, f"newfstatat({cwd('/workspace')}, {quoted('lock')},  <unfinished ...>"),
        (7, "<... access resumed>) = 0"),
        (8, "+++ killed by SIGKILL +++"),
    ) == [
        operation(1, "access", Kind.PROBE, "/tmp/lock", ends=3),
        operation(2, "newfstatat", Kind.PROBE, "/workspace/lock", pid=8, ends=4, finished=False),
    ]


def test_asking_about_a_descriptor_that_is_open_already_is_no_probe() -> None:
    there, link = on(3, NOTES), on(4, "/workspace/current")
    statx = "{stx_mask=STATX_BASIC_STATS, stx_mode=S_IFREG|0644, stx_size=5, ...}"
    found_here, stats = counted(
        (7, f"fstat({there}, {STAT}) = 0"),
        (7, f'newfstatat({there}, "", {STAT}, AT_EMPTY_PATH) = 0'),
        (7, f'statx({there}, "", AT_STATX_SYNC_AS_STAT|AT_EMPTY_PATH, STATX_INO, {statx}) = 0'),
        (7, f"statx({there}, NULL, AT_EMPTY_PATH, STATX_ALL, {statx}) = 0"),
        (7, f'faccessat2({there}, "", R_OK, AT_EMPTY_PATH) = 0'),
        (7, f'readlinkat({link}, "", {quoted("v2")}, 4096) = 2'),
        (7, f"lseek({there}, 0, SEEK_CUR) = 0"),
        (7, f"close({there}) = 0"),
    )
    assert found_here == []
    assert stats.calls == {
        "fstat": 1,
        "newfstatat": 1,
        "statx": 2,
        "faccessat2": 1,
        "readlinkat": 1,
        "lseek": 1,
        "close": 1,
    }
    assert not stats.unknown_calls
    assert not stats.unparsed


@pytest.mark.parametrize(
    "flags",
    [
        "O_RDONLY",
        "O_RDONLY|O_NONBLOCK|O_CLOEXEC|O_DIRECTORY",
        "O_RDONLY|O_PATH|O_NOFOLLOW",
        "O_WRONLY|O_APPEND",
        "O_RDWR|O_EXCL",
    ],
)
def test_an_open_that_neither_makes_nor_empties_a_file_is_a_probe(flags: str) -> None:
    body = f"openat({cwd('/workspace')}, {quoted('link/notes.txt')}, {flags}) = {on(3, NOTES)}"
    assert found((7, body)) == [
        operation(1, "openat", Kind.PROBE, NOTES, flags=tuple(flags.split("|")))
    ]


def test_a_read_only_open_is_a_probe_and_the_reads_after_it_are_reads() -> None:
    there = on(3, NOTES)
    assert found(
        (7, f"openat({cwd('/workspace')}, {quoted('notes.txt')}, O_RDONLY|O_CLOEXEC) = {there}"),
        (7, f"read({there}, {quoted('hello')}, 4096) = 5"),
        (7, f'read({there}, "", 4096) = 0'),
        (7, f"close({there}) = 0"),
    ) == [
        operation(1, "openat", Kind.PROBE, NOTES, flags=("O_RDONLY", "O_CLOEXEC")),
        operation(2, "read", Kind.READ, NOTES, size=5),
        operation(3, "read", Kind.READ, NOTES, size=0),
    ]


def test_an_open_of_a_file_that_is_not_there_is_a_failed_probe_of_the_named_path() -> None:
    body = f"openat({cwd('/workspace')}, {quoted('./lock')}, O_RDONLY) = -1 ENOENT (No such file)"
    assert found((7, body)) == [
        operation(1, "openat", Kind.PROBE, "/workspace/lock", flags=("O_RDONLY",), error="ENOENT")
    ]


@pytest.mark.parametrize(
    ("flags", "kinds"),
    [
        ("O_WRONLY|O_CREAT|O_EXCL|O_CLOEXEC", [Kind.CREATE]),
        ("O_WRONLY|O_CREAT|O_APPEND", [Kind.CREATE]),
        ("O_WRONLY|O_CREAT|O_TRUNC", [Kind.CREATE, Kind.TRUNCATE]),
        ("O_RDWR|O_TRUNC", [Kind.TRUNCATE]),
        ("O_RDWR|O_TMPFILE", [Kind.CREATE]),
    ],
)
def test_an_open_that_asks_for_a_new_or_an_empty_file_says_so_with_its_flags(
    flags: str, kinds: list[Kind]
) -> None:
    body = f"openat({cwd('/workspace')}, {quoted('out.txt')}, {flags}, 0644) = {on(3, REPORT)}"
    names = tuple(flags.split("|"))
    assert found((7, body)) == [operation(1, "openat", kind, REPORT, flags=names) for kind in kinds]


def test_the_path_of_an_open_is_the_one_that_the_kernel_printed() -> None:
    body = (
        f"openat({cwd('/workspace')}, {quoted('link/../link/out.txt')}, O_WRONLY|O_TRUNC)"
        f" = {on(3, REPORT)}"
    )
    assert facts(found((7, body))) == [("truncate", REPORT, None)]


def test_an_open_that_failed_is_one_operation_at_the_path_that_the_call_named() -> None:
    flags = "O_WRONLY|O_CREAT|O_TRUNC"
    body = (
        f"openat({cwd('/workspace')}, {quoted('cache/./x.pyc')}, {flags}, 0644)"
        " = -1 EROFS (Read-only file system)"
    )
    assert found((7, body)) == [
        operation(
            1,
            "openat",
            Kind.CREATE,
            "/workspace/cache/x.pyc",
            flags=tuple(flags.split("|")),
            error="EROFS",
        )
    ]


def test_a_relative_path_starts_from_the_directory_descriptor_of_the_call() -> None:
    body = (
        f"openat({on(5, '/var/tmp/exports')}, {quoted('a/../b.txt')}, O_WRONLY|O_CREAT|O_EXCL,"
        " 0600) = -1 EACCES (Permission denied)"
    )
    assert facts(found((7, body))) == [("create", "/var/tmp/exports/b.txt", None)]


@pytest.mark.parametrize(
    ("body", "call", "flags", "kinds"),
    [
        (
            f"open({quoted('/tmp/a')}, O_WRONLY|O_CREAT|O_TRUNC, 0666) = {on(3, '/tmp/a')}",
            "open",
            ("O_WRONLY", "O_CREAT", "O_TRUNC"),
            [Kind.CREATE, Kind.TRUNCATE],
        ),
        (
            f"creat({quoted('/tmp/a')}, 0644) = {on(3, '/tmp/a')}",
            "creat",
            ("O_WRONLY", "O_CREAT", "O_TRUNC"),
            [Kind.CREATE, Kind.TRUNCATE],
        ),
        (
            f"openat2({cwd('/tmp')}, {quoted('a')}, {{flags=O_WRONLY|O_CREAT, mode=0644,"
            f" resolve=RESOLVE_NO_SYMLINKS}}, 24) = {on(3, '/tmp/a')}",
            "openat2",
            ("O_WRONLY", "O_CREAT"),
            [Kind.CREATE],
        ),
        (
            f"open({quoted('/tmp/a')}, O_RDONLY|O_CLOEXEC) = {on(3, '/tmp/a')}",
            "open",
            ("O_RDONLY", "O_CLOEXEC"),
            [Kind.PROBE],
        ),
        (
            f"openat2({cwd('/tmp')}, {quoted('a')}, {{flags=O_RDONLY, resolve=RESOLVE_BENEATH}},"
            f" 24) = {on(3, '/tmp/a')}",
            "openat2",
            ("O_RDONLY",),
            [Kind.PROBE],
        ),
    ],
)
def test_the_other_calls_that_open_follow_the_same_rule(
    body: str, call: str, flags: tuple[str, ...], kinds: list[Kind]
) -> None:
    assert found((7, body)) == [operation(1, call, kind, "/tmp/a", flags=flags) for kind in kinds]


@pytest.mark.parametrize(
    ("protection", "mapping", "kinds"),
    [
        ("PROT_READ", "MAP_PRIVATE", [Kind.MAP_READ]),
        ("PROT_READ|PROT_EXEC", "MAP_PRIVATE|MAP_DENYWRITE", [Kind.MAP_READ]),
        ("PROT_EXEC", "MAP_PRIVATE", [Kind.MAP_READ]),
        ("PROT_READ|PROT_WRITE", "MAP_PRIVATE", [Kind.MAP_READ]),
        ("PROT_READ|PROT_WRITE", "MAP_SHARED", [Kind.MAP_READ, Kind.MAP_WRITE]),
        ("PROT_WRITE", "MAP_SHARED_VALIDATE|MAP_SYNC", [Kind.MAP_WRITE]),
        ("PROT_READ", "MAP_SHARED", [Kind.MAP_READ]),
    ],
)
def test_a_mapping_of_a_file_reads_it_and_a_shared_writable_one_writes_it(
    protection: str, mapping: str, kinds: list[Kind]
) -> None:
    board = "/var/tmp/exports/board.bin"
    body = f"mmap(NULL, 8192, {protection}, {mapping}, {on(3, board)}, 0) = 0x7f0000000000"
    flags = (*protection.split("|"), *mapping.split("|"))
    assert found((7, body)) == [
        operation(1, "mmap", kind, board, size=8192, flags=flags) for kind in kinds
    ]


def test_a_mapping_without_a_file_or_without_access_is_no_operation() -> None:
    found_here, stats = counted(
        (7, "mmap(NULL, 8192, PROT_READ|PROT_WRITE, MAP_PRIVATE|MAP_ANONYMOUS, -1, 0) = 0x7f00"),
        (7, f"mmap(NULL, 4096, PROT_NONE, MAP_PRIVATE, {on(3, NOTES)}, 0) = 0x7f00"),
        (7, f"mmap(NULL, 4096, PROT_READ, MAP_SHARED, {on(4, 'pipe:[9]')}, 0) = 0x7f00"),
    )
    assert found_here == []
    assert stats.mappings_without_access == 1


def test_a_mapping_that_failed_has_no_size() -> None:
    body = f"mmap(NULL, 4096, PROT_READ, MAP_SHARED, {on(3, NOTES)}, 0) = -1 EACCES (Denied)"
    assert found((7, body)) == [
        operation(
            1, "mmap", Kind.MAP_READ, NOTES, flags=("PROT_READ", "MAP_SHARED"), error="EACCES"
        )
    ]


def test_a_copy_inside_the_kernel_reads_one_file_and_writes_the_other() -> None:
    source, sink = "/var/tmp/exports/a.c", "/tmp/a.c"
    body = f"copy_file_range({on(3, source)}, NULL, {on(4, sink)}, NULL, 65536, 0) = 120"
    assert found((7, body)) == [
        operation(1, "copy_file_range", Kind.READ, source, target=sink, size=120),
        operation(1, "copy_file_range", Kind.WRITE, sink, target=source, size=120),
    ]


def test_a_copy_that_failed_is_a_failed_read_and_a_failed_write() -> None:
    source, sink = "/var/tmp/exports/a.c", "/tmp/a.c"
    body = (
        f"copy_file_range({on(3, source)}, NULL, {on(4, sink)}, NULL, 65536, 0)"
        " = -1 EXDEV (Invalid cross-device link)"
    )
    assert found((7, body)) == [
        operation(1, "copy_file_range", Kind.READ, source, target=sink, error="EXDEV"),
        operation(1, "copy_file_range", Kind.WRITE, sink, target=source, error="EXDEV"),
    ]


def test_sendfile_names_the_sink_first_and_a_socket_as_sink_is_a_send() -> None:
    body = f"sendfile(4<UNIX-STREAM:[11->12]>, {on(3, NOTES)}, NULL, 100) = 100"
    assert found((7, body)) == [
        operation(1, "sendfile", Kind.READ, NOTES, target="socket:[11]", size=100),
        operation(1, "sendfile", Kind.SEND, "socket:[11]", target=NOTES, size=100),
    ]


def test_a_splice_from_a_pipe_writes_the_file_and_names_no_source() -> None:
    body = f"splice({on(3, 'pipe:[5]')}, NULL, {on(4, REPORT)}, NULL, 4096, 0) = 9"
    found_here, stats = counted((7, body))
    assert found_here == [operation(1, "splice", Kind.WRITE, REPORT, size=9)]
    assert stats.other_descriptors == {"pipe": 1}


@pytest.mark.parametrize(
    ("body", "call", "kind", "path", "target"),
    [
        (f"truncate({quoted('out.bin')}, 0) = 0", "truncate", Kind.TRUNCATE, "/work/out.bin", None),
        (f"ftruncate({on(3, REPORT)}, 4096) = 0", "ftruncate", Kind.TRUNCATE, REPORT, None),
        (f"unlink({quoted('/tmp/a')}) = 0", "unlink", Kind.DELETE, "/tmp/a", None),
        (
            f"unlinkat({cwd('/tmp/ref')}, {quoted('o.y4m')}, 0) = 0",
            "unlinkat",
            Kind.DELETE,
            "/tmp/ref/o.y4m",
            None,
        ),
        (
            f"unlinkat({cwd('/tmp')}, {quoted('ref')}, AT_REMOVEDIR) = 0",
            "unlinkat",
            Kind.REMOVE_DIRECTORY,
            "/tmp/ref",
            None,
        ),
        (f"rmdir({quoted('old')}) = 0", "rmdir", Kind.REMOVE_DIRECTORY, "/work/old", None),
        (f"mkdir({quoted('ref')}, 0777) = 0", "mkdir", Kind.MAKE_DIRECTORY, "/work/ref", None),
        (
            f"mkdirat({on(4, '/tmp')}, {quoted('x/')}, 0755) = 0",
            "mkdirat",
            Kind.MAKE_DIRECTORY,
            "/tmp/x",
            None,
        ),
        (
            f"mkdirat({on(4, '/')}, {quoted('x')}, 0755) = 0",
            "mkdirat",
            Kind.MAKE_DIRECTORY,
            "/x",
            None,
        ),
        (
            f"rename({quoted('a.partial')}, {quoted('a')}) = 0",
            "rename",
            Kind.RENAME,
            "/work/a.partial",
            "/work/a",
        ),
        (
            f"renameat({on(4, '/a')}, {quoted('x')}, {on(5, '/b')}, {quoted('y')}) = 0",
            "renameat",
            Kind.RENAME,
            "/a/x",
            "/b/y",
        ),
        (
            f"renameat2({cwd('/p')}, {quoted('src/.f.new')}, {cwd('/p')}, {quoted('src/f')},"
            " RENAME_NOREPLACE) = 0",
            "renameat2",
            Kind.RENAME,
            "/p/src/.f.new",
            "/p/src/f",
        ),
        (
            f"link({quoted('/tmp/a')}, {quoted('/tmp/b')}) = 0",
            "link",
            Kind.LINK,
            "/tmp/a",
            "/tmp/b",
        ),
        (
            f"linkat({cwd('/w')}, {quoted('a')}, {on(4, '/x')}, {quoted('b')}, 0) = 0",
            "linkat",
            Kind.LINK,
            "/w/a",
            "/x/b",
        ),
        (
            f"symlink({quoted('../data/a')}, {quoted('/w/links/a')}) = 0",
            "symlink",
            Kind.LINK,
            "/w/data/a",
            "/w/links/a",
        ),
        (
            f"symlinkat({quoted('/etc/hosts')}, {cwd('/w')}, {quoted('h')}) = 0",
            "symlinkat",
            Kind.LINK,
            "/etc/hosts",
            "/w/h",
        ),
        (f"chmod({quoted('run.sh')}, 0755) = 0", "chmod", Kind.METADATA, "/work/run.sh", None),
        (f"fchmod({on(3, REPORT)}, 0644) = 0", "fchmod", Kind.METADATA, REPORT, None),
        (
            f"fchmodat({cwd('/p')}, {quoted('REPORT.md')}, 0666) = 0",
            "fchmodat",
            Kind.METADATA,
            "/p/REPORT.md",
            None,
        ),
        (
            f"fchmodat2({on(4, '/p/app')}, {quoted('bin')}, 0777, AT_SYMLINK_NOFOLLOW) = 0",
            "fchmodat2",
            Kind.METADATA,
            "/p/app/bin",
            None,
        ),
        (f"fchown({on(4, REPORT)}, 62000, 62000) = 0", "fchown", Kind.METADATA, REPORT, None),
        (
            f"fsetxattr({on(4, REPORT)}, {quoted('user.note')}, {quoted('a, b')}, 4, 0) = 0",
            "fsetxattr",
            Kind.METADATA,
            REPORT,
            None,
        ),
        (
            f"utimensat({cwd('/w')}, {quoted('a')}, NULL, 0) = 0",
            "utimensat",
            Kind.METADATA,
            "/w/a",
            None,
        ),
        (
            f"utimensat({on(3, '/w/a')}, NULL, [UTIME_NOW, UTIME_OMIT], 0) = 0",
            "utimensat",
            Kind.METADATA,
            "/w/a",
            None,
        ),
        (
            f"execve({quoted('/usr/bin/env')}, [{quoted('env')}, {quoted('a, b')}],"
            " 0x7ffd10 /* 7 vars */) = 0",
            "execve",
            Kind.EXECUTE,
            "/usr/bin/env",
            None,
        ),
        (
            f"execve({quoted('./tool')}, [{quoted('tool')}], 0x7ffd10 /* 7 vars */) = 0",
            "execve",
            Kind.EXECUTE,
            "/work/tool",
            None,
        ),
        (
            f"execveat({on(3, '/opt/bin')}, {quoted('tool')}, [{quoted('tool')}], 0x7f, 0) = 0",
            "execveat",
            Kind.EXECUTE,
            "/opt/bin/tool",
            None,
        ),
    ],
)
def test_each_call_on_a_name_gives_its_kind_and_its_absolute_paths(
    body: str, call: str, kind: Kind, path: str, target: str | None
) -> None:
    assert found((7, body), cwd="/work") == [operation(1, call, kind, path, target=target)]


def test_a_call_on_a_name_that_failed_keeps_its_paths() -> None:
    body = (
        f"renameat2({cwd('/p')}, {quoted('.f.new')}, {cwd('/p')}, {quoted('f')}, RENAME_NOREPLACE)"
        " = -1 EEXIST (File exists)"
    )
    assert found((7, body)) == [
        operation(1, "renameat2", Kind.RENAME, "/p/.f.new", target="/p/f", error="EEXIST")
    ]


def made(found: list[Operation]) -> list[str]:
    """The paths of the directories that the calls made."""
    assert all(item.kind is Kind.MAKE_DIRECTORY for item in found)
    return [item.path for item in found]


def make(name: str) -> str:
    return f"mkdir({quoted(name)}, 0777) = 0"


def test_a_relative_path_starts_from_the_working_directory_that_the_process_moved_to() -> None:
    assert made(
        found(
            (7, make("a")),
            (7, f"chdir({quoted('/tmp/ref')}) = 0"),
            (7, make("b")),
            (7, f"chdir({quoted('../out')}) = 0"),
            (7, make("c")),
            (7, f"chdir({quoted('/nowhere')}) = -1 ENOENT (No such file or directory)"),
            (7, f"fchdir({on(3, '/srv')}) = -1 EACCES (Permission denied)"),
            (7, make("d")),
            (7, f"fchdir({on(3, '/var/tmp/exports')}) = 0"),
            (7, make("e")),
        )
    ) == ["/workspace/a", "/tmp/ref/b", "/tmp/out/c", "/tmp/out/d", "/var/tmp/exports/e"]


def test_after_a_move_to_a_descriptor_without_a_path_the_directory_is_unknown() -> None:
    found_here, stats = counted((7, "fchdir(3) = 0"), (7, make("a")))
    assert made(found_here) == ["a"]
    assert stats.unresolved_paths == {"mkdir": 1}


def test_the_kernel_can_tell_a_working_directory_that_differs_from_the_given_one() -> None:
    assert made(
        found(
            (7, make("a")),
            (7, f"getcwd({quoted('/home/u')}, 4096) = 8"),
            (7, make("b")),
            cwd="/elsewhere",
        )
    ) == ["/elsewhere/a", "/home/u/b"]


def test_the_directory_that_a_call_prints_holds_for_the_calls_after_it() -> None:
    assert facts(
        found(
            (7, f"unlinkat({cwd('/srv')}, {quoted('x')}, 0) = 0"),
            (7, make("c")),
            cwd="/elsewhere",
        )
    ) == [("delete", "/srv/x", None), ("make_directory", "/srv/c", None)]


def test_a_new_process_starts_in_the_directory_of_its_parent_and_then_moves_alone() -> None:
    assert made(
        found(
            (7, f"chdir({quoted('/tmp')}) = 0"),
            (7, f"clone({NEW_PROCESS}, child_tidptr=0x7f10) = 8"),
            (8, make("a")),
            (7, f"chdir({quoted('/var')}) = 0"),
            (8, make("b")),
            (8, f"chdir({quoted('/srv')}) = 0"),
            (7, make("c")),
            (8, make("d")),
        )
    ) == ["/tmp/a", "/tmp/b", "/var/c", "/srv/d"]


def test_a_thread_shares_the_working_directory_with_its_process() -> None:
    assert made(
        found(
            (7, f"clone({NEW_THREAD}, parent_tid=[8], tls=0x7f20, child_tidptr=0x7f10) = 8"),
            (8, f"chdir({quoted('/tmp')}) = 0"),
            (7, make("a")),
            (7, f"chdir({quoted('/var')}) = 0"),
            (8, make("b")),
        )
    ) == ["/tmp/a", "/var/b"]


@pytest.mark.parametrize(
    ("start", "end"),
    [
        (f"clone({NEW_PROCESS} <unfinished ...>", "<... clone resumed>, child_tidptr=0x7f10) = 8"),
        ("vfork( <unfinished ...>", "<... vfork resumed>) = 8"),
        (
            "clone3({flags=CLONE_VM|CLONE_VFORK, exit_signal=SIGCHLD, stack=0x7a00}, 88"
            " <unfinished ...>",
            "<... clone3 resumed>) = 8",
        ),
    ],
)
def test_a_child_that_acts_before_its_parent_returned_has_the_directory_of_the_parent(
    start: str, end: str
) -> None:
    assert made(
        found(
            (7, f"chdir({quoted('/tmp')}) = 0"),
            (7, start),
            (8, make("a")),
            (8, f"chdir({quoted('/srv')}) = 0"),
            (7, end),
            (8, make("b")),
            (7, make("c")),
        )
    ) == ["/tmp/a", "/srv/b", "/tmp/c"]


def test_a_thread_that_acts_before_its_process_returned_shares_the_directory() -> None:
    assert made(
        found(
            (7, f"clone({NEW_THREAD} <unfinished ...>"),
            (8, f"chdir({quoted('/tmp')}) = 0"),
            (7, "<... clone resumed>, parent_tid=[8], tls=0x7f20, child_tidptr=0x7f10) = 8"),
            (7, make("a")),
        )
    ) == ["/tmp/a"]


def test_a_relative_path_starts_from_the_directory_at_the_start_of_the_call() -> None:
    # Thread 8 moves the shared directory while thread 7 is inside its call.
    assert made(
        found(
            (7, f"clone({NEW_THREAD}, parent_tid=[8], tls=0x7f20, child_tidptr=0x7f10) = 8"),
            (7, f"mkdir({quoted('a')},  <unfinished ...>"),
            (8, f"chdir({quoted('/tmp')}) = 0"),
            (7, "<... mkdir resumed>0777) = 0"),
            (7, make("b")),
        )
    ) == ["/workspace/a", "/tmp/b"]


def test_the_directory_that_a_cut_call_printed_does_not_undo_a_later_move() -> None:
    assert facts(
        found(
            (7, f"clone({NEW_THREAD}, parent_tid=[8], tls=0x7f20, child_tidptr=0x7f10) = 8"),
            (7, f"unlinkat({cwd('/workspace')}, {quoted('a')}, 0 <unfinished ...>"),
            (8, f"chdir({quoted('/tmp')}) = 0"),
            (7, "<... unlinkat resumed>) = 0"),
            (7, make("b")),
        )
    ) == [("delete", "/workspace/a", None), ("make_directory", "/tmp/b", None)]


def test_a_relative_move_starts_from_the_directory_at_the_start_of_the_call() -> None:
    assert made(
        found(
            (7, f"clone({NEW_THREAD}, parent_tid=[8], tls=0x7f20, child_tidptr=0x7f10) = 8"),
            (7, f"chdir({quoted('sub')} <unfinished ...>"),
            (8, f"chdir({quoted('/tmp')}) = 0"),
            (7, "<... chdir resumed>) = 0"),
            (8, make("a")),
        )
    ) == ["/workspace/sub/a"]


def test_a_call_cut_after_a_comma_has_only_the_arguments_before_it() -> None:
    source = on(3, NOTES)
    found_here, stats = counted(
        (7, f"copy_file_range({source}, NULL,  <unfinished ...>"),
        (7, "+++ killed by SIGKILL +++"),
    )
    assert found_here == []
    assert not stats.other_descriptors
    assert stats.never_returned == {"copy_file_range": 1}


def test_a_thread_that_acts_first_shares_the_directory_from_its_first_line() -> None:
    # Thread 9 shares the directory too, and it acts while process 7 is still inside clone.
    assert made(
        found(
            (7, f"clone({NEW_THREAD}, parent_tid=[9], tls=0x7f20, child_tidptr=0x7f10) = 9"),
            (7, f"clone({NEW_THREAD} <unfinished ...>"),
            (8, f"chdir({quoted('/tmp')}) = 0"),
            (9, make("a")),
        )
    ) == ["/tmp/a"]


def test_between_two_possible_parents_the_directory_is_unknown_until_one_returns() -> None:
    found_here, stats = counted(
        (7, f"chdir({quoted('/tmp')}) = 0"),
        (6, f"clone({NEW_PROCESS} <unfinished ...>"),
        (7, f"clone({NEW_PROCESS} <unfinished ...>"),
        (9, make("a")),
        (7, "<... clone resumed>, child_tidptr=0x7f10) = 9"),
        (9, make("b")),
        (6, "<... clone resumed>, child_tidptr=0x7f10) = 10"),
        (10, make("c")),
    )
    assert made(found_here) == ["a", "/tmp/b", "/workspace/c"]
    assert stats.unresolved_paths == {"mkdir": 1}


def test_between_two_possible_parents_with_one_directory_the_directory_is_known() -> None:
    found_here, stats = counted(
        (6, f"clone({NEW_PROCESS} <unfinished ...>"),
        (7, f"clone({NEW_PROCESS} <unfinished ...>"),
        (9, make("a")),
    )
    assert made(found_here) == ["/workspace/a"]
    assert not stats.unresolved_paths


def test_an_unknown_directory_becomes_known_when_the_kernel_prints_it() -> None:
    assert facts(
        found(
            (7, f"chdir({quoted('/tmp')}) = 0"),
            (6, f"clone({NEW_PROCESS} <unfinished ...>"),
            (7, f"clone({NEW_PROCESS} <unfinished ...>"),
            (9, f"openat({cwd('/tmp')}, {quoted('x')}, O_RDONLY) = {on(3, '/tmp/x')}"),
            (9, make("a")),
        )
    ) == [("probe", "/tmp/x", None), ("make_directory", "/tmp/a", None)]


def test_a_process_number_that_comes_back_is_a_new_process() -> None:
    assert made(
        found(
            (7, f"clone({NEW_PROCESS}, child_tidptr=0x7f10) = 8"),
            (8, f"chdir({quoted('/tmp')}) = 0"),
            (8, "+++ exited with 0 +++"),
            (7, f"clone({NEW_PROCESS}, child_tidptr=0x7f10) = 8"),
            (8, make("a")),
        )
    ) == ["/workspace/a"]


def test_a_child_that_ended_before_its_parent_returned_leaves_nothing_behind() -> None:
    # The second child has the number of the first. It must not start where the first one was.
    assert made(
        found(
            (7, f"chdir({quoted('/tmp')}) = 0"),
            (7, "vfork( <unfinished ...>"),
            (8, f"chdir({quoted('/srv')}) = 0"),
            (8, "+++ exited with 0 +++"),
            (7, "<... vfork resumed>) = 8"),
            (7, f"chdir({quoted('/var')}) = 0"),
            (7, "vfork( <unfinished ...>"),
            (8, make("a")),
        )
    ) == ["/var/a"]


def test_a_process_that_ended_beside_a_parent_in_clone_does_not_hide_a_later_child() -> None:
    # Process 8 ends while process 6 is inside clone. Later process 7 gets a child with the
    # number 8, and that child starts in the directory of process 7.
    assert made(
        found(
            (7, f"clone({NEW_PROCESS}, child_tidptr=0x7f10) = 8"),
            (6, f"clone({NEW_PROCESS} <unfinished ...>"),
            (8, "+++ exited with 0 +++"),
            (6, "<... clone resumed>, child_tidptr=0x7f10) = 9"),
            (7, f"chdir({quoted('/tmp')}) = 0"),
            (7, f"clone({NEW_PROCESS}, child_tidptr=0x7f10) = 8"),
            (8, make("a")),
        )
    ) == ["/tmp/a"]


def test_a_data_call_on_a_pipe_or_on_an_unknown_descriptor_is_counted_and_gives_nothing() -> None:
    found_here, stats = counted(
        (7, f"read({on(0, 'pipe:[123]')}, {quoted('ab')}, 4096) = 2"),
        (7, f"write({on(1, 'pipe:[124]')}, {quoted('ab')}, 2) = 2"),
        (7, "read(5, 0x7ffd10, 4096) = -1 EBADF (Bad file descriptor)"),
        (7, f"read({on(6, 'anon_inode:[eventfd]')}, {quoted('12345678')}, 8) = 8"),
    )
    assert found_here == []
    assert stats.other_descriptors == {"pipe": 2, "(no path)": 1, "anon_inode": 1}


def test_a_descriptor_of_a_deleted_file_names_the_file() -> None:
    gone = on(3, "/tmp/gone.txt") + "(deleted)"
    assert facts(
        found(
            (7, f"read({gone}, {quoted('x')}, 4096) = 1"),
            (7, f"openat({cwd('/tmp')}, {quoted('.')}, O_RDWR|O_TMPFILE, 0600) = {gone}"),
            (7, f"read({on(3, '/tmp/a (deleted)')}, {quoted('x')}, 4096) = 1"),
        )
    ) == [
        ("read", "/tmp/gone.txt", None),
        ("create", "/tmp/gone.txt", None),
        ("read", "/tmp/a (deleted)", None),
    ]


def test_a_descriptor_of_a_device_names_its_path() -> None:
    body = f"write(1<{hexed('/dev/null')}<char 1:3>>, {quoted('x')}, 1) = 1"
    assert facts(found((7, body))) == [("write", "/dev/null", None)]


def test_a_path_that_is_no_utf8_keeps_its_bytes() -> None:
    name = b"/tmp/caf\xe9"
    (only,) = found((7, f"unlink({quoted(name)}) = 0"))
    assert only.path.encode("utf-8", "surrogateescape") == name


def unix_address(path: str) -> str:
    return f"{{sa_family=AF_UNIX, sun_path={quoted(path)}}}"


def inet_address(host: str, port: int) -> str:
    return f'{{sa_family=AF_INET, sin_port=htons({port}), sin_addr=inet_addr("{host}")}}'


def test_a_client_of_a_unix_socket_sends_to_the_path_and_receives_from_it() -> None:
    assert found(
        (7, "socket(AF_UNIX, SOCK_STREAM|SOCK_CLOEXEC, 0) = 3<UNIX-STREAM:[41]>"),
        (7, f"connect(3<UNIX-STREAM:[41]>, {unix_address(HUB)}, 110) = 0"),
        (7, f"write(3<UNIX-STREAM:[41->42]>, {quoted('hi')}, 2) = 2"),
        (7, f"read(3<UNIX-STREAM:[41->42]>, {quoted('ok!')}, 4096) = 3"),
        (7, f"sendto(3<UNIX-STREAM:[41->42]>, {quoted('a')}, 1, MSG_NOSIGNAL, NULL, 0) = 1"),
        (7, f"recvfrom(3<UNIX-STREAM:[41->42]>, {quoted('b')}, 4096, 0, NULL, NULL) = 1"),
    ) == [
        operation(2, "connect", Kind.CONNECT, HUB),
        operation(3, "write", Kind.SEND, HUB, size=2),
        operation(4, "read", Kind.RECEIVE, HUB, size=3),
        operation(5, "sendto", Kind.SEND, HUB, size=1),
        operation(6, "recvfrom", Kind.RECEIVE, HUB, size=1),
    ]


def test_a_connect_that_failed_is_reported_and_gives_the_socket_no_address() -> None:
    assert found(
        (7, f"connect(3<UNIX-STREAM:[41]>, {unix_address('hub.sock')}, 110) = -1 ENOENT (None)"),
        (7, f"write(3<UNIX-STREAM:[41]>, {quoted('hi')}, 2) = -1 ENOTCONN (Not connected)"),
    ) == [
        operation(1, "connect", Kind.CONNECT, "/workspace/hub.sock", error="ENOENT"),
        operation(2, "write", Kind.SEND, "socket:[41]", error="ENOTCONN"),
    ]


def test_a_server_of_a_unix_socket_binds_accepts_and_receives_on_the_path() -> None:
    listening = f'3<UNIX-STREAM:[50,"{hexed(HUB)}"]>'
    accepted = f'4<UNIX-STREAM:[51->41,"{hexed(HUB)}"]>'
    assert found(
        (7, f"bind(3<UNIX-STREAM:[50]>, {unix_address(HUB)}, 110) = 0"),
        (7, f"listen({listening}, 16) = 0"),
        (7, f"accept4({listening}, NULL, NULL, SOCK_CLOEXEC) = {accepted}"),
        (7, f"recvfrom({accepted}, {quoted('hi')}, 4096, 0, NULL, NULL) = 2"),
        (7, f"write({accepted}, {quoted('ok!')}, 3) = 3"),
    ) == [
        operation(1, "bind", Kind.BIND, HUB),
        operation(3, "accept4", Kind.ACCEPT, HUB),
        operation(4, "recvfrom", Kind.RECEIVE, HUB, size=2),
        operation(5, "write", Kind.SEND, HUB, size=3),
    ]


def test_a_bind_that_failed_gives_the_socket_no_address() -> None:
    assert facts(
        found(
            (7, f"bind(3<UNIX-STREAM:[50]>, {unix_address(HUB)}, 110) = -1 EADDRINUSE (In use)"),
            (7, f"write(3<UNIX-STREAM:[50]>, {quoted('a')}, 1) = -1 ENOTCONN (Not connected)"),
        )
    ) == [("bind", HUB, None), ("send", "socket:[50]", None)]


def test_a_socket_keeps_the_address_of_its_bind_when_strace_prints_no_path() -> None:
    assert facts(
        found(
            (7, f"bind(3<UNIX-STREAM:[50]>, {unix_address(HUB)}, 110) = 0"),
            (7, "accept(3<UNIX-STREAM:[50]>, NULL, NULL) = 4<UNIX-STREAM:[51->41]>"),
            (7, f"read(4<UNIX-STREAM:[51->41]>, {quoted('hi')}, 4096) = 2"),
        )
    ) == [("bind", HUB, None), ("accept", HUB, None), ("receive", HUB, None)]


def test_a_unix_socket_that_no_call_named_has_the_path_that_strace_printed_or_its_inode() -> None:
    assert facts(
        found(
            (7, f'read(4<UNIX-STREAM:[51->41,"{hexed(HUB)}"]>, {quoted("a")}, 4096) = 1'),
            (7, f'read(4<UNIX-DGRAM:[52,@"{hexed("bus")}"]>, {quoted("a")}, 4096) = 1'),
            (7, f"read(4<UNIX-STREAM:[77->78]>, {quoted('a')}, 4096) = 1"),
            (7, f"read({on(4, 'socket:[79]')}, {quoted('a')}, 4096) = 1"),
        )
    ) == [
        ("receive", HUB, None),
        ("receive", "unix:@bus", None),
        ("receive", "socket:[77]", None),
        ("receive", "socket:[79]", None),
    ]


def test_an_abstract_unix_address_is_no_path() -> None:
    body = f'connect(3<UNIX-STREAM:[41]>, {{sa_family=AF_UNIX, sun_path=@"{hexed("hub")}"}}, 6) = 0'
    assert facts(found((7, body))) == [("connect", "unix:@hub", None)]


def test_a_new_socket_with_the_inode_of_an_old_one_has_no_address() -> None:
    pair = "[3<UNIX-STREAM:[41->43]>, 4<UNIX-STREAM:[43->41]>]"
    assert facts(
        found(
            (7, f"connect(3<UNIX-STREAM:[41]>, {unix_address(HUB)}, 110) = 0"),
            (7, f"connect(5<UNIX-STREAM:[43]>, {unix_address(HUB)}, 110) = 0"),
            (7, "socket(AF_UNIX, SOCK_STREAM, 0) = 3<UNIX-STREAM:[41]>"),
            (7, f"write(3<UNIX-STREAM:[41]>, {quoted('a')}, 1) = -1 ENOTCONN (Not connected)"),
            (7, f"socketpair(AF_UNIX, SOCK_STREAM, 0, {pair}) = 0"),
            (7, f"write(4<UNIX-STREAM:[43->41]>, {quoted('a')}, 1) = 1"),
        )[2:]
    ) == [("send", "socket:[41]", None), ("send", "socket:[43]", None)]


def test_a_client_of_an_inet_socket_sends_to_the_address_it_connected_to() -> None:
    connected = "3<TCP:[10.0.0.3:40000->10.0.0.2:8080]>"
    service = "tcp:10.0.0.2:8080"
    assert found(
        (7, f"connect(3<TCP:[60]>, {inet_address('10.0.0.2', 8080)}, 16) = 0"),
        (7, f"sendto({connected}, {quoted('GET /')}, 5, MSG_NOSIGNAL, NULL, 0) = 5"),
        (7, f"recvfrom({connected}, {quoted('ok')}, 8192, 0, NULL, NULL) = 2"),
        (7, f"read({connected}, {quoted('k')}, 8192) = 1"),
    ) == [
        operation(1, "connect", Kind.CONNECT, service),
        operation(2, "sendto", Kind.SEND, service, size=5),
        operation(3, "recvfrom", Kind.RECEIVE, service, size=2),
        operation(4, "read", Kind.RECEIVE, service, size=1),
    ]


def test_a_connection_in_progress_names_the_later_calls_too() -> None:
    address = inet_address("10.0.0.2", 8080)
    assert facts(
        found(
            (7, f"connect(3<TCP:[60]>, {address}, 16) = -1 EINPROGRESS (Now in progress)"),
            (7, f"write(3<TCP:[10.0.0.3:40000->10.0.0.2:8080]>, {quoted('a')}, 1) = 1"),
        )
    ) == [("connect", "tcp:10.0.0.2:8080", None), ("send", "tcp:10.0.0.2:8080", None)]


def test_an_inet_socket_that_nobody_here_connected_has_its_own_end() -> None:
    accepted = "4<TCP:[10.0.0.2:8080->10.0.0.3:40000]>"
    assert facts(
        found(
            (7, f"bind(3<TCP:[61]>, {inet_address('0.0.0.0', 8080)}, 16) = 0"),
            (
                7,
                f"accept(3<TCP:[0.0.0.0:8080]>, {inet_address('10.0.0.3', 40000)}, [16])"
                f" = {accepted}",
            ),
            (7, f"read({accepted}, {quoted('a')}, 4096) = 1"),
        )
    ) == [
        ("bind", "tcp:0.0.0.0:8080", None),
        ("accept", "tcp:0.0.0.0:8080", None),
        ("receive", "tcp:10.0.0.2:8080", None),
    ]


def test_an_inet6_address_keeps_its_brackets() -> None:
    address = (
        "{sa_family=AF_INET6, sin6_port=htons(8080), sin6_flowinfo=htonl(0),"
        ' inet_pton(AF_INET6, "::1", &sin6_addr), sin6_scope_id=0}'
    )
    assert facts(
        found(
            (7, f"connect(3<TCPv6:[62]>, {address}, 28) = 0"),
            (7, f"write(3<TCPv6:[[::1]:40000->[::1]:8080]>, {quoted('a')}, 1) = 1"),
        )
    ) == [("connect", "tcpv6:[::1]:8080", None), ("send", "tcpv6:[::1]:8080", None)]


def test_a_message_to_a_named_address_goes_there() -> None:
    resolver = inet_address("127.0.0.11", 53)
    message = (
        f"{{msg_name={resolver}, msg_namelen=16, msg_iov=[{{iov_base={quoted('q')},"
        " iov_len=1}], msg_iovlen=1, msg_controllen=0, msg_flags=0}"
    )
    unnamed = message.replace(resolver, "NULL")
    assert facts(
        found(
            (7, f"sendto(3<UDP:[0.0.0.0:5000]>, {quoted('q')}, 1, 0, {resolver}, 16) = 1"),
            (7, f"recvfrom(3<UDP:[0.0.0.0:5000]>, {quoted('r')}, 512, 0, {resolver}, [16]) = 1"),
            (7, f"sendmsg(3<UDP:[0.0.0.0:5000]>, {message}, 0) = 1"),
            (7, f"recvmsg(3<UDP:[0.0.0.0:5000]>, {unnamed}, 0) = 1"),
        )
    ) == [
        ("send", "udp:127.0.0.11:53", None),
        ("receive", "udp:127.0.0.11:53", None),
        ("send", "udp:127.0.0.11:53", None),
        ("receive", "udp:0.0.0.0:5000", None),
    ]


def test_a_call_with_many_messages_returns_their_number_and_gives_no_size() -> None:
    socket = "3<UDP:[0.0.0.0:5000]>"
    messages = (
        f"[{{msg_hdr={{msg_name=NULL, msg_namelen=0, msg_iov=[{{iov_base={quoted('ab')},"
        " iov_len=2}], msg_iovlen=1, msg_controllen=0, msg_flags=0}, msg_len=2}]"
    )
    assert found(
        (7, f"sendmmsg({socket}, {messages}, 1, MSG_NOSIGNAL) = 1"),
        (7, f"recvmmsg({socket}, {messages}, 1, 0, NULL) = 1"),
    ) == [
        operation(1, "sendmmsg", Kind.SEND, "udp:0.0.0.0:5000"),
        operation(2, "recvmmsg", Kind.RECEIVE, "udp:0.0.0.0:5000"),
    ]


def test_a_call_whose_process_ended_before_it_returned_is_not_finished() -> None:
    found_here, stats = counted(
        (7, f"read({on(3, NOTES)},  <unfinished ...>"),
        (8, "wait4(-1,  <unfinished ...>"),
        (8, "+++ killed by SIGKILL +++"),
        (7, "+++ exited with 1 +++"),
    )
    assert found_here == [operation(1, "read", Kind.READ, NOTES, ends=4, finished=False)]
    assert stats.never_returned == {"read": 1, "wait4": 1}
    assert stats.exits == 2


def test_a_call_that_its_process_died_in_is_printed_as_cut_with_no_result() -> None:
    flags = ("O_WRONLY", "O_CREAT", "O_TRUNC")
    found_here, stats = counted(
        (7, f"read({on(3, NOTES)},  <unfinished ...>) = ?"),
        (7, "+++ killed by SIGKILL +++"),
        (8, f"write({on(1, REPORT)}, {quoted('abc')}, 3 <unfinished ...>"),
        (9, f"openat({cwd('/workspace')}, {quoted('a')}, {'|'.join(flags)} <unfinished ...>) = ?"),
        (8, "<... write resumed> <unfinished ...>) = ?"),
        (9, f"copy_file_range({on(3, NOTES)}, NULL,  <unfinished ...>) = ?"),
        (9, "wait4(-1,  <unfinished ...>) = ?"),
        (9, "exit_group(0) = ?"),
    )
    assert found_here == [
        operation(1, "read", Kind.READ, NOTES, finished=False),
        operation(4, "openat", Kind.CREATE, "/workspace/a", pid=9, flags=flags, finished=False),
        operation(3, "write", Kind.WRITE, REPORT, pid=8, ends=5, finished=False),
    ]
    assert stats.never_returned == {
        "read": 1,
        "openat": 1,
        "write": 1,
        "copy_file_range": 1,
        "wait4": 1,
    }
    assert stats.calls == {"exit_group": 1}
    assert not stats.unparsed
    assert not stats.other_descriptors


def test_a_call_that_a_signal_broke_off_failed_and_returned() -> None:
    body = (
        f"read({on(3, NOTES)}, 0x55d1, 8192) = ? ERESTARTSYS (To be restarted if SA_RESTART is set)"
    )
    assert found((7, body)) == [operation(1, "read", Kind.READ, NOTES, error="ERESTARTSYS")]


def test_the_end_of_a_process_is_no_call_that_never_returned() -> None:
    found_here, stats = counted(
        (7, "exit_group(0 <unfinished ...>"),
        (8, "exit(0 <unfinished ...>"),
        (8, "<... exit resumed>) = ?"),
        (8, "+++ exited with 0 +++"),
        (7, "+++ exited with 0 +++"),
    )
    assert found_here == []
    assert not stats.never_returned
    assert stats.calls == {"exit": 1}


def test_the_calls_that_the_log_ends_in_come_last_with_the_time_of_the_last_line() -> None:
    found_here, stats = counted(
        (8, f"write({on(1, REPORT)}, {quoted('abc')}, 3 <unfinished ...>"),
        (
            7,
            f"openat({cwd('/workspace')}, {quoted('a')}, O_WRONLY|O_CREAT|O_TRUNC <unfinished ...>",
        ),
        (9, f"read({on(3, NOTES)}, {quoted('x')}, 4096) = 1"),
        (6, "exit_group(0 <unfinished ...>"),
    )
    flags = ("O_WRONLY", "O_CREAT", "O_TRUNC")
    assert found_here == [
        operation(3, "read", Kind.READ, NOTES, pid=9, size=1),
        operation(1, "write", Kind.WRITE, REPORT, pid=8, ends=4, finished=False),
        operation(2, "openat", Kind.CREATE, "/workspace/a", ends=4, flags=flags, finished=False),
    ]
    assert stats.never_returned == {"write": 1, "openat": 1}


def test_a_call_cut_before_the_arguments_that_its_rule_needs_gives_nothing() -> None:
    found_here, stats = counted((7, f"openat({cwd('/workspace')},  <unfinished ...>"))
    assert found_here == []
    assert stats.never_returned == {"openat": 1}
    assert not stats.unparsed


def test_a_call_without_a_rule_is_counted_by_its_name() -> None:
    found_here, stats = counted(
        (7, "frobnicate(3, 0x7f00) = 0"),
        (7, "frobnicate(4 <unfinished ...>"),
        (7, "<... frobnicate resumed>) = 0"),
        (7, "brk(NULL) = 0x5589"),
    )
    assert found_here == []
    assert stats.unknown_calls == {"frobnicate": 2}
    assert stats.calls == {"frobnicate": 2, "brk": 1}


def test_a_line_that_does_not_parse_is_counted_and_the_parsing_goes_on() -> None:
    lines = [
        line_at(7, time_of(1), "?????"),
        b"no head at all\n",
        line_at(7, time_of(3), f"read({on(3, NOTES)}, {quoted('x')}, 1)"),
        line_at(7, time_of(4), f"rename(NULL, {quoted('x')}) = -1 EFAULT (Bad address)"),
        line_at(7, time_of(5), f"unlink({quoted('/tmp/a')[:-3]}) = 0"),
        line_at(7, time_of(6), "<... read resumed>) = 1"),
        line_at(7, time_of(7), "--- SIGCHLD {si_signo=SIGCHLD, si_code=CLD_EXITED, si_pid=8} ---"),
        line_at(7, time_of(8), f"unlink({quoted('/tmp/a')}) = 0"),
    ]
    stats = Stats()
    assert list(operations(lines, stats=stats)) == [operation(8, "unlink", Kind.DELETE, "/tmp/a")]
    assert stats.unparsed == {"(no call)": 2, "read": 1, "rename": 1, "unlink": 1}
    assert stats.unparsed_lines == [1, 2, 3, 4, 5]
    assert stats.unmatched_resumed == {"read": 1}
    assert (stats.lines, stats.signals) == (8, 1)


def test_the_first_and_the_last_time_are_those_of_lines_that_give_no_operation() -> None:
    lines = [
        b"no head at all\n",
        line_at(7, time_of(2), "--- SIGCHLD {si_signo=SIGCHLD, si_code=CLD_EXITED, si_pid=8} ---"),
        line_at(7, time_of(3), f"read({on(3, NOTES)}, {quoted('x')}, 1) = 1"),
        line_at(7, time_of(4), "+++ exited with 0 +++"),
        b"?????\n",
    ]
    stats = Stats()
    assert [item.line for item in operations(lines, stats=stats)] == [3]
    assert (stats.first_us, stats.last_us) == (time_of(2), time_of(4))


def test_a_log_without_a_line_that_has_a_time_has_no_first_or_last_time() -> None:
    stats = Stats()
    assert list(operations([b"no head\n", b"?????\n"], stats=stats)) == []
    assert (stats.first_us, stats.last_us) == (None, None)


def test_only_the_first_lines_that_do_not_parse_are_kept_by_number() -> None:
    stats = Stats()
    assert list(operations([b"x\n" * 500], stats=stats)) == []
    assert stats.unparsed == {"(no call)": 500}
    assert stats.unparsed_lines == list(range(1, 21))


SAMPLE = log(
    (7, f"clone({NEW_PROCESS} <unfinished ...>"),
    (8, f"read({on(3, NOTES)},  <unfinished ...>"),
    (7, "<... clone resumed>, child_tidptr=0x7f10) = 8"),
    (7, f"rename({quoted('a.partial')}, {quoted('a')}) = 0"),
    (8, f"<... read resumed>{quoted('hello')}, 4096) = 5"),
    (8, f"openat({cwd('/workspace')}, {quoted('b')}, O_WRONLY|O_CREAT|O_TRUNC, 0666) = "
        f"{on(3, '/workspace/b')}"),
    (8, f"write({on(3, '/workspace/b')}, {quoted('x' * 300)}, 300 <unfinished ...>"),
    (8, "+++ killed by SIGTERM +++"),
)  # fmt: skip


def test_the_blocks_can_cut_the_log_at_any_byte() -> None:
    whole = list(operations([SAMPLE]))
    assert len(whole) == 5
    for cut in range(len(SAMPLE) + 1):
        assert list(operations([SAMPLE[:cut], b"", SAMPLE[cut:]])) == whole
    assert list(operations(SAMPLE[index : index + 1] for index in range(len(SAMPLE)))) == whole


def test_a_last_line_without_a_line_end_counts() -> None:
    stats = Stats()
    whole = list(operations([SAMPLE]))
    assert list(operations([SAMPLE.rstrip(b"\n")], stats=stats)) == whole
    assert stats.lines == 8
    assert list(operations([SAMPLE.rstrip(b"\n"), b""])) == whole


def test_an_empty_log_has_no_operations() -> None:
    stats = Stats()
    assert list(operations([], stats=stats)) == []
    assert list(operations([b""], stats=stats)) == []
    assert stats == Stats()


def test_an_operation_comes_out_as_soon_as_its_line_is_read() -> None:
    def blocks() -> Iterator[bytes]:
        yield log((7, f"read({on(3, NOTES)}, {quoted('hello')}, 4096) = 5"))
        raise AssertionError("the next block was asked for before the operation came out")

    assert next(operations(blocks())) == operation(1, "read", Kind.READ, NOTES, size=5)


def test_the_content_of_calls_in_flight_is_not_kept() -> None:
    # 40 processes are inside a write of 400,000 bytes each; a line has 1.6 million bytes.
    content = quoted(b"\x00" * 400_000)
    processes = 40

    def blocks() -> Iterator[bytes]:
        for pid in range(100, 100 + processes):
            yield line_at(
                pid, time_of(pid), f"write({on(4, REPORT)}, {content}, 400000 <unfinished ...>"
            )
        for pid in range(100, 100 + processes):
            yield line_at(pid, time_of(pid + processes), "<... write resumed>) = 400000")

    tracemalloc.start()
    try:
        found_here = list(operations(blocks()))
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert [(item.kind, item.path, item.size) for item in found_here] == [
        (Kind.WRITE, REPORT, 400_000)
    ] * processes
    assert peak < 8 * len(content)
