"""What an opaque reason can stand for: reads only, or a change as well.

Each opaque reason of an analysis names a part of the command that the analysis could not
settle. The scope of a reason says what that part can do:

- `Hides.CHANGES`: anything. A write, a delete, a run of a program that the analysis does not
  know, a send over the network, a change of the state of a process or of the system, or
  anything that is not proven to be a read.
- `Hides.READS`: reads of files, and nothing else. The paths of the reads, or some of them,
  are not known.

`Hides.CHANGES` is the default. A reason gets `Hides.READS` only where the code that gives it
proves that what it leaves unknown is a read: the effect that the model asks for on a path it
cannot name is `Effect.READ`, or the model of a tool states that no word of the tool can make
it change a file or run a program. A reason that a part gives with both scopes counts with
`Hides.CHANGES`.

An analysis whose reasons all have `Hides.READS` knows every change that the command makes:
each write and delete is among its effects, under the assumptions of the analysis. Its reads
are not known in full.
"""

from __future__ import annotations

from enum import Enum

from fieldkit.model import Effect


class Hides(Enum):
    """What an opaque reason can stand for."""

    READS = "reads"
    CHANGES = "changes"


def hides_for(effect: Effect) -> Hides:
    """Return what an unknown path hides when the command has `effect` on it."""
    return Hides.READS if effect is Effect.READ else Hides.CHANGES


class Reasons:
    """Opaque reasons in the order they first came up, each with the widest scope it had."""

    def __init__(self) -> None:
        self._scopes: dict[str, Hides] = {}

    def add(self, reason: str, hides: Hides) -> None:
        if self._scopes.get(reason) is not Hides.CHANGES:
            self._scopes[reason] = hides

    def update(self, reasons: tuple[str, ...], reads: tuple[str, ...]) -> None:
        """Add the reasons of another analysis: `reads` are those of them with `Hides.READS`."""
        read_only = set(reads)
        for reason in reasons:
            self.add(reason, Hides.READS if reason in read_only else Hides.CHANGES)

    def __contains__(self, reason: object) -> bool:
        return reason in self._scopes

    def all(self) -> tuple[str, ...]:
        return tuple(self._scopes)

    def reads(self) -> tuple[str, ...]:
        """Return the reasons that stand only for reads."""
        return tuple(reason for reason, hides in self._scopes.items() if hides is Hides.READS)
