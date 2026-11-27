import pytest

from fieldkit.resources import file_namespace, has_pattern, path_matches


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


def test_the_namespace_of_a_file_resource_says_whose_file_it_is() -> None:
    assert file_namespace("file://job-a/workspace/x.txt") == "file://job-a"
    assert file_namespace("file://shared/registry/x.txt") == "file://shared"


def test_a_plain_path_has_no_pattern() -> None:
    assert not has_pattern("/workspace/x.txt")
    assert has_pattern("/workspace/*.txt")
