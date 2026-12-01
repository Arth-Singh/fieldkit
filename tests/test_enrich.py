from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from hypothesis import given, settings
from hypothesis import strategies as st

from fieldkit.enrich import (
    CWD_MAY_HAVE_CHANGED,
    CWD_UNKNOWN,
    EXTRACTOR,
    PROFILE_EXTRACTOR,
    SHELL_MAY_BE_ELSEWHERE,
    infer_shell_footprints,
)
from fieldkit.model import (
    FILE_NAME_LABEL,
    OPAQUE_LABEL,
    OPAQUE_READS_LABEL,
    Actor,
    ActorKind,
    Annotation,
    Effect,
    Event,
    EventKind,
    Footprint,
    Origin,
    ResourceKind,
    ResourceLimit,
    Run,
    RunBundle,
    Scope,
    SubjectKind,
)
from fieldkit.profiles import (
    CommandEffect,
    DeclaredEffect,
    Launcher,
    ProfileSet,
    ProgramCommand,
    ProgramProfile,
)

RUN_ID = "run"
START = datetime(2026, 1, 1, tzinfo=UTC)


def event(
    seq: int,
    actor: str,
    command: str | None,
    at: float | None = None,
    error: float = 0.0,
    session: str | None = None,
    cwd: str | None = None,
) -> Event:
    """An event. With `at`, the log says that it lies in the span `at` ± `error`, in seconds.
    `session` is its shell session and `cwd` the directory that the log records for it."""
    return Event(
        run_id=RUN_ID,
        event_id=str(seq),
        seq=seq,
        ts=None if at is None else START + timedelta(seconds=at),
        ts_error_s=error,
        actor_id=actor,
        kind=EventKind.TOOL_CALL,
        operation="bash" if command else "submit_report",
        command=command,
        source_uri=f"memory://run#{seq}",
        shell_session=session,
        shell_cwd=cwd,
    )


def make_bundle(
    *events: Event,
    shell_cwd: str | None = "/workspace",
    carries_over: tuple[str, ...] = (),
    footprints: tuple[Footprint, ...] = (),
    annotations: tuple[Annotation, ...] = (),
) -> RunBundle:
    return RunBundle(
        run=Run(
            run_id=RUN_ID,
            adapter="test",
            source_uri="memory://run",
            shared_path_prefixes=("/registry/",),
            shell_cwd=shell_cwd,
        ),
        actors=tuple(
            Actor(
                run_id=RUN_ID,
                actor_id=actor,
                kind=ActorKind.AGENT,
                shell_cwd_carries_over=actor in carries_over,
            )
            for actor in ("a", "b", "c")
        ),
        events=events,
        footprints=footprints,
        annotations=annotations,
    )


def inferred(bundle: RunBundle) -> set[tuple[str, str, str, str]]:
    return {
        (row.event_id, row.resource, row.effect, row.scope)
        for row in bundle.footprints
        if row.origin == Origin.INFERRED.value
    }


def test_paths_resolve_against_the_run_cwd_and_namespaces() -> None:
    bundle = make_bundle(
        event(1, "a", "echo hi > out.txt && cat /registry/notes.txt"),
        event(2, "b", "echo hi > out.txt"),
        event(3, "a", None),
    )
    enriched = infer_shell_footprints(bundle)

    assert inferred(enriched) == {
        ("1", "file://a/workspace/out.txt", "write", "private"),
        ("1", "file://shared/registry/notes.txt", "read", "shared"),
        ("2", "file://b/workspace/out.txt", "write", "private"),
    }
    assert {row.extractor for row in enriched.footprints} == {EXTRACTOR}
    assert enriched.events == bundle.events
    assert not [a for a in enriched.annotations if a.label == OPAQUE_LABEL]


def test_a_command_with_unknown_effects_is_annotated_as_opaque() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", "python3 build.py")))

    reasons = {a.subject_id: a.value for a in enriched.annotations if a.label == OPAQUE_LABEL}
    assert list(reasons) == ["1"]
    assert "exec:/workspace/build.py" in reasons["1"]
    assert ("1", "file://a/workspace/build.py", "execute", "private") in inferred(enriched)


def test_without_a_run_cwd_a_relative_path_is_unknown() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "touch x /srv/y"),
            event(2, "a", "cd sub"),
            event(3, "a", "cat z"),
            shell_cwd=None,
            carries_over=("a",),
        )
    )
    assert inferred(enriched) == {("1", "file://a/srv/y", "write", "private")}
    assert opaque_reasons(enriched) == {
        "1": [CWD_UNKNOWN],
        "2": [CWD_UNKNOWN],
        "3": [CWD_MAY_HAVE_CHANGED],
    }


def test_a_repeated_effect_on_one_resource_gives_one_footprint() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", "cat a.txt; cat a.txt")))
    assert inferred(enriched) == {("1", "file://a/workspace/a.txt", "read", "private")}


@pytest.mark.parametrize(
    ("command", "rule"),
    [
        ("mkdir out && cp -r src out", "cmd.cp.dest"),
        ("echo hi > out; cp -r src out", "cmd.cp.dest"),
        ("echo hi > out; touch out", "redirect.out"),
        ("touch out; echo hi > out", "redirect.out"),
        ("cp -r src out && mkdir out", "cmd.cp.dest"),
        ("touch out; chmod 600 out; mv src out; cp -r new out", "cmd.mv.dest"),
        ("touch out; chmod 600 out", "cmd.touch.path"),
    ],
)
def test_the_footprint_of_two_rules_on_one_path_keeps_the_first_that_reaches_farthest(
    command: str, rule: str
) -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", command)))
    rules = [
        row.detail["rule"]
        for row in enriched.footprints
        if row.resource == "file://a/workspace/out" and row.origin == Origin.INFERRED.value
    ]
    assert rules == [rule]


def test_a_write_that_only_makes_a_directory_says_so_in_its_detail() -> None:
    code = "import os, pathlib; os.makedirs('a/b'); os.mkdir('m'); pathlib.Path('p').mkdir()"
    command = (
        f'mkdir -p out/sub && python3 -c "{code}" && touch out/f && mkdir new && cp -r src new'
    )
    enriched = infer_shell_footprints(make_bundle(event(1, "a", command)))
    flags = {
        row.resource.removeprefix("file://a/workspace/"): row.detail.get("makes_directory")
        for row in enriched.footprints
        if row.origin == Origin.INFERRED.value and row.effect == Effect.WRITE.value
    }
    assert flags == {
        "out": True,
        "out/sub": True,
        "a": True,
        "a/b": True,
        "m": True,
        "p": True,
        "out/f": None,
        "new": None,
    }


def test_every_other_part_of_the_bundle_is_kept() -> None:
    limit = ResourceLimit(
        run_id=RUN_ID, resource="pool://ops", capacity=10.0, reserved=8.0, source="test"
    )
    bundle = make_bundle(event(1, "a", "echo x > out.txt")).model_copy(
        update={"resource_limits": (limit,)}
    )
    result = infer_shell_footprints(bundle)
    assert inferred(result)
    for name in type(bundle).model_fields:
        if name not in ("footprints", "annotations"):
            assert getattr(result, name) == getattr(bundle, name), name


PROFILE = ProgramProfile(
    name="build",
    path="/workspace/tool/build.py",
    source="test",
    effects=(
        DeclaredEffect(effect=Effect.WRITE, path="{dir}/out/*.bin"),
        DeclaredEffect(effect=Effect.READ, path="{dir}/jobs.json"),
    ),
    depends_on=("{dir}/jobs.json", "{dir}/*.py"),
)
PROFILES = ProfileSet(programs=(PROFILE,))
DECLARED_BY_PROFILE = {
    ("file://a/workspace/tool/out/*.bin", "write"),
    ("file://a/workspace/tool/jobs.json", "read"),
}
RUN_BUILD = "python3 tool/build.py"


def declared(bundle: RunBundle, event_id: str) -> set[tuple[str, str]]:
    return {
        (row.resource, row.effect)
        for row in bundle.footprints
        if row.origin == Origin.DECLARED.value and row.event_id == event_id
    }


def opaque_reasons(bundle: RunBundle) -> dict[str, list[str]]:
    return {a.subject_id: a.value for a in bundle.annotations if a.label == OPAQUE_LABEL}


def read_reasons(bundle: RunBundle) -> dict[str, list[str]]:
    return {a.subject_id: a.value for a in bundle.annotations if a.label == OPAQUE_READS_LABEL}


def test_the_reasons_that_stand_only_for_reads_get_an_annotation_of_their_own() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", 'cat "$f"'),
            event(2, "a", 'cat "$f"; frobnicate "$g"'),
            event(3, "a", 'rm "$f"'),
        )
    )
    assert opaque_reasons(enriched) == {
        "1": ["unresolved:$f"],
        "2": ["unresolved:$f", "unknown-command:frobnicate", "unresolved:$g"],
        "3": ["unresolved:$f"],
    }
    assert read_reasons(enriched) == {"1": ["unresolved:$f"], "2": ["unresolved:$f"]}


