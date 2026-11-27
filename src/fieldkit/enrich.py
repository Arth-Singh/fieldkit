"""Add inferred and declared footprints to a run from its shell commands.

Inferred footprints come from static analysis of each command. Declared footprints come
from the profile of a known program that a command runs (see `fieldkit.profiles`).
"""

from __future__ import annotations

from bisect import bisect_right
from collections.abc import Iterable, Iterator, Mapping, Sequence

from pydantic import Field, ValidationError

from fieldkit.footprint.shell import analyse, exec_reason
from fieldkit.model import (
    FILE_NAME_LABEL,
    Annotation,
    Effect,
    Footprint,
    Origin,
    Outcome,
    Record,
    ResourceKind,
    RunBundle,
    Scope,
    SubjectKind,
)
from fieldkit.profiles import ProfileSet, find_profile
from fieldkit.resources import (
    file_namespace,
    file_path,
    file_resource,
    network_resource,
    path_matches,
)

EXTRACTOR = "shell.static"
PROFILE_EXTRACTOR = "profile"
OPAQUE_LABEL = "shell.opaque"
CHANGE_EFFECTS = (Effect.WRITE.value, Effect.DELETE.value)


def modified_program_reason(path: str) -> str:
    """Reason for a program with a profile whose file changed earlier in the run."""
    return f"exec-modified:{path}"


def changed_dependency_reason(path: str) -> str:
    """Reason for a profiled program that depends on a file that changed earlier in the run."""
    return f"exec-depends-on-changed:{path}"


NO_PROFILES = ProfileSet()


def infer_shell_footprints(bundle: RunBundle, profiles: ProfileSet = NO_PROFILES) -> RunBundle:
    """Return the bundle with the footprints of its shell commands added.

    Each file effect that static analysis finds gives one inferred footprint. A call of
    a declared launcher is read as a call of the command it starts. A call of a program
    with a profile gives one declared footprint per effect that the profile declares for
    the call. The reason `exec:<path>` of the program goes away when the profile explains
    every call of the program in the event. A call that it does not explain puts its own
    reason in that place. An event whose command still has effects nobody can state gets a
    `shell.opaque` annotation that lists the reasons.

    A file counts as changed when a footprint of the bundle, or an inferred footprint on
    a plain path, wrote or deleted it at or before the event. An inferred change through
    a pattern is not counted.

    An annotation with the label `FILE_NAME_LABEL` on an event binds a name of the setup
    to a file. A profile can declare an effect through such a name. A name stands for the
    file of its last binding at or before the event, in the order of `seq`. A name that
    the run binds only later stands for its first binding: the clock of a setup is not
    always exact, and a name cannot be used before it exists.
    """
    run = bundle.run
    cwd = run.shell_cwd or "/"
    footprints: list[Footprint] = []
    annotations: list[Annotation] = []
    launchers = tuple((launcher.path, launcher.runs) for launcher in profiles.launchers)
    bindings = _name_bindings(bundle)
    changes = _Changes(
        (row.seq, row.resource)
        for row in bundle.footprints
        if _is_change(row.resource_kind, row.effect, row.outcome)
    )

    for event in sorted(bundle.events, key=lambda item: item.seq):
        if event.command is None:
            continue
        changes.advance(event.seq)
        analysis = analyse(event.command, cwd=cwd, launchers=launchers)
        seen: set[tuple[str, str, str]] = set()

        def add(
            resource: str,
            kind: ResourceKind,
            scope: Scope,
            effect: Effect | str,
            detail: dict[str, object],
            origin: Origin = Origin.INFERRED,
            extractor: str = EXTRACTOR,
            seen: set[tuple[str, str, str]] = seen,
            event_id: str = event.event_id,
            seq: int = event.seq,
            actor_id: str = event.actor_id,
        ) -> None:
            if (resource, effect, origin) in seen:
                return
            seen.add((resource, effect, origin))
            footprints.append(
                Footprint(
                    run_id=run.run_id,
                    event_id=event_id,
                    seq=seq,
                    actor_id=actor_id,
                    resource=resource,
                    resource_kind=kind,
                    scope=scope,
                    effect=effect,
                    origin=origin,
                    extractor=extractor,
                    detail=detail,
                )
            )

        for path_effect in analysis.effects:
            resource, scope = file_resource(
                path_effect.path, event.actor_id, run.shared_path_prefixes
            )
            add(
                resource,
                ResourceKind.FILE,
                scope,
                path_effect.effect,
                {"rule": path_effect.rule, "is_glob": path_effect.is_glob},
            )
            if not path_effect.is_glob and path_effect.effect in CHANGE_EFFECTS:
                changes.note(resource)
        for host in analysis.hosts:
            add(network_resource(host), ResourceKind.NETWORK, Scope.EXTERNAL, Effect.SEND, {})

        reasons = list(analysis.opaque)
        names = _NamesAt(bindings, event.seq)
        for program in dict.fromkeys(call.program for call in analysis.calls):
            profile = find_profile(profiles.programs, program)
            if profile is None:
                continue
            position = reasons.index(exec_reason(program))
            program_resource, _ = file_resource(program, event.actor_id, run.shared_path_prefixes)
            if changes.has(program_resource):
                reasons[position] = modified_program_reason(program)
                continue
            unexplained: list[str] = []
            for call in analysis.calls:
                if call.program != program:
                    continue
                explanation = profile.explain(call, names)
                if explanation.reason is not None:
                    unexplained.append(explanation.reason)
                    continue
                for declared in explanation.effects:
                    detail: dict[str, object] = {
                        "profile": profile.name,
                        "is_glob": declared.is_glob,
                    }
                    if explanation.command is not None:
                        detail["command"] = explanation.command
                    if declared.name is not None:
                        detail["name"] = declared.name
                    resource, scope = file_resource(
                        declared.path, event.actor_id, run.shared_path_prefixes
                    )
                    add(
                        resource,
                        ResourceKind.FILE,
                        scope,
                        declared.effect,
                        detail,
                        origin=Origin.DECLARED,
                        extractor=PROFILE_EXTRACTOR,
                    )
            changed = sorted(
                {
                    path
                    for pattern in profile.dependency_paths(program)
                    for path in changes.matching(
                        file_resource(pattern, event.actor_id, run.shared_path_prefixes)[0]
                    )
                }
            )
            reasons[position : position + 1] = [
                *unexplained,
                *(changed_dependency_reason(path) for path in changed),
            ]

        reasons = list(dict.fromkeys(reasons))
        if reasons:
            annotations.append(
                Annotation(
                    run_id=run.run_id,
                    subject_kind=SubjectKind.EVENT,
                    subject_id=event.event_id,
                    label=OPAQUE_LABEL,
                    value=reasons,
                    source=EXTRACTOR,
                )
            )

    return RunBundle.model_validate(
        {
            **dict(bundle),
            "footprints": (*bundle.footprints, *footprints),
            "annotations": (*bundle.annotations, *annotations),
        }
    )


