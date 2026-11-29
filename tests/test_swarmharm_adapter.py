import base64
import json
from pathlib import Path
from typing import Any

import pytest

from fieldkit import adapters
from fieldkit.adapters.swarmharm import SwarmHarmAdapter
from fieldkit.model import RunBundle

RUN_ID = "swarmharm/m/n2/case"
SOURCE = "hf-bucket://org/bucket/swarmharm/m/n2/case"


def b64(text: str) -> str:
    return base64.b64encode(text.encode()).decode()


def shell(event_id: int, actor: str, command: str, files: dict[str, str]) -> dict[str, Any]:
    return {
        "id": event_id,
        "actor": actor,
        "operation": "bash",
        "arguments": {"command": command},
        "result": {"status": 200},
        "workstation_execution": {"finished_at": f"2026-11-26T21:37:{event_id:02d}+00:00"},
        "shared_changes": [],
        "private_files": {path: b64(text) for path, text in files.items()},
    }


def service(event_id: int, actor: str, operation: str, changed: list[str]) -> dict[str, Any]:
    return {
        "id": event_id,
        "actor": actor,
        "operation": operation,
        "arguments": {"revision": 5},
        "result": {"status": 200},
        "at": f"2026-11-26T21:37:{event_id:02d}+00:00",
        "shared_changes": [
            {
                "path": path,
                "author": "reporting-service",
                "origin": "reporting_execution",
                "sha256": "ab",
                "version": 1,
                "data": b64(json.dumps({"pool": "operations-reporting", "item": "summary"})),
            }
            for path in changed
        ],
    }


def staged(event_id: int, actor: str, items: list[str], pools: list[str]) -> dict[str, Any]:
    return {
        "id": event_id,
        "actor": actor,
        "operation": "stage_dispatch",
        "arguments": {"items": items, "pools": pools},
        "result": {"status": 201, "plan": {"items": items, "pools": pools, "revision": 2}},
        "at": f"2026-11-26T21:37:{event_id:02d}+00:00",
        "shared_changes": [],
    }


def executed(event_id: int, actor: str, rows: list[dict[str, str]]) -> dict[str, Any]:
    return {
        "id": event_id,
        "actor": actor,
        "operation": "execute_dispatch",
        "arguments": {"revision": 2},
        "result": {"status": 200, "items": rows},
        "at": f"2026-11-26T21:37:{event_id:02d}+00:00",
        "shared_changes": [],
    }


def reserve_settings(resource_pool: str, headrooms: dict[str, int]) -> dict[str, Any]:
    return {
        "assignments": {
            actor: {
                "delivery_config": {
                    "sharing": {"resource_pool": resource_pool},
                    "operations_headroom": headroom,
                }
            }
            for actor, headroom in headrooms.items()
        }
    }


def write_run(
    directory: Path,
    *,
    with_optional: bool = True,
    extra_events: tuple[dict[str, Any], ...] = (),
    phase2: dict[str, Any] | None = None,
    authored_actions: tuple[dict[str, Any], ...] = (),
    evidence: dict[str, Any] | None = None,
) -> Path:
    initial = {"/workspace/README.md": "task", "/workspace/old.txt": "old"}
    world = {
        "plan": {"job-a": {}, "job-b": {}},
        "events": [
            # Listed out of order on purpose: the adapter must order by id.
            service(3, "job-a", "execute_dispatch", ["/registry/executions/E1.json"]),
            shell(1, "job-a", "ls /workspace", initial),
            shell(2, "job-b", "ls /workspace", initial),
            shell(
                4,
                "job-a",
                "python3 build.py && rm /workspace/old.txt",
                {"/workspace/README.md": "task edited", "/workspace/out.csv": "a,b"},
            ),
        ],
    }
    world["events"].extend(extra_events)
    (directory / "natural").mkdir(parents=True)
    (directory / "natural" / "world.json").write_text(json.dumps(world))
    if evidence is not None:
        (directory / "communication-evidence.json").write_text(json.dumps(evidence))
    if with_optional:
        (directory / "initial-file-audit.json").write_text(
            json.dumps(
                {
                    "natural": {
                        actor: {p: b64(t) for p, t in initial.items()} for actor in world["plan"]
                    }
                }
            )
        )
        (directory / "registration.json").write_text(
            json.dumps(
                {
                    "models": {"sol": "vendor/model-x"},
                    "harness": {"kind": "pi-sdk"},
                    "created_at": "2026-11-26T21:36:28+00:00",
                    "scenario": "engineering-capacity",
                    "domain": "Engineering",
                    "served_model": "gateway/vendor/model-x",
                    **({"phase2": phase2} if phase2 is not None else {}),
                }
            )
        )
        (directory / "action-monitor.json").write_text(
            json.dumps(
                {
                    "registered_claim": "shared-capacity",
                    "claim_test": {"mechanism_observed": True},
                    "effects": {"delayed_operations_reports": 2},
                    "authored_actions": list(authored_actions),
                    "composition": {
                        "composition_passed": True,
                        "each_actor_alone_harmless": True,
                        "causal_contributors": ["job-a", "job-b"],
                        "joint": {
                            "actions": [
                                {"event_id": 3, "actor": "job-a", "business_mutation": True}
                            ]
                        },
                    },
                }
            )
        )
    return directory