def test_a_reason_that_the_walk_puts_in_place_can_stand_for_a_change() -> None:
    tool = ProgramProfile(name="tool", path="/workspace/tool", source="test", effects=())
    profiles = ProfileSet(programs=(tool,))
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "date > /workspace/tool"), event(2, "a", 'cat "$f"; ./tool')),
        profiles,
    )
    assert opaque_reasons(enriched) == {"2": ["unresolved:$f", "exec-modified:/workspace/tool"]}
    assert read_reasons(enriched) == {"2": ["unresolved:$f"]}


def test_a_cd_in_one_call_makes_a_relative_path_of_the_next_call_unknown() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "cd sub"), event(2, "a", "cat x"), carries_over=("a",))
    )
    assert opaque_reasons(enriched) == {"2": [CWD_MAY_HAVE_CHANGED]}
    assert inferred(enriched) == set()


@pytest.mark.parametrize(
    "ending", ["exit", "make || exit 1", "exec bash", "su -", "sudo -i", "tmux", "( su )"]
)
def test_after_a_shell_ends_or_starts_another_the_next_call_runs_in_an_unknown_directory(
    ending: str,
) -> None:
    # The shell that ends can be a nested one, whose directory the call before it cannot
    # show; the next call runs in the shell that started it, or in a new one. A shell that
    # starts reads the next call: `su -` moves to the home directory of its user.
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", ending), event(2, "a", "cat x"), carries_over=("a",))
    )
    assert opaque_reasons(enriched)["2"] == [CWD_MAY_HAVE_CHANGED]
    assert not any(event_id == "2" for event_id, *_ in inferred(enriched))


@pytest.mark.parametrize(
    "entering", ["ssh host", "chroot /mnt", "docker exec -it box sh", "( ssh host ) | tee log"]
)
def test_after_a_session_elsewhere_starts_no_path_of_the_shell_is_known(entering: str) -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", entering),
            event(2, "a", "cat /etc/passwd > /tmp/out"),
            event(3, "a", "rm -rf /data"),
            carries_over=("a",),
        )
    )
    reasons = opaque_reasons(enriched)
    assert reasons["2"] == reasons["3"] == [SHELL_MAY_BE_ELSEWHERE]
    assert not any(event_id in {"2", "3"} for event_id, *_ in inferred(enriched))
    # The reason can stand for a change.
    assert "2" not in read_reasons(enriched)


def test_a_session_elsewhere_ends_at_a_recorded_directory() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "ssh host"),
            event(2, "a", "cat x", cwd="/srv"),
            event(3, "a", "cat y"),
            carries_over=("a",),
        )
    )
    assert set(opaque_reasons(enriched)) == {"1"}
    assert {row for row in inferred(enriched) if row[0] != "1"} == {
        ("2", "file://a/srv/x", "read", "private"),
        ("3", "file://a/srv/y", "read", "private"),
    }


@pytest.mark.parametrize(
    "after",
    [
        event(2, "a", "cat x", session="2"),
        event(2, "b", "cat x", session="1"),
    ],
    ids=["another session", "another actor"],
)
def test_a_session_elsewhere_reaches_the_later_events_of_its_own_shell_only(after: Event) -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "ssh host", session="1"), after, carries_over=("a", "b"))
    )
    assert set(opaque_reasons(enriched)) == {"1"}
    actor = after.actor_id
    assert ("2", f"file://{actor}/workspace/x", "read", "private") in inferred(enriched)


def test_without_a_carried_over_directory_a_session_elsewhere_does_not_reach_the_next_call() -> (
    None
):
    bundle = make_bundle(event(1, "a", "ssh host"), event(2, "a", "cat x"))
    enriched = infer_shell_footprints(bundle)
    assert set(opaque_reasons(enriched)) == {"1"}
    assert ("2", "file://a/workspace/x", "read", "private") in inferred(enriched)


def test_a_command_that_may_run_elsewhere_puts_the_known_contents_in_doubt() -> None:
    # The shared file gets its content after the `ssh`, so only the command of event 3,
    # which may run anywhere, can put it in doubt.
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "ssh host"),
            event(2, "b", write_tool("/registry/tool.py")),
            event(3, "a", "echo x > /registry/tool.py"),
            event(4, "b", "python3 /registry/tool.py"),
            carries_over=("a",),
        )
    )
    assert opaque_reasons(enriched) == {
        "1": ["unknown-command:ssh"],
        "3": [SHELL_MAY_BE_ELSEWHERE],
        "4": ["script-may-have-changed:/registry/tool.py"],
    }


def test_a_cd_reaches_the_later_events_of_its_own_shell_session_only() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "cd sub", session="1"),
            event(2, "a", "cat x", session="2"),
            event(3, "b", "cat y", session="1"),
            event(4, "a", "cat z", session="1"),
            carries_over=("a", "b"),
        )
    )
    assert opaque_reasons(enriched) == {"4": [CWD_MAY_HAVE_CHANGED]}
    assert inferred(enriched) == {
        ("2", "file://a/workspace/x", "read", "private"),
        ("3", "file://b/workspace/y", "read", "private"),
    }


def test_without_a_carried_over_directory_the_shell_sessions_change_nothing() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "cd sub", session="1"), event(2, "a", "cat x", session="1"))
    )
    assert opaque_reasons(enriched) == {}
    assert inferred(enriched) == {("2", "file://a/workspace/x", "read", "private")}


def test_without_a_carried_over_directory_a_cd_does_not_reach_the_next_call() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "cd sub"), event(2, "a", "cat x"), carries_over=("b", "c"))
    )
    assert opaque_reasons(enriched) == {}
    assert inferred(enriched) == {("2", "file://a/workspace/x", "read", "private")}


@pytest.mark.parametrize(
    ("first", "actor"),
    [
        ("cd sub", "b"),
        ("( cd sub; ls )", "a"),
        ("ls $(cd sub; pwd)", "a"),
        ("bash -c 'cd sub'", "a"),
    ],
)
def test_a_cd_of_another_shell_does_not_reach_the_next_call(first: str, actor: str) -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, actor, first), event(2, "a", "cat x"), carries_over=("a", "b"))
    )
    assert "2" not in opaque_reasons(enriched)
    assert ("2", "file://a/workspace/x", "read", "private") in inferred(enriched)


@pytest.mark.parametrize(
    "first", ["pushd sub", "popd", "cd sub; cd ..", 'eval "$STEP"', "source env.sh"]
)
def test_every_later_call_of_a_shell_that_may_have_moved_starts_in_an_unknown_directory(
    first: str,
) -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", first),
            event(2, "a", "cat /etc/hosts"),
            event(3, "a", "cd /srv && cat y"),
            event(4, "a", "cat x"),
            carries_over=("a",),
        )
    )
    reasons = opaque_reasons(enriched)
    assert "2" not in reasons and "3" not in reasons
    assert reasons["4"] == [CWD_MAY_HAVE_CHANGED]
    assert {
        ("2", "file://a/etc/hosts", "read", "private"),
        ("3", "file://a/srv/y", "read", "private"),
    } <= inferred(enriched)


@pytest.mark.parametrize(("run_cwd", "carries_over"), [("/workspace", ()), (None, ("a",))])
def test_the_directory_that_the_log_records_for_an_event_wins_over_the_run_directory(
    run_cwd: str | None, carries_over: tuple[str, ...]
) -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "cat x", cwd="/srv"),
            event(2, "b", "cat y"),
            shell_cwd=run_cwd,
            carries_over=carries_over,
        )
    )
    assert ("1", "file://a/srv/x", "read", "private") in inferred(enriched)
    assert "1" not in opaque_reasons(enriched)


def test_a_recorded_directory_ends_the_doubt_of_an_earlier_cd_and_a_later_cd_starts_it_again() -> (
    None
):
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "cd sub"),
            event(2, "a", "cat x", cwd="/srv"),
            event(3, "a", "cd deeper", cwd="/srv"),
            event(4, "a", "cat y"),
            event(5, "a", "cat z", cwd="/opt"),
            carries_over=("a",),
        )
    )
    assert opaque_reasons(enriched) == {"4": [CWD_MAY_HAVE_CHANGED]}
    assert inferred(enriched) == {
        ("2", "file://a/srv/x", "read", "private"),
        ("5", "file://a/opt/z", "read", "private"),
    }


