"""Local commands (build, upload): rendered with the same helpers, run without a shell."""

from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass
from typing import Callable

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

    def run(self, echo: Callable[[str], None] | None = None) -> None:
        """Run it; `echo` gets the rendered command first (the report's `command`)."""
        (echo or (lambda text: print("  $ " + text, flush=True)))(self.render())
        r = subprocess.run(list(self.argv), cwd=self.cwd)
        if r.returncode != 0:
            raise LocalError(f"command failed ({r.returncode}): {self.render()}")
