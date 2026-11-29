import hashlib
import os
from pathlib import Path

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st
from typer.testing import CliRunner

from fieldkit.cli import app
from fieldkit.evidence.digest import (
    ALGORITHM,
    SOURCE_DIGEST_LABEL,
    TreeDigest,
    tree_digest,
    with_source_digest,
)


def sha(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def expected(lines: list[bytes]) -> str:
    """The digest by the rule of the module docstring, from the lines a test writes out."""
    return sha(b"".join(sorted(lines)))


def make_tree(root: Path) -> Path:
    (root / "sub" / "deeper").mkdir(parents=True)
    (root / "empty" / "inner").mkdir(parents=True)
    (root / "a.txt").write_bytes(b"x")
    (root / "sub" / "b.bin").write_bytes(b"\x00\x01\x02")
    (root / "sub" / "deeper" / "c").write_bytes(b"")
    os.symlink("a.txt", root / "link")
    os.symlink("/nowhere/at/all", root / "sub" / "dangling")
    return root


def test_a_folder_digest_follows_the_rule_line_by_line(tmp_path: Path) -> None:
    root = make_tree(tmp_path / "run")
    lines = [
        b"a.txt\x001\x00" + sha(b"x").encode() + b"\n",
        b"sub/b.bin\x003\x00" + sha(b"\x00\x01\x02").encode() + b"\n",
        b"sub/deeper/c\x000\x00" + sha(b"").encode() + b"\n",
        b"link\x00symlink\x00" + sha(b"a.txt").encode() + b"\n",
        b"sub/dangling\x00symlink\x00" + sha(b"/nowhere/at/all").encode() + b"\n",
        b"empty/inner/\x00folder\x00\n",
    ]
    assert tree_digest(root) == TreeDigest(expected(lines), files=3, bytes=4)


def test_a_file_location_gives_one_line_with_its_name(tmp_path: Path) -> None:
    log = tmp_path / "agent.jsonl"
    log.write_bytes(b'{"a": 1}\n')
    line = b"agent.jsonl\x009\x00" + sha(b'{"a": 1}\n').encode() + b"\n"
    assert tree_digest(log) == TreeDigest(sha(line), files=1, bytes=9)


def test_an_empty_folder_location_has_the_digest_of_no_bytes(tmp_path: Path) -> None:
    assert tree_digest(tmp_path) == TreeDigest(sha(b""), files=0, bytes=0)


def test_a_symbolic_link_to_a_folder_is_not_followed(tmp_path: Path) -> None:
    outside = tmp_path / "outside"
    outside.mkdir()
    (outside / "secret").write_bytes(b"s")
    root = tmp_path / "run"
    root.mkdir()
    os.symlink(outside, root / "linked")
    line = b"linked\x00symlink\x00" + sha(os.fsencode(outside)).encode() + b"\n"
    assert tree_digest(root) == TreeDigest(sha(line), files=0, bytes=0)


def test_a_location_that_is_a_link_is_followed(tmp_path: Path) -> None:
    root = make_tree(tmp_path / "run")
    os.symlink(root, tmp_path / "alias")
    assert tree_digest(tmp_path / "alias") == tree_digest(root)


@pytest.mark.parametrize(
    "change",
    [
        "content",
        "rename",
        "new empty folder",
        "removed empty folder",
        "link target",
        "file to link",
        "new file",
    ],
)
def test_every_kind_of_change_changes_the_digest(tmp_path: Path, change: str) -> None:
    root = make_tree(tmp_path / "run")
    before = tree_digest(root)
    if change == "content":
        (root / "sub" / "b.bin").write_bytes(b"\x00\x01\x03")
    elif change == "rename":
        (root / "a.txt").rename(root / "b.txt")
    elif change == "new empty folder":
        (root / "sub" / "deeper" / "new").mkdir()
    elif change == "removed empty folder":
        (root / "empty" / "inner").rmdir()
    elif change == "link target":
        (root / "link").unlink()
        os.symlink("sub/b.bin", root / "link")
    elif change == "file to link":
        (root / "a.txt").unlink()
        os.symlink("x", root / "a.txt")
    else:
        (root / "sub" / "new").write_bytes(b"")
    assert tree_digest(root).digest != before.digest


def test_an_entry_of_another_type_is_an_error(tmp_path: Path) -> None:
    os.mkfifo(tmp_path / "pipe")
    with pytest.raises(ValueError, match="pipe is neither a file, a folder nor a symbolic link"):
        tree_digest(tmp_path)


def test_the_annotation_value_reads_back_and_rejects_other_values() -> None:
    found = TreeDigest("a" * 64, files=2, bytes=10)
    assert TreeDigest.from_value(found.as_value()) == found
    assert found.as_value()["algorithm"] == ALGORITHM
    for value in (
        {**found.as_value(), "algorithm": "md5"},
        {**found.as_value(), "digest": "A" * 64},
        {**found.as_value(), "files": True},
        {**found.as_value(), "bytes": -1},
        {**found.as_value(), "note": "x"},
        "a" * 64,
    ):
        with pytest.raises(ValueError):
            TreeDigest.from_value(value)


names = st.text(alphabet="abc._-", min_size=1, max_size=4).filter(lambda n: n not in (".", ".."))


@settings(max_examples=40, deadline=None)
@given(
    files=st.dictionaries(
        st.lists(names, min_size=1, max_size=3).map(tuple), st.binary(max_size=8), max_size=6
    ),
    data=st.data(),
)
def test_the_digest_does_not_depend_on_the_order_files_are_made_in(
    tmp_path_factory: pytest.TempPathFactory,
    files: dict[tuple[str, ...], bytes],
    data: st.DataObject,
) -> None:
    # A path that is a prefix of another would need to be a file and a folder at once.
    paths = sorted(files)
    kept = [p for p in paths if not any(o[: len(p)] == p and o != p for o in paths)]
    order = data.draw(st.permutations(kept))
    roots = []
    for listing in (kept, order):
        root = tmp_path_factory.mktemp("tree")
        for parts in listing:
            path = root.joinpath(*parts)
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(files[parts])
        roots.append(root)
    first, second = (tree_digest(root) for root in roots)
    assert first == second
    assert first.files == len(kept)
    assert first.bytes == sum(len(files[parts]) for parts in kept)


def test_the_digest_command_prints_the_digest_files_and_bytes(tmp_path: Path) -> None:
    root = make_tree(tmp_path / "run")
    found = tree_digest(root)
    outcome = CliRunner().invoke(app, ["digest", str(root)])
    assert outcome.exit_code == 0, outcome.output
    assert outcome.output == f"{found.digest}\t3 files\t4 bytes\n"


def test_a_new_digest_replaces_the_one_a_run_had() -> None:
    from builders import make_run

    from fieldkit.model import Effect

    bundle = make_run("r", [("a", "file://shared/x", Effect.WRITE)])
    first = with_source_digest(bundle, TreeDigest("a" * 64, files=1, bytes=1))
    second = with_source_digest(first, TreeDigest("b" * 64, files=2, bytes=2))
    digests = [note.value for note in second.annotations if note.label == SOURCE_DIGEST_LABEL]
    assert digests == [TreeDigest("b" * 64, files=2, bytes=2).as_value()]
    assert len(second.annotations) == len(bundle.annotations) + 1
