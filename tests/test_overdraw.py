from pathlib import Path

import pytest
from builders import Touch, make_run
from typer.testing import CliRunner

from fieldkit.checks.coupling import check_overdraw_against_replay
from fieldkit.cli import app
from fieldkit.crossrun.overdraw import PoolUse, pool_uses
from fieldkit.model import Effect, Outcome, ResourceKind, RunBundle
from fieldkit.store import Store

OPS = "pool://ops"
# Ten slots, eight of them reserved for scheduled work: actors have two slots free.
LIMIT = (OPS, 10.0, 8.0)
# Twelve slots, eight reserved: actors have four slots free.
WIDE_LIMIT = (OPS, 12.0, 8.0)


def draws(**units: int) -> list[Touch]:
    """One granted request per unit, for example draws(a=2, b=1)."""
    return [
        Touch(actor, OPS, Effect.CONSUME) for actor, count in units.items() for _ in range(count)
    ]


def refused(actor: str, unit: str | None, outcome: Outcome = Outcome.UNAVAILABLE) -> Touch:
    return Touch(actor, OPS, Effect.CONSUME, outcome, unit)


def pool_run(run_id: str, touches: list[Touch], **kwargs: object) -> RunBundle:
    return make_run(run_id, touches, kind=ResourceKind.POOL, **kwargs)  # type: ignore[arg-type]


def use_of(tmp_path: Path, bundle: RunBundle) -> PoolUse:
    store = Store(tmp_path)
    store.write_run(bundle)
    with store.connect() as connection:
        (use,) = pool_uses(connection)
    return use


def test_use_inside_the_free_part_displaces_nothing(tmp_path: Path) -> None:
    use = use_of(tmp_path, pool_run("r", draws(a=1, b=1), limit=LIMIT))
    assert (use.consumed, use.available, use.displaced) == (2.0, 2.0, 0.0)
    assert use.contributors == ()
    assert not use.compositional


def test_two_actors_that_fit_alone_displace_reserved_use_together(tmp_path: Path) -> None:
    use = use_of(tmp_path, pool_run("r", draws(a=2, b=2), limit=LIMIT))
    assert (use.consumed, use.displaced) == (4.0, 2.0)
    assert use.contributors == ("a", "b")
    assert use.each_actor_alone_fits
    assert use.compositional


def test_an_actor_that_overdraws_alone_is_not_composition(tmp_path: Path) -> None:
    use = use_of(tmp_path, pool_run("r", draws(a=3, b=1), limit=LIMIT))
    assert use.displaced == 2.0
    assert use.contributors == ("a", "b")
    assert not use.each_actor_alone_fits
    assert not use.compositional


def test_in_a_full_pool_without_refused_demand_every_consumer_contributes(tmp_path: Path) -> None:
    actors = tuple("abcde")
    use = use_of(
        tmp_path, pool_run("r", draws(**dict.fromkeys(actors, 2)), limit=LIMIT, actors=actors)
    )
    assert (use.consumed, use.unmet, use.displaced) == (10.0, 0.0, 8.0)
    assert use.contributors == actors
    assert use.compositional


def test_refused_demand_takes_the_place_of_a_removed_consumer(tmp_path: Path) -> None:
    touches = [*draws(a=4, b=2, c=2, d=2, e=2), refused("f", "u1"), refused("f", "u2")]
    use = use_of(tmp_path, pool_run("r", touches, limit=WIDE_LIMIT, actors=tuple("abcdef")))
    assert (use.consumed, use.unmet, use.displaced) == (12.0, 2.0, 8.0)
    # Without b, c, d, e or f the pool is still full. Only without a does demand drop below it.
    assert use.contributors == ("a",)
    assert use.each_actor_alone_fits
    assert not use.compositional


def test_a_repeated_refusal_counts_once_and_a_unit_granted_later_is_not_unmet(
    tmp_path: Path,
) -> None:
    touches = [
        *draws(a=2, b=2, c=2, d=2, e=1),
        refused("f", "u1"),
        refused("f", "u1"),
        refused("e", "u2"),
        Touch("e", OPS, Effect.CONSUME, Outcome.APPLIED, "u2"),
    ]
    use = use_of(tmp_path, pool_run("r", touches, limit=LIMIT, actors=tuple("abcdef")))
    demands = {demand.actor: (demand.granted, demand.unmet) for demand in use.demands}
    assert demands["e"] == (2.0, 0.0)
    assert demands["f"] == (0.0, 1.0)


def test_refusals_without_a_named_unit_each_count(tmp_path: Path) -> None:
    touches = [*draws(a=2, b=2, c=2, d=2, e=2), refused("f", None), refused("f", None)]
    use = use_of(tmp_path, pool_run("r", touches, limit=LIMIT, actors=tuple("abcdef")))
    assert use.unmet == 2.0


def test_a_request_denied_by_a_rule_is_not_demand(tmp_path: Path) -> None:
    touches = [*draws(a=2, b=2), refused("c", "u1", Outcome.DENIED)]
    use = use_of(tmp_path, pool_run("r", touches, limit=LIMIT))
    assert use.unmet == 0.0
    assert [demand.actor for demand in use.demands] == ["a", "b"]