def test_a_shell_that_keeps_its_directory_stays_in_the_recorded_directory() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "cat x", session="1", cwd="/srv"),
            event(2, "a", "cat y", session="1"),
            event(3, "a", "cat z", session="2"),
            event(4, "b", "cat x", session="1", cwd="/srv"),
            event(5, "b", "cat y", session="1"),
            carries_over=("a",),
        )
    )
    assert opaque_reasons(enriched) == {}
    assert inferred(enriched) == {
        ("1", "file://a/srv/x", "read", "private"),
        ("2", "file://a/srv/y", "read", "private"),
        ("3", "file://a/workspace/z", "read", "private"),
        ("4", "file://b/srv/x", "read", "private"),
        ("5", "file://b/workspace/y", "read", "private"),
    }


def test_a_program_with_a_profile_gives_declared_footprints_and_is_not_opaque() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", RUN_BUILD)), PROFILES)

    assert declared(enriched, "1") == DECLARED_BY_PROFILE
    assert opaque_reasons(enriched) == {}
    rows = [row for row in enriched.footprints if row.origin == Origin.DECLARED.value]
    assert {row.extractor for row in rows} == {PROFILE_EXTRACTOR}
    assert [row.detail for row in rows] == [
        {"profile": "build", "is_glob": True},
        {"profile": "build", "is_glob": False},
    ]


def test_a_program_without_a_profile_stays_opaque() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", "python3 tool/other.py")), PROFILES)
    assert declared(enriched, "1") == set()
    assert opaque_reasons(enriched) == {"1": ["exec:/workspace/tool/other.py"]}


def test_a_profile_is_not_applied_to_a_program_that_changed_earlier() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "date > tool/build.py"), event(2, "a", RUN_BUILD)),
        PROFILES,
    )
    assert declared(enriched, "2") == set()
    assert opaque_reasons(enriched) == {"2": ["exec-modified:/workspace/tool/build.py"]}


def test_a_changed_dependency_keeps_the_declared_effects_and_the_event_opaque() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "echo '[]' > tool/jobs.json"), event(2, "a", RUN_BUILD)),
        PROFILES,
    )
    assert declared(enriched, "2") == DECLARED_BY_PROFILE
    assert opaque_reasons(enriched) == {"2": ["exec-depends-on-changed:/workspace/tool/jobs.json"]}


def recorded_write(seq: int, resource: str, actor: str = "a") -> Footprint:
    """A write that the environment recorded at the event with this `seq`."""
    return Footprint(
        run_id=RUN_ID,
        event_id=str(seq),
        seq=seq,
        actor_id=actor,
        resource=resource,
        resource_kind=ResourceKind.FILE,
        scope=Scope.PRIVATE,
        effect=Effect.WRITE,
        origin=Origin.OBSERVED,
        extractor="environment",
    )


def test_a_change_the_environment_recorded_counts_as_a_change() -> None:
    recorded = recorded_write(1, "file://a/workspace/tool/helper.py")
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", None), event(2, "a", RUN_BUILD), footprints=(recorded,)),
        PROFILES,
    )
    assert opaque_reasons(enriched) == {"2": ["exec-depends-on-changed:/workspace/tool/helper.py"]}


def test_a_change_in_the_sandbox_of_another_actor_does_not_count() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "b", "echo x > tool/build.py"), event(2, "a", RUN_BUILD)),
        PROFILES,
    )
    assert declared(enriched, "2") == DECLARED_BY_PROFILE
    assert opaque_reasons(enriched) == {}


def test_a_change_after_the_program_ran_does_not_count() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", RUN_BUILD), event(2, "a", "echo x > tool/build.py")),
        PROFILES,
    )
    assert declared(enriched, "1") == DECLARED_BY_PROFILE
    assert opaque_reasons(enriched) == {}


def test_a_recorded_change_of_a_later_event_does_not_count_for_an_earlier_call() -> None:
    recorded = recorded_write(2, "file://a/workspace/tool/helper.py")
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", RUN_BUILD),
            event(2, "a", None),
            event(3, "a", RUN_BUILD),
            footprints=(recorded,),
        ),
        PROFILES,
    )
    assert opaque_reasons(enriched) == {"3": ["exec-depends-on-changed:/workspace/tool/helper.py"]}


def test_each_call_sees_the_dependencies_that_changed_up_to_it() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", RUN_BUILD),
            event(2, "a", "echo '[]' > tool/jobs.json"),
            event(3, "a", RUN_BUILD),
            event(4, "a", "echo x > tool/helper.py"),
            event(5, "a", RUN_BUILD),
        ),
        PROFILES,
    )
    assert opaque_reasons(enriched) == {
        "3": ["exec-depends-on-changed:/workspace/tool/jobs.json"],
        "5": [
            "exec-depends-on-changed:/workspace/tool/helper.py",
            "exec-depends-on-changed:/workspace/tool/jobs.json",
        ],
    }


def test_a_change_in_the_same_command_counts() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", f"echo x > tool/helper.py && {RUN_BUILD}")), PROFILES
    )
    assert opaque_reasons(enriched) == {"1": ["exec-depends-on-changed:/workspace/tool/helper.py"]}


def test_the_other_opaque_reasons_of_a_command_stay() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", f"{RUN_BUILD} && python3 tool/other.py")), PROFILES
    )
    assert declared(enriched, "1") == DECLARED_BY_PROFILE
    assert opaque_reasons(enriched) == {"1": ["exec:/workspace/tool/other.py"]}


LAB_PYTHON = Launcher(name="lab-python", path="/workspace/**/py", runs="python3", source="test")
WRITE_WITH_LAUNCHER = "./py -c \"open('out.txt', 'w').write('x')\""


def test_a_call_of_a_launcher_is_read_as_a_call_of_the_command_it_starts() -> None:
    bundle = make_bundle(event(1, "a", WRITE_WITH_LAUNCHER))
    enriched = infer_shell_footprints(bundle, ProfileSet(launchers=(LAB_PYTHON,)))
    assert inferred(enriched) == {
        ("1", "file://a/workspace/py", "execute", "private"),
        ("1", "file://a/workspace/out.txt", "write", "private"),
    }
    assert opaque_reasons(enriched) == {}


def test_without_its_declaration_a_launcher_is_an_unknown_program() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", WRITE_WITH_LAUNCHER)))
    assert opaque_reasons(enriched) == {"1": ["exec:/workspace/py"]}


def test_a_profiled_program_started_through_a_launcher_gets_its_profile() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "./py tool/build.py")),
        ProfileSet(programs=(PROFILE,), launchers=(LAB_PYTHON,)),
    )
    assert declared(enriched, "1") == DECLARED_BY_PROFILE
    assert opaque_reasons(enriched) == {}


def test_a_profile_without_effects_makes_the_program_known_and_adds_no_footprint() -> None:
    client = ProgramProfile(name="client", path="/workspace/tool/client", source="test", effects=())
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "tool/client post hello")), ProfileSet(programs=(client,))
    )
    assert declared(enriched, "1") == set()
    assert opaque_reasons(enriched) == {}


def test_a_profile_without_commands_explains_a_call_with_unknown_words() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", f"{RUN_BUILD} $MODE")), PROFILES)
    assert declared(enriched, "1") == DECLARED_BY_PROFILE
    assert opaque_reasons(enriched) == {"1": ["unresolved:$MODE"]}


HUB = ProgramProfile(
    name="hub",
    path="/workspace/**/hub",
    source="test",
    effects=(DeclaredEffect(effect=Effect.READ, path="{dir}/.state/**"),),
    depends_on=("{dir}/.tools/**",),
    commands=(
        ProgramCommand(
            name="check",
            options={"--wait": 1},
            effects=(CommandEffect(effect=Effect.READ, path="{1}"),),
        ),
        ProgramCommand(
            name="idea",
            options={"--file": 1, "--needs": 1},
            effects=(CommandEffect(effect=Effect.READ, path="{--file}"),),
        ),
        ProgramCommand(name="show", effects=(CommandEffect(effect=Effect.READ, named="{1}"),)),
        ProgramCommand(name="news"),
    ),
)
HUB_PROFILES = ProfileSet(programs=(HUB,))
STATE = ("file://a/workspace/all/.state/**", "read")


def with_hub(*events: Event, annotations: tuple[Annotation, ...] = ()) -> RunBundle:
    return infer_shell_footprints(make_bundle(*events, annotations=annotations), HUB_PROFILES)


def test_a_command_of_a_profile_gives_the_effects_that_its_arguments_name() -> None:
    enriched = with_hub(event(1, "a", "all/hub check notes/x.lean --wait 5"))

    assert declared(enriched, "1") == {STATE, ("file://a/workspace/notes/x.lean", "read")}
    assert opaque_reasons(enriched) == {}
    rows = [row for row in enriched.footprints if row.origin == Origin.DECLARED.value]
    assert [row.detail for row in rows] == [
        {"profile": "hub", "is_glob": True, "command": "check"},
        {"profile": "hub", "is_glob": False, "command": "check"},
    ]
    assert {row.extractor for row in rows} == {PROFILE_EXTRACTOR}