class _FileName(Record):
    """The value of an annotation with the label `FILE_NAME_LABEL`."""

    name: str = Field(min_length=1)
    path: str | None


class _NamesAt(Mapping[str, str | None]):
    """What each name of a run stands for at one event: a path, or None for no file."""

    def __init__(
        self, bindings: Mapping[str, tuple[Sequence[int], Sequence[str | None]]], seq: int
    ) -> None:
        self._bindings = bindings
        self._seq = seq

    def __getitem__(self, name: str) -> str | None:
        seqs, paths = self._bindings[name]
        # Before its first binding, a name stands for that first binding.
        return paths[max(bisect_right(seqs, self._seq) - 1, 0)]

    def __iter__(self) -> Iterator[str]:
        return iter(self._bindings)

    def __len__(self) -> int:
        return len(self._bindings)


def _name_bindings(bundle: RunBundle) -> dict[str, tuple[list[int], list[str | None]]]:
    """Return, for each name that the run binds, the `seq` and the path of each binding.

    The bindings of a name are in the order of `seq`. Two bindings on one event keep the
    order of the annotations.
    """
    seq_of = {event.event_id: event.seq for event in bundle.events}
    rows: list[tuple[int, str, str | None]] = []
    for annotation in bundle.annotations:
        if annotation.label != FILE_NAME_LABEL:
            continue
        where = f"annotation {FILE_NAME_LABEL!r} on {annotation.subject_id!r}"
        if annotation.subject_kind != SubjectKind.EVENT.value:
            raise ValueError(f"{where}: the subject must be an event")
        try:
            binding = _FileName.model_validate(annotation.value)
        except ValidationError as error:
            raise ValueError(f"{where}: {error}") from error
        if binding.path is not None and not binding.path.startswith("/"):
            raise ValueError(f"{where}: path must be absolute or null, got {binding.path!r}")
        rows.append((seq_of[annotation.subject_id], binding.name, binding.path))
    bindings: dict[str, tuple[list[int], list[str | None]]] = {}
    for seq, name, path in sorted(rows, key=lambda row: row[0]):
        seqs, paths = bindings.setdefault(name, ([], []))
        seqs.append(seq)
        paths.append(path)
    return bindings


def _is_change(kind: str, effect: str, outcome: str) -> bool:
    return (
        kind == ResourceKind.FILE.value
        and effect in CHANGE_EFFECTS
        and outcome == Outcome.APPLIED.value
    )


class _Changes:
    """The files that changed at or before the event at which the walk over a run stands.

    The walk goes through the events in the order of `seq`. A dependency pattern is asked
    for at every call of its program, so each pattern keeps the paths it has matched and
    looks only at the files that changed since it was last asked.
    """

    def __init__(self, recorded: Iterable[tuple[int, str]]) -> None:
        # Changes that footprints of the bundle record, latest first: `advance` takes
        # them from the end.
        self._ahead = sorted(recorded, reverse=True)
        self._changed: dict[str, None] = {}
        self._order: list[str] = []
        # Pattern resource -> how much of `_order` it has seen, and the paths that match.
        self._matches: dict[str, tuple[int, list[str]]] = {}

    def advance(self, seq: int) -> None:
        """Move to the event with this `seq`: its recorded changes and all earlier ones count."""
        while self._ahead and self._ahead[-1][0] <= seq:
            self.note(self._ahead.pop()[1])

    def note(self, resource: str) -> None:
        """Record a change at the event at which the walk stands."""
        if resource not in self._changed:
            self._changed[resource] = None
            self._order.append(resource)

    def has(self, resource: str) -> bool:
        return resource in self._changed

    def matching(self, pattern_resource: str) -> list[str]:
        """Return the paths of the changed files that the pattern resource matches."""
        seen, paths = self._matches.get(pattern_resource, (0, []))
        if seen < len(self._order):
            namespace = file_namespace(pattern_resource)
            pattern = file_path(pattern_resource)
            paths.extend(
                file_path(resource)
                for resource in self._order[seen:]
                if file_namespace(resource) == namespace
                and path_matches(pattern, file_path(resource))
            )
            self._matches[pattern_resource] = (len(self._order), paths)
        return paths
