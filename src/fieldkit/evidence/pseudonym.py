"""Pseudonyms with per-name openings: names a lab can withhold and an assessor can prove.

A lab keeps the right to redact the names in a finding: runs, agents, files, tools. The
evidence package (`fieldkit.evidence.package`) replaces each name with a pseudonym. The
assessor can later prove which name stands behind one pseudonym without exposing any other.

Design `fieldkit-pseudonym-v1` (`DESIGN`):

- One secret key of 32 random bytes per assessment (`create_key`). The key file stays
  with the assessor and is never part of a package.
- Every name has a kind (`Kind`): run, actor, event, resource, operation, model, harness
  or shell-session. The kind separates the domains: one string as a resource and as an
  actor gives two unrelated pseudonyms.
- The opening of a name is
  `HMAC-SHA256(key, b"fieldkit-opening-v1\\0" + kind + b"\\0" + name)`, 32 bytes.
- The pseudonym is the first 16 bytes, as 32 lowercase hex characters, of
  `SHA-256(b"fieldkit-pseudonym-v1\\0" + kind + b"\\0" + opening + name)`.
- Kind and name are UTF-8. A kind holds no NUL byte and the opening has a fixed length,
  so the input of each hash splits back into its parts one way only.

Claims:

- Equal names of one kind give equal pseudonyms, so counts, groups and the graph of who
  touched what survive.
- Without its opening, a pseudonym says nothing about its name. The opening is the output
  of a pseudorandom function under the secret key, so a reader who guesses a name cannot
  test the guess: a dictionary attack needs the key.
- The assessor discloses a name by giving its opening (`fieldkit package-open`). Anyone
  then computes the pseudonym from kind, name and opening and finds it in the package
  (`check_opening`). Finding another name with an opening that gives the same pseudonym
  means a second preimage of SHA-256 truncated to 128 bits. One opening says nothing about
  any other name: the openings of other names are other outputs of the function.

Limits:

- Equality leaks. A reader sees that two rows name the same resource, how often a name
  occurs, and which runs share a name. A name that occurs in only one place, or a count
  that only one name can have, can identify the thing behind it to a reader who knows the
  setup.
- Times, counts, sizes and the order of events leak what they leak. The package can drop
  times or make them relative to each run (`--times`), not hide counts.
- A key reused across packages links them: the same name gets the same pseudonym. Use one
  key per assessment, or per package that must not be linked.
- An opening proves that a name stands behind a pseudonym of the package. It cannot
  prove that a name is absent: a reader cannot tell a true opening from random bytes
  without the key, so an assessor could hand over a false opening of a name the package
  holds. A proof of absence needs a verifiable random function, which this design lacks.
- Whoever holds the key can open every name. A stolen key undoes the redaction of every
  package made with it.
"""

from __future__ import annotations

import hashlib
import hmac
import os
import re
import secrets
import stat
from enum import StrEnum
from pathlib import Path

DESIGN = "fieldkit-pseudonym-v1"
KEY_BYTES = 32
OPENING_BYTES = 32
PSEUDONYM_BYTES = 16
OPENING_PREFIX = b"fieldkit-opening-v1\0"
PSEUDONYM_PREFIX = b"fieldkit-pseudonym-v1\0"
_HEX_KEY = re.compile(r"[0-9a-f]{64}")
PSEUDONYM_PATTERN = re.compile(r"[0-9a-f]{32}")


class Kind(StrEnum):
    """The kinds of names that a package replaces with pseudonyms."""

    RUN = "run"
    ACTOR = "actor"
    EVENT = "event"
    RESOURCE = "resource"
    OPERATION = "operation"
    MODEL = "model"
    HARNESS = "harness"
    SHELL_SESSION = "shell-session"


def opening(key: bytes, kind: Kind, name: str) -> bytes:
    """The opening of a name: the secret that proves the name behind its pseudonym."""
    _check_key(key)
    message = OPENING_PREFIX + kind.value.encode() + b"\0" + name.encode()
    return hmac.digest(key, message, "sha256")


def pseudonym_of_opening(kind: Kind, name: str, opened: bytes) -> str:
    """The pseudonym that a name with this opening has."""
    if len(opened) != OPENING_BYTES:
        raise ValueError(f"an opening has {OPENING_BYTES} bytes, not {len(opened)}")
    message = PSEUDONYM_PREFIX + kind.value.encode() + b"\0" + opened + name.encode()
    return hashlib.sha256(message).digest()[:PSEUDONYM_BYTES].hex()


def pseudonym(key: bytes, kind: Kind, name: str) -> str:
    return pseudonym_of_opening(kind, name, opening(key, kind, name))


def check_opening(kind: Kind, name: str, opened: bytes, claimed: str) -> bool:
    """True when the name with this opening has the claimed pseudonym."""
    if len(opened) != OPENING_BYTES:
        return False
    return hmac.compare_digest(pseudonym_of_opening(kind, name, opened), claimed)


class Pseudonymiser:
    """Pseudonyms under one key, each name computed once.

    Two names of one kind with one pseudonym would merge two things in the package, so
    that is an error. It needs a collision of 128 bits, which no real store produces.
    """

    def __init__(self, key: bytes) -> None:
        _check_key(key)
        self._key = key
        self._known: dict[tuple[Kind, str], str] = {}
        self._names: dict[tuple[Kind, str], str] = {}

    def __call__(self, kind: Kind, name: str) -> str:
        found = self._known.get((kind, name))
        if found is None:
            found = pseudonym(self._key, kind, name)
            earlier = self._names.setdefault((kind, found), name)
            if earlier != name:
                raise ValueError(f"two {kind} names have the pseudonym {found}")
            self._known[(kind, name)] = found
        return found

    def optional(self, kind: Kind, name: str | None) -> str | None:
        return None if name is None else self(kind, name)


def create_key(path: Path, *, replace: bool = False) -> None:
    """Write a new random key to a file that only its owner can read or write (mode 0600).

    An existing file is an error unless `replace` is set: a lost key cannot open the names
    of a package made with it.
    """
    text = secrets.token_bytes(KEY_BYTES).hex() + "\n"
    if replace:
        temporary = path.with_name(f".{path.name}.{secrets.token_hex(8)}.tmp")
        try:
            _write_private(temporary, text)
            os.replace(temporary, path)
        except BaseException:
            temporary.unlink(missing_ok=True)
            raise
        return
    try:
        _write_private(path, text)
    except FileExistsError:
        raise ValueError(
            f"{path} exists; a key in it may be needed to open the names of a package."
            " Choose another path, or pass --replace to overwrite it"
        ) from None


def read_key(path: Path) -> bytes:
    """Read a key file that `create_key` wrote. Refuse one that others can read."""
    mode = stat.S_IMODE(path.stat().st_mode)
    if mode & 0o077:
        raise ValueError(
            f"{path} can be read or written by others (mode {mode:o}); run `chmod 600 {path}`"
        )
    text = path.read_text(encoding="ascii").strip()
    if not _HEX_KEY.fullmatch(text):
        raise ValueError(f"{path} holds no fieldkit key: expected {KEY_BYTES * 2} hex characters")
    return bytes.fromhex(text)


def _write_private(path: Path, text: str) -> None:
    descriptor = os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
    with os.fdopen(descriptor, "w", encoding="ascii") as handle:
        handle.write(text)


def _check_key(key: bytes) -> None:
    if len(key) != KEY_BYTES:
        raise ValueError(f"a key has {KEY_BYTES} bytes, not {len(key)}")