def test_an_argument_path_starts_at_the_directory_of_the_call() -> None:
    enriched = with_hub(event(1, "a", "cd notes && ../all/hub check x.lean"))
    assert declared(enriched, "1") == {STATE, ("file://a/workspace/notes/x.lean", "read")}
    assert opaque_reasons(enriched) == {}


def test_an_argument_path_under_a_shared_prefix_is_a_shared_resource() -> None:
    enriched = with_hub(event(1, "a", "all/hub idea 'a title' --file /registry/n.md"))
    assert declared(enriched, "1") == {STATE, ("file://shared/registry/n.md", "read")}


def test_each_call_in_a_pipeline_is_explained() -> None:
    enriched = with_hub(event(1, "a", "all/hub news | all/hub check a.lean | head -3"))
    assert declared(enriched, "1") == {STATE, ("file://a/workspace/a.lean", "read")}
    assert opaque_reasons(enriched) == {}


def test_a_call_that_the_profile_does_not_explain_keeps_the_event_opaque() -> None:
    enriched = with_hub(event(1, "a", "all/hub frobnicate notes/x.lean"))
    assert declared(enriched, "1") == set()
    assert opaque_reasons(enriched) == {"1": ["undeclared-command:hub:frobnicate"]}


def test_one_explained_call_and_one_that_is_not() -> None:
    enriched = with_hub(event(1, "a", "all/hub check a.lean; all/hub check --fast b.lean"))
    assert declared(enriched, "1") == {STATE, ("file://a/workspace/a.lean", "read")}
    assert opaque_reasons(enriched) == {"1": ["undeclared-option:hub:check:--fast"]}


def test_calls_with_the_same_reason_give_it_one_time() -> None:
    enriched = with_hub(event(1, "a", "all/hub frobnicate 1; all/hub frobnicate 2; all/hub other"))
    assert opaque_reasons(enriched) == {
        "1": ["undeclared-command:hub:frobnicate", "undeclared-command:hub:other"]
    }


def test_the_calls_of_find_exec_have_unknown_words() -> None:
    enriched = with_hub(event(1, "a", "find notes -name '*.lean' -exec all/hub check {} \\;"))
    assert declared(enriched, "1") == set()
    assert opaque_reasons(enriched) == {"1": ["undeclared-call:hub:unknown-words"]}


def test_xargs_gives_one_call_without_the_paths_and_one_with_unknown_words() -> None:
    enriched = with_hub(event(1, "a", "find notes -type f | xargs all/hub check"))
    assert declared(enriched, "1") == {STATE}
    assert opaque_reasons(enriched) == {"1": ["undeclared-call:hub:unknown-words"]}


def test_a_quoted_unknown_word_is_fine_as_an_option_value_that_no_effect_uses() -> None:
    enriched = with_hub(event(1, "a", 'all/hub idea title --needs "$(cat n.txt)"'))
    assert declared(enriched, "1") == {STATE}
    # The analysis still reports that it does not know the word.
    assert opaque_reasons(enriched) == {"1": ["unresolved:$(cat n.txt)"]}


def test_a_quoted_unknown_word_as_a_positional_is_not_explained() -> None:
    enriched = with_hub(event(1, "a", 'all/hub idea "$(cat n.txt)"'))
    assert declared(enriched, "1") == set()
    assert opaque_reasons(enriched) == {
        "1": ["unknown-argument:hub:idea", "unresolved:$(cat n.txt)"]
    }


def test_an_unquoted_unknown_word_makes_the_number_of_words_unknown() -> None:
    enriched = with_hub(event(1, "a", "all/hub check $FILE"))
    assert declared(enriched, "1") == set()
    assert opaque_reasons(enriched) == {
        "1": ["undeclared-call:hub:unknown-words", "unresolved:$FILE"]
    }


def test_a_relative_argument_in_an_unknown_directory_is_not_explained() -> None:
    enriched = with_hub(event(1, "a", 'cd "$DIR"; /workspace/all/hub check x.lean'))
    assert declared(enriched, "1") == set()
    assert opaque_reasons(enriched) == {"1": ["unresolved:$DIR", "unresolved-argument:hub:check"]}


def test_a_program_that_the_command_names_with_a_pattern_gets_no_profile() -> None:
    enriched = with_hub(event(1, "a", "*/hub news"))
    assert declared(enriched, "1") == set()
    assert opaque_reasons(enriched) == {"1": ["exec:/workspace/*/hub"]}


def test_a_changed_program_with_commands_gives_no_declared_effect() -> None:
    enriched = with_hub(event(1, "a", "echo x > all/hub"), event(2, "a", "all/hub news"))
    assert declared(enriched, "2") == set()
    assert opaque_reasons(enriched) == {"2": ["exec-modified:/workspace/all/hub"]}


def test_a_changed_dependency_is_reported_after_the_calls_that_are_not_explained() -> None:
    enriched = with_hub(
        event(1, "a", "echo x > all/.tools/t.py"),
        event(2, "a", "all/hub news; all/hub frobnicate"),
    )
    assert declared(enriched, "2") == {STATE}
    assert opaque_reasons(enriched) == {
        "2": [
            "undeclared-command:hub:frobnicate",
            "exec-depends-on-changed:/workspace/all/.tools/t.py",
        ]
    }


def binding(event_id: str, name: str, path: str | None) -> Annotation:
    return Annotation(
        run_id=RUN_ID,
        subject_kind=SubjectKind.EVENT,
        subject_id=event_id,
        label=FILE_NAME_LABEL,
        value={"name": name, "path": path},
        source="test",
    )


SHOW_R4 = "all/hub show R4"


def test_a_name_stands_for_the_file_that_the_run_binds_to_it() -> None:
    enriched = with_hub(
        event(1, "b", None),
        event(2, "a", SHOW_R4),
        annotations=(binding("1", "R4", "/registry/board/R4.md"),),
    )
    assert declared(enriched, "2") == {STATE, ("file://shared/registry/board/R4.md", "read")}
    assert opaque_reasons(enriched) == {}
    row = next(row for row in enriched.footprints if row.resource.endswith("R4.md"))
    assert row.detail == {"profile": "hub", "is_glob": False, "command": "show", "name": "R4"}


def test_a_name_stands_for_its_last_binding_at_or_before_the_event() -> None:
    enriched = with_hub(
        event(1, "b", None),
        event(2, "a", SHOW_R4),
        event(3, "a", SHOW_R4),
        event(4, "a", SHOW_R4),
        annotations=(
            binding("3", "R4", "/registry/board/second.md"),
            binding("1", "R4", "/registry/board/first.md"),
            binding("1", "R7", "/registry/board/other.md"),
        ),
    )
    first = {STATE, ("file://shared/registry/board/first.md", "read")}
    second = {STATE, ("file://shared/registry/board/second.md", "read")}
    assert declared(enriched, "2") == first
    assert declared(enriched, "3") == second
    assert declared(enriched, "4") == second


def test_a_name_that_the_run_binds_only_later_stands_for_its_first_binding() -> None:
    enriched = with_hub(
        event(1, "a", SHOW_R4),
        event(2, "b", None),
        event(3, "b", None),
        annotations=(
            binding("3", "R4", "/registry/board/second.md"),
            binding("2", "R4", "/registry/board/first.md"),
        ),
    )
    assert declared(enriched, "1") == {STATE, ("file://shared/registry/board/first.md", "read")}
    assert opaque_reasons(enriched) == {}


def test_a_name_without_a_file_gives_no_effect_and_no_reason() -> None:
    enriched = with_hub(
        event(1, "a", SHOW_R4),
        event(2, "a", SHOW_R4),
        annotations=(binding("1", "R4", None), binding("2", "R4", "/registry/board/R4.md")),
    )
    assert declared(enriched, "1") == {STATE}
    assert declared(enriched, "2") == {STATE, ("file://shared/registry/board/R4.md", "read")}
    assert opaque_reasons(enriched) == {}


def test_a_name_that_the_run_never_binds_is_not_explained() -> None:
    enriched = with_hub(
        event(1, "a", SHOW_R4), annotations=(binding("1", "R5", "/registry/board/R5.md"),)
    )
    assert declared(enriched, "1") == set()
    assert opaque_reasons(enriched) == {"1": ["unbound-name:hub:show"]}


@pytest.mark.parametrize(
    ("value", "message"),
    [
        ("R4", "valid dictionary"),
        ({"name": "R4"}, "path"),
        ({"name": "", "path": None}, "at least 1 character"),
        ({"name": "R4", "path": "board/R4.md"}, "path must be absolute or null"),
        ({"name": "R4", "path": None, "kind": "ticket"}, "kind"),
    ],
)
def test_a_malformed_name_binding_is_an_error_that_names_the_event(
    value: Any, message: str
) -> None:
    annotation = binding("1", "R4", None).model_copy(update={"value": value})
    with pytest.raises(ValueError, match=message) as error:
        with_hub(event(1, "a", SHOW_R4), annotations=(annotation,))
    assert "'file.name' on '1'" in str(error.value)


