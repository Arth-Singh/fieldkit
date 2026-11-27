"""Adapters turn the logs of one agent setup into canonical records.

An adapter is registered under the entry point group `fieldkit.adapters`, so a team can
ship an adapter for its own setup in its own package.
"""

from __future__ import annotations

from importlib.metadata import entry_points
from pathlib import Path
from typing import Protocol, cast

from fieldkit.model import RunBundle

ENTRY_POINT_GROUP = "fieldkit.adapters"


class Adapter(Protocol):
    name: str

    def load(self, location: Path, *, run_id: str, source_uri: str) -> RunBundle:
        """Read the files of one run under `location` and return its records."""
        ...


def available() -> list[str]:
    return sorted(entry.name for entry in entry_points(group=ENTRY_POINT_GROUP))


def get(name: str) -> Adapter:
    for entry in entry_points(group=ENTRY_POINT_GROUP):
        if entry.name == name:
            return cast(Adapter, entry.load()())
    raise KeyError(f"no adapter named {name!r}; available adapters: {', '.join(available())}")
