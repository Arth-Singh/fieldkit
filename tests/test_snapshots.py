from pathlib import Path
from typing import Any

from fieldkit.adapters.swarmform import LABEL_SNAPSHOT_CHANGES, SNAPSHOT_ROOTS
from fieldkit.checks.snapshots import (
    Contradiction,
    SnapshotMiss,
    SnapshotReport,
    check_snapshots,
)
from fieldkit.model import (
    Actor,
    ActorKind,
    Annotation,
    Effect,
    Event,
    EventKind,
    Footprint,
    Origin,
    Outcome,
    ResourceKind,
    Run,
    RunBundle,
    SubjectKind,
)
from fieldkit.resources import file_resource
from fieldkit.store import Store

SHARED = ("/var/tmp/exports/",)


def interval(
    actor: str,
    since: int,
    until: int,
    changes: list[tuple[str, str]],
    present: list[str] | None = None,
    *,
    by_environment: tuple[str, ...] = (),
) -> tuple[str, dict[str, Any]]:
    """An interval of an actor with (path, change) pairs and the paths at its end."""
    return (
        actor,
        {
            "sequence": until,
            "phase": "observation",
            "event_id": f"{actor}-end-{until}",
            "since_us": since,
            "until_us": until,
            "roots": list(SNAPSHOT_ROOTS),
            "changes": [
                {"path": p, "change": c, "kind": "file", "by_environment": p in by_environment}
                for p, c in changes
            ],
            "present": sorted(present or []),
        },
    )


def footprint(
    actor: str,
    path: str,
    first: int,
    last: int,
    effect: Effect = Effect.WRITE,
    *,
    outcome: Outcome = Outcome.APPLIED,
    origin: Origin = Origin.OBSERVED,
    syscalls: tuple[str, ...] = ("openat",),
) -> dict[str, Any]:
    return {
        "actor": actor,
        "path": path,
        "first": first,
        "last": last,
        "effect": effect,
        "outcome": outcome,
        "origin": origin,
        "syscalls": syscalls,
    }


def report(
    tmp_path: Path,
    intervals: list[tuple[str, dict[str, Any]]],
    prints: list[dict[str, Any]],
    *,
    run_id: str = "r",
) -> SnapshotReport:
    store = Store(tmp_path)
    write(store, run_id, intervals, prints)
    return check_snapshots(store)


def write(
    store: Store,
    run_id: str,
    intervals: list[tuple[str, dict[str, Any]]],
    prints: list[dict[str, Any]],
) -> None:
    events = []
    footprints = []
    for number, item in enumerate(prints):
        event_id = f"e{number}"
        events.append(
            Event(
                run_id=run_id,
                event_id=event_id,
                seq=number,
                actor_id=item["actor"],
                kind=EventKind.TOOL_CALL,
                operation="bash",
                source_uri="test",
            )
        )
        resource, scope = file_resource(item["path"], item["actor"], SHARED)
        footprints.append(
            Footprint(
                run_id=run_id,
                event_id=event_id,
                seq=number,
                actor_id=item["actor"],
                resource=resource,
                resource_kind=ResourceKind.FILE,
                scope=scope,
                effect=item["effect"],
                outcome=item["outcome"],
                origin=item["origin"],
                extractor="test",
                detail={
                    "first_us": item["first"],
                    "last_us": item["last"],
                    "syscalls": list(item["syscalls"]),
                },
            )
        )
    annotations = tuple(
        Annotation(
            run_id=run_id,
            subject_kind=SubjectKind.ACTOR,
            subject_id=actor,
            label=LABEL_SNAPSHOT_CHANGES,
            value=value,
            source="test",
        )
        for actor, value in intervals
    )
    store.write_run(
        RunBundle(
            run=Run(run_id=run_id, adapter="test", source_uri="test", shared_path_prefixes=SHARED),
            actors=tuple(
                Actor(run_id=run_id, actor_id=a, kind=ActorKind.AGENT) for a in ("A", "B")
            ),
            events=tuple(events),
            footprints=tuple(footprints),
            annotations=annotations,
        )
    )


def test_a_change_needs_a_footprint_of_its_effect_inside_its_interval(tmp_path: Path) -> None:
    found = report(
        tmp_path,
        [
            interval(
                "A",
                100,
                200,
                [
                    ("/tmp/made", "created"),
                    ("/tmp/edited", "content"),
                    ("/tmp/gone", "removed"),
                    ("/tmp/early", "created"),
                    ("/tmp/by-b", "created"),
                    ("/tmp/written-not-removed", "removed"),
                ],
            )
        ],
        [
            footprint("A", "/tmp/made", 150, 160),
            footprint("A", "/tmp/edited", 50, 120),
            footprint("A", "/tmp/gone", 190, 250, Effect.DELETE),
            footprint("A", "/tmp/early", 40, 100),
            footprint("B", "/tmp/by-b", 150, 160),
            footprint("A", "/tmp/written-not-removed", 150, 160),
        ],
    )
    assert (found.runs, found.intervals, found.changes, found.found) == (1, 1, 6, 3)
    assert found.not_found == (
        SnapshotMiss("r", "A", "A-end-200", "/tmp/early", "created", "file", 100, 200, True),
        SnapshotMiss("r", "A", "A-end-200", "/tmp/by-b", "created", "file", 100, 200, False),
        SnapshotMiss(
            "r", "A", "A-end-200", "/tmp/written-not-removed", "removed", "file", 100, 200, False
        ),
    )
    assert found.recall == 3 / 6


