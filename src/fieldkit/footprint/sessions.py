"""Commands that can start a shell or a terminal session that reads the input after them.

In a log of keystrokes (a terminal that an agent types into), the text after such a command
goes to the new shell, not to the shell that ran the command: after `su -` that shell is in
the home directory of the user; after `ssh host`, `chroot DIR` or `docker exec -it`, it is
on another host or under another root, where no path of the local file system means what it
says. A shell that runs each command on its own (`bash -c`) gives the new session no input,
so there the rule only costs precision.

`session_of` reads the words of one command. It errs towards a session: a word it cannot
read never proves that the command runs no session. The commands it knows are a list, and
the list is not complete: a command it does not name (`vagrant ssh`, a program of the task)
is not a session here, although it is opaque in its own event. A shell started with no
script (`bash`) is not a session here: it starts in the directory of the shell that runs
it, and the analysis follows `cd` and `exit` in it.
"""

from __future__ import annotations

import posixpath
import re
from collections.abc import Sequence
from enum import Enum


class Session(Enum):
    """Where the input after a command can go."""

    # Another shell on the same file system, in a directory the command does not show.
    SAME_SYSTEM = "same-system"
    # A shell on another host or under another root directory.
    ELSEWHERE = "elsewhere"


# The words of a command; None stands for a word whose value the analysis does not know.
Words = Sequence[str | None]

_SHELLS = frozenset({"sh", "bash", "dash", "zsh", "ksh", "mksh", "ash", "fish", "tcsh", "csh"})
_ALWAYS_ELSEWHERE = frozenset(
    {"mosh", "telnet", "rlogin", "rsh", "nsenter", "systemd-nspawn", "toolbox", "distrobox"}
)
_ALWAYS_SAME_SYSTEM = frozenset({"login", "newgrp"})
_CONTAINER_TOOLS = frozenset({"docker", "podman", "nerdctl", "kubectl", "oc"})
_SHORT_CLUSTER = re.compile(r"-[A-Za-z0-9]+")

# ssh(1): the options that take a value, and the forms that run no session.
_SSH_VALUE_OPTIONS = frozenset("BbcDEeFIiJLlmOoPpQRSWw")
# sudo(8): the options that take a value, short and long.
_SUDO_VALUE_OPTIONS = frozenset("CDghprTtUu")
_SUDO_LONG_VALUE_OPTIONS = frozenset(
    {
        "user",
        "group",
        "chdir",
        "prompt",
        "role",
        "type",
        "host",
        "close-from",
        "other-user",
        "command-timeout",
    }
)
# tmux(1): the options before the command that take a value, and the commands that start or
# join a session in the foreground.
_TMUX_VALUE_OPTIONS = frozenset("cfLST")
_TMUX_SESSION_COMMANDS = frozenset({"new-session", "new", "attach-session", "attach", "a", "at"})
_SCREEN_NO_SESSION = frozenset({"-ls", "-list", "-wipe", "-v", "-version", "-X", "-Q"})
# The global options of the container tools that take a value.
_CONTAINER_VALUE_OPTIONS = frozenset(
    {
        "-c",
        "--context",
        "--config",
        "-H",
        "--host",
        "-l",
        "--log-level",
        "-n",
        "--namespace",
        "--kubeconfig",
        "-s",
        "--server",
        "--cluster",
        "--user",
        "--tlscacert",
        "--tlscert",
        "--tlskey",
        "--url",
        "--connection",
        "--identity",
    }
)
# The options that give the process the input of the terminal. A terminal alone (`-t`,
# `--tty`) gives it none: the keystrokes stay with the shell that ran the command.
_CONTAINER_INTERACTIVE = ("--interactive", "--stdin")


def session_of(name: str, words: Words) -> Session | None:
    """The session that the command `name` with the words after it can start, or None."""
    base = posixpath.basename(name)
    if base in _ALWAYS_ELSEWHERE:
        return Session.ELSEWHERE
    if base in _ALWAYS_SAME_SYSTEM:
        return Session.SAME_SYSTEM
    if base in {"ssh", "slogin"}:
        return _ssh(words)
    if base == "chroot":
        return _chroot(words)
    if base == "lxc-attach":
        return None if _command_after_separator(words) else Session.ELSEWHERE
    if base == "machinectl":
        return Session.ELSEWHERE if _first_operand(words) in {"shell", "login", None} else None
    if base in _CONTAINER_TOOLS:
        return _container(words)
    if base in {"su", "runuser", "script"}:
        return None if _has_command_option(words) else Session.SAME_SYSTEM
    if base == "sg":
        return Session.SAME_SYSTEM if len(words) <= 1 else None
    if base == "sudo":
        return _sudo(words)
    if base in {"tmux", "byobu"}:
        return _tmux(words)
    if base == "screen":
        return _screen(words)
    return None


