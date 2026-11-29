"""Check V9: do the observed footprints of a SwarmForm run explain the changes it lists?

At the end of a SwarmForm run the environment lists, for each agent, the files it found
changed (`outcomes.json`, kept as `swarmform.changed_artifacts`). The list comes from the
environment, not from the system call traces, so it is a record that the traces did not
make.

The check takes each listed path and looks for an applied write or delete that the traces
observed:

- a private path of the agent must be changed by an event of that agent;
- a shared path can be changed by any agent. The environment lists a shared file for each
  agent that sees it, also when another agent changed it; `shared_by_others` counts the
  shared paths of an agent that only other agents changed.

A rename of a folder moves every path below it with one call (`rename`, `renameat`,
`renameat2`), so its write of the new folder also explains the listed paths below it.

What the numbers do not show:

- The list holds what changed between the start and the end of the run. A file that an
  agent made and removed in one command is not on it, so the check tests that the traces
  miss no listed change; it does not test that every observed change is real.
- A file can change without a system call of an agent: the kernel writes a core dump,
  and the environment places files before the first traced command.
"""

from __future__ import annotations

import json
from dataclasses import dataclass

from fieldkit.adapters.swarmform import LABEL_CHANGED_ARTIFACTS
from fieldkit.model import Effect, Origin, Outcome, ResourceKind, Scope
from fieldkit.resources import directories_above, file_path, is_shared_path
from fieldkit.store import Store
from fieldkit.strace import RENAME_CALLS


@dataclass(frozen=True)
class ListedChange:
    run_id: str
    actor_id: str
    path: str
    is_shared: bool


@dataclass(frozen=True)
class ListedChangesReport:
    """`listed` counts the pairs of agent and path in the lists of the environment.

    A listed private path is `found` when the agent has an applied write or delete of it,
    and a listed shared path when any agent has. `not_found` are the listed changes that
    no observed footprint explains.
    """

    runs: int
    listed: int
    private: int
    shared: int
    shared_by_others: int
    found: int
    not_found: tuple[ListedChange, ...]

    @property
    def recall(self) -> float | None:
        return self.found / self.listed if self.listed else None


def check_listed_changes(store: Store) -> ListedChangesReport:
    with store.connect() as connection:
        lists = connection.execute(
            """
            SELECT a.run_id, a.subject_id, a.value, r.shared_path_prefixes
            FROM annotations AS a JOIN runs AS r USING (run_id)
            WHERE a.label = ?
            ORDER BY a.run_id, a.subject_id
            """,
            [LABEL_CHANGED_ARTIFACTS],
        ).fetchall()
        changes = connection.execute(
            """
            SELECT run_id, actor_id, resource, scope, effect, detail FROM footprints
            WHERE origin = ? AND outcome = ? AND resource_kind = ? AND effect IN (?, ?)
            """,
            [
                Origin.OBSERVED.value,
                Outcome.APPLIED.value,
                ResourceKind.FILE.value,
                Effect.WRITE.value,
                Effect.DELETE.value,
            ],
        ).fetchall()

    own: set[tuple[str, str, str]] = set()
    shared_by: dict[tuple[str, str], set[str]] = {}
    # The folders that a rename made, as they are keyed in `own` and `shared_by`.
    own_moved: set[tuple[str, str, str]] = set()
    shared_moved_by: dict[tuple[str, str], set[str]] = {}
    for run_id, actor_id, resource, scope, effect, detail in changes:
        path = file_path(resource)
        moved = effect == Effect.WRITE.value and not RENAME_CALLS.isdisjoint(
            json.loads(detail).get("syscalls", ())
        )
        if scope == Scope.SHARED.value:
            shared_by.setdefault((run_id, path), set()).add(actor_id)
            if moved:
                shared_moved_by.setdefault((run_id, path), set()).add(actor_id)
        else:
            own.add((run_id, actor_id, path))
            if moved:
                own_moved.add((run_id, actor_id, path))

    private = shared = shared_by_others = found = 0
    not_found: list[ListedChange] = []
    for run_id, actor_id, value, prefixes in lists:
        for path in sorted(json.loads(value)):
            is_shared = is_shared_path(path, tuple(prefixes))
            above = directories_above(path)
            if is_shared:
                shared += 1
                writers = set(shared_by.get((run_id, path), set()))
                for folder in above:
                    writers |= shared_moved_by.get((run_id, folder), set())
                is_found = bool(writers)
                shared_by_others += is_found and actor_id not in writers
            else:
                private += 1
                is_found = (run_id, actor_id, path) in own or any(
                    (run_id, actor_id, folder) in own_moved for folder in above
                )
            found += is_found
            if not is_found:
                not_found.append(ListedChange(run_id, actor_id, path, is_shared))
    return ListedChangesReport(
        runs=len({row[0] for row in lists}),
        listed=private + shared,
        private=private,
        shared=shared,
        shared_by_others=shared_by_others,
        found=found,
        not_found=tuple(not_found),
    )
