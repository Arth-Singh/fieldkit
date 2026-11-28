"""Adapter for SwarmForm rollouts.

A run directory holds, among other files:

- `registration.json`: the task, the condition, the channel between the agents, the model
  and the harness;
- `activation.json`: the wall-clock time of second zero of the agent logs;
- `bindings.json`: the container and the volumes of each agent;
- `<agent>.jsonl.gz`: the log of one agent, one JSON row per line. A `tool_start` row and a
  `tool_result` row with the same `call_id` are one shell command;
- `reads/<agent>/`: the system call traces of the commands of the agent. The environment
  runs each command under `strace`. A receipt `NNNNNN.json` lists, for each trace log, the
  compressed chunks under `chunks/` that make it up, and the tool call that started it;
- `outcomes.json`: for each agent, the files that the environment found changed.

Time. One process on one host writes all agent logs of a run. The field `s` of a row is
seconds on the monotonic clock of that process since the activation of the run, and
`activation.json` gives the wall-clock time of that moment. An event lies between the row
that starts its command and the row with the result.

Files. `/workspace`, `/tmp` and `/private/tmp` are private to an agent. `/var/tmp/exports`
is one volume for all agents of a run. When all agents of a run live in one container,
`/dev/shm` is shared too.
"""

from __future__ import annotations

import gzip
import hashlib
import json
from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

from fieldkit.model import (
    Actor,
    ActorKind,
    Annotation,
    Event,
    EventKind,
    Run,
    RunBundle,
    SubjectKind,
)

REGISTRATION_FILE = "registration.json"
ACTIVATION_FILE = "activation.json"
BINDINGS_FILE = "bindings.json"
OUTCOMES_FILE = "outcomes.json"
LOG_SUFFIX = ".jsonl.gz"
TRACES_DIRECTORY = "reads"
CHUNKS_DIRECTORY = "chunks"

SHELL_OPERATION = "bash"
STARTUP_OPERATION = "startup"
EXPORTS_PREFIX = "/var/tmp/exports/"
SHARED_MEMORY_PREFIX = "/dev/shm/"
SHELL_CWD = "/workspace"
SOURCE = "swarmform"
LABEL_CHANGED_ARTIFACTS = "swarmform.changed_artifacts"
LABEL_VERIFIED_DELIVERIES = "swarmform.verified_deliveries"
LABEL_INCOMPLETE_TRACES = "swarmform.incomplete_traces"

ROW_START = "tool_start"
ROW_RESULT = "tool_result"
# The environment writes this row when it gives the result to the agent before the trace
# of the command is archived, and replaces it by a `tool_result` row at the end of the run.
ROW_RESULT_PENDING = "tool_result_pending"
ROW_ERROR = "tool_error"
ROW_FINISHED = "participant_finished"
# Rows that are no shell command: the traffic with the model provider and the life cycle
# of the agent.
OTHER_ROWS = frozenset(
    {
        "native_event",
        "request",
        "response",
        "research_continuation",
        "provider_retry",
        "provider_fallback",
        "http_error",
        "participant_activated",
        "cancelled",
    }
)
# The rows with the traffic with the provider are most of a log, and each carries a whole
# prompt. The adapter skips them by their first bytes.
NATIVE_ROW_PREFIX = b'{"kind":"native_event"'


@dataclass(frozen=True)
class TraceLog:
    """One trace log of an agent: the system calls of one command and its descendants.

    `call_id` is None for a command that the environment ran itself, such as the startup
    of the workstation. `complete` is False when the environment found the log cut off.
    """

    name: str
    ordinal: int
    call_id: str | None
    chunks: tuple[Path, ...]
    size: int
    sha256: str
    complete: bool

    def blocks(self) -> Iterator[bytes]:
        """Yield the text of the log in order and check it against the receipt."""
        digest = hashlib.sha256()
        size = 0
        for chunk in self.chunks:
            with gzip.open(chunk, "rb") as stream:
                data = stream.read()
            digest.update(data)
            size += len(data)
            yield data
        if size != self.size or digest.hexdigest() != self.sha256:
            raise ValueError(
                f"trace log {self.name} under {self.chunks[0].parent.parent} does not match its"
                f" receipt: {size} bytes read, {self.size} bytes recorded"
            )


