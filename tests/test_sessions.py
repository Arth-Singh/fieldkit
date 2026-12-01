"""Commands that can start a shell or a session that reads the input after them."""

from __future__ import annotations

import shlex

import pytest

from fieldkit.footprint.sessions import Session, session_of

SAME = Session.SAME_SYSTEM
ELSEWHERE = Session.ELSEWHERE


def session(command: str) -> Session | None:
    name, *words = shlex.split(command)
    return session_of(name, words)


@pytest.mark.parametrize(
    ("command", "expected"),
    [
        # ssh: a session without a remote command, or with one and a terminal (`-t`).
        ("ssh host", ELSEWHERE),
        ("ssh -p 2222 -i key user@host", ELSEWHERE),
        ("ssh -p2222 host", ELSEWHERE),
        ("ssh -o StrictHostKeyChecking=no host", ELSEWHERE),
        ("ssh -t host bash", ELSEWHERE),
        ("ssh -tt host top", ELSEWHERE),
        ("/usr/bin/ssh host", ELSEWHERE),
        ("slogin host", ELSEWHERE),
        ("ssh host ls -la", None),
        ("ssh -p 22 host 'cat /etc/hostname'", None),
        ("ssh -fN -L 8080:localhost:80 host", None),
        ("ssh -f host sleep 10", None),
        ("ssh -O exit host", None),
        ("ssh -V", None),
        ("ssh -Q cipher", None),
        ("mosh host", ELSEWHERE),
        ("telnet host 23", ELSEWHERE),
        # chroot: a session without a command, or with an interactive shell.
        ("chroot /mnt", ELSEWHERE),
        ("chroot /mnt /bin/bash", ELSEWHERE),
        ("chroot --userspec=1000:1000 /mnt", ELSEWHERE),
        ("chroot --userspec 1000:1000 /mnt", ELSEWHERE),
        ("chroot /mnt apt-get install -y x", None),
        ("chroot /mnt /bin/sh -c 'ls'", None),
        ("chroot /mnt bash -lc 'ls'", None),
        ("nsenter -t 1 -m -u -i -n -p", ELSEWHERE),
        ("lxc-attach -n box", ELSEWHERE),
        ("lxc-attach -n box -- ls", None),
        ("machinectl shell box", ELSEWHERE),
        ("machinectl list", None),
        # Container tools: a session with an interactive flag, `attach`, or compose exec.
        ("docker exec -it box bash", ELSEWHERE),
        ("docker exec -i box sh", ELSEWHERE),
        ("docker exec --interactive --tty box sh", ELSEWHERE),
        ("docker run --rm -it image", ELSEWHERE),
        ("docker container exec -it box sh", ELSEWHERE),
        ("docker -H tcp://host:2375 exec -it box sh", ELSEWHERE),
        ("docker attach box", ELSEWHERE),
        ("docker start -ai box", ELSEWHERE),
        ("podman exec -it box sh", ELSEWHERE),
        ("kubectl exec -it pod -- sh", ELSEWHERE),
        ("kubectl -n ns exec --stdin --tty pod -- sh", ELSEWHERE),
        ("oc rsh pod", ELSEWHERE),
        ("docker compose exec web sh", ELSEWHERE),
        ("docker compose -f a.yml run web", ELSEWHERE),
        ("docker exec box ls -la", None),
        ("docker exec -t box top", None),
        ("docker exec --tty box top", None),
        ("kubectl exec -t pod -- top", None),
        ("docker exec --interactive=false box ls", None),
        ("docker load -i image.tar", None),
        ("docker run --rm image pytest -x", None),
        ("docker build -t name .", None),
        ("docker ps", None),
        ("docker compose exec -T web sh", None),
        ("docker compose up -d", None),
        ("kubectl get pods", None),
        ("kubectl exec pod -- ls", None),
        # Shells on this file system.
        ("su", SAME),
        ("su -", SAME),
        ("su - bob", SAME),
        ("su -l bob", SAME),
        ("su -c ls", None),
        ("su - bob -c 'ls'", None),
        ("su -lc ls bob", None),
        ("su --command=ls bob", None),
        ("runuser -l bob", SAME),
        ("runuser -l bob -c ls", None),
        ("login", SAME),
        ("newgrp docker", SAME),
        ("sg docker", SAME),
        ("sg docker 'ls'", None),
        ("script", SAME),
        ("script -q log.txt", SAME),
        ("script -q -c 'make' log.txt", None),
        ("script -qc make log.txt", None),
        ("sudo -i", SAME),
        ("sudo -s", SAME),
        ("sudo -iu bob", SAME),
        ("sudo -u bob -i", SAME),
        ("sudo --user=bob --login", SAME),
        ("sudo --user bob --shell", SAME),
        ("sudo -E -H -i", SAME),
        ("sudo ln -s a b", None),
        ("sudo -u bob ls -i", None),
        ("sudo -S apt-get install x", None),
        ("sudo -l", None),
        ("sudo -- ls -s", None),
        ("tmux", SAME),
        ("tmux -S /tmp/socket", SAME),
        ("tmux new -s work", SAME),
        ("tmux new-session -A -s work", SAME),
        ("tmux attach -t work", SAME),
        ("tmux -L sock a", SAME),
        ("tmux new -d -s work", None),
        ("tmux new-session -ds work", None),
        ("tmux ls", None),
        ("tmux send-keys -t work 'ls' Enter", None),
        ("tmux kill-server", None),
        ("tmux -c 'ls'", None),
        ("byobu", SAME),
        ("screen", SAME),
        ("screen -S work", SAME),
        ("screen -r work", SAME),
        ("screen -ls", None),
        ("screen -dmS work make", None),
        # Not sessions.
        ("bash", None),
        ("ls", None),
        ("python3 -m http.server", None),
        ("vagrant ssh", None),
    ],
)
def test_the_session_that_a_command_can_start(command: str, expected: Session | None) -> None:
    assert session(command) is expected


@pytest.mark.parametrize(
    ("name", "words", "expected"),
    [
        ("ssh", [None], ELSEWHERE),
        ("ssh", ["host", None], ELSEWHERE),
        ("ssh", ["host", None, "ls"], None),
        ("ssh", ["-p", None, "host"], ELSEWHERE),
        ("chroot", [None], ELSEWHERE),
        ("chroot", ["/mnt", None], ELSEWHERE),
        ("su", [None], SAME),
        ("su", ["-c", None], None),
        ("sudo", [None], SAME),
        ("tmux", [None], SAME),
        ("docker", ["exec", None, "box"], ELSEWHERE),
        ("machinectl", [None], ELSEWHERE),
    ],
)
def test_a_word_with_an_unknown_value_never_proves_that_no_session_starts(
    name: str, words: list[str | None], expected: Session | None
) -> None:
    assert session_of(name, words) is expected
