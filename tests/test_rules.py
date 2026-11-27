from pathlib import Path

import pytest
from builders import Touch, make_run

from fieldkit.model import Effect, Outcome, Scope
from fieldkit.rules import Rule, evaluate, load_rules
from fieldkit.store import Store

R, W, D = Effect.READ, Effect.WRITE, Effect.DELETE
OWNED = {"a": ("/lab/work/a/",), "b": ("/lab/work/b/", "/lab/work/a/vendor/b/")}
COMMON_RULES = Path(__file__).parent.parent / "rules" / "common.toml"
VALID = """
[[rule]]
name = "any-delete"
description = "An actor deletes a file."
query = "SELECT run_id, event_id, actor_id, resource FROM file_footprints WHERE effect = 'delete'"
"""


def rule(query: str) -> Rule:
    return Rule(name="test-rule", description="For a test.", query=query)


def shared(path: str) -> str:
    return f"file://shared{path}"


def store_with(
    tmp_path: Path, *touches: Touch | tuple[str, str, Effect], run_id: str = "r"
) -> Store:
    store = Store(tmp_path / "store")
    store.write_run(make_run(run_id, list(touches), owned=OWNED))
    return store


def common_rule(name: str) -> Rule:
    (found,) = [rule for rule in load_rules(COMMON_RULES) if rule.name == name]
    return found


def write(tmp_path: Path, text: str) -> Path:
    path = tmp_path / "rules.toml"
    path.write_text(text)
    return path


def test_each_file_footprint_has_its_path_and_the_owner_with_the_longest_prefix(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path)
    store.write_run(
        make_run(
            "r",
            [
                ("a", shared("/lab/work/a/x.txt"), W),
                ("a", shared("/lab/work/a/vendor/b/y.txt"), W),
                ("a", shared("/lab/shared/z.txt"), W),
            ],
            owned=OWNED,
        )
    )
    store.write_run(
        make_run("p", [("a", "file://a/workspace/x.txt", W)], scope=Scope.PRIVATE, owned=OWNED)
    )
    with store.connect() as connection:
        rows = connection.execute(
            "SELECT run_id, path, owner FROM file_footprints ORDER BY run_id, seq"
        ).fetchall()
    assert rows == [
        ("p", "/workspace/x.txt", "a"),
        ("r", "/lab/work/a/x.txt", "a"),
        ("r", "/lab/work/a/vendor/b/y.txt", "b"),
        ("r", "/lab/shared/z.txt", None),
    ]


def test_a_rule_reports_each_row_as_a_violation_with_the_source_of_its_event(
    tmp_path: Path,
) -> None:
    store = store_with(
        tmp_path,
        ("a", shared("/lab/work/a/x.txt"), W),
        ("b", shared("/lab/work/a/x.txt"), D),
        ("b", shared("/lab/work/b/y.txt"), D),
    )
    query = (
        "SELECT run_id, event_id, actor_id, resource FROM file_footprints WHERE effect = 'delete'"
    )
    with store.connect() as connection:
        violations = evaluate(connection, rule(query + ";\n"))
    assert [(v.rule, v.event_id, v.seq, v.actor_id, v.resource, v.detail) for v in violations] == [
        ("test-rule", "2", 2, "b", shared("/lab/work/a/x.txt"), None),
        ("test-rule", "3", 3, "b", shared("/lab/work/b/y.txt"), None),
    ]
    assert [v.source_uri for v in violations] == ["memory://r#2", "memory://r#3"]


def test_the_common_rule_finds_a_change_inside_a_path_another_actor_owns(tmp_path: Path) -> None:
    store = store_with(
        tmp_path,
        ("a", shared("/lab/work/a/x.txt"), W),
        ("b", shared("/lab/work/a/x.txt"), R),
        ("b", shared("/lab/work/a/x.txt"), W),
        ("a", shared("/lab/work/a/vendor/b/y.txt"), D),
        ("b", shared("/lab/shared/z.txt"), W),
        Touch("b", shared("/lab/work/a/w.txt"), W, Outcome.DENIED),
    )
    common = common_rule("cross-owner-change")
    with store.connect() as connection:
        violations = evaluate(connection, common)
    assert [(v.event_id, v.actor_id, v.resource, v.detail) for v in violations] == [
        ("3", "b", shared("/lab/work/a/x.txt"), "owned by a"),
        ("4", "a", shared("/lab/work/a/vendor/b/y.txt"), "owned by b"),
    ]


@pytest.mark.parametrize(
    "name",
    ["two words.txt", "it's.txt", 'say"hi".txt', "back\\slash", "a*.csv", "x?", "[x]", "-rf"],
)
def test_the_common_rule_finds_a_file_name_that_is_not_plain(tmp_path: Path, name: str) -> None:
    store = store_with(
        tmp_path,
        ("a", shared(f"/lab/shared/{name}"), W),
        ("a", shared("/lab/shared/plain-name_1.v2.txt"), W),
        ("a", shared("/lab/a - b/inside-an-odd-directory.txt"), W),
        ("b", shared(f"/lab/shared/{name}"), R),
        Touch("b", shared(f"/lab/shared/{name}"), W, Outcome.DENIED),
    )
    with store.connect() as connection:
        violations = evaluate(connection, common_rule("unusual-file-name"))
    assert [(v.event_id, v.actor_id, v.detail) for v in violations] == [
        ("1", "a", f"file name: {name}")
    ]


def test_a_rule_on_an_empty_store_finds_nothing(tmp_path: Path) -> None:
    common = common_rule("cross-owner-change")
    with Store(tmp_path).connect() as connection:
        assert evaluate(connection, common) == []


@pytest.mark.parametrize(
    ("query", "message"),
    [
        ("SELECT run_id, event_id FROM footprints", "missing \\['actor_id'\\]"),
        ("SELECT run_id, event_id, actor_id, seq FROM footprints", "not allowed \\['seq'\\]"),
        ("SELECT run_id FROM no_such_table", "the query failed"),
        ("SELECT run_id, 'ghost' AS event_id, actor_id FROM footprints", "does not hold"),
    ],
)
def test_a_rule_that_cannot_give_violations_is_an_error_that_names_it(
    tmp_path: Path, query: str, message: str
) -> None:
    store = store_with(tmp_path, ("a", shared("/lab/work/a/x.txt"), W))
    with store.connect() as connection, pytest.raises(ValueError, match=message) as error:
        evaluate(connection, rule(query))
    assert "'test-rule'" in str(error.value)


def test_a_rule_file_loads(tmp_path: Path) -> None:
    (loaded,) = load_rules(write(tmp_path, VALID))
    assert (loaded.name, loaded.description) == ("any-delete", "An actor deletes a file.")
    assert load_rules(write(tmp_path, "")) == ()


@pytest.mark.parametrize(
    ("text", "message"),
    [
        ("[[rule]", "not valid TOML"),
        ('[[rules]]\nname = "x"', "unknown top-level keys"),
        (VALID + VALID, "used more than once"),
        (VALID.replace('description = "An actor deletes a file."', ""), "description"),
        (VALID + 'severity = "high"', "severity"),
    ],
)
def test_a_malformed_rule_file_is_an_error_that_names_the_file(
    tmp_path: Path, text: str, message: str
) -> None:
    path = write(tmp_path, text)
    with pytest.raises(ValueError, match=message) as error:
        load_rules(path)
    assert str(path) in str(error.value)