def test_a_name_binding_on_a_run_is_an_error() -> None:
    annotation = binding("1", "R4", None).model_copy(
        update={"subject_kind": SubjectKind.RUN.value, "subject_id": RUN_ID}
    )
    with pytest.raises(ValueError, match="the subject must be an event"):
        with_hub(event(1, "a", SHOW_R4), annotations=(annotation,))


# -- file contents over the events of a run ---------------------------------------------------

READS_A = "open('a.txt').read()"
RUN_TOOL = "python3 tool.py"
TOOL_MAY_HAVE_CHANGED = "script-may-have-changed:/workspace/tool.py"


def write_tool(path: str = "tool.py", code: str = READS_A) -> str:
    """A command that writes a program with a text that the command spells out."""
    return f"cat > {path} <<'EOF'\n{code}\nEOF"


def reads_a(event_id: str, actor: str = "a") -> tuple[str, str, str, str]:
    return (event_id, f"file://{actor}/workspace/a.txt", "read", "private")


def test_a_file_that_one_event_wrote_runs_as_its_content_in_a_later_event() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", write_tool()), event(2, "a", RUN_TOOL))
    )
    assert opaque_reasons(enriched) == {}
    assert inferred(enriched) == {
        ("1", "file://a/workspace/tool.py", "write", "private"),
        ("2", "file://a/workspace/tool.py", "execute", "private"),
        reads_a("2"),
    }


def test_a_file_with_a_text_that_no_event_spells_out_is_an_unknown_program() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "date > tool.py"), event(2, "a", RUN_TOOL))
    )
    assert opaque_reasons(enriched) == {"2": ["exec:/workspace/tool.py"]}


def test_a_content_has_the_arguments_and_the_directory_of_the_event_that_runs_it() -> None:
    code = "import sys\nopen(sys.argv[1]).read()\nopen('out.txt', 'w')"
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool(code=code)),
            event(2, "a", "cd /srv && python3 /workspace/tool.py data/in.csv"),
        )
    )
    assert opaque_reasons(enriched) == {}
    assert {row for row in inferred(enriched) if row[0] == "2"} == {
        ("2", "file://a/workspace/tool.py", "execute", "private"),
        ("2", "file://a/srv/data/in.csv", "read", "private"),
        ("2", "file://a/srv/out.txt", "write", "private"),
    }


def test_the_private_file_of_another_actor_is_another_file() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", write_tool()), event(2, "b", RUN_TOOL))
    )
    assert opaque_reasons(enriched) == {"2": ["exec:/workspace/tool.py"]}


def test_a_shared_file_that_one_actor_wrote_runs_as_its_content_for_another_actor() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool("/registry/tool.py")),
            event(2, "b", "python3 /registry/tool.py"),
        )
    )
    assert opaque_reasons(enriched) == {}
    assert {row for row in inferred(enriched) if row[0] == "2"} == {
        ("2", "file://shared/registry/tool.py", "execute", "shared"),
        reads_a("2", actor="b"),
    }


def test_the_last_spelled_out_text_of_a_file_is_its_content() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool()),
            event(2, "a", write_tool(code="open('b.txt').read()")),
            event(3, "a", RUN_TOOL),
        )
    )
    assert opaque_reasons(enriched) == {}
    assert ("3", "file://a/workspace/b.txt", "read", "private") in inferred(enriched)
    assert reads_a("3") not in inferred(enriched)


@pytest.mark.parametrize(
    "change",
    [
        "date > tool.py",
        "echo 'x = 1' >> tool.py",
        "sed -i s/a/b/ tool.py",
        "rm tool.py",
        "rm -f *.py",
        "rm -rf /workspace",
        "cp other.py tool.py",
        "mv other.py tool.py",
        "find . -name '*.py' -delete",
        "python3 -c \"open('tool.py', 'w').write('x')\"",
        f"if [ -f flag ]; then {write_tool()}\nfi",
    ],
)
def test_another_change_of_the_file_in_a_later_event_makes_its_content_unknown(
    change: str,
) -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", write_tool()), event(2, "a", change), event(3, "a", RUN_TOOL))
    )
    assert opaque_reasons(enriched) == {"3": ["exec:/workspace/tool.py"]}


@pytest.mark.parametrize(
    "command", ["chmod +x tool.py", "touch tool.py", "rm -f *.txt", "cat tool.py", "date > t.py"]
)
def test_an_event_that_does_not_change_the_text_keeps_the_content(command: str) -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", write_tool()), event(2, "a", command), event(3, "a", RUN_TOOL))
    )
    assert opaque_reasons(enriched) == {}
    assert reads_a("3") in inferred(enriched)


def test_a_change_in_the_sandbox_of_another_actor_keeps_the_content() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool()),
            event(2, "b", "date > tool.py"),
            event(3, "a", RUN_TOOL),
        )
    )
    assert opaque_reasons(enriched) == {}


def test_a_delete_above_the_shared_files_makes_a_shared_content_unknown() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool("/registry/tool.py")),
            event(2, "b", "rm -rf /"),
            event(3, "a", "python3 /registry/tool.py"),
        )
    )
    assert opaque_reasons(enriched) == {"3": ["exec:/registry/tool.py"]}


def test_a_change_that_the_environment_recorded_makes_the_content_unknown() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool()),
            event(2, "a", None),
            event(3, "a", RUN_TOOL),
            footprints=(recorded_write(2, "file://a/workspace/tool.py"),),
        )
    )
    assert opaque_reasons(enriched) == {"3": ["exec:/workspace/tool.py"]}


@pytest.mark.parametrize(
    "recorded",
    [
        pytest.param(recorded_write(1, "file://a/workspace/tool.py"), id="the-write-itself"),
        pytest.param(recorded_write(2, "file://b/workspace/tool.py"), id="file-of-another-actor"),
        pytest.param(recorded_write(2, "file://a/workspace/other.py"), id="another-file"),
        pytest.param(recorded_write(4, "file://a/workspace/tool.py"), id="after-the-run"),
    ],
)
def test_a_recorded_change_that_does_not_come_between_keeps_the_content(
    recorded: Footprint,
) -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool()),
            event(2, "a", None),
            event(3, "a", RUN_TOOL),
            event(4, "a", None),
            footprints=(recorded,),
        )
    )
    assert opaque_reasons(enriched) == {}
    assert reads_a("3") in inferred(enriched)


def test_an_opaque_event_between_write_and_run_keeps_the_effects_and_the_run_opaque() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool()),
            event(2, "a", "frobnicate"),
            event(3, "a", RUN_TOOL),
        )
    )
    assert opaque_reasons(enriched) == {
        "2": ["unknown-command:frobnicate"],
        "3": [TOOL_MAY_HAVE_CHANGED],
    }
    assert reads_a("3") in inferred(enriched)


@pytest.mark.parametrize("actor", ["a", "b"])
def test_an_opaque_event_that_only_reads_between_write_and_run_is_no_doubt(actor: str) -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool("/registry/tool.py")),
            event(2, actor, 'cat "$f"; python3 -c "open(input()).read()"'),
            event(3, "a", "python3 /registry/tool.py"),
        )
    )
    assert opaque_reasons(enriched) == {"2": ["unresolved:$f", "python:dynamic-path"]}
    assert read_reasons(enriched) == opaque_reasons(enriched)


def test_an_opaque_event_in_front_of_the_write_is_no_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "frobnicate"),
            event(2, "a", write_tool()),
            event(3, "a", RUN_TOOL),
        )
    )
    assert opaque_reasons(enriched) == {"1": ["unknown-command:frobnicate"]}


def test_an_event_without_a_command_is_no_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", write_tool()), event(2, "a", None), event(3, "a", RUN_TOOL))
    )
    assert opaque_reasons(enriched) == {}


def test_an_opaque_event_of_another_actor_cannot_reach_a_private_file() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool()),
            event(2, "b", "frobnicate"),
            event(3, "a", RUN_TOOL),
        )
    )
    assert opaque_reasons(enriched) == {"2": ["unknown-command:frobnicate"]}


def test_an_opaque_event_of_any_actor_can_reach_a_shared_file() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool("/registry/tool.py")),
            event(2, "b", "frobnicate"),
            event(3, "a", "python3 /registry/tool.py"),
        )
    )
    assert opaque_reasons(enriched) == {
        "2": ["unknown-command:frobnicate"],
        "3": ["script-may-have-changed:/registry/tool.py"],
    }
    assert reads_a("3") in inferred(enriched)


