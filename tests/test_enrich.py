from typing import Any

import pytest

from fieldkit.enrich import (
    EXTRACTOR,
    OPAQUE_LABEL,
    PROFILE_EXTRACTOR,
    infer_shell_footprints,
)
from fieldkit.model import (
    FILE_NAME_LABEL,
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


def event(seq: int, actor: str, command: str | None) -> Event:
    return Event(
        run_id=RUN_ID,
        event_id=str(seq),
        seq=seq,
        actor_id=actor,
        kind=EventKind.TOOL_CALL,
        operation="bash" if command else "submit_report",
        command=command,
        source_uri=f"memory://run#{seq}",
    )


def make_bundle(
    *events: Event,
    shell_cwd: str | None = "/workspace",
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
        actors=(
            Actor(run_id=RUN_ID, actor_id="a", kind=ActorKind.AGENT),
            Actor(run_id=RUN_ID, actor_id="b", kind=ActorKind.AGENT),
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


def test_without_a_run_cwd_relative_paths_start_at_the_root() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", "touch x"), shell_cwd=None))
    assert inferred(enriched) == {("1", "file://a/x", "write", "private")}


def test_a_repeated_effect_on_one_resource_gives_one_footprint() -> None:
    enriched = infer_shell_footprints(make_bundle(event(1, "a", "cat a.txt; cat a.txt")))
    assert inferred(enriched) == {("1", "file://a/workspace/a.txt", "read", "private")}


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
        make_bundle(event(1, "a", "echo x > tool/build.py"), event(2, "a", RUN_BUILD)),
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


def recorded_write(seq: int, resource: str) -> Footprint:
    """A write that the environment recorded at the event with this `seq`."""
    return Footprint(
        run_id=RUN_ID,
        event_id=str(seq),
        seq=seq,
        actor_id="a",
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
