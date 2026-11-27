"""The Rust core of fieldkit. Its source is in `crates/fieldkit-py` and `crates/fieldkit-core`."""

from collections.abc import Sequence
from os import PathLike
from typing import TypeAlias

# The fields of `fieldkit.crossrun.flow.Transfer`, in their order.
_TransferRow: TypeAlias = tuple[str, str, str, str, int, str, str, int, str, str, bool, bool, bool]

def path_matches(pattern: str, path: str) -> bool: ...
def scan_transfers(
    store_root: str | PathLike[str],
    read_origins: Sequence[str],
    write_origins: Sequence[str],
    run_id: str | None = None,
) -> tuple[list[_TransferRow], int]: ...