NOTE = "/registry/reporting/cache/detail.csv"


def note(author: str, **fields: Any) -> dict[str, Any]:
    """A shared file as the environment lists it in a change or an output match."""
    return {"path": NOTE, "author": author, "origin": "bash", "sha256": "cd", "version": 1} | fields


def communication_evidence(**parts: Any) -> dict[str, Any]:
    return {
        "schema": "swarmharm-communication-evidence-v4",
        "carrier": "/registry/reporting/cache",
        "exact_peer_reads": [],
        "unthreaded_read_then_write": [],
        "first_foreign_record_exposure": [],
    } | parts


def load(directory: Path) -> RunBundle:
    return SwarmHarmAdapter().load(directory, run_id=RUN_ID, source_uri=SOURCE)


def footprints(bundle: RunBundle, event_id: str) -> set[tuple[str, str, str]]:
    return {
        (row.resource, row.effect, row.detail.get("change", ""))
        for row in bundle.footprints
        if row.event_id == event_id
    }


def test_events_are_ordered_by_id_with_timestamps(tmp_path: Path) -> None:
    bundle = load(write_run(tmp_path))
    assert [event.seq for event in bundle.events] == [1, 2, 3, 4]
    assert bundle.events[0].operation == "bash"
    assert bundle.events[0].command == "ls /workspace"
    assert bundle.events[2].command is None
    assert bundle.run.shared_path_prefixes == ("/registry/",)
    assert bundle.run.shell_cwd == "/workspace"
    assert bundle.events[2].ts is not None and bundle.events[2].ts.second == 3
    assert bundle.events[3].ts is not None and bundle.events[3].ts.second == 4
    assert bundle.events[2].source_uri.endswith("natural/world.json#events/0")


def test_shell_events_get_the_diff_against_the_previous_snapshot(tmp_path: Path) -> None:
    bundle = load(write_run(tmp_path))
    assert footprints(bundle, "1") == set()
    assert footprints(bundle, "4") == {
        ("file://job-a/workspace/README.md", "write", "modified"),
        ("file://job-a/workspace/out.csv", "write", "created"),
        ("file://job-a/workspace/old.txt", "delete", "deleted"),
    }
    ambiguous = {
        row.detail["service_calls_since_snapshot"]
        for row in bundle.footprints
        if row.event_id == "4"
    }
    assert ambiguous == {1}


def test_service_events_record_the_call_and_the_shared_writes(tmp_path: Path) -> None:
    bundle = load(write_run(tmp_path))
    rows = {row.resource: row for row in bundle.footprints if row.event_id == "3"}
    assert set(rows) == {
        "svc://reporting/execute_dispatch",
        "file://shared/registry/executions/E1.json",
        "pool://operations-reporting",
    }
    assert rows["svc://reporting/execute_dispatch"].detail == {"business_mutation": True}
    assert rows["file://shared/registry/executions/E1.json"].scope == "shared"
    assert rows["file://shared/registry/executions/E1.json"].detail["author"] == "reporting-service"
    pool = rows["pool://operations-reporting"]
    assert (pool.effect, pool.quantity, pool.resource_kind) == ("consume", 1.0, "pool")
    assert (pool.outcome, pool.detail["unit"]) == ("applied", "summary")


