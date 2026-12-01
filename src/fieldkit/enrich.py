"""Add inferred and declared footprints to a run from its shell commands.

Inferred footprints come from static analysis of each command. Declared footprints come
from the profile of a known program that a command runs (see `fieldkit.profiles`).
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections import ChainMap, defaultdict
from collections.abc import (
    Callable,
    Collection,
    Container,
    Iterable,
    Iterator,
    Mapping,
    Sequence,
)
from dataclasses import dataclass
from itertools import accumulate

from pydantic import Field, ValidationError

from fieldkit.footprint.commands import CONTENT_KEEPING_RULES, DIRECTORY_RULES, TREE_RULES
from fieldkit.footprint.inline_python import (
    import_shadowed_reason,
    module_of_entry,
    shadowed_modules,
)
from fieldkit.footprint.shell import (
    PathEffect,
    ShellAnalysis,
    analyse,
    change_reaches,
    changed_script_reason,
    exec_reason,
    pattern_start,
)
from fieldkit.model import (
    FILE_NAME_LABEL,
    OPAQUE_LABEL,
    OPAQUE_READS_LABEL,
    Annotation,
    Effect,
    Event,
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
# The run annotation that names the profiles and launchers an analysis was given.
PROFILES_LABEL = "shell.profiles"
CHANGE_EFFECTS = (Effect.WRITE.value, Effect.DELETE.value)
# The reason for a relative path of a command that starts where an earlier command of the same
# shell may have moved it (see `Actor.shell_cwd_carries_over`).
CWD_MAY_HAVE_CHANGED = "cwd-may-have-changed"
# The reason for a relative path in a run without a `Run.shell_cwd`.
CWD_UNKNOWN = "cwd-unknown"
# The reason for a command of a shell in which an earlier command may have started a session
# on another host or under another root (see `ShellAnalysis.leaves_the_system`).
SHELL_MAY_BE_ELSEWHERE = "shell-may-be-elsewhere"
# A start directory that `analyse` reads as unknown: it is not absolute.
_UNKNOWN_DIRECTORY = ""


def modified_program_reason(path: str) -> str:
    """Reason for a program with a profile whose file changed earlier in the run."""
    return f"exec-modified:{path}"


def changed_dependency_reason(path: str) -> str:
    """Reason for a profiled program that depends on a file that changed earlier in the run."""
    return f"exec-depends-on-changed:{path}"


NO_PROFILES = ProfileSet()


def profile_names(profiles: ProfileSet) -> frozenset[str]:
    """The names of the programs and launchers that a profile set declares."""
    return frozenset(
        [program.name for program in profiles.programs]
        + [launcher.name for launcher in profiles.launchers]
    )


def analysed_profile_names(bundle: RunBundle) -> frozenset[str]:
    """The names of the profiles and launchers that the analysis of the bundle was given.

    A bundle analysed before the analysis named them in a `PROFILES_LABEL` annotation gives
    the profiles that declared one of its footprints; a launcher it was given is then not
    found.
    """
    named = [
        annotation.value
        for annotation in bundle.annotations
        if annotation.label == PROFILES_LABEL and annotation.source == EXTRACTOR
    ]
    if named:
        return frozenset(name for names in named for name in names)
    return frozenset(
        footprint.detail["profile"]
        for footprint in bundle.footprints
        if footprint.extractor == PROFILE_EXTRACTOR
    )


def without_shell_analysis(bundle: RunBundle) -> RunBundle:
    """Return the bundle without the records that `infer_shell_footprints` added.

    These are the footprints of the extractors `EXTRACTOR` and `PROFILE_EXTRACTOR` and the
    annotations of the source `EXTRACTOR`. What is left is the bundle that the adapter gave,
    so the analysis can run on it again, with a newer analyser or other profiles.
    """
    return bundle.model_copy(
        update={
            "footprints": tuple(
                footprint
                for footprint in bundle.footprints
                if footprint.extractor not in (EXTRACTOR, PROFILE_EXTRACTOR)
            ),
            "annotations": tuple(
                annotation for annotation in bundle.annotations if annotation.source != EXTRACTOR
            ),
        }
    )


def infer_shell_footprints(bundle: RunBundle, profiles: ProfileSet = NO_PROFILES) -> RunBundle:
    """Return the bundle with the footprints of its shell commands added.

    Each file effect that static analysis finds gives one inferred footprint. Its detail
    has the rule, and `makes_directory` when the rule only makes a directory
    (`DIRECTORY_RULES`). Of several rules with one effect on one path, the footprint keeps
    the first that can change content. A call of a declared launcher is read as a call of
    the command it starts. A call of a program with a profile gives one declared footprint
    per effect that the profile declares for the call. The reason `exec:<path>` of the
    program goes away when the profile explains every call of the program in the event. A
    call that it does not explain puts its own reason in that place. An event whose command
    still has effects nobody can state gets a `shell.opaque` annotation that lists the
    reasons. When some of them stand only for reads (see `fieldkit.footprint.scope`), the
    event also gets a `shell.opaque-reads` annotation that lists those, in the same order.
    Every other reason, and each reason that this function adds, can stand for a change. An
    event whose reasons all stand for reads changed no file beyond its footprints. Without a
    `shell.opaque-reads` annotation, as in a store analysed before it existed, every reason
    counts as one that can stand for a change (see `hidden_changes`). When the analysis is
    given profiles, the run gets a `shell.profiles` annotation
    with the names of its programs and launchers, so a later analysis of the stored run can
    tell when one is missing (`fieldkit reanalyse`).

    A file counts as changed when a footprint of the bundle, or an inferred footprint on
    a plain path, wrote or deleted it at or before the event. An inferred change through
    a pattern is not counted.

    A Python run looks for a module first in one directory of the run (see
    `fieldkit.footprint.inline_python`). The event has the reason
    `python:import-shadowed:<name>` when a file changed, at or before the event, that
    Python can load from that directory as a module of the standard library or as a module
    that the source imports. A change that keeps the content of the file, as `touch` does,
    is not counted, and a change of the directory as a whole is not counted.

    The walk follows the content of each file that a command wrote in full with a text
    that the command spells out (see `fieldkit.footprint.shell`). A later command that runs
    such a file is analysed with that content, also when another actor wrote the file. A
    file has the content of its last change. Every other known change makes the content
    unknown: a change that a footprint of the bundle records, an inferred change, a declared
    change, also through a pattern or a directory that reaches the file. An opaque event with
    a reason that can stand for a change can have changed every file that its actor can
    reach, and the log cannot say; an event whose reasons all stand for reads changed none.
    A file that runs after such an event is still analysed with the content that is known,
    and the event
    of the run has the reason `script-may-have-changed:<path>`. The reason `exec:<path>` of
    a program that its profile explains in full is not such a doubt, unless a change that
    the profile declares reaches the file. The contents live only during this call: no
    footprint or annotation holds one.

    A command starts in its `Event.shell_cwd`, the directory that the log records for it.
    Without one, it starts in `Run.shell_cwd`. Without either, the start directory is
    unknown, and each relative path gives the reason `CWD_UNKNOWN`. When the shell of an
    actor keeps its directory from one command to the next (`Actor.shell_cwd_carries_over`),
    a shell is the actor with one `Event.shell_session`. Each event of a shell after one that
    may have changed the directory (see `ShellAnalysis.changes_directory`) starts in an
    unknown directory: a relative path in it gives the reason `CWD_MAY_HAVE_CHANGED`. The
    new directory is never guessed, also when the command named it. The shell stays in an
    unknown directory, also after a command that names an absolute directory (it can fail),
    until an event of the shell has an `Event.shell_cwd`. That event starts in its recorded
    directory. When it does not change the directory either, the later events of the shell
    without a recorded directory start there too, until the next event that may change it.
    After an event that may have started a session on another host or under another root
    (`ShellAnalysis.leaves_the_system`: `ssh host`, `chroot DIR`), each later event of the
    shell without a recorded directory has the one reason `SHELL_MAY_BE_ELSEWHERE` and no
    inferred footprint: no path of it is known to be local. A recorded directory ends this,
    because an adapter records one only from the harness or from a prompt form of the harness.

    The walk takes `seq` as the order of the events. `seq` is exact between the events of
    one actor. Between two actors only the time spans say which event came first (see
    `fieldkit.model.Event`). So a pass after the walk looks again at each run of a file
    with the content that an earlier event wrote. The content is certain only when the log
    settles that the write was the last thing before the run that can have changed the
    file. The write must have ended before the run began. Each other known change that
    reaches the file, and each event of an actor that can reach it with a reason that can
    stand for a change, must have ended
    before the write began or must have begun after the run ended. If not, the event of
    the run has the reason `script-may-have-changed:<path>`, and the effects of the known
    content stay. Such an event is an opaque event for the other runs. The analysis of
    its command took the content as certain, so each other content of an earlier event
    that it ran, and each content that it left behind, is in doubt too. A run in which an
    event has no time uses `seq` as its clock, as the transfer scan does (see
    `fieldkit.crossrun.flow`): it has no doubt of this kind.

    An annotation with the label `FILE_NAME_LABEL` on an event binds a name of the setup
    to a file. A profile can declare an effect through such a name. A name stands for the
    file of its last binding at or before the event, in the order of `seq`. A name that
    the run binds only later stands for its first binding: the clock of a setup is not
    always exact, and a name cannot be used before it exists.
    """
    run = bundle.run
    carries_over = {actor.actor_id for actor in bundle.actors if actor.shell_cwd_carries_over}
    # Where the next command of a shell, as (actor, session), that keeps its directory starts,
    # as a directory and the reason when it is unknown, once an earlier event of the shell
    # decided it: it may have moved, or the log recorded its directory.
    next_start: dict[tuple[str, str | None], tuple[str, str | None]] = {}
    # The shells that keep their directory and may now run on another host or root.
    elsewhere: set[tuple[str, str | None]] = set()
    footprints: list[Footprint] = []
    # `seq` of an event -> its opaque reasons, and those of them that stand only for reads.
    opaque: dict[int, list[str]] = {}
    opaque_reads: dict[int, set[str]] = {}
    known_runs: list[_KnownRun] = []
    launchers = tuple((launcher.path, launcher.runs) for launcher in profiles.launchers)
    bindings = _name_bindings(bundle)
    changes = _Changes(
        (row.seq, row.resource)
        for row in bundle.footprints
        if _is_change(row.resource_kind, row.effect, row.outcome)
    )
    seq_of = {event.event_id: event.seq for event in bundle.events}
    contents = _Contents(
        (seq_of[row.event_id], row.resource, bool(row.detail.get("is_glob")))
        for row in bundle.footprints
        if _is_change(row.resource_kind, row.effect, row.outcome)
    )

    for event in sorted(bundle.events, key=lambda item: item.seq):
        if event.command is None:
            continue
        changes.advance(event.seq)
        contents.advance(event.seq)
        namespaces = _reachable_namespaces(event.actor_id)
        shell = (event.actor_id, event.shell_session)
        if event.shell_cwd is None and shell in elsewhere:
            opaque[event.seq] = [SHELL_MAY_BE_ELSEWHERE]
            opaque_reads[event.seq] = set()
            # The command can still change what its actor reaches: a root is a directory.
            _follow_contents(
                contents,
                _NO_ANALYSIS,
                _NOTHING_EXPLAINED,
                seq=event.seq,
                actor_id=event.actor_id,
                shared_path_prefixes=run.shared_path_prefixes,
                hides_changes=True,
            )
            continue
        if event.shell_cwd is not None:
            cwd, cwd_reason = event.shell_cwd, None
        elif shell in next_start:
            cwd, cwd_reason = next_start[shell]
        elif run.shell_cwd is None:
            cwd, cwd_reason = _UNKNOWN_DIRECTORY, CWD_UNKNOWN
        else:
            cwd, cwd_reason = run.shell_cwd, None
        analysis = analyse(
            event.command,
            cwd=cwd,
            cwd_reason=cwd_reason,
            launchers=launchers,
            files=contents.known(namespaces),
            changed=contents.doubted(namespaces),
        )
        if event.actor_id in carries_over:
            if analysis.leaves_the_system:
                elsewhere.add(shell)
            else:
                elsewhere.discard(shell)
            if analysis.changes_directory:
                next_start[shell] = _UNKNOWN_DIRECTORY, CWD_MAY_HAVE_CHANGED
            elif event.shell_cwd is not None:
                next_start[shell] = event.shell_cwd, None
        for path in analysis.given_runs:
            resource, _ = file_resource(path, event.actor_id, run.shared_path_prefixes)
            known_runs.append(_KnownRun(event.seq, path, resource, contents.written_at(resource)))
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

        for path_effect in _one_effect_per_path(analysis.effects):
            resource, scope = file_resource(
                path_effect.path, event.actor_id, run.shared_path_prefixes
            )
            inferred: dict[str, object] = {"rule": path_effect.rule, "is_glob": path_effect.is_glob}
            if path_effect.rule in DIRECTORY_RULES:
                inferred["makes_directory"] = True
            add(resource, ResourceKind.FILE, scope, path_effect.effect, inferred)
        for path_effect in analysis.effects:
            if not path_effect.is_glob and path_effect.effect in CHANGE_EFFECTS:
                resource, _ = file_resource(
                    path_effect.path, event.actor_id, run.shared_path_prefixes
                )
                changes.note(resource, keeps_content=path_effect.rule in CONTENT_KEEPING_RULES)
        for host in analysis.hosts:
            add(network_resource(host), ResourceKind.NETWORK, Scope.EXTERNAL, Effect.SEND, {})

        reasons = list(analysis.opaque)
        # The reasons that stand only for reads. Each reason that the walk puts in place is of
        # a family that the analysis never gives as a read (`exec-modified:`, a reason of a
        # profile, `python:import-shadowed:`), so it can stand for a change.
        reads = set(analysis.opaque_reads)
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

        for directory, imported in analysis.module_directories.items():
            for found in changes.modules(namespaces, directory):
                reasons.extend(map(import_shadowed_reason, shadowed_modules(found, imported)))
        explained = _Explained(frozenset(explained_reasons), tuple(declared_changes))
        reasons = _without_explained_doubts(reasons, analysis, explained)
        _follow_contents(
            contents,
            analysis,
            explained,
            seq=event.seq,
            actor_id=event.actor_id,
            shared_path_prefixes=run.shared_path_prefixes,
            hides_changes=any(reason not in reads for reason in reasons),
        )
        if reasons:
            opaque[event.seq] = reasons
            opaque_reads[event.seq] = reads & set(reasons)

    counted_changes = contents.finish()
    moments = _moments(bundle.events)
    if moments is not None:
        hiding = {
            seq: [reason for reason in reasons if reason not in opaque_reads[seq]]
            for seq, reasons in opaque.items()
        }
        hiding = {seq: reasons for seq, reasons in hiding.items() if reasons}
        for doubted in _runs_in_doubt_between_actors(known_runs, counted_changes, hiding, moments):
            opaque.setdefault(doubted.seq, []).append(changed_script_reason(doubted.path))
    event_ids = {seq: event_id for event_id, seq in seq_of.items()}
    annotations: list[Annotation] = []
    for seq, reasons in sorted(opaque.items()):
        annotations.append(
            Annotation(
                run_id=run.run_id,
                subject_kind=SubjectKind.EVENT,
                subject_id=event_ids[seq],
                label=OPAQUE_LABEL,
                value=reasons,
                source=EXTRACTOR,
            )
        )
        reads_only = [reason for reason in reasons if reason in opaque_reads.get(seq, ())]
        if reads_only:
            annotations.append(
                Annotation(
                    run_id=run.run_id,
                    subject_kind=SubjectKind.EVENT,
                    subject_id=event_ids[seq],
                    label=OPAQUE_READS_LABEL,
                    value=reads_only,
                    source=EXTRACTOR,
                )
            )
    given_profiles = profile_names(profiles)
    if given_profiles:
        annotations.append(
            Annotation(
                run_id=run.run_id,
                subject_kind=SubjectKind.RUN,
                subject_id=run.run_id,
                label=PROFILES_LABEL,
                value=sorted(given_profiles),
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


def _one_effect_per_path(effects: Iterable[PathEffect]) -> list[PathEffect]:
    """Return one effect for each path and kind of effect, in the order of the first.

    When several rules give the same effect on a path, the one kept is the first tree rule
    (`TREE_RULES`), else the first rule that can change content. Check V1 lets only a tree
    rule explain a change below its path (see `fieldkit.checks.extraction`), so neither
    `echo x > out` nor `mkdir out` may hide the `cp -r src out` after it.
    """
    kept: dict[tuple[str, Effect], PathEffect] = {}
    for effect in effects:
        key = (effect.path, effect.effect)
        held = kept.get(key)
        if held is None or _reach(effect.rule) > _reach(held.rule):
            kept[key] = effect
    return list(kept.values())


def _reach(rule: str) -> int:
    """Rank a rule by what its change can reach: the paths below, the content, or neither."""
    if rule in TREE_RULES:
        return 2
    return 0 if rule in CONTENT_KEEPING_RULES else 1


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


# The analysis and the explanation of a command that the walk does not analyse.
_NO_ANALYSIS = ShellAnalysis(effects=(), opaque=(SHELL_MAY_BE_ELSEWHERE,), hosts=())
_NOTHING_EXPLAINED = _Explained(frozenset(), ())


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
    hides_changes: bool,
) -> None:
    """Bring the known contents to the state after one event.

    The steps go from what is certain to what is new: every known change makes its files
    unknown, then an event with a reason that can stand for a change (`hides_changes`)
    puts the files that its actor can reach in doubt, then each file that the command left
    behind has its new content.
    """

    namespaces = _reachable_namespaces(actor_id)
    for effect in analysis.effects:
        if effect.effect in CHANGE_EFFECTS and effect.rule not in CONTENT_KEEPING_RULES:
            contents.forget(namespaces, effect.path, effect.is_glob, seq)
    contents.forget_recorded_at(seq)
    for changed, is_pattern in {
        (changed, is_pattern) for _, changed, is_pattern in explained.changes
    }:
        contents.forget(namespaces, changed, is_pattern, seq)
    if hides_changes:
        for namespace in namespaces:
            contents.doubt(namespace)
    for path, written in analysis.files.items():
        # A declared change of a program that ran after the write is a later change.
        if not explained.changes_file(path, written.doubts):
            resource, _ = file_resource(path, actor_id, shared_path_prefixes)
            is_doubted = explained.leaves_doubt(path, written.doubts)
            contents.write(resource, written.text, is_doubted=is_doubted, seq=seq)


@dataclass(frozen=True, slots=True)
class _Change:
    """A write or delete that the walk counted: its event, and the place that it names."""

    seq: int
    namespaces: tuple[str, ...]
    changed: str
    is_pattern: bool


@dataclass(frozen=True, slots=True)
class _KnownRun:
    """A run of a file with a content that the walk knew.

    `seq` is the event of the run. `written_at` is the event that gave the file the content.
    """

    seq: int
    path: str
    resource: str
    written_at: int


@dataclass(frozen=True, slots=True)
class _Moment:
    """When one event ran: its place in the log, its actor, and its time span in seconds."""

    seq: int
    actor_id: str
    start: float
    end: float

    def is_before(self, other: _Moment) -> bool:
        """True when the log settles that this event ended before the other one began.

        `seq` is exact between the events of one actor. Between two actors only the time
        spans say.
        """
        if self.actor_id == other.actor_id:
            return self.seq < other.seq
        return self.end < other.start


def _moments(events: Iterable[Event]) -> dict[int, _Moment] | None:
    """Return `seq` -> moment for the events of a run, or None when an event has no time."""
    moments: dict[int, _Moment] = {}
    for event in events:
        if event.ts is None:
            return None
        time = event.ts.timestamp()
        moments[event.seq] = _Moment(
            event.seq, event.actor_id, time - event.ts_error_s, time + event.ts_error_s
        )
    return moments


def _runs_in_doubt_between_actors(
    runs: Sequence[_KnownRun],
    changes: Iterable[_Change],
    opaque: Mapping[int, Container[str]],
    moments: Mapping[int, _Moment],
) -> list[_KnownRun]:
    """Return the runs of which the order between actors does not settle the content.

    `opaque` gives the reasons of each event that was opaque after the walk. A run that
    has its reason already is not returned. See `infer_shell_footprints` for the rule.
    """
    waiting = [
        run for run in runs if changed_script_reason(run.path) not in opaque.get(run.seq, ())
    ]
    doubted: list[_KnownRun] = []

    def doubt_where(is_in_doubt: Callable[[_KnownRun], bool]) -> frozenset[int]:
        """Move the waiting runs that are in doubt to `doubted`. Return their events."""
        nonlocal waiting
        found = [run for run in waiting if is_in_doubt(run)]
        taken = set(found)
        waiting = [run for run in waiting if run not in taken]
        doubted.extend(found)
        return frozenset(run.seq for run in found)

    changes_by_file = _ChangesByFile(changes)
    changes_of: dict[str, _Between] = {}

    def has_unsettled_change(run: _KnownRun) -> bool:
        if run.resource not in changes_of:
            changes_of[run.resource] = _Between(
                moments[seq] for seq in changes_by_file.reaching(run.resource)
            )
        write, at = moments[run.written_at], moments[run.seq]
        return not write.is_before(at) or changes_of[run.resource].has_one(write, at)

    def has_unsettled_event(
        events: Collection[int], *, also_inside: bool
    ) -> Callable[[_KnownRun], bool]:
        """Return the test for an opaque event among `events` that the log does not settle.

        With `also_inside`, a run is in doubt too when its own event or the event of its
        write is among them: the analysis of that command took a content as certain that
        is now in doubt, so the order inside the command says nothing.
        """
        between = _Between(moments[seq] for seq in events)

        def is_in_doubt(run: _KnownRun) -> bool:
            if also_inside and (run.seq in events or run.written_at in events):
                return True
            at = moments[run.seq]
            # An opaque event can change the files that its actor can reach.
            is_shared = file_namespace(run.resource) == _SHARED_NAMESPACE
            return between.has_one(
                moments[run.written_at], at, of_actor=None if is_shared else at.actor_id
            )

        return is_in_doubt

    events = doubt_where(has_unsettled_change)
    events |= doubt_where(has_unsettled_event(opaque.keys(), also_inside=False))
    while events:
        # An event with a run that is in doubt is an opaque event for the other runs.
        events = doubt_where(has_unsettled_event(events, also_inside=True))
    return doubted


class _ChangesByFile:
    """The changes that the walk counted, in a form that gives those that reach one file."""

    def __init__(self, changes: Iterable[_Change]) -> None:
        # (namespace, file or directory) -> the events that changed it.
        self._plain: dict[tuple[str, str], list[int]] = defaultdict(list)
        # (namespace, directory) -> the patterns of which every match is below the
        # directory, each with its events.
        self._patterns: dict[tuple[str, str], dict[str, list[int]]] = defaultdict(
            lambda: defaultdict(list)
        )
        for change in changes:
            for namespace in dict.fromkeys(change.namespaces):
                if change.is_pattern:
                    directory = pattern_start(change.changed).rpartition("/")[0]
                    self._patterns[namespace, directory][change.changed].append(change.seq)
                else:
                    self._plain[namespace, change.changed.rstrip("/")].append(change.seq)

    def reaching(self, resource: str) -> list[int]:
        """Return the `seq` of each event with a change that reaches the file."""
        namespace, path = file_namespace(resource), file_path(resource)
        seqs = list(self._plain.get((namespace, path), ()))
        for directory in _directories_above(path):
            seqs.extend(self._plain.get((namespace, directory), ()))
            for pattern, events in self._patterns.get((namespace, directory), {}).items():
                if change_reaches(pattern, True, path):
                    seqs.extend(events)
        return seqs


class _Between:
    """Answers whether one of some events can lie between a write and a run of its content.

    An event lies outside when the log settles that it ended before the write began, or
    that it began after the run ended (see `_Moment.is_before`). The events of the write
    and of the run themselves are never counted: the analysis of a command follows the
    order inside it.
    """

    def __init__(self, moments: Iterable[_Moment]) -> None:
        by_actor: dict[str, set[_Moment]] = defaultdict(set)
        for moment in moments:
            by_actor[moment.actor_id].add(moment)
        self._actors = {actor: _EventsOfActor(events) for actor, events in by_actor.items()}

    def has_one(self, write: _Moment, run: _Moment, *, of_actor: str | None = None) -> bool:
        """True when one of the events can lie between. `of_actor` limits them to one actor."""
        if of_actor is not None:
            events = self._actors.get(of_actor)
            return events is not None and events.has_one_between(of_actor, write, run)
        return any(
            events.has_one_between(actor, write, run) for actor, events in self._actors.items()
        )


class _EventsOfActor:
    """Some events of one actor, in the forms that the question of `_Between` needs."""

    def __init__(self, moments: Iterable[_Moment]) -> None:
        ordered = sorted(moments, key=lambda moment: moment.seq)
        starts = [moment.start for moment in ordered]
        ends = [moment.end for moment in ordered]
        self._seqs = [moment.seq for moment in ordered]
        self._spans = list(zip(starts, ends, strict=True))
        # For each position in the order of `seq`: the latest end of the events up to it,
        # and the earliest start of the events from it on.
        self._latest_end = list(accumulate(ends, max))
        self._earliest_start = list(accumulate(reversed(starts), min))
        self._earliest_start.reverse()
        self._starts = sorted(starts)
        self._ends = sorted(ends)

    def has_one_between(self, actor_id: str, write: _Moment, run: _Moment) -> bool:
        # The events of the actor after the write and before the run, in the order of `seq`.
        after_write = bisect_right(self._seqs, write.seq)
        before_run = bisect_left(self._seqs, run.seq)
        is_writer = actor_id == write.actor_id
        is_runner = actor_id == run.actor_id
        if is_writer and is_runner:
            return after_write < before_run
        if is_writer:
            return after_write < len(self._seqs) and self._earliest_start[after_write] <= run.end
        if is_runner:
            return before_run > 0 and self._latest_end[before_run - 1] >= write.start
        if write.start <= run.end:
            # Each event that ended before the write began is among the events that began
            # before the run ended.
            return bisect_right(self._starts, run.end) > bisect_left(self._ends, write.start)
        return any(start <= run.end and end >= write.start for start, end in self._spans)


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
        # Changed resource -> whether a change can have given the file another content.
        self._changed: dict[str, bool] = {}
        self._order: list[str] = []
        # Pattern resource -> how much of `_order` it has seen, and the paths that match.
        self._matches: dict[str, tuple[int, list[str]]] = {}
        # (namespace, directory) -> the modules that Python can load from the entries of
        # the directory at or below which a file has another content. The directory None
        # has those of every directory of the namespace.
        self._modules: dict[tuple[str, str | None], set[str]] = {}

    def advance(self, seq: int) -> None:
        """Move to the event with this `seq`: its recorded changes and all earlier ones count."""
        while self._ahead and self._ahead[-1][0] <= seq:
            self.note(self._ahead.pop()[1])

    def note(self, resource: str, *, keeps_content: bool = False) -> None:
        """Record a change at the event at which the walk stands.

        `keeps_content` is true for a change that gives a file no other content, as `touch`
        and `mkdir` do. Such a change gives Python no module to load.
        """
        if resource not in self._changed:
            self._changed[resource] = False
            self._order.append(resource)
        if keeps_content or self._changed[resource]:
            return
        self._changed[resource] = True
        namespace = file_namespace(resource)
        names = file_path(resource).split("/")
        for depth in range(1, len(names)):
            module = module_of_entry(names[depth])
            if module:
                directory = "/".join(names[:depth])
                self._modules.setdefault((namespace, directory), set()).add(module)
                self._modules.setdefault((namespace, None), set()).add(module)

    def has(self, resource: str) -> bool:
        return resource in self._changed

    def modules(self, namespaces: Sequence[str], directory: str | None) -> list[set[str]]:
        """Return the modules that Python can load from the changed entries of a directory.

        `namespaces` are those of the actor that looks, and the result has one set for each
        of them that has such an entry. A directory of None stands for a directory that is
        not known: every directory counts.
        """
        place = None if directory is None else directory.rstrip("/")
        return [
            self._modules[namespace, place]
            for namespace in namespaces
            if (namespace, place) in self._modules
        ]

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
        # Every change that the walk counted so far, for the pass after the walk.
        self._changes: list[_Change] = []

    def advance(self, seq: int) -> None:
        """Move to the event with this `seq`: the recorded changes of earlier events count."""
        self._forget_recorded(lambda recorded_seq: recorded_seq < seq)

    def forget_recorded_at(self, seq: int) -> None:
        """Count the changes that the bundle records for the event with this `seq`."""
        self._forget_recorded(lambda recorded_seq: recorded_seq == seq)

    def finish(self) -> list[_Change]:
        """End the walk. Return every change of the run that the walk counts."""
        self._forget_recorded(lambda _: True)
        return self._changes

    def _forget_recorded(self, is_due: Callable[[int], bool]) -> None:
        while self._ahead and is_due(self._ahead[-1][0]):
            seq, resource, is_pattern = self._ahead.pop()
            namespaces = (file_namespace(resource), _SHARED_NAMESPACE)
            self.forget(namespaces, file_path(resource), is_pattern, seq)

    def known(self, namespaces: Sequence[str]) -> Mapping[str, str]:
        """Return path -> text for the files of these namespaces. No path is in two of them."""
        found = [space.texts for space in self._filled(namespaces)]
        return found[0] if len(found) == 1 else ChainMap(*found)

    def doubted(self, namespaces: Sequence[str]) -> Container[str]:
        """Return the paths of these namespaces whose file may have changed."""
        return _Doubted(self._filled(namespaces))

    def forget(self, namespaces: Sequence[str], changed: str, is_pattern: bool, seq: int) -> None:
        """The event `seq` wrote or deleted `changed`: the files it reaches have an unknown content.

        `namespaces` are those that the change can reach: the one of its path and the
        shared one, because a directory such as `/` is above every shared file.
        """
        self._changes.append(_Change(seq, tuple(namespaces), changed, is_pattern))
        for name in namespaces:
            space = self._spaces.get(name)
            if space is not None:
                space.forget(changed, is_pattern)

    def doubt(self, namespace: str) -> None:
        """An opaque event of an actor that can reach this namespace ran."""
        if namespace in self._spaces:
            self._spaces[namespace].opaque_events += 1

    def write(self, resource: str, text: str, *, is_doubted: bool, seq: int) -> None:
        """The event `seq` left the file with this text."""
        space = self._spaces.setdefault(file_namespace(resource), _Namespace())
        space.write(file_path(resource), text, is_doubted=is_doubted, seq=seq)

    def written_at(self, resource: str) -> int:
        """Return the `seq` of the event that gave a known file its content."""
        return self._spaces[file_namespace(resource)].written_at[file_path(resource)]

    def _filled(self, namespaces: Sequence[str]) -> list[_Namespace]:
        spaces = [self._spaces.get(name) for name in namespaces]
        return [space for space in spaces if space is not None and space.texts]


class _Namespace:
    """The known contents of the files of one namespace."""

    def __init__(self) -> None:
        self.texts: dict[str, str] = {}
        # Path -> the `seq` of the event that wrote the text.
        self.written_at: dict[str, int] = {}
        # The number of opaque events that could reach the namespace so far.
        self.opaque_events = 0
        # Path -> the value of `opaque_events` up to which the content is not in doubt.
        self._sure_until: dict[str, int] = {}
        # Directory -> the known paths below it, at any depth.
        self._below: dict[str, set[str]] = {}

    def is_doubted(self, path: str) -> bool:
        return self._sure_until.get(path, self.opaque_events) < self.opaque_events

    def write(self, path: str, text: str, *, is_doubted: bool, seq: int) -> None:
        if path not in self.texts:
            for directory in _directories_above(path):
                self._below.setdefault(directory, set()).add(path)
        self.texts[path] = text
        self.written_at[path] = seq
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
                del self.written_at[path]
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
