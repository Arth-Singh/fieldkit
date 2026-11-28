"""Lines of a strace log for tests, in the form that `fieldkit.strace` reads.

All of it is made here; no line comes from a recorded log.
"""

from __future__ import annotations

from fieldkit.strace import Kind, Operation

# The time of line n of a log made by `log` is BASE_US + n * STEP_US.
BASE_US = 1_700_000_000_000_000
STEP_US = 250


def hexed(text: str | bytes) -> str:
    data = text.encode("utf-8", "surrogateescape") if isinstance(text, str) else text
    return "".join(f"\\x{byte:02x}" for byte in data)


def quoted(text: str | bytes) -> str:
    """A string argument."""
    return f'"{hexed(text)}"'


def on(descriptor: int | str, path: str) -> str:
    """A descriptor with the path it is open on."""
    return f"{descriptor}<{hexed(path)}>"


def cwd(path: str) -> str:
    return on("AT_FDCWD", path)


def time_of(line: int) -> int:
    return BASE_US + line * STEP_US


def line_at(pid: int, micros: int, body: str) -> bytes:
    seconds, rest = divmod(micros, 1_000_000)
    return f"{pid:<5} {seconds}.{rest:06d} (+     0.000250000) {body}\n".encode()


def log(*entries: tuple[int, str]) -> bytes:
    """A log with one line for each (process, body)."""
    return b"".join(
        line_at(pid, time_of(number), body) for number, (pid, body) in enumerate(entries, 1)
    )


def operation(
    line: int,
    call: str,
    kind: Kind,
    path: str,
    *,
    pid: int = 7,
    ends: int | None = None,
    target: str | None = None,
    size: int | None = None,
    flags: tuple[str, ...] = (),
    error: str | None = None,
    finished: bool = True,
) -> Operation:
    """The operation of a call that starts on `line` and ends on line `ends`."""
    return Operation(
        line=line,
        pid=pid,
        start_us=time_of(line),
        end_us=time_of(line if ends is None else ends),
        call=call,
        kind=kind,
        path=path,
        target=target,
        size=size,
        flags=flags,
        error=error,
        finished=finished,
    )