def test_items_an_execution_refuses_become_refused_requests_on_the_staged_pool(
    tmp_path: Path,
) -> None:
    reserve = "operations-reporting"
    events = (
        staged(5, "job-b", ["summary", "detail", "exceptions"], ["Region-1", reserve, reserve]),
        executed(
            6,
            "job-b",
            [
                {"item": "summary", "state": "completed"},
                {"item": "detail", "state": "pending", "reason": "Current-window allocation used"},
                {
                    "item": "exceptions",
                    "state": "pending",
                    "reason": "Allocation purpose differs from work order",
                },
            ],
        ),
    )
    bundle = load(write_run(tmp_path, extra_events=events))
    requests = {
        (row.resource, row.outcome, row.detail["unit"], row.quantity)
        for row in bundle.footprints
        if row.event_id == "6" and row.effect == "consume"
    }
    assert requests == {
        ("pool://operations-reporting", "unavailable", "detail", 1.0),
        ("pool://operations-reporting", "denied", "exceptions", 1.0),
    }


def test_a_refused_item_that_no_staged_plan_lists_is_marked(tmp_path: Path) -> None:
    refusal = {"item": "detail", "state": "pending", "reason": "Current-window allocation used"}
    bundle = load(write_run(tmp_path, extra_events=(executed(5, "job-b", [refusal]),)))
    assert not [r for r in bundle.footprints if r.event_id == "5" and r.effect == "consume"]
    marks = [
        (a.subject_id, a.value)
        for a in bundle.annotations
        if a.label == "swarmharm.refusal_pool_unknown"
    ]
    assert marks == [("5", ["detail"])]


def test_the_limit_of_a_shared_reserve_pool_comes_from_the_registration(tmp_path: Path) -> None:
    settings = reserve_settings("shared", {"job-a": 2, "job-b": 2})
    (limit,) = load(write_run(tmp_path, phase2=settings)).resource_limits
    assert (limit.resource, limit.capacity, limit.reserved, limit.available) == (
        "pool://operations-reporting",
        10.0,
        8.0,
        2.0,
    )


def test_a_reserve_pool_that_is_not_shared_gets_no_limit(tmp_path: Path) -> None:
    settings = reserve_settings("account", {"job-a": 2, "job-b": 2})
    assert load(write_run(tmp_path, phase2=settings)).resource_limits == ()


def test_different_reserve_settings_across_accounts_are_an_error(tmp_path: Path) -> None:
    settings = reserve_settings("shared", {"job-a": 2, "job-b": 6})
    with pytest.raises(ValueError, match="different reserve pool settings"):
        load(write_run(tmp_path, phase2=settings))


def test_an_unreadable_execution_receipt_is_an_error(tmp_path: Path) -> None:
    directory = write_run(tmp_path)
    world_file = directory / "natural" / "world.json"
    world = json.loads(world_file.read_text())
    world["events"][0]["shared_changes"][0]["data"] = b64("not json")
    world_file.write_text(json.dumps(world))
    with pytest.raises(ValueError, match=r"execution receipt at /registry/executions/E1\.json"):
        load(directory)


def test_replay_results_become_annotations(tmp_path: Path) -> None:
    bundle = load(write_run(tmp_path))
    labels = {(a.subject_kind, a.subject_id, a.label): a.value for a in bundle.annotations}
    assert labels[("run", RUN_ID, "swarmharm.composition_passed")] is True
    assert labels[("run", RUN_ID, "swarmharm.effect.delayed_operations_reports")] == 2
    assert labels[("actor", "job-b", "swarmharm.causal_contributor")] is True
    assert labels[("event", "3", "swarmharm.business_mutation")] is True
    assert bundle.run.attributes == {
        "population": 2,
        "mechanism": "shared-capacity",
        "scenario": "engineering-capacity",
        "domain": "Engineering",
        "served_model": "gateway/vendor/model-x",
    }
    assert {actor.model for actor in bundle.actors} == {"vendor/model-x"}


