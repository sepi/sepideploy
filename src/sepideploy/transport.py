"""Transports (4.1): the only part that knows how the target is reached."""

from __future__ import annotations

import shlex
import subprocess
from pathlib import Path
from typing import Callable

from .local import LocalCommand, LocalError


class TransportError(Exception):
    pass


class Transport:
    """Over ssh to `host`, or directly on this machine with host `local`."""

    def __init__(self, host: str | None):
        if not host:
            raise TransportError("install_host is not configured (set it in sepideploy.local.toml)")
        self.host = host
        self.local = host == "local"

    def _wrap(self, remote_cmd: str, tty: bool = False) -> list[str]:
        if self.local:
            return ["bash", "-c", remote_cmd]
        return ["ssh", *(["-t"] if tty else []), self.host, remote_cmd]

    def probe(self, script: str) -> str:
        r = subprocess.run(self._wrap("bash -s"), input=script, capture_output=True, text=True)
        if r.returncode != 0:
            raise TransportError(f"probe failed ({r.returncode}):\n{r.stderr}")
        return r.stdout

    def upload_command(self, src: str, dst: str) -> LocalCommand:
        parent = str(Path(dst).parent)
        is_dir = Path(src).is_dir()
        source = src.rstrip("/") + "/" if is_dir else src
        target = dst.rstrip("/") + "/" if is_dir else dst
        rsync_path = f"sudo mkdir -p {shlex.quote(parent)} && sudo rsync"
        return LocalCommand(("rsync", "-r", "-t", "--delete", f"--rsync-path={rsync_path}", source,
                             target if self.local else f"{self.host}:{target}"))

    def run(self, script: str, path: str, output: Callable[[str], None] | None = None) -> int:
        """Store the script at `path` on the target and run it; each line of its
        output (stdout and stderr) goes to `output`, if given."""
        remote = (f"sudo install -D -m 0644 /dev/stdin {shlex.quote(path)} && "
                  f"bash {shlex.quote(path)}")
        if output is None:
            return subprocess.run(self._wrap(remote), input=script, text=True).returncode
        with subprocess.Popen(self._wrap(remote), stdin=subprocess.PIPE, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, bufsize=1) as p:
            p.stdin.write(script)
            p.stdin.close()
            for line in p.stdout:
                output(line.rstrip("\n"))
        return p.returncode

    def interactive(self, cmd: str, tty: bool) -> int:
        return subprocess.run(self._wrap(cmd, tty=tty)).returncode

    def capture(self, cmd: str, out: Path) -> int:
        with out.open("wb") as f:
            return subprocess.run(self._wrap(cmd), stdout=f).returncode