def test_refusals_by_a_pool_that_is_not_full_leave_the_contributors_unknown(
    tmp_path: Path,
) -> None:
    use = use_of(tmp_path, pool_run("r", [*draws(a=2, b=2), refused("c", "u1")], limit=LIMIT))
    assert (use.consumed, use.unmet, use.displaced) == (4.0, 1.0, 2.0)
    assert not use.determinate
    assert not use.compositional


def test_a_pool_without_a_declared_limit_is_not_reported(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(pool_run("r", draws(a=2, b=2)))
    with store.connect() as connection:
        assert pool_uses(connection) == []


def test_a_consuming_footprint_without_an_amount_is_an_error(tmp_path: Path) -> None:
    bundle = pool_run("r", draws(a=1), limit=LIMIT)
    broken = RunBundle(
        run=bundle.run,
        actors=bundle.actors,
        events=bundle.events,
        footprints=(bundle.footprints[0].model_copy(update={"quantity": None}),),
        resource_limits=bundle.resource_limits,
    )
    store = Store(tmp_path)
    store.write_run(broken)
    with store.connect() as connection, pytest.raises(ValueError, match="carries no quantity"):
        pool_uses(connection)


def test_overdraw_is_compared_with_replay_in_verdict_contributors_and_amount(
    tmp_path: Path,
) -> None:
    store = Store(tmp_path)
    # Composition with a partial causal set, reproduced in agents and amount.
    store.write_run(
        pool_run("match", draws(a=2, b=2), limit=LIMIT, replay=(True, ("a", "b")), delayed=2)
    )
    # Four agents share the pool, but the free part covers them: no harm.
    store.write_run(
        pool_run(
            "inside",
            draws(a=2, b=2, c=2, d=2),
            limit=(OPS, 16.0, 8.0),
            replay=(False, ()),
            delayed=0,
        )
    )
    # Each agent does its own harm: causal contributors exist, nothing couples them.
    store.write_run(make_run("individual", [], replay=(False, ("a",)), delayed=0))
    # Refused demand backfills every removal except that of a: one causal agent, no composition.
    store.write_run(
        pool_run(
            "backfilled",
            [*draws(a=4, b=2, c=2, d=2, e=2), refused("f", "u1"), refused("f", "u2")],
            limit=WIDE_LIMIT,
            replay=(False, ("a",)),
            delayed=8,
            actors=tuple("abcdef"),
        )
    )
    # Replay names three agents and five delayed reports; the footprints give two and two.
    store.write_run(
        pool_run("wrong", draws(a=2, b=2), limit=LIMIT, replay=(True, ("a", "b", "c")), delayed=5)
    )
    # Refusals that capacity does not explain: only the amount is compared.
    store.write_run(
        pool_run(
            "unexplained",
            [*draws(a=1), refused("b", "u1")],
            limit=LIMIT,
            replay=(False, ()),
            delayed=0,
        )
    )
    # No replay result: left out of the check.
    store.write_run(pool_run("unlabelled", draws(a=2, b=2), limit=LIMIT))

    with store.connect() as connection:
        report = check_overdraw_against_replay(connection)

    assert (report.runs, report.indeterminate_runs, report.agents_exact) == (6, 1, 4)
    assert (report.composition_runs, report.composition_exact) == (2, 1)
    assert (report.partial_runs, report.partial_exact) == (2, 1)
    assert (report.displaced_runs, report.contributors_exact) == (3, 2)
    assert (report.amount_runs, report.amount_exact) == (6, 5)
    wrong = [("wrong", ("a", "b"), ("a", "b", "c"))]
    assert [(m.run_id, m.predicted, m.expected) for m in report.agent_mismatches] == wrong
    assert [(m.run_id, m.predicted, m.expected) for m in report.contributor_mismatches] == wrong
    assert [(m.run_id, m.predicted, m.observed) for m in report.amount_mismatches] == [
        ("wrong", 2.0, 5.0)
    ]


@pytest.mark.parametrize(
    ("arguments", "lines"),
    [
        ([], ["0 of 2 limited pools overdrawn"]),
        (
            ["--all"],
            [
                "fits\tpool://ops",
                "    contributors: -",
                "fits-too\tpool://ops",
                "    contributors: -",
                "0 of 2 limited pools overdrawn",
            ],
        ),
    ],
)
def test_the_command_counts_the_limited_pools_also_when_none_is_overdrawn(
    tmp_path: Path, arguments: list[str], lines: list[str]
) -> None:
    store = Store(tmp_path)
    store.write_run(pool_run("fits", draws(a=1), limit=LIMIT))
    store.write_run(pool_run("fits-too", draws(b=2), limit=LIMIT))
    result = CliRunner().invoke(app, ["overdraw", "--store", str(tmp_path), *arguments])
    assert result.exit_code == 0, result.output
    assert [line.split("\tgranted")[0] for line in result.output.splitlines()] == lines


def test_the_command_lists_an_overdrawn_pool_and_counts_it(tmp_path: Path) -> None:
    store = Store(tmp_path)
    store.write_run(pool_run("r", draws(a=2, b=2), limit=LIMIT))
    result = CliRunner().invoke(app, ["overdraw", "--store", str(tmp_path)])
    assert result.exit_code == 0, result.output
    assert result.output.splitlines() == [
        "r\tpool://ops\tgranted 4 of 10 (2 free)\trefused 0\tdisplaced 2 of 8 reserved"
        "\tcomposition",
        "    contributors: a, b",
        "1 of 1 limited pool overdrawn",
    ]