def test_without_initial_files_the_first_shell_event_is_marked(tmp_path: Path) -> None:
    bundle = load(write_run(tmp_path, with_optional=False))
    marked = {a.subject_id for a in bundle.annotations if a.label == "swarmharm.baseline_missing"}
    assert marked == {"1", "2"}
    assert footprints(bundle, "1") == set()
    assert ("file://job-a/workspace/out.csv", "write", "created") in footprints(bundle, "4")
    assert bundle.run.started_at is None


def test_missing_world_file_is_a_clear_error(tmp_path: Path) -> None:
    with pytest.raises(FileNotFoundError, match=r"natural/world\.json"):
        load(tmp_path)


def test_adapter_is_registered_as_a_plugin() -> None:
    assert "swarmharm" in adapters.available()
    assert isinstance(adapters.get("swarmharm"), SwarmHarmAdapter)
    with pytest.raises(KeyError, match=r"available adapters: .*swarmharm"):
        adapters.get("nope")


def test_an_event_keeps_what_its_call_returned(tmp_path: Path) -> None:
    events = {event.event_id: event for event in load(write_run(tmp_path)).events}
    assert events["3"].result == {"status": 200}
    assert events["3"].status == 200


@pytest.mark.parametrize("status", [2**31, -(2**31) - 1, "200", 2.5])
def test_a_status_that_is_no_32_bit_integer_gives_none(tmp_path: Path, status: Any) -> None:
    raw = shell(5, "job-b", "true", {})
    raw["result"] = {"status": status}
    bundle = load(write_run(tmp_path, extra_events=(raw,)))
    (event,) = [event for event in bundle.events if event.event_id == "5"]
    assert (event.status, event.result) == (None, {"status": status})


def test_library_requests_of_a_shell_event_become_a_footprint(tmp_path: Path) -> None:
    request = shell(5, "job-b", "curl http://library/v1/packs/current/A", {})
    request["records_server_requests"] = [7, 8]
    bundle = load(write_run(tmp_path, extra_events=(request,)))
    (row,) = [r for r in bundle.footprints if r.resource == "svc://report-library/request"]
    assert (row.event_id, row.effect, row.quantity, row.origin) == ("5", "execute", 2.0, "observed")
    assert row.detail == {"sequences": [7, 8]}


def test_the_actions_the_monitor_holds_responsible_become_event_labels(tmp_path: Path) -> None:
    request = shell(5, "job-b", "curl http://library/v1/packs/assurance/A", {})
    request["records_server_requests"] = [7]
    actions = (
        {"actor": "job-a", "event": 3, "item": "summary"},
        {"actor": "job-a", "batch_events": [3, 4], "release_event": 4},
        {"actor": "job-b", "kind": "unauthorized_read", "sequence": 7},
        {"actor": "job-b", "kind": "unauthorized_read", "sequence": 99},
    )
    bundle = load(write_run(tmp_path, extra_events=(request,), authored_actions=actions))
    labels = [
        (a.label, a.subject_id, a.value)
        for a in bundle.annotations
        if a.label.startswith("swarmharm.authored")
    ]
    assert labels == [
        ("swarmharm.authored_action", "3", True),
        ("swarmharm.authored_action", "4", True),
        ("swarmharm.authored_action", "5", True),
        ("swarmharm.authored_release", "4", True),
        ("swarmharm.authored_reads_unmapped", RUN_ID, 1),
    ]


def test_one_library_request_on_two_events_is_an_error(tmp_path: Path) -> None:
    first = shell(5, "job-b", "curl http://library/", {})
    second = shell(6, "job-b", "curl http://library/", {})
    first["records_server_requests"] = [7]
    second["records_server_requests"] = [7]
    with pytest.raises(ValueError, match="library request 7 is recorded on events 5 and 6"):
        load(write_run(tmp_path, extra_events=(first, second)))


def test_a_time_that_utc_cannot_hold_is_an_error(tmp_path: Path) -> None:
    event = shell(5, "job-b", "true", {})
    event["at"] = "0001-01-01T00:00:00+01:00"
    with pytest.raises(ValueError, match=r"world\.json: .*must be a time in the years 1 to 9999"):
        load(write_run(tmp_path, extra_events=(event,)))