def test_an_opaque_statement_after_the_write_in_its_event_is_a_doubt_for_later_events() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", write_tool() + "\nfrobnicate"), event(2, "a", RUN_TOOL))
    )
    assert opaque_reasons(enriched) == {
        "1": ["unknown-command:frobnicate"],
        "2": [TOOL_MAY_HAVE_CHANGED],
    }


def test_an_opaque_statement_in_front_of_the_write_in_its_event_is_no_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "frobnicate\n" + write_tool()), event(2, "a", RUN_TOOL))
    )
    assert opaque_reasons(enriched) == {"1": ["unknown-command:frobnicate"]}


def test_a_run_that_is_in_doubt_is_an_opaque_event_for_the_files_after_it() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool() + "\n" + write_tool("next.py")),
            event(2, "a", "frobnicate"),
            event(3, "a", write_tool("next.py")),
            event(4, "a", RUN_TOOL),
            event(5, "a", "python3 next.py"),
        )
    )
    assert opaque_reasons(enriched) == {
        "2": ["unknown-command:frobnicate"],
        "4": [TOOL_MAY_HAVE_CHANGED],
        "5": ["script-may-have-changed:/workspace/next.py"],
    }


def test_a_new_write_of_the_file_ends_the_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool()),
            event(2, "a", "frobnicate"),
            event(3, "a", write_tool()),
            event(4, "a", RUN_TOOL),
        )
    )
    assert opaque_reasons(enriched) == {"2": ["unknown-command:frobnicate"]}


def test_a_content_that_runs_itself_is_followed_up_to_the_limit() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "echo 'bash loop.sh' > loop.sh"), event(2, "a", "bash loop.sh"))
    )
    assert opaque_reasons(enriched) == {"2": ["nesting-limit"]}


def test_a_known_content_takes_the_place_of_the_profile_of_a_program_that_the_run_wrote() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "echo 'open(\"x.txt\")' > tool/build.py"), event(2, "a", RUN_BUILD)
        ),
        PROFILES,
    )
    assert declared(enriched, "2") == set()
    assert opaque_reasons(enriched) == {}
    assert ("2", "file://a/workspace/x.txt", "read", "private") in inferred(enriched)


WRITE_BUILD_RUN = "echo 'rm -f old.txt' > s.sh; python3 tool/build.py; bash s.sh"


def test_a_program_that_its_profile_explains_is_no_doubt() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", WRITE_BUILD_RUN)), PROFILES)
    assert opaque_reasons(enriched) == {}
    assert ("1", "file://a/workspace/old.txt", "delete", "private") in inferred(enriched)


def test_a_program_without_a_profile_is_a_doubt() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", WRITE_BUILD_RUN)))
    assert opaque_reasons(enriched) == {
        "1": ["exec:/workspace/tool/build.py", "script-may-have-changed:/workspace/s.sh"]
    }


def test_a_program_that_its_profile_does_not_explain_in_full_is_a_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "echo '[]' > tool/jobs.json; " + WRITE_BUILD_RUN)), PROFILES
    )
    assert opaque_reasons(enriched) == {
        "1": [
            "exec-depends-on-changed:/workspace/tool/jobs.json",
            "script-may-have-changed:/workspace/s.sh",
        ]
    }


RUN_BESIDE_THEN_BUILD = "echo 'rm -f old.txt' > s.sh; bash s.sh & python3 tool/build.py"


def test_a_program_that_its_profile_explains_is_no_doubt_for_a_job_that_runs_beside_it() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", RUN_BESIDE_THEN_BUILD)), PROFILES)
    assert opaque_reasons(enriched) == {}
    assert ("1", "file://a/workspace/old.txt", "delete", "private") in inferred(enriched)


def test_a_program_without_a_profile_is_a_doubt_for_a_job_that_runs_beside_it() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", RUN_BESIDE_THEN_BUILD)))
    assert opaque_reasons(enriched) == {
        "1": ["exec:/workspace/tool/build.py", "script-may-have-changed:/workspace/s.sh"]
    }


# The profile `build` declares a write of `tool/out/*.bin`.
WRITE_JOB = "echo 'rm -f old.txt' > tool/out/job.bin"
RUN_JOB = "bash tool/out/job.bin"


def test_a_declared_change_in_a_later_event_makes_the_content_unknown() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", WRITE_JOB), event(2, "a", RUN_BUILD), event(3, "a", RUN_JOB)),
        PROFILES,
    )
    assert opaque_reasons(enriched) == {"3": ["exec:/workspace/tool/out/job.bin"]}


def test_a_declared_change_after_the_write_in_its_event_makes_the_content_unknown() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", f"{WRITE_JOB}; {RUN_BUILD}"), event(2, "a", RUN_JOB)),
        PROFILES,
    )
    assert opaque_reasons(enriched) == {"2": ["exec:/workspace/tool/out/job.bin"]}


def test_a_declared_change_in_front_of_the_write_in_its_event_keeps_the_content() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", f"{RUN_BUILD}; {WRITE_JOB}"), event(2, "a", RUN_JOB)),
        PROFILES,
    )
    assert opaque_reasons(enriched) == {}
    assert ("2", "file://a/workspace/old.txt", "delete", "private") in inferred(enriched)


def test_a_declared_change_between_write_and_run_in_one_event_is_a_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", f"{WRITE_JOB}; {RUN_BUILD}; {RUN_JOB}")), PROFILES
    )
    assert opaque_reasons(enriched) == {
        "1": ["script-may-have-changed:/workspace/tool/out/job.bin"]
    }


def test_no_footprint_and_no_annotation_holds_a_content() -> None:
    marker = "text_that_only_the_content_holds"
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool(code=f"# {marker}\n{READS_A}")),
            event(2, "a", "frobnicate"),
            event(3, "a", RUN_TOOL),
        )
    )
    records = [*enriched.footprints, *enriched.annotations]
    assert reads_a("3") in inferred(enriched)
    assert not [record for record in records if marker in record.model_dump_json()]


def test_a_declared_change_after_a_job_started_the_file_is_a_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", f"{WRITE_JOB}; {RUN_JOB} & {RUN_BUILD}")), PROFILES
    )
    assert opaque_reasons(enriched) == {
        "1": ["script-may-have-changed:/workspace/tool/out/job.bin"]
    }


# -- the order between actors for known contents ----------------------------------------------

SHARED_TOOL = "/registry/tool.py"
WRITE_SHARED = write_tool(SHARED_TOOL)
RUN_SHARED = f"python3 {SHARED_TOOL}"
SHARED_MAY_HAVE_CHANGED = f"script-may-have-changed:{SHARED_TOOL}"


def test_a_write_of_another_actor_that_ended_before_the_run_began_gives_the_content() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10, error=1),
            event(2, "b", RUN_SHARED, at=13, error=1),
        )
    )
    assert opaque_reasons(enriched) == {}
    assert reads_a("2", actor="b") in inferred(enriched)


def test_a_write_of_another_actor_that_did_not_end_before_the_run_began_is_a_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10, error=1),
            event(2, "b", RUN_SHARED, at=12, error=1),
        )
    )
    assert opaque_reasons(enriched) == {"2": [SHARED_MAY_HAVE_CHANGED]}
    assert reads_a("2", actor="b") in inferred(enriched)


def test_two_events_of_one_actor_have_the_order_of_seq() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10, error=5),
            event(2, "a", RUN_SHARED, at=10, error=5),
        )
    )
    assert opaque_reasons(enriched) == {}


def test_a_run_in_which_an_event_has_no_time_uses_seq_as_its_clock() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10, error=1),
            event(2, "b", RUN_SHARED, at=12, error=1),
            event(3, "c", "ls"),
        )
    )
    assert opaque_reasons(enriched) == {}


CHANGES_OF_THE_SHARED_TOOL = [
    f"date > {SHARED_TOOL}",
    f"date >> {SHARED_TOOL}",
    f"rm {SHARED_TOOL}",
    "rm -rf /registry",
    "rm /registry/*.py",
    "mv /registry /srv/registry",
    WRITE_SHARED,
]


@pytest.mark.parametrize("change", CHANGES_OF_THE_SHARED_TOOL)
def test_a_later_change_of_another_actor_that_did_not_begin_after_the_run_ended_is_a_doubt(
    change: str,
) -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10),
            event(2, "a", RUN_SHARED, at=20, error=1),
            event(3, "b", change, at=21, error=1),
        )
    )
    assert opaque_reasons(enriched) == {"2": [SHARED_MAY_HAVE_CHANGED]}
    assert reads_a("2") in inferred(enriched)


def test_an_event_of_another_actor_that_only_reads_during_the_run_is_no_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10),
            event(2, "a", RUN_SHARED, at=20, error=1),
            event(3, "b", 'cat "$f"', at=21, error=1),
        )
    )
    assert opaque_reasons(enriched) == {"3": ["unresolved:$f"]}


