from itertools import product

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fieldkit import _core
from fieldkit.resources import directories_above, file_namespace, has_pattern, path_matches


@pytest.mark.parametrize(
    ("pattern", "path", "expected"),
    [
        ("/a/b.py", "/a/b.py", True),
        ("/a/*.py", "/a/x.py", True),
        ("/a/*.py", "/a/b/x.py", False),
        ("/a/?.txt", "/a/x.txt", True),
        ("/a/?.txt", "/a/xy.txt", False),
        ("/a/file[12].txt", "/a/file1.txt", True),
        ("/a/file[12].txt", "/a/file3.txt", False),
        ("/a/**/x.py", "/a/x.py", True),
        ("/a/**/x.py", "/a/b/c/x.py", True),
        ("/a/**/x.py", "/a/b/c/y.py", False),
        ("/a/**", "/a/b/c", True),
        ("/a/**", "/a", True),
        ("/a/**", "/ab", False),
        ("/a/*", "/a", False),
    ],
)
def test_patterns_match_segment_by_segment(pattern: str, path: str, expected: bool) -> None:
    assert path_matches(pattern, path) is expected


# Characters with a meaning in a pattern or in a set, and three without.
pattern_texts = st.text("ab/*?[]!-^\\é", max_size=10)
path_texts = st.text("ab/-]![^\\é", max_size=8)


@st.composite
def patterns_and_paths(draw: st.DrawFn) -> tuple[str, str]:
    """A pattern and a path. Half of the patterns are made from the path, so many match."""
    path = draw(path_texts)
    if draw(st.booleans()):
        return draw(pattern_texts), path
    pieces = []
    for character in path:
        same = [character] * 4
        wider = ["?", "*", f"[{character}]", f"[!{character}]", f"[{character}-b]", "**/", ""]
        pieces.append(draw(st.sampled_from(same + wider)))
    return "".join(pieces), path


@settings(max_examples=3000, deadline=None)
@given(pair=patterns_and_paths())
def test_the_rust_matcher_gives_the_answer_of_the_python_matcher(pair: tuple[str, str]) -> None:
    pattern, path = pair
    assert _core.path_matches(pattern, path) is path_matches(pattern, path)


def test_the_rust_matcher_reads_every_short_set_as_the_python_matcher_does() -> None:
    patterns = ["".join(text) for size in range(6) for text in product("ab-[]!", repeat=size)]
    paths = ["".join(text) for size in range(3) for text in product("ab-]![", repeat=size)]
    different = [
        (pattern, path)
        for pattern in patterns
        for path in paths
        if _core.path_matches(pattern, path) is not path_matches(pattern, path)
    ]
    assert different == []


def test_the_namespace_of_a_file_resource_says_whose_file_it_is() -> None:
    assert file_namespace("file://job-a/workspace/x.txt") == "file://job-a"
    assert file_namespace("file://shared/registry/x.txt") == "file://shared"


def test_a_plain_path_has_no_pattern() -> None:
    assert not has_pattern("/workspace/x.txt")
    assert has_pattern("/workspace/*.txt")


@pytest.mark.parametrize(
    ("path", "expected"),
    [
        ("a/b/c", ["a", "a/b"]),
        ("/tmp/a/", ["/", "/tmp"]),
        ("../a/./b", ["..", "../a", "../a/."]),
        ("a", []),
        ("/", []),
        ("", []),
    ],
)
def test_the_directories_above_a_path_are_those_that_its_text_names(
    path: str, expected: list[str]
) -> None:
    assert directories_above(path) == expected