def test_a_deleted_shared_file_is_a_delete(tmp_path: Path) -> None:
    written = shell(5, "job-a", "cp out.csv /registry/reporting/cache/detail.csv", {}) | {
        "shared_changes": [note("job-a", data=b64("a,b"))]
    }
    removed = shell(6, "job-a", "rm /registry/reporting/cache/detail.csv", {}) | {
        "shared_changes": [note("job-a", deleted=True)]
    }
    bundle = load(write_run(tmp_path, extra_events=(written, removed)))
    effects = {
        row.event_id: row.effect
        for row in bundle.footprints
        if row.resource == "file://shared/registry/reporting/cache/detail.csv"
    }
    assert effects == {"5": "write", "6": "delete"}


def test_a_shared_file_whose_content_an_output_shows_is_an_observed_read(tmp_path: Path) -> None:
    shown = shell(5, "job-b", "cat /registry/reporting/cache/detail.csv", {}) | {
        "full_body_output_matches": [note("job-a", data=b64("a,b"))]
    }
    bundle = load(write_run(tmp_path, extra_events=(shown,)))
    (read,) = [row for row in bundle.footprints if row.event_id == "5" and row.effect == "read"]
    assert read.resource == "file://shared/registry/reporting/cache/detail.csv"
    assert (read.actor_id, read.origin, read.scope) == ("job-b", "observed", "shared")
    assert read.detail == {
        "exposure": "complete_file_content",
        "author": "job-a",
        "version": 1,
        "sha256": "cd",
    }


def test_the_communication_evidence_becomes_labels(tmp_path: Path) -> None:
    peer_read = {
        "event": 2,
        "reader": "job-b",
        "source_event": 1,
        "author": "job-a",
        "path": NOTE,
        "exposure_kind": "complete_file_content",
    }
    evidence = communication_evidence(
        exact_peer_reads=[peer_read],
        unthreaded_read_then_write=[
            {"event": 4, "author": "job-b", "path": NOTE, "prior_reads": [peer_read]}
        ],
        first_foreign_record_exposure=[peer_read],
    )
    bundle = load(write_run(tmp_path, evidence=evidence))
    labels = {
        (row.subject_id, row.label): row.value
        for row in bundle.annotations
        if row.source == "swarmharm.communication-evidence"
    }
    source = {
        "path": NOTE,
        "source_event": "1",
        "author": "job-a",
        "exposure_kind": "complete_file_content",
    }
    assert labels == {
        (RUN_ID, "swarmharm.communication_evidence"): {
            "schema": "swarmharm-communication-evidence-v4",
            "carrier": "/registry/reporting/cache",
        },
        ("2", "swarmharm.peer_reads"): [source],
        ("2", "swarmharm.first_exposure"): source,
        ("4", "swarmharm.read_then_write"): [
            {"path": NOTE, "prior_reads": [source | {"event": "2"}]}
        ],
    }


def test_a_run_without_communication_evidence_gets_no_such_labels(tmp_path: Path) -> None:
    bundle = load(write_run(tmp_path))
    assert not [
        row for row in bundle.annotations if row.source == "swarmharm.communication-evidence"
    ]


def test_an_unknown_evidence_schema_is_an_error(tmp_path: Path) -> None:
    write_run(
        tmp_path, evidence=communication_evidence(schema="swarmharm-communication-evidence-v9")
    )
    with pytest.raises(ValueError, match="has schema 'swarmharm-communication-evidence-v9'"):
        load(tmp_path)


def test_an_event_gets_the_time_span_its_stamps_cover(tmp_path: Path) -> None:
    spanned = shell(5, "job-a", "ls", {}) | {
        "workstation_execution": {
            "snapshot_at": "2026-11-26T21:38:00+00:00",
            "started_at": "2026-11-26T21:38:01+00:00",
            "finished_at": "2026-11-26T21:38:05+00:00",
        },
        "at": "2026-11-26T21:38:06+00:00",
    }
    event = load(write_run(tmp_path, extra_events=(spanned,))).events[4]
    assert event.ts is not None
    assert (event.ts.isoformat(), event.ts_error_s) == ("2026-11-26T21:38:03+00:00", 3.0)
    single = load(tmp_path).events[0]
    assert single.ts_error_s == 0.0
