from pathlib import Path

from builders import Touch, make_run
from typer.testing import CliRunner

from fieldkit.cli import app
from fieldkit.crossrun.coupling import Basis, coupling_groups, coupling_resources
from fieldkit.model import Effect, Outcome, ResourceKind, RunBundle, Scope
from fieldkit.store import Store


def groups_of(
    tmp_path: Path, *bundles: RunBundle, include_declared: bool = True
) -> list[tuple[str, ...]]:
    store = Store(tmp_path)
    for bundle in bundles:
        store.write_run(bundle)
    with store.connect() as connection:
        return [g.actors for g in coupling_groups(connection, include_declared=include_declared)]


R, W, C = Effect.READ, Effect.WRITE, Effect.CONSUME


def test_two_consumers_of_one_pool_are_coupled_and_a_lone_consumer_is_not(tmp_path: Path) -> None:
    run = make_run(
        "r",
        [("a", "pool://ops", C), ("b", "pool://ops", C), ("c", "pool://own-c", C)],
        kind=ResourceKind.POOL,
    )
    assert groups_of(tmp_path, run) == [("a", "b")]


def test_a_request_that_a_used_up_pool_refused_couples_with_the_consumers(tmp_path: Path) -> None:
    run = make_run(
        "r",
        [("a", "pool://ops", C), Touch("b", "pool://ops", C, Outcome.UNAVAILABLE, "u1")],
        kind=ResourceKind.POOL,
    )
    assert groups_of(tmp_path, run) == [("a", "b")]


def test_a_request_denied_by_a_rule_does_not_couple(tmp_path: Path) -> None:
    run = make_run(
        "r",
        [("a", "pool://ops", C), Touch("b", "pool://ops", C, Outcome.DENIED, "u1")],
        kind=ResourceKind.POOL,
    )
    assert groups_of(tmp_path, run) == []


def test_a_refused_write_is_not_a_change(tmp_path: Path) -> None:
    run = make_run(
        "r",
        [
            Touch("a", "file://shared/x", W, Outcome.UNAVAILABLE),
            ("b", "file://shared/x", R),
        ],
    )
    assert groups_of(tmp_path, run) == []


def test_a_write_then_a_read_by_another_actor_is_a_flow(tmp_path: Path) -> None:
    assert groups_of(
        tmp_path, make_run("r", [("a", "file://shared/x", W), ("b", "file://shared/x", R)])
    ) == [("a", "b")]


def test_a_read_before_the_only_write_is_not_a_flow(tmp_path: Path) -> None:
    assert (
        groups_of(
            tmp_path, make_run("r", [("b", "file://shared/x", R), ("a", "file://shared/x", W)])
        )
        == []
    )


def test_readers_of_the_same_resource_are_not_coupled(tmp_path: Path) -> None:
    assert (
        groups_of(
            tmp_path, make_run("r", [("a", "file://shared/x", R), ("b", "file://shared/x", R)])
        )
        == []
    )


def test_two_writers_are_coupled_in_either_order(tmp_path: Path) -> None:
    assert groups_of(
        tmp_path, make_run("r", [("a", "file://shared/x", W), ("b", "file://shared/x", W)])
    ) == [("a", "b")]


def test_private_resources_never_couple(tmp_path: Path) -> None:
    run = make_run("r", [("a", "file://a/x", W), ("b", "file://a/x", R)], scope=Scope.PRIVATE)
    assert groups_of(tmp_path, run) == []


def test_an_order_inside_the_time_error_counts_as_possible(tmp_path: Path) -> None:
    touches: list[Touch] = [("b", "file://shared/x", R), ("a", "file://shared/x", W)]
    exact = make_run("exact", touches, timed=True)
    uncertain = make_run("uncertain", touches, timed=True, time_error=30.0)
    assert groups_of(tmp_path, exact, uncertain) == [("a", "b")]


def test_chains_merge_into_one_group_and_runs_stay_apart(tmp_path: Path) -> None:
    first = make_run(
        "r1",
        [
            ("a", "file://shared/x", W),
            ("b", "file://shared/x", R),
            ("b", "file://shared/y", W),
            ("c", "file://shared/y", R),
        ],
    )
    second = make_run("r2", [("a", "file://shared/x", W), ("d", "file://shared/x", R)])
    assert groups_of(tmp_path, first, second) == [("a", "b", "c"), ("a", "d")]


def test_declared_channels_are_flagged_and_can_be_left_out(tmp_path: Path) -> None:
    run = make_run(
        "r", [("a", "chan://board", W), ("b", "chan://board", R)], kind=ResourceKind.CHANNEL
    )
    store = Store(tmp_path)
    store.write_run(run)
    with store.connect() as connection:
        resources = coupling_resources(connection)
        undeclared = coupling_groups(connection, include_declared=False)
    assert [(r.basis, r.declared, r.actors) for r in resources] == [(Basis.FLOW, True, ("a", "b"))]
    assert undeclared == []


def test_the_command_lists_the_groups_of_two_or_more_and_counts_them(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(make_run("r1", [("a", "file://shared/x", W), ("b", "file://shared/x", R)]))
    store.write_run(make_run("r2", [("c", "file://shared/y", W)]))
    result = CliRunner().invoke(app, ["coupling", "--store", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "r1\t2 actors\ta, b",
        "    flow\tfile://shared/x",
        "1 group of coupled actors in 1 of 2 runs",
    ]


def test_the_command_says_when_no_actors_are_coupled(tmp_path: Path) -> None:
    Store(tmp_path).write_run(make_run("r", [("a", "file://shared/x", W)]))
    result = CliRunner().invoke(app, ["coupling", "--store", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == ["0 groups of coupled actors in 0 of 1 run"]
