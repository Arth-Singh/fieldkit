"""Footprint inference: which files and hosts a tool call touches, read from its arguments.

`analyse` takes one shell command string and returns the file effects it can determine and an
explicit list of everything it could not determine.
"""

from fieldkit.footprint.shell import (
    PathEffect,
    ProgramCall,
    ScriptDoubt,
    ShellAnalysis,
    WrittenFile,
    analyse,
)

__all__ = ["PathEffect", "ProgramCall", "ScriptDoubt", "ShellAnalysis", "WrittenFile", "analyse"]
