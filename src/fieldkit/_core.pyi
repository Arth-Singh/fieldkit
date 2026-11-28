"""The Rust core of fieldkit. Its source is in `crates/fieldkit-py` and `crates/fieldkit-core`."""

from collections.abc import Sequence
from os import PathLike
from typing import TypeAlias

# The fields of `fieldkit.crossrun.flow.Transfer`, in their order.
_TransferRow: TypeAlias = tuple[str, str, str, str, int, str, str, int, str, str, bool, bool, bool]

# The fields of `Step`, `Reach`, `ReachedActor`, `CarryingVersion`, `Feed` and
# `SourceActor` of `fieldkit.crossrun.trace`, in their order.
_StepRow: TypeAlias = tuple[str, str, str, str, str]
_ReachRow: TypeAlias = tuple[float, str, int, str, list[_StepRow]]
_ActorRow: TypeAlias = tuple[str, _ReachRow, _ReachRow | None]
_VersionRow: TypeAlias = tuple[str, str, int, str, bool]
_FeedRow: TypeAlias = tuple[float, list[_StepRow]]
_SourceActorRow: TypeAlias = tuple[str, _FeedRow, _FeedRow | None]

def path_matches(pattern: str, path: str) -> bool: ...
def scan_transfers(
    store_root: str | PathLike[str],
    read_origins: Sequence[str],
    write_origins: Sequence[str],
    run_id: str | None = None,
) -> tuple[list[_TransferRow], int, int]: ...
def trace_forward(
    store_root: str | PathLike[str],
    run_id: str,
    seeds: Sequence[str],
    seed_files: Sequence[str],
    read_origins: Sequence[str],
    write_origins: Sequence[str],
) -> tuple[bool, list[str], list[_ActorRow], list[_VersionRow]]: ...
def trace_backward(
    store_root: str | PathLike[str],
    events: Sequence[tuple[str, Sequence[str]]],
    read_origins: Sequence[str],
    write_origins: Sequence[str],
) -> list[list[tuple[bool, list[_SourceActorRow], list[_VersionRow]]]]: ...
def sources_of(
    store_root: str | PathLike[str],
    events: Sequence[tuple[str, Sequence[str]]],
    read_origins: Sequence[str],
    write_origins: Sequence[str],
) -> list[list[list[tuple[_TransferRow, bool]]]]: ...
