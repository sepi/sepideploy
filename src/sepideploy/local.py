"""Local commands (build, upload): rendered with the same helpers, run without a shell."""

from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass

from .render import sh


class LocalError(Exception):
    pass


@dataclass(frozen=True)
class LocalCommand:
    argv: tuple[str, ...]
    cwd: str = "."

    def render(self) -> str:
        cmd = sh(self.argv, user=None)
        return cmd if self.cwd == "." else f"(cd {shlex.quote(self.cwd)} && {cmd})"

    def run(self) -> None:
        print("  $ " + self.render(), flush=True)
        r = subprocess.run(list(self.argv), cwd=self.cwd)
        if r.returncode != 0:
            raise LocalError(f"command failed ({r.returncode}): {self.render()}")