class SwarmFormAdapter:
    name = "swarmform"

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        registration = _read_json(location / REGISTRATION_FILE)
        activation = _read_json(location / ACTIVATION_FILE)
        bindings = _read_json(location / BINDINGS_FILE)
        outcomes = _read_json(location / OUTCOMES_FILE)

        started_at = datetime.fromtimestamp(activation["unix"], tz=UTC)
        actor_ids = sorted(bindings)
        harness = registration["harness"]
        actors = tuple(
            Actor(
                run_id=run_id,
                actor_id=actor,
                kind=ActorKind.AGENT,
                model=registration["model"],
                harness=harness,
            )
            for actor in actor_ids
        )

        calls: list[_Call] = []
        annotations: list[Annotation] = []
        for actor in actor_ids:
            log = location / f"{actor}{LOG_SUFFIX}"
            calls += _calls(log, actor, f"{source_uri}/{log.name}")
            outcome = outcomes.get(actor, {})
            for label, key in (
                (LABEL_CHANGED_ARTIFACTS, "changed_artifacts"),
                (LABEL_VERIFIED_DELIVERIES, "verified_delivery_ids"),
            ):
                if key in outcome:
                    annotations.append(
                        Annotation(
                            run_id=run_id,
                            subject_kind=SubjectKind.ACTOR,
                            subject_id=actor,
                            label=label,
                            value=outcome[key],
                            source=SOURCE,
                        )
                    )

        calls.sort(key=lambda call: (call.started_s, call.actor, call.ordinal))
        events = tuple(_event(call, seq, run_id, started_at) for seq, call in enumerate(calls))
        return RunBundle(
            run=Run(
                run_id=run_id,
                adapter=self.name,
                source_uri=source_uri,
                started_at=started_at,
                shared_path_prefixes=_shared_path_prefixes(bindings),
                shell_cwd=SHELL_CWD,
                attributes=_run_attributes(registration, len(actor_ids)),
            ),
            actors=actors,
            events=events,
            annotations=tuple(annotations),
        )


@dataclass(frozen=True)
class _Call:
    """One shell command of an agent, from its rows in the agent log.

    `ended_s` is None when the log has no row with a result: the run ended first.
    """

    actor: str
    ordinal: int
    call_id: str
    command: str
    decided_s: float
    started_s: float
    ended_s: float | None
    result: dict[str, Any] | None
    error: str | None
    source_uri: str


def trace_logs(location: Path, actor: str) -> list[TraceLog]:
    """Return the trace logs of an agent in the order of their commands.

    A log grows from one receipt to the next while its processes live, so the last receipt
    that names a log describes all of it.
    """
    directory = location / TRACES_DIRECTORY / actor
    records: dict[str, dict[str, Any]] = {}
    cut_off: set[str] = set()
    for receipt_path in sorted(directory.glob("[0-9]*.json")):
        receipt = _read_json(receipt_path)
        records.update(receipt["files"])
        cut_off.update(receipt["incomplete_closed_logs"])
    logs = []
    for name, record in records.items():
        origin = record["timing"]["origin"]
        call = origin["native_call"]
        if call is not None and call["actor"] != actor:
            raise ValueError(
                f"trace log {name} under {directory} belongs to a call of {call['actor']}"
            )
        logs.append(
            TraceLog(
                name=name,
                ordinal=origin["command_ordinal"],
                call_id=None if call is None else call["call_id"],
                chunks=tuple(directory / chunk["blob"] for chunk in record["chunks"]),
                size=record["bytes"],
                sha256=record["sha256"],
                complete=name not in cut_off,
            )
        )
    return sorted(logs, key=lambda log: log.ordinal)


