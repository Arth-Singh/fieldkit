from fieldkit.enrich import (
    EXTRACTOR,
    OPAQUE_LABEL,
    PROFILE_EXTRACTOR,
    infer_shell_footprints,
)
from fieldkit.model import (
    Actor,
    ActorKind,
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
)
from fieldkit.profiles import DeclaredEffect, Launcher, ProfileSet, ProgramProfile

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
    *events: Event, shell_cwd: str | None = "/workspace", footprints: tuple[Footprint, ...] = ()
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
    assert {(row.detail["profile"], row.detail["is_glob"]) for row in rows} == {
        ("build", True),
        ("build", False),
    }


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


def test_a_change_the_environment_recorded_counts_as_a_change() -> None:
    recorded = Footprint(
        run_id=RUN_ID,
        event_id="1",
        seq=1,
        actor_id="a",
        resource="file://a/workspace/tool/helper.py",
        resource_kind=ResourceKind.FILE,
        scope=Scope.PRIVATE,
        effect=Effect.WRITE,
        origin=Origin.OBSERVED,
        extractor="environment",
    )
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