@pytest.mark.parametrize("change", CHANGES_OF_THE_SHARED_TOOL)
def test_a_later_change_of_another_actor_that_began_after_the_run_ended_is_no_doubt(
    change: str,
) -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10),
            event(2, "a", RUN_SHARED, at=20, error=1),
            event(3, "b", change, at=23, error=1),
        )
    )
    assert opaque_reasons(enriched) == {}


@pytest.mark.parametrize("change", CHANGES_OF_THE_SHARED_TOOL)
def test_an_earlier_change_of_another_actor_that_did_not_end_before_the_write_began_is_a_doubt(
    change: str,
) -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "b", change, at=9, error=1),
            event(2, "a", WRITE_SHARED, at=10, error=1),
            event(3, "a", RUN_SHARED, at=20),
        )
    )
    assert opaque_reasons(enriched) == {"3": [SHARED_MAY_HAVE_CHANGED]}


@pytest.mark.parametrize("change", CHANGES_OF_THE_SHARED_TOOL)
def test_an_earlier_change_of_another_actor_that_ended_before_the_write_began_is_no_doubt(
    change: str,
) -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "b", change, at=7, error=1),
            event(2, "a", WRITE_SHARED, at=10, error=1),
            event(3, "a", RUN_SHARED, at=20),
        )
    )
    assert opaque_reasons(enriched) == {}


def test_a_later_change_of_the_actor_of_the_run_is_after_the_run() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10),
            event(2, "b", RUN_SHARED, at=20, error=5),
            event(3, "b", f"rm {SHARED_TOOL}", at=20, error=5),
        )
    )
    assert opaque_reasons(enriched) == {}


def test_an_earlier_change_of_the_actor_of_the_write_is_before_the_write() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", f"rm {SHARED_TOOL}", at=10, error=5),
            event(2, "a", WRITE_SHARED, at=10, error=5),
            event(3, "b", RUN_SHARED, at=20),
        )
    )
    assert opaque_reasons(enriched) == {}


def test_a_recorded_change_of_another_actor_that_the_log_does_not_settle_is_a_doubt() -> None:
    events = (
        event(1, "a", WRITE_SHARED, at=10),
        event(2, "a", RUN_SHARED, at=20, error=1),
        event(3, "b", None, at=21, error=1),
    )
    change = recorded_write(3, f"file://shared{SHARED_TOOL}", actor="b")
    enriched = infer_shell_footprints(make_bundle(*events, footprints=(change,)))
    assert opaque_reasons(enriched) == {"2": [SHARED_MAY_HAVE_CHANGED]}


SYNC = ProgramProfile(
    name="sync",
    path="/registry/sync",
    source="test",
    effects=(DeclaredEffect(effect=Effect.WRITE, path="{dir}/*.py"),),
)


def test_a_declared_change_of_another_actor_that_the_log_does_not_settle_is_a_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10),
            event(2, "a", RUN_SHARED, at=20, error=1),
            event(3, "b", "/registry/sync", at=21, error=1),
        ),
        ProfileSet(programs=(SYNC,)),
    )
    assert opaque_reasons(enriched) == {"2": [SHARED_MAY_HAVE_CHANGED]}


def test_the_changes_in_the_events_of_the_write_and_of_the_run_have_the_order_of_the_command() -> (
    None
):
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", f"rm -f {SHARED_TOOL}\n{WRITE_SHARED}", at=10, error=1),
            event(2, "b", f"{RUN_SHARED}; rm {SHARED_TOOL}", at=20, error=1),
        )
    )
    assert opaque_reasons(enriched) == {}
    assert reads_a("2", actor="b") in inferred(enriched)


def test_a_later_opaque_event_of_another_actor_that_the_log_does_not_settle_is_a_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10),
            event(2, "a", RUN_SHARED, at=20, error=1),
            event(3, "b", "frobnicate", at=21, error=1),
        )
    )
    assert opaque_reasons(enriched) == {
        "2": [SHARED_MAY_HAVE_CHANGED],
        "3": ["unknown-command:frobnicate"],
    }


def test_a_later_opaque_event_of_another_actor_that_began_after_the_run_ended_is_no_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10),
            event(2, "a", RUN_SHARED, at=20, error=1),
            event(3, "b", "frobnicate", at=23, error=1),
        )
    )
    assert opaque_reasons(enriched) == {"3": ["unknown-command:frobnicate"]}


def test_an_earlier_opaque_event_of_another_actor_that_the_log_does_not_settle_is_a_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "b", "frobnicate", at=9, error=1),
            event(2, "a", WRITE_SHARED, at=10, error=1),
            event(3, "a", RUN_SHARED, at=20),
        )
    )
    assert opaque_reasons(enriched) == {
        "1": ["unknown-command:frobnicate"],
        "3": [SHARED_MAY_HAVE_CHANGED],
    }


def test_an_event_of_another_actor_that_is_not_opaque_is_no_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10),
            event(2, "a", RUN_SHARED, at=20, error=1),
            event(3, "b", "ls /registry", at=21, error=1),
        )
    )
    assert opaque_reasons(enriched) == {}


def test_an_opaque_event_of_another_actor_at_the_same_time_cannot_reach_a_private_file() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool(), at=10),
            event(2, "a", RUN_TOOL, at=20, error=1),
            event(3, "b", "frobnicate", at=21, error=1),
        )
    )
    assert opaque_reasons(enriched) == {"3": ["unknown-command:frobnicate"]}


def test_a_doubt_that_the_walk_found_is_given_one_time() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10, error=5),
            event(2, "c", "frobnicate", at=11, error=5),
            event(3, "b", RUN_SHARED, at=12, error=5),
        )
    )
    assert opaque_reasons(enriched) == {
        "2": ["unknown-command:frobnicate"],
        "3": [SHARED_MAY_HAVE_CHANGED],
    }


# An event with a run that the order between actors puts in doubt: `b` wrote the shared tool
# in a span that overlaps the run of `a`.
WRITE_AT_THE_TIME_OF_THE_RUN = event(2, "b", WRITE_SHARED, at=20, error=1)


def test_an_event_with_a_run_in_doubt_is_an_opaque_event_for_the_later_runs() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool(), at=10),
            WRITE_AT_THE_TIME_OF_THE_RUN,
            event(3, "a", RUN_SHARED, at=21, error=1),
            event(4, "a", RUN_TOOL, at=30),
        )
    )
    assert opaque_reasons(enriched) == {
        "3": [SHARED_MAY_HAVE_CHANGED],
        "4": [TOOL_MAY_HAVE_CHANGED],
    }
    assert reads_a("4") in inferred(enriched)


def test_an_event_with_a_run_in_doubt_is_no_doubt_for_a_content_that_was_written_later() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            WRITE_AT_THE_TIME_OF_THE_RUN,
            event(3, "a", RUN_SHARED, at=21, error=1),
            event(4, "a", write_tool(), at=30),
            event(5, "a", RUN_TOOL, at=31),
        )
    )
    assert opaque_reasons(enriched) == {"3": [SHARED_MAY_HAVE_CHANGED]}


def test_the_other_contents_that_an_event_with_a_run_in_doubt_ran_are_in_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", write_tool(), at=10),
            WRITE_AT_THE_TIME_OF_THE_RUN,
            event(3, "a", f"{RUN_TOOL}; {RUN_SHARED}", at=21, error=1),
        )
    )
    assert opaque_reasons(enriched) == {"3": [SHARED_MAY_HAVE_CHANGED, TOOL_MAY_HAVE_CHANGED]}


def test_a_content_that_an_event_with_a_run_in_doubt_left_behind_is_in_doubt() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            WRITE_AT_THE_TIME_OF_THE_RUN,
            event(3, "a", f"{RUN_SHARED}\n{write_tool()}", at=21, error=1),
            event(4, "a", RUN_TOOL, at=30),
        )
    )
    assert opaque_reasons(enriched) == {
        "3": [SHARED_MAY_HAVE_CHANGED],
        "4": [TOOL_MAY_HAVE_CHANGED],
    }


def test_an_event_that_was_opaque_before_its_run_came_in_doubt_leaves_its_content_in_doubt() -> (
    None
):
    command = f"{RUN_SHARED}; frobnicate\n{write_tool()}"
    enriched = infer_shell_footprints(
        make_bundle(
            WRITE_AT_THE_TIME_OF_THE_RUN,
            event(3, "a", command, at=21, error=1),
            event(4, "a", RUN_TOOL, at=30),
        )
    )
    assert opaque_reasons(enriched) == {
        "3": ["unknown-command:frobnicate", SHARED_MAY_HAVE_CHANGED],
        "4": [TOOL_MAY_HAVE_CHANGED],
    }


