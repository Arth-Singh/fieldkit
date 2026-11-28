"""Add inferred and declared footprints to a run from its shell commands.

Inferred footprints come from static analysis of each command. Declared footprints come
from the profile of a known program that a command runs (see `fieldkit.profiles`).
"""

from __future__ import annotations

from bisect import bisect_right
from collections import ChainMap
from collections.abc import Callable, Container, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass

from pydantic import Field, ValidationError

from fieldkit.footprint.commands import CONTENT_KEEPING_RULES
from fieldkit.footprint.shell import (
    ShellAnalysis,
    analyse,
    change_reaches,
    changed_script_reason,
    exec_reason,
    pattern_start,
)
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
    private_file_resource,
    shared_file_resource,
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

    The walk follows the content of each file that a command wrote in full with a text
    that the command spells out (see `fieldkit.footprint.shell`). A later command that runs
    such a file is analysed with that content, also when another actor wrote the file. A
    file has the content of its last change. Every other known change makes the content
    unknown: a change that a footprint of the bundle records, an inferred change, a declared
    change, also through a pattern or a directory that reaches the file. An opaque event can
    have changed every file that its actor can reach, and the log cannot say. A file that
    runs after such an event is still analysed with the content that is known, and the event
    of the run has the reason `script-may-have-changed:<path>`. The reason `exec:<path>` of
    a program that its profile explains in full is not such a doubt, unless a change that
    the profile declares reaches the file. The contents live only during this call: no
    footprint or annotation holds one.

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
    contents = _Contents(
        (row.seq, row.resource, bool(row.detail.get("is_glob")))
        for row in bundle.footprints
        if _is_change(row.resource_kind, row.effect, row.outcome)
    )

    for event in sorted(bundle.events, key=lambda item: item.seq):
        if event.command is None:
            continue
        changes.advance(event.seq)
        contents.advance(event.seq)
        namespaces = _reachable_namespaces(event.actor_id)
        analysis = analyse(
            event.command,
            cwd=cwd,
            launchers=launchers,
            files=contents.known(namespaces),
            changed=contents.doubted(namespaces),
        )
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
        # The reasons `exec:<path>` that a profile takes away in full, and the changes
        # that the profiles declare, each with the reason of its program.
        explained_reasons: set[str] = set()
        declared_changes: list[tuple[str, str, bool]] = []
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
                    if declared.effect in CHANGE_EFFECTS:
                        declared_changes.append(
                            (exec_reason(program), declared.path, declared.is_glob)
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
            if not unexplained and not changed:
                explained_reasons.add(exec_reason(program))

        explained = _Explained(frozenset(explained_reasons), tuple(declared_changes))
        reasons = _without_explained_doubts(reasons, analysis, explained)
        _follow_contents(
            contents,
            analysis,
            explained,
            seq=event.seq,
            actor_id=event.actor_id,
            shared_path_prefixes=run.shared_path_prefixes,
            is_opaque=bool(reasons),
        )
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


_SHARED_NAMESPACE = file_namespace(shared_file_resource("/"))


def _reachable_namespaces(actor_id: str) -> tuple[str, str]:
    """Return the namespaces of the files an actor can reach: its own and the shared one."""
    return (file_namespace(private_file_resource(actor_id, "/")), _SHARED_NAMESPACE)


@dataclass(frozen=True)
class _Explained:
    """What the profiles say about the programs of one event.

    `reasons` are the reasons `exec:<path>` that a profile takes away in full. `changes`
    are the writes and deletes that the profiles declare: the reason of the program, the
    path or pattern, and whether it is a pattern.
    """

    reasons: frozenset[str]
    changes: tuple[tuple[str, str, bool], ...]

    def leaves_doubt(self, path: str, causes: Iterable[str]) -> bool:
        """True when one of these opaque reasons can stand for a change of the file.

        A reason that a profile takes away cannot, unless a change that the profile
        declares for the program reaches the file.
        """
        return any(
            cause not in self.reasons or self.changes_file(path, (cause,)) for cause in causes
        )

    def changes_file(self, path: str, causes: Container[str]) -> bool:
        """True when a program with one of these reasons has a declared change of the file."""
        return any(
            reason in causes and change_reaches(changed, is_pattern, path)
            for reason, changed, is_pattern in self.changes
        )


def _without_explained_doubts(
    reasons: Sequence[str], analysis: ShellAnalysis, explained: _Explained
) -> list[str]:
    """Return the reasons of an event, each one time, without the doubts that are explained.

    A reason `script-may-have-changed:<path>` goes away when a profile explains every
    opaque reason between the write of the file and each of its runs.
    """
    is_doubted: dict[str, bool] = {}
    for doubt in analysis.doubts:
        is_real = explained.leaves_doubt(doubt.path, doubt.reasons)
        is_doubted[doubt.path] = is_doubted.get(doubt.path, False) or is_real
    gone = {changed_script_reason(path) for path, is_real in is_doubted.items() if not is_real}
    return [reason for reason in dict.fromkeys(reasons) if reason not in gone]


def _follow_contents(
    contents: _Contents,
    analysis: ShellAnalysis,
    explained: _Explained,
    *,
    seq: int,
    actor_id: str,
    shared_path_prefixes: tuple[str, ...],
    is_opaque: bool,
) -> None:
    """Bring the known contents to the state after one event.

    The steps go from what is certain to what is new: every known change makes its files
    unknown, then an opaque event puts the files that its actor can reach in doubt, then
    each file that the command left behind has its new content.
    """

    namespaces = _reachable_namespaces(actor_id)
    for effect in analysis.effects:
        if effect.effect in CHANGE_EFFECTS and effect.rule not in CONTENT_KEEPING_RULES:
            contents.forget(namespaces, effect.path, effect.is_glob)
    contents.forget_recorded_at(seq)
    for changed, is_pattern in {
        (changed, is_pattern) for _, changed, is_pattern in explained.changes
    }:
        contents.forget(namespaces, changed, is_pattern)
    if is_opaque:
        for namespace in namespaces:
            contents.doubt(namespace)
    for path, written in analysis.files.items():
        # A declared change of a program that ran after the write is a later change.
        if not explained.changes_file(path, written.doubts):
            resource, _ = file_resource(path, actor_id, shared_path_prefixes)
            is_doubted = explained.leaves_doubt(path, written.doubts)
            contents.write(resource, written.text, is_doubted=is_doubted)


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


class _Contents:
    """The files whose content is known at the event at which the walk over a run stands.

    Each namespace of files has its own contents: the files of one actor, and the files
    that all actors share. A content is in doubt when an opaque event of an actor that can
    reach the file came after the write. A run can write thousands of files, so a change
    looks only at the known files below the directory that it names.
    """

    def __init__(self, recorded: Iterable[tuple[int, str, bool]]) -> None:
        # Changes that footprints of the bundle record, latest first: the `seq` of the
        # event, the resource, and whether it is a pattern.
        self._ahead = sorted(recorded, reverse=True)
        self._spaces: dict[str, _Namespace] = {}

    def advance(self, seq: int) -> None:
        """Move to the event with this `seq`: the recorded changes of earlier events count."""
        self._forget_recorded(lambda recorded_seq: recorded_seq < seq)

    def forget_recorded_at(self, seq: int) -> None:
        """Count the changes that the bundle records for the event with this `seq`."""
        self._forget_recorded(lambda recorded_seq: recorded_seq == seq)

    def _forget_recorded(self, is_due: Callable[[int], bool]) -> None:
        while self._ahead and is_due(self._ahead[-1][0]):
            _, resource, is_pattern = self._ahead.pop()
            namespaces = (file_namespace(resource), _SHARED_NAMESPACE)
            self.forget(namespaces, file_path(resource), is_pattern)

    def known(self, namespaces: Sequence[str]) -> Mapping[str, str]:
        """Return path -> text for the files of these namespaces. No path is in two of them."""
        found = [space.texts for space in self._filled(namespaces)]
        return found[0] if len(found) == 1 else ChainMap(*found)

    def doubted(self, namespaces: Sequence[str]) -> Container[str]:
        """Return the paths of these namespaces whose file may have changed."""
        return _Doubted(self._filled(namespaces))

    def forget(self, namespaces: Sequence[str], changed: str, is_pattern: bool) -> None:
        """A write or delete of `changed` ran: the files it reaches have an unknown content.

        `namespaces` are those that the change can reach: the one of its path and the
        shared one, because a directory such as `/` is above every shared file.
        """
        for name in namespaces:
            space = self._spaces.get(name)
            if space is not None:
                space.forget(changed, is_pattern)

    def doubt(self, namespace: str) -> None:
        """An opaque event of an actor that can reach this namespace ran."""
        if namespace in self._spaces:
            self._spaces[namespace].opaque_events += 1

    def write(self, resource: str, text: str, *, is_doubted: bool) -> None:
        space = self._spaces.setdefault(file_namespace(resource), _Namespace())
        space.write(file_path(resource), text, is_doubted=is_doubted)

    def _filled(self, namespaces: Sequence[str]) -> list[_Namespace]:
        spaces = [self._spaces.get(name) for name in namespaces]
        return [space for space in spaces if space is not None and space.texts]


class _Namespace:
    """The known contents of the files of one namespace."""

    def __init__(self) -> None:
        self.texts: dict[str, str] = {}
        # The number of opaque events that could reach the namespace so far.
        self.opaque_events = 0
        # Path -> the value of `opaque_events` up to which the content is not in doubt.
        self._sure_until: dict[str, int] = {}
        # Directory -> the known paths below it, at any depth.
        self._below: dict[str, set[str]] = {}

    def is_doubted(self, path: str) -> bool:
        return self._sure_until.get(path, self.opaque_events) < self.opaque_events

    def write(self, path: str, text: str, *, is_doubted: bool) -> None:
        if path not in self.texts:
            for directory in _directories_above(path):
                self._below.setdefault(directory, set()).add(path)
        self.texts[path] = text
        self._sure_until[path] = self.opaque_events - 1 if is_doubted else self.opaque_events

    def forget(self, changed: str, is_pattern: bool) -> None:
        """Forget each known file that a write or delete of `changed` reaches."""
        if is_pattern:
            # Every match is below the last directory that the start of the pattern names
            # in full.
            directory = pattern_start(changed).rpartition("/")[0]
            candidates = list(self._below.get(directory, ()))
        else:
            candidates = [changed, *self._below.get(changed.rstrip("/"), ())]
        for path in candidates:
            if path in self.texts and change_reaches(changed, is_pattern, path):
                del self.texts[path]
                del self._sure_until[path]
                for directory in _directories_above(path):
                    self._below[directory].discard(path)


class _Doubted(Container[str]):
    """The paths of some namespaces whose file may have changed since its content was set."""

    def __init__(self, spaces: Sequence[_Namespace]) -> None:
        self._spaces = spaces

    def __contains__(self, path: object) -> bool:
        return isinstance(path, str) and any(
            path in space.texts and space.is_doubted(path) for space in self._spaces
        )


def _directories_above(path: str) -> list[str]:
    """Return the directories above an absolute path: `` for the root, then `/a`, `/a/b`."""
    parts = path.split("/")
    return ["/".join(parts[:end]) for end in range(1, len(parts))]