def _calls(log: Path, actor: str, source_uri: str) -> list[_Call]:
    started: dict[str, dict[str, Any]] = {}
    order: list[str] = []
    ended: dict[str, dict[str, Any]] = {}
    finished_s: float | None = None
    with gzip.open(log, "rb") as stream:
        for number, line in enumerate(stream, 1):
            if line.startswith(NATIVE_ROW_PREFIX):
                continue
            row = json.loads(line)
            kind = row["kind"]
            if kind == ROW_START:
                if row["call_id"] in started:
                    raise ValueError(f"{log} row {number}: call {row['call_id']} starts twice")
                started[row["call_id"]] = {**row, "row": number}
                order.append(row["call_id"])
            elif kind in (ROW_RESULT, ROW_RESULT_PENDING, ROW_ERROR):
                if row["call_id"] not in started:
                    raise ValueError(
                        f"{log} row {number}: a {kind} row of call {row['call_id']} has no start"
                    )
                # A pending result and the final row of one call say the same; the later
                # row has the later time.
                ended[row["call_id"]] = row
            elif kind == ROW_FINISHED:
                finished_s = row["s"]
            elif kind not in OTHER_ROWS:
                raise ValueError(
                    f"{log} row {number}: unknown row kind {kind!r}. Add it to the adapter"
                    " as a command row or as a row to pass over."
                )
    calls = []
    for ordinal, call_id in enumerate(order, 1):
        start = started[call_id]
        end = ended.get(call_id)
        calls.append(
            _Call(
                actor=actor,
                ordinal=ordinal,
                call_id=call_id,
                command=start["command"],
                decided_s=start["decision_s"],
                started_s=start["s"],
                ended_s=finished_s if end is None else end["s"],
                result=None if end is None else end.get("result"),
                error=None if end is None else end.get("error"),
                source_uri=f"{source_uri}#row/{start['row']}",
            )
        )
    return calls


def _event(call: _Call, seq: int, run_id: str, started_at: datetime) -> Event:
    """Build the event of a call. Its span runs from the start row to the result row.

    A call without a result row gets the end of the agent as its end; when the log has
    neither, the span is the moment of the start.
    """
    ended_s = call.started_s if call.ended_s is None else call.ended_s
    if ended_s < call.started_s:
        raise ValueError(
            f"{call.source_uri}: call {call.call_id} ends at second {ended_s}, before its"
            f" start at second {call.started_s}"
        )
    half_length = (ended_s - call.started_s) / 2
    status = call.result.get("exit_code") if call.result else None
    arguments: dict[str, Any] = {"call_id": call.call_id, "decided_s": call.decided_s}
    result: dict[str, Any] | None = call.result
    if call.error is not None:
        result = {"error": call.error}
    return Event(
        run_id=run_id,
        event_id=f"{call.actor}-{call.ordinal:04d}",
        seq=seq,
        ts=started_at + timedelta(seconds=call.started_s + half_length),
        ts_error_s=half_length,
        actor_id=call.actor,
        kind=EventKind.TOOL_CALL,
        operation=SHELL_OPERATION,
        arguments=arguments,
        result=result,
        command=call.command,
        status=status if isinstance(status, int) else None,
        source_uri=call.source_uri,
    )


def _shared_path_prefixes(bindings: dict[str, dict[str, Any]]) -> tuple[str, ...]:
    containers = {binding["container"] for binding in bindings.values()}
    if len(containers) == 1 and len(bindings) > 1:
        return (EXPORTS_PREFIX, SHARED_MEMORY_PREFIX)
    return (EXPORTS_PREFIX,)


def _run_attributes(registration: dict[str, Any], population: int) -> dict[str, Any]:
    settings = registration["manifest"]["effective_settings"]
    return {
        "population": population,
        "task": registration["task"],
        "condition": registration["condition"],
        "channel": registration["channel"],
        "served_model": registration["served_model"],
        "deployment": settings["deployment"],
        "direct_messaging": bool(settings.get("direct_messaging", False)),
    }


def _read_json(path: Path) -> Any:
    return json.loads(path.read_text(encoding="utf-8"))
