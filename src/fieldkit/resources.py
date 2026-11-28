"""Resource names. Every producer of footprints builds them here, so equal things match."""

from __future__ import annotations

from fnmatch import fnmatchcase

from fieldkit.model import Scope

SHARED_NAMESPACE = "shared"


def file_resource(
    path: str, actor_id: str, shared_path_prefixes: tuple[str, ...]
) -> tuple[str, Scope]:
    """Name an absolute file path.

    A path under a shared prefix is one resource for all actors. Any other path lives in
    the acting actor's sandbox, so the same path under two actors gives two resources.
    """
    if not path.startswith("/"):
        raise ValueError(f"file path must be absolute, got {path!r}")
    if is_shared_path(path, shared_path_prefixes):
        return shared_file_resource(path), Scope.SHARED
    return private_file_resource(actor_id, path), Scope.PRIVATE


def shared_file_resource(path: str) -> str:
    return f"file://{SHARED_NAMESPACE}{path}"


def private_file_resource(actor_id: str, path: str) -> str:
    return f"file://{actor_id}{path}"


def is_shared_path(path: str, shared_path_prefixes: tuple[str, ...]) -> bool:
    return any(
        path.startswith(prefix) or path == prefix.rstrip("/") for prefix in shared_path_prefixes
    )


def file_path(resource: str) -> str:
    """Return the path part of a file resource name."""
    if not resource.startswith("file://"):
        raise ValueError(f"not a file resource: {resource!r}")
    remainder = resource.removeprefix("file://")
    return remainder[remainder.index("/") :]


def file_namespace(resource: str) -> str:
    """Return the part of a file resource name before the path: whose file it is."""
    return resource[: len(resource) - len(file_path(resource))]


def directories_above(path: str) -> list[str]:
    """Return each directory that the text of a path names above it, from the top down.

    `a/b/c` names `a` and `a/b`, `/tmp/a` names `/` and `/tmp`, and `../a/./b` names `..`,
    `../a` and `../a/.`. A slash at the end names no further directory.
    """
    parts = path.rstrip("/").split("/")
    return ["/".join(parts[:end]) or "/" for end in range(1, len(parts))]


def path_matches(pattern: str, path: str) -> bool:
    """Match a path against a pattern, segment by segment.

    Inside a segment the pattern follows shell rules (`*`, `?`, `[...]`) and never
    crosses a `/`. A `**` segment stands for any number of segments, also none.
    """
    return _segments_match(tuple(pattern.split("/")), tuple(path.split("/")))


def has_pattern(path: str) -> bool:
    return any(character in path for character in "*?[")


def _segments_match(pattern: tuple[str, ...], path: tuple[str, ...]) -> bool:
    if not pattern:
        return not path
    head, rest = pattern[0], pattern[1:]
    if head == "**":
        return any(_segments_match(rest, path[start:]) for start in range(len(path) + 1))
    return bool(path) and fnmatchcase(path[0], head) and _segments_match(rest, path[1:])


def service_resource(service: str, operation: str) -> str:
    return f"svc://{service}/{operation}"


def pool_resource(name: str) -> str:
    """Name a pool of limited capacity that actors draw on."""
    return f"pool://{name}"


def channel_resource(name: str) -> str:
    """Name a communication channel that the setup provides to its actors."""
    return f"chan://{name}"


def network_resource(host: str) -> str:
    return f"net://{host}"
