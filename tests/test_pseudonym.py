import hashlib
import hmac
import stat
import sys
from pathlib import Path

import pytest
from hypothesis import assume, given
from hypothesis import strategies as st
from typer.testing import CliRunner

from fieldkit.cli import app, main
from fieldkit.evidence import pseudonym as module
from fieldkit.evidence.pseudonym import (
    PSEUDONYM_PATTERN,
    Kind,
    Pseudonymiser,
    check_opening,
    create_key,
    opening,
    pseudonym,
    pseudonym_of_opening,
    read_key,
)

KEY = bytes(range(32))
keys = st.binary(min_size=32, max_size=32)
kinds = st.sampled_from(list(Kind))
names = st.text(max_size=40)


def by_the_rule(key: bytes, kind: str, name: str) -> tuple[bytes, str]:
    """The opening and the pseudonym, written out from the design in the module docstring."""
    opened = hmac.new(
        key, b"fieldkit-opening-v1\0" + kind.encode() + b"\0" + name.encode(), hashlib.sha256
    ).digest()
    full = hashlib.sha256(
        b"fieldkit-pseudonym-v1\0" + kind.encode() + b"\0" + opened + name.encode()
    ).digest()
    return opened, full[:16].hex()


def test_a_known_name_has_the_pseudonym_the_design_gives() -> None:
    name = "file://shared/workspace/board.md"
    opened, expected = by_the_rule(KEY, "resource", name)
    assert opening(KEY, Kind.RESOURCE, name) == opened
    assert pseudonym(KEY, Kind.RESOURCE, name) == expected
    # Fixed once, so a change of the rule in the test and in the code together shows too.
    assert expected == "f7fce318e32fb05529ae285a9be5dbe7"


@given(key=keys, kind=kinds, name=names)
def test_the_code_follows_the_design_for_any_name(key: bytes, kind: Kind, name: str) -> None:
    opened, expected = by_the_rule(key, kind.value, name)
    assert opening(key, kind, name) == opened
    assert pseudonym(key, kind, name) == expected
    assert PSEUDONYM_PATTERN.fullmatch(expected)


@given(key=keys, kind=kinds, other=kinds, name=names)
def test_one_name_of_two_kinds_has_two_pseudonyms(
    key: bytes, kind: Kind, other: Kind, name: str
) -> None:
    assume(kind != other)
    assert pseudonym(key, kind, name) != pseudonym(key, other, name)
    assert opening(key, kind, name) != opening(key, other, name)


@given(key=keys, other=keys, kind=kinds, name=names)
def test_two_keys_give_two_pseudonyms(key: bytes, other: bytes, kind: Kind, name: str) -> None:
    assume(key != other)
    assert pseudonym(key, kind, name) != pseudonym(other, kind, name)


@given(key=keys, kind=kinds, name=names, other=names)
def test_two_names_give_two_pseudonyms(key: bytes, kind: Kind, name: str, other: str) -> None:
    assume(name != other)
    assert pseudonym(key, kind, name) != pseudonym(key, kind, other)


@given(key=keys, kind=kinds, name=names, other=names, flip=st.integers(0, 255))
def test_an_opening_proves_its_name_and_nothing_else(
    key: bytes, kind: Kind, name: str, other: str, flip: int
) -> None:
    opened = opening(key, kind, name)
    claimed = pseudonym(key, kind, name)
    assert check_opening(kind, name, opened, claimed)
    assert pseudonym_of_opening(kind, name, opened) == claimed
    if other != name:
        assert not check_opening(kind, other, opened, claimed)
    for wrong_kind in Kind:
        if wrong_kind != kind:
            assert not check_opening(wrong_kind, name, opened, claimed)
    changed = bytes([opened[0] ^ (flip or 1)]) + opened[1:]
    assert not check_opening(kind, name, changed, claimed)
    assert not check_opening(kind, name, opened[:-1], claimed)
    assert not check_opening(kind, name, opened, "0" * 32 if claimed != "0" * 32 else "1" * 32)


def test_an_opening_of_another_length_is_refused() -> None:
    with pytest.raises(ValueError, match="an opening has 32 bytes, not 31"):
        pseudonym_of_opening(Kind.RUN, "r", bytes(31))


def test_a_key_of_another_length_is_refused() -> None:
    with pytest.raises(ValueError, match="a key has 32 bytes, not 16"):
        opening(bytes(16), Kind.RUN, "r")
    with pytest.raises(ValueError, match="a key has 32 bytes"):
        Pseudonymiser(bytes(33))


def test_the_pseudonymiser_gives_the_pseudonyms_and_refuses_a_collision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    names = Pseudonymiser(KEY)
    assert names(Kind.ACTOR, "a") == pseudonym(KEY, Kind.ACTOR, "a")
    assert names.optional(Kind.MODEL, None) is None
    monkeypatch.setattr(module, "pseudonym", lambda key, kind, name: "f" * 32)
    colliding = Pseudonymiser(KEY)
    colliding(Kind.ACTOR, "a")
    colliding(Kind.RUN, "b")
    with pytest.raises(ValueError, match=r"two actor names have the pseudonym f{32}"):
        colliding(Kind.ACTOR, "b")


def test_a_new_key_file_is_private_and_reads_back(tmp_path: Path) -> None:
    path = tmp_path / "assessment.key"
    create_key(path)
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    key = read_key(path)
    assert len(key) == 32
    assert path.read_text() == key.hex() + "\n"


def test_an_existing_key_is_replaced_only_when_asked(tmp_path: Path) -> None:
    path = tmp_path / "assessment.key"
    create_key(path)
    first = read_key(path)
    with pytest.raises(ValueError, match="exists; a key in it may be needed"):
        create_key(path)
    assert read_key(path) == first
    create_key(path, replace=True)
    assert read_key(path) != first
    assert stat.S_IMODE(path.stat().st_mode) == 0o600
    assert [entry.name for entry in tmp_path.iterdir()] == ["assessment.key"]


def test_a_key_file_that_others_can_read_is_refused(tmp_path: Path) -> None:
    path = tmp_path / "assessment.key"
    create_key(path)
    path.chmod(0o644)
    with pytest.raises(ValueError, match=r"mode 644\); run `chmod 600"):
        read_key(path)


@pytest.mark.parametrize("text", ["", "ab" * 31, "AB" * 32, "zz" * 32])
def test_a_file_that_holds_no_key_is_refused(tmp_path: Path, text: str) -> None:
    path = tmp_path / "assessment.key"
    path.write_text(text)
    path.chmod(0o600)
    with pytest.raises(ValueError, match="holds no fieldkit key"):
        read_key(path)


def test_the_package_key_command_writes_a_key_and_keeps_an_existing_one(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    path = tmp_path / "assessment.key"
    first = CliRunner().invoke(app, ["package-key", "--out", str(path)])
    assert first.exit_code == 0, first.output
    assert first.output == f"wrote a new key to {path}\n"
    key = read_key(path)
    monkeypatch.setattr(sys, "argv", ["fieldkit", "package-key", "--out", str(path)])
    with pytest.raises(SystemExit) as stopped:
        main()
    assert stopped.value.code == 1
    assert "exists; a key in it may be needed" in capsys.readouterr().err
    assert read_key(path) == key