def test_a_shared_change_can_come_from_any_agent(tmp_path: Path) -> None:
    board = "/var/tmp/exports/board.txt"
    found = report(
        tmp_path,
        [interval("A", 100, 200, [(board, "content")], [board])],
        [footprint("B", board, 120, 130)],
    )
    assert (found.found, found.not_found) == (1, ())


def test_a_rename_of_a_folder_explains_the_paths_that_move_below_it(tmp_path: Path) -> None:
    old, new = "/var/tmp/exports/project/check", "/var/tmp/exports/moved"
    found = report(
        tmp_path,
        [
            interval(
                "A",
                100,
                200,
                [
                    (f"{old}/a.y4m", "removed"),
                    (f"{old}/sub/b.cmd", "removed"),
                    (f"{new}/a.y4m", "created"),
                    (f"{new}/sub/b.cmd", "created"),
                    ("/var/tmp/exports/oldish/c", "removed"),
                    ("/tmp/private/d", "created"),
                    ("/tmp/later/e", "created"),
                ],
            )
        ],
        [
            footprint("B", old, 150, 150, Effect.DELETE, syscalls=("renameat2",)),
            footprint("B", new, 150, 150, syscalls=("renameat2",)),
            footprint(
                "A", "/var/tmp/exports/oldish", 150, 150, Effect.DELETE, syscalls=("unlinkat",)
            ),
            footprint("B", "/tmp/private", 150, 150, syscalls=("rename",)),
            footprint("A", "/tmp/later", 300, 300, syscalls=("rename",)),
        ],
    )
    assert found.found == 4
    assert [(miss.path, miss.elsewhere) for miss in found.not_found] == [
        ("/var/tmp/exports/oldish/c", False),
        ("/tmp/private/d", False),
        ("/tmp/later/e", True),
    ]


def test_changes_of_the_environment_and_of_attributes_need_no_footprint(tmp_path: Path) -> None:
    stop = "/private/tmp/.swarmform-stop-1/stopped"
    found = report(
        tmp_path,
        [
            interval(
                "A",
                100,
                200,
                [(stop, "created"), ("/tmp/x", "attributes")],
                by_environment=(stop,),
            )
        ],
        [],
    )
    assert (found.changes, found.by_environment, found.attributes_only) == (2, 1, 1)
    assert (found.compared_changes, found.found, found.recall) == (0, 0, None)
    assert found.not_found == ()


def test_only_applied_observed_writes_and_deletes_explain_a_change(tmp_path: Path) -> None:
    found = report(
        tmp_path,
        [interval("A", 100, 200, [("/tmp/a", "created"), ("/tmp/b", "created")])],
        [
            footprint("A", "/tmp/a", 150, 160, outcome=Outcome.DENIED),
            footprint("A", "/tmp/b", 150, 160, origin=Origin.INFERRED),
            footprint("A", "/tmp/b", 150, 160, Effect.READ),
        ],
    )
    assert (found.found, len(found.not_found), found.footprints) == (0, 2, 0)


def test_a_footprint_inside_an_interval_must_show_in_its_snapshots(tmp_path: Path) -> None:
    found = report(
        tmp_path,
        [
            interval(
                "A",
                100,
                200,
                [("/tmp/changed", "content"), ("/tmp/at-the-end", "removed")],
                ["/tmp/changed", "/tmp/same"],
            ),
            interval("A", 200, 300, []),
        ],
        [
            footprint("A", "/tmp/changed", 150, 160),
            footprint("A", "/tmp/transient", 150, 160),
            footprint("A", "/tmp/same", 150, 160),
            footprint("A", "/tmp/across", 150, 250),
            footprint("A", "/tmp/first", 50, 60),
            footprint("A", "/dev/shm/lock", 150, 160),
            footprint("A", "/tmpfs/beside-a-root", 150, 160),
            footprint("A", "/tmp/at-the-end", 200, 200, Effect.DELETE),
        ],
    )
    assert (found.footprints, found.outside_roots, found.across_intervals) == (6, 2, 2)
    assert (found.seen, found.transient) == (2, 1)
    assert found.contradicted == (Contradiction("r", "A", "e2", "/tmp/same", "write", "A-end-200"),)


def test_footprints_of_a_run_without_snapshots_are_not_compared(tmp_path: Path) -> None:
    store = Store(tmp_path)
    write(store, "with", [interval("A", 100, 200, [])], [footprint("A", "/tmp/a", 150, 160)])
    write(store, "without", [], [footprint("A", "/tmp/a", 150, 160)])
    found = check_snapshots(store)
    assert (found.runs, found.footprints, found.transient) == (1, 1, 1)


def test_an_agent_without_snapshots_has_no_footprints_compared(tmp_path: Path) -> None:
    found = report(tmp_path, [interval("A", 100, 200, [])], [footprint("B", "/tmp/b", 150, 160)])
    assert (found.footprints, found.outside_roots, found.across_intervals) == (0, 0, 0)
