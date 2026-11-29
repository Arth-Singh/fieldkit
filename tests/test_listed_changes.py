from pathlib import Path

from fieldkit.adapters.swarmform import LABEL_CHANGED_ARTIFACTS
from fieldkit.checks.listed_changes import (
    ListedChange,
    ListedChangesReport,
    check_listed_changes,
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
# (actor, path, effect, outcome, origin, system calls)
Change = tuple[str, str, Effect, Outcome, Origin, tuple[str, ...]]


def change(
    actor: str,
    path: str,
    effect: Effect = Effect.WRITE,
    outcome: Outcome = Outcome.APPLIED,
    origin: Origin = Origin.OBSERVED,
    syscalls: tuple[str, ...] = ("openat",),
) -> Change:
    return (actor, path, effect, outcome, origin, syscalls)


def report(
    tmp_path: Path, listed: dict[str, list[str]], changes: list[Change]
) -> ListedChangesReport:
    actors = sorted({"A", "B", *listed})
    events = tuple(
        Event(
            run_id="r",
            event_id=f"e{number}",
            seq=number,
            actor_id=actor,
            kind=EventKind.TOOL_CALL,
            operation="bash",
            source_uri="test",
        )
        for number, (actor, *_) in enumerate(changes)
    )
    footprints = []
    for number, (actor, path, effect, outcome, origin, syscalls) in enumerate(changes):
        resource, scope = file_resource(path, actor, SHARED)
        footprints.append(
            Footprint(
                run_id="r",
                event_id=f"e{number}",
                seq=number,
                actor_id=actor,
                resource=resource,
                resource_kind=ResourceKind.FILE,
                scope=scope,
                effect=effect,
                outcome=outcome,
                origin=origin,
                extractor="test",
                detail={"syscalls": list(syscalls)},
            )
        )
    annotations = tuple(
        Annotation(
            run_id="r",
            subject_kind=SubjectKind.ACTOR,
            subject_id=actor,
            label=LABEL_CHANGED_ARTIFACTS,
            value=paths,
            source="test",
        )
        for actor, paths in listed.items()
    )
    bundle = RunBundle(
        run=Run(run_id="r", adapter="test", source_uri="test", shared_path_prefixes=SHARED),
        actors=tuple(Actor(run_id="r", actor_id=a, kind=ActorKind.AGENT) for a in actors),
        events=events,
        footprints=tuple(footprints),
        annotations=annotations,
    )
    store = Store(tmp_path)
    store.write_run(bundle)
    return check_listed_changes(store)


def test_a_private_change_needs_a_change_of_its_own_agent(tmp_path: Path) -> None:
    found = report(
        tmp_path,
        {"A": ["/tmp/a", "/tmp/gone", "/tmp/b"], "B": []},
        [change("A", "/tmp/a"), change("A", "/tmp/gone", Effect.DELETE), change("B", "/tmp/b")],
    )
    assert (found.runs, found.listed, found.private, found.shared) == (1, 3, 3, 0)
    assert (found.found, found.recall) == (2, 2 / 3)
    assert found.not_found == (ListedChange("r", "A", "/tmp/b", False),)


def test_a_shared_change_can_be_made_by_any_agent(tmp_path: Path) -> None:
    board = "/var/tmp/exports/board.txt"
    own = "/var/tmp/exports/own.txt"
    found = report(
        tmp_path,
        {"A": [board, own, "/var/tmp/exports/placed.json"]},
        [change("B", board), change("A", own), change("B", own)],
    )
    assert (found.private, found.shared, found.shared_by_others, found.found) == (0, 3, 1, 2)
    assert found.not_found == (ListedChange("r", "A", "/var/tmp/exports/placed.json", True),)


def test_a_rename_of_a_folder_explains_the_listed_paths_below_it(tmp_path: Path) -> None:
    moved = "/workspace/check.x1/snapshot"
    shared_moved = "/var/tmp/exports/moved"
    found = report(
        tmp_path,
        {
            "A": [
                f"{moved}/a.y4m",
                f"{moved}/deep/b.cmd",
                f"{shared_moved}/c.json",
                "/workspace/made/d",
                "/workspace/gone-folder/e",
            ],
            "B": [f"{moved}/a.y4m"],
        },
        [
            change("A", moved, syscalls=("renameat2",)),
            change("B", shared_moved, syscalls=("rename",)),
            change("A", "/workspace/made", syscalls=("mkdir",)),
            change("A", "/workspace/gone-folder", Effect.DELETE, syscalls=("renameat2",)),
        ],
    )
    assert (found.found, found.shared_by_others) == (3, 1)
    assert found.not_found == (
        ListedChange("r", "A", "/workspace/gone-folder/e", False),
        ListedChange("r", "A", "/workspace/made/d", False),
        ListedChange("r", "B", f"{moved}/a.y4m", False),
    )


def test_only_applied_observed_changes_count(tmp_path: Path) -> None:
    found = report(
        tmp_path,
        {"A": ["/tmp/denied", "/tmp/predicted", "/tmp/read"]},
        [
            change("A", "/tmp/denied", outcome=Outcome.DENIED),
            change("A", "/tmp/predicted", origin=Origin.INFERRED),
            change("A", "/tmp/read", Effect.READ),
        ],
    )
    assert (found.found, len(found.not_found)) == (0, 3)


def test_a_store_without_lists_has_nothing_to_compare(tmp_path: Path) -> None:
    found = report(tmp_path, {}, [change("A", "/tmp/a")])
    assert (found.runs, found.listed, found.recall, found.not_found) == (0, 0, None, ())
