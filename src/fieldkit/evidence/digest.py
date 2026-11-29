"""Digests of the raw inputs of a run: evidence that the logs did not change after ingest.

A run commits to the files it was read from. `tree_digest` gives one SHA-256 for a file or
a folder tree, and `ingest` and the `*-pull` commands store it with each run as the run
annotation `source.digest` (`SOURCE_DIGEST_LABEL`). Whoever later holds the raw files
computes the digest again with `fieldkit digest LOCATION` and compares the two.

The rule, version `fieldkit-tree-sha256-v1` (`ALGORITHM`):

- The entries of a folder are the regular files, the symbolic links and the empty folders
  at any depth below it. A symbolic link is an entry of its own and is not followed. An
  entry of any other type, such as a socket, a named pipe or a device, is an error: it
  has no content to commit to.
- Each entry gives one line of bytes, `path NUL size NUL hash LF`:
  - `path` is the path of the entry relative to the location, with `/` between the
    names, as bytes of the file system (`os.fsencode`). The path of an empty folder
    ends with `/`.
  - A regular file: `size` is its length in bytes, in decimal ASCII digits, and `hash`
    is the SHA-256 of its content, in lowercase hex.
  - A symbolic link: `size` is `symlink`, and `hash` is the SHA-256, in lowercase hex, of
    the target that the link holds, as bytes (`os.readlink`).
  - An empty folder: `size` is `folder`, and `hash` is empty.
- The digest is the SHA-256, in lowercase hex, of the lines sorted by their bytes and
  joined without a separator.
- A location that is a file gives one line, with the last name of the location as its
  path. A location that is a symbolic link is followed. An empty folder as the location
  gives no line, so its digest is the SHA-256 of no bytes.

`files` counts the regular files and `bytes` adds up their sizes. Both are stored with
the digest, so a reader sees how much the digest covers.

Limits. The digest covers every entry of the location at the time of the ingest, also
files that the adapter does not read: a check needs the same set of files. It commits to
content and names, not to times, owners or modes. A digest computed before an adapter
reads the files does not prove that the adapter read the same bytes, when something
changes the files while the ingest runs.
"""

from __future__ import annotations

import hashlib
import os
import re
import stat
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fieldkit.model import Annotation, RunBundle, SubjectKind

ALGORITHM = "fieldkit-tree-sha256-v1"
SOURCE_DIGEST_LABEL = "source.digest"
DIGEST_SOURCE = "fieldkit.inputs"
SYMLINK_SIZE = b"symlink"
FOLDER_SIZE = b"folder"
_CHUNK_BYTES = 1 << 20
_HEX_DIGEST = re.compile(r"[0-9a-f]{64}")


@dataclass(frozen=True)
class TreeDigest:
    """The digest of a location, with the number of regular files and their bytes."""

    digest: str
    files: int
    bytes: int

    def as_value(self) -> dict[str, Any]:
        """The value of a `source.digest` annotation."""
        return {
            "algorithm": ALGORITHM,
            "files": self.files,
            "bytes": self.bytes,
            "digest": self.digest,
        }

    @classmethod
    def from_value(cls, value: Any) -> TreeDigest:
        """Read the value of a `source.digest` annotation; raise ValueError when it is not one."""
        if not isinstance(value, dict) or set(value) != {"algorithm", "files", "bytes", "digest"}:
            raise ValueError(f"not a {SOURCE_DIGEST_LABEL} value: {value!r}")
        if value["algorithm"] != ALGORITHM:
            raise ValueError(f"unknown digest algorithm {value['algorithm']!r}")
        files, size, digest = value["files"], value["bytes"], value["digest"]
        counts_ok = all(
            isinstance(count, int) and not isinstance(count, bool) and count >= 0
            for count in (files, size)
        )
        if not counts_ok or not isinstance(digest, str) or not _HEX_DIGEST.fullmatch(digest):
            raise ValueError(f"not a {SOURCE_DIGEST_LABEL} value: {value!r}")
        return cls(digest=digest, files=files, bytes=size)


def tree_digest(location: Path) -> TreeDigest:
    """Return the digest of a file or a folder tree by the rule of the module docstring."""
    if location.is_file():
        size, content = _file_hash(location)
        line = _line(os.fsencode(location.name), str(size).encode(), content.encode())
        return TreeDigest(hashlib.sha256(line).hexdigest(), files=1, bytes=size)
    if not location.is_dir():
        raise ValueError(f"{location} is neither a file nor a folder")
    lines = list(digest_lines(location))
    lines.sort()
    files = 0
    total = 0
    digest = hashlib.sha256()
    for line in lines:
        digest.update(line)
        _, size_field, _ = line.split(b"\0", 2)
        if size_field not in (SYMLINK_SIZE, FOLDER_SIZE):
            files += 1
            total += int(size_field)
    return TreeDigest(digest.hexdigest(), files=files, bytes=total)


def digest_lines(folder: Path) -> list[bytes]:
    """Return the lines of the entries below a folder, in no particular order."""
    lines: list[bytes] = []
    pending = [(folder, b"")]
    while pending:
        directory, prefix = pending.pop()
        with os.scandir(directory) as scan:
            entries = list(scan)
        if not entries and prefix:
            lines.append(_line(prefix, FOLDER_SIZE, b""))
        for entry in entries:
            path = prefix + os.fsencode(entry.name)
            if entry.is_symlink():
                target = os.fsencode(os.readlink(entry.path))
                lines.append(_line(path, SYMLINK_SIZE, hashlib.sha256(target).hexdigest().encode()))
            elif entry.is_dir(follow_symlinks=False):
                pending.append((Path(entry.path), path + b"/"))
            elif entry.is_file(follow_symlinks=False):
                size, content = _file_hash(Path(entry.path))
                lines.append(_line(path, str(size).encode(), content.encode()))
            else:
                mode = entry.stat(follow_symlinks=False).st_mode
                raise ValueError(
                    f"{entry.path} is neither a file, a folder nor a symbolic link"
                    f" (file type {stat.S_IFMT(mode):o}): a digest cannot cover it"
                )
    return lines


def with_source_digest(bundle: RunBundle, location: Path) -> RunBundle:
    """Return the bundle with the digest of `location` as its `source.digest` annotation.

    An earlier `source.digest` annotation of the run is replaced.
    """
    found = tree_digest(location)
    annotation = Annotation(
        run_id=bundle.run.run_id,
        subject_kind=SubjectKind.RUN,
        subject_id=bundle.run.run_id,
        label=SOURCE_DIGEST_LABEL,
        value=found.as_value(),
        source=DIGEST_SOURCE,
    )
    kept = tuple(
        existing for existing in bundle.annotations if existing.label != SOURCE_DIGEST_LABEL
    )
    return bundle.model_copy(update={"annotations": (*kept, annotation)})


def _line(path: bytes, size: bytes, content: bytes) -> bytes:
    return path + b"\0" + size + b"\0" + content + b"\n"


def _file_hash(path: Path) -> tuple[int, str]:
    """Return the size of a file as read and the SHA-256 of what was read."""
    digest = hashlib.sha256()
    size = 0
    with path.open("rb") as handle:
        while chunk := handle.read(_CHUNK_BYTES):
            digest.update(chunk)
            size += len(chunk)
    return size, digest.hexdigest()