def _ssh(words: Words) -> Session | None:
    flags: set[str] = set()
    index = 0
    while index < len(words):
        word = words[index]
        if word is None:
            return Session.ELSEWHERE
        if word == "--":
            index += 1
            break
        if not word.startswith("-") or word == "-":
            break
        for position, letter in enumerate(word[1:], start=1):
            if letter in _SSH_VALUE_OPTIONS:
                if position == len(word) - 1:
                    index += 1
                flags.add(letter)
                break
            flags.add(letter)
        index += 1
    if index >= len(words):
        # No destination: `ssh -V`, `ssh -Q cipher`.
        return None
    # A remote command whose words are all unknown can expand to no word at all.
    has_command = any(word is not None for word in words[index + 1 :])
    if "O" in flags or ("f" in flags and (has_command or "N" in flags)):
        # A control command, or a session that goes to the background at once.
        return None
    if has_command and "t" not in flags:
        return None
    return Session.ELSEWHERE


def _chroot(words: Words) -> Session | None:
    index = 0
    while index < len(words):
        word = words[index]
        if word is None:
            return Session.ELSEWHERE
        if word == "--":
            index += 1
            break
        if not word.startswith("--"):
            break
        if "=" not in word and word in {"--userspec", "--groups"}:
            index += 1
        index += 1
    command = words[index + 1 :]
    return Session.ELSEWHERE if _runs_a_shell(command) else None


def _runs_a_shell(command: Words) -> bool:
    """True when `command` is empty (the default shell) or an interactive shell."""
    if not command:
        return True
    program = command[0]
    if program is None:
        return True
    if posixpath.basename(program) not in _SHELLS:
        return False
    return not any(word is None or _is_cluster_with(word, "c") for word in command[1:])


def _container(words: Words) -> Session | None:
    operands = _container_operands(words)
    if not operands:
        return None
    command = operands[0]
    if command == "container" and len(operands) > 1:
        command = operands[1]
    if command in {"attach", "rsh"}:
        return Session.ELSEWHERE
    if command == "compose":
        runs = any(word in {"exec", "run"} for word in operands[1:])
        detached = any(word in {"-T", "--no-TTY", "--no-tty", "-d", "--detach"} for word in words)
        return Session.ELSEWHERE if runs and not detached else None
    if command not in {"exec", "run", "start", "debug"}:
        return None
    for word in words:
        if word is None:
            return Session.ELSEWHERE
        if word.startswith(_CONTAINER_INTERACTIVE) and not word.endswith("=false"):
            return Session.ELSEWHERE
        if _SHORT_CLUSTER.fullmatch(word) and "i" in word:
            return Session.ELSEWHERE
    return None


def _container_operands(words: Words) -> list[str | None]:
    """The words of a container tool that are not options or the values of global options."""
    operands: list[str | None] = []
    index = 0
    while index < len(words):
        word = words[index]
        if word is not None and word.startswith("-"):
            if word in _CONTAINER_VALUE_OPTIONS and not operands:
                index += 1
        else:
            operands.append(word)
        index += 1
    return operands


def _sudo(words: Words) -> Session | None:
    index = 0
    while index < len(words):
        word = words[index]
        if word is None:
            return Session.SAME_SYSTEM
        if word == "--" or not word.startswith("-") or word == "-":
            return None
        if word.startswith("--"):
            option = word[2:].split("=", 1)[0]
            if option in {"login", "shell"}:
                return Session.SAME_SYSTEM
            if option in _SUDO_LONG_VALUE_OPTIONS and "=" not in word:
                index += 1
        else:
            for position, letter in enumerate(word[1:], start=1):
                if letter in {"i", "s"}:
                    return Session.SAME_SYSTEM
                if letter in _SUDO_VALUE_OPTIONS:
                    if position == len(word) - 1:
                        index += 1
                    break
        index += 1
    return None


def _tmux(words: Words) -> Session | None:
    index = 0
    while index < len(words):
        word = words[index]
        if word is None:
            return Session.SAME_SYSTEM
        if not word.startswith("-") or word == "-":
            break
        if word[1:2] == "c":
            # `tmux -c COMMAND` runs the command in a shell and returns.
            return None
        if word[-1] in _TMUX_VALUE_OPTIONS:
            index += 1
        index += 1
    if index == len(words):
        return Session.SAME_SYSTEM
    if words[index] not in _TMUX_SESSION_COMMANDS:
        return None
    detached = any(word is not None and _is_cluster_with(word, "d") for word in words[index + 1 :])
    return None if detached else Session.SAME_SYSTEM


def _screen(words: Words) -> Session | None:
    for word in words:
        if word in _SCREEN_NO_SESSION:
            return None
        if word is not None and _is_cluster_with(word, "d") and _is_cluster_with(word, "m"):
            return None
    return Session.SAME_SYSTEM


def _has_command_option(words: Words) -> bool:
    """True when the words hold `-c` (also in a cluster) or `--command`: the command returns."""
    for word in words:
        if word is None:
            return False
        if word == "--":
            return False
        if word.startswith(("--command", "--session-command")) or _is_cluster_with(word, "c"):
            return True
    return False


def _is_cluster_with(word: str, letter: str) -> bool:
    return bool(_SHORT_CLUSTER.fullmatch(word)) and letter in word[1:]


def _command_after_separator(words: Words) -> bool:
    return "--" in words and words.index("--") < len(words) - 1


def _first_operand(words: Words) -> str | None:
    for word in words:
        if word is None or not word.startswith("-"):
            return word
    return None