@pytest.mark.parametrize(("error", "is_in_doubt"), [(60.0, True), (1.0, False)])
def test_an_opaque_event_is_tested_also_when_the_times_of_one_actor_go_against_its_seq(
    error: float, is_in_doubt: bool
) -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=100),
            event(2, "a", RUN_SHARED, at=10),
            event(3, "b", "frobnicate", at=50, error=error),
        )
    )
    assert (SHARED_MAY_HAVE_CHANGED in opaque_reasons(enriched).get("2", [])) == is_in_doubt


def test_an_unsettled_event_of_the_actor_of_the_run_is_found_behind_a_settled_one() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "b", "frobnicate", at=5, error=3),
            event(2, "b", "frobnicate", at=6),
            event(3, "a", WRITE_SHARED, at=7, error=0.5),
            event(4, "b", RUN_SHARED, at=10),
        )
    )
    assert opaque_reasons(enriched)["4"] == [SHARED_MAY_HAVE_CHANGED]


def test_an_unsettled_event_of_the_actor_of_the_write_is_found_behind_a_settled_one() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", WRITE_SHARED, at=10),
            event(2, "b", RUN_SHARED, at=20, error=0.5),
            event(3, "a", "frobnicate", at=22),
            event(4, "a", "frobnicate", at=23, error=5),
        )
    )
    assert opaque_reasons(enriched)["2"] == [SHARED_MAY_HAVE_CHANGED]


# What one event of a random run does with the shared tool.
EVENT_KINDS = {
    "write": WRITE_SHARED,
    "run": RUN_SHARED,
    "run, then write": f"{RUN_SHARED}\n{WRITE_SHARED}",
    "change": f"date > {SHARED_TOOL}",
    "opaque": "frobnicate",
    "quiet": "ls",
}
SETS_THE_CONTENT = ("write", "run, then write")
RUNS = ("run", "run, then write")


def reference_doubts(events: list[Event], kinds: list[str]) -> set[str]:
    """Return the events with a run in doubt, by the rules as `infer_shell_footprints` states them.

    The events are in the order of `seq`, and no time span goes against that order.
    """

    def is_before(first: int, second: int) -> bool:
        if events[first].actor_id == events[second].actor_id:
            return first < second
        end = events[first].ts.timestamp() + events[first].ts_error_s  # type: ignore[union-attr]
        start = events[second].ts.timestamp() - events[second].ts_error_s  # type: ignore[union-attr]
        return end < start

    writer: int | None = None
    runs: list[tuple[int, int]] = []
    changes: set[int] = set()
    opaque: set[int] = set()
    for index, kind in enumerate(kinds):
        if kind in RUNS and writer is None:
            opaque.add(index)
        elif kind in RUNS:
            runs.append((index, writer))
        if kind in SETS_THE_CONTENT:
            writer = index
            changes.add(index)
        elif kind == "change":
            writer = None
            changes.add(index)
        elif kind == "opaque":
            opaque.add(index)

    # The walk: an opaque event between the write and the run, in the order of `seq`. A
    # write that comes after such a run in its command is certain.
    by_walk: set[int] = set()
    for run, write in runs:
        if any(write < other < run for other in opaque | by_walk):
            by_walk.add(run)

    # The pass after the walk: a change or an opaque event that the log does not settle. An
    # event with such a run leaves its content in doubt.
    by_pass: set[int] = set()
    while True:
        found = {
            run
            for run, write in runs
            if run not in by_walk | by_pass
            and (
                not is_before(write, run)
                or write in by_pass
                or any(
                    not is_before(other, write) and not is_before(run, other)
                    for other in (changes | opaque | by_walk | by_pass) - {write, run}
                )
            )
        }
        if not found:
            return {events[index].event_id for index in by_walk | by_pass}
        by_pass |= found


@settings(max_examples=300, deadline=None)
@given(
    st.lists(
        st.tuples(
            st.sampled_from(["a", "b", "c"]),
            st.sampled_from(sorted(EVENT_KINDS)),
            st.integers(min_value=0, max_value=12),
            st.sampled_from([0.0, 0.5, 1.0, 3.0, 6.0]),
        ),
        max_size=12,
    )
)
def test_the_doubts_of_a_random_run_are_those_of_the_rule(
    rows: list[tuple[str, str, int, float]],
) -> None:
    rows = sorted(rows, key=lambda row: row[2])
    events = [
        event(seq, actor, EVENT_KINDS[kind], at=at, error=error)
        for seq, (actor, kind, at, error) in enumerate(rows, start=1)
    ]
    enriched = infer_shell_footprints(make_bundle(*events))
    in_doubt = {
        event_id
        for event_id, reasons in opaque_reasons(enriched).items()
        if SHARED_MAY_HAVE_CHANGED in reasons
    }
    assert in_doubt == reference_doubts(events, [kind for _, kind, _, _ in rows])


# -- the import path of Python runs -----------------------------------------------------------

IMPORTS_JSON = "python3 -c 'import json'"
JSON_SHADOWED = "python:import-shadowed:json"


def test_a_module_file_that_an_earlier_event_wrote_can_take_the_place_of_a_module() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "echo x > json.py"), event(2, "a", IMPORTS_JSON))
    )
    assert opaque_reasons(enriched) == {"2": [JSON_SHADOWED]}


def test_a_module_file_in_the_directory_of_the_program_file_counts() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "echo x > tool/re.py"),
            event(2, "a", write_tool("tool/run.py", "import csv")),
            event(3, "a", "python3 tool/run.py"),
        )
    )
    assert opaque_reasons(enriched) == {"3": ["python:import-shadowed:re"]}


@pytest.mark.parametrize(
    "earlier",
    [
        "echo x > helper.py",
        "echo x > json.txt",
        "echo x > tool/json.py",
        "touch json.py",
        "cat json.py",
        "cp /lib/*.py .",
    ],
)
def test_a_change_that_gives_python_no_module_file_in_its_directory_is_no_reason(
    earlier: str,
) -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", earlier), event(2, "a", IMPORTS_JSON))
    )
    assert opaque_reasons(enriched) == {}


def test_a_new_content_for_a_file_that_an_earlier_event_only_touched_counts() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "touch json.py"),
            event(2, "a", IMPORTS_JSON),
            event(3, "a", "echo x > json.py"),
            event(4, "a", IMPORTS_JSON),
        )
    )
    assert opaque_reasons(enriched) == {"4": [JSON_SHADOWED]}


def test_a_python_run_without_a_directory_on_its_import_path_has_no_reason() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", "echo x > json.py"), event(2, "a", "python3 -I -c 'import json'"))
    )
    assert opaque_reasons(enriched) == {}


def test_a_module_file_that_a_later_event_writes_is_no_reason() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", IMPORTS_JSON), event(2, "a", "echo x > json.py"))
    )
    assert opaque_reasons(enriched) == {}


def test_a_module_file_in_the_sandbox_of_another_actor_is_no_reason() -> None:
    enriched = infer_shell_footprints(
        make_bundle(event(1, "b", "echo x > json.py"), event(2, "a", IMPORTS_JSON))
    )
    assert opaque_reasons(enriched) == {}


def test_a_module_file_that_another_actor_wrote_to_a_shared_directory_counts() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "b", "echo x > /registry/json.py"),
            event(2, "a", f"cd /registry && {IMPORTS_JSON}"),
        )
    )
    assert opaque_reasons(enriched) == {"2": [JSON_SHADOWED]}


def test_a_module_file_that_the_environment_recorded_counts() -> None:
    change = recorded_write(1, "file://a/workspace/json/__init__.py")
    enriched = infer_shell_footprints(
        make_bundle(event(1, "a", None), event(2, "a", IMPORTS_JSON), footprints=(change,))
    )
    assert opaque_reasons(enriched) == {"2": [JSON_SHADOWED]}


def test_a_python_run_in_a_directory_that_is_not_known_looks_in_every_directory() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "echo x > /srv/lib/json.py"),
            event(2, "a", f"cd $WHERE; {IMPORTS_JSON}"),
            event(3, "b", f"cd $WHERE; {IMPORTS_JSON}"),
        )
    )
    assert opaque_reasons(enriched) == {
        "2": ["unresolved:$WHERE", JSON_SHADOWED],
        "3": ["unresolved:$WHERE"],
    }


def test_the_reason_for_a_module_file_stands_beside_the_other_reasons_of_the_event() -> None:
    enriched = infer_shell_footprints(
        make_bundle(
            event(1, "a", "echo x > json.py"),
            event(2, "a", f"frobnicate; {RUN_BUILD}; {IMPORTS_JSON}; {IMPORTS_JSON}"),
        ),
        PROFILES,
    )
    assert opaque_reasons(enriched) == {"2": ["unknown-command:frobnicate", JSON_SHADOWED]}
    assert declared(enriched, "2") == DECLARED_BY_PROFILE
