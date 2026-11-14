"""Local commands (build, upload): rendered with the same helpers, run without a shell."""

from __future__ import annotations

import shlex
import subprocess
from dataclasses import dataclass
from typing import Callable

from .render import sh


class LocalError(Exception):
    def __init__(self, message: str, output: str = ""):
        super().__init__(message)
        self.output = output


@dataclass(frozen=True)
class LocalCommand:
    argv: tuple[str, ...]
    cwd: str = "."

    def render(self) -> str:
        cmd = sh(self.argv, user=None)
        return cmd if self.cwd == "." else f"(cd {shlex.quote(self.cwd)} && {cmd})"

    def run(self, echo: Callable[[str], None] | None = None) -> str:
        """Run it, its output streaming through; `echo` gets the rendered command first.

        Returns the output (stdout and stderr), which LocalError also carries."""
        (echo or (lambda text: print("  $ " + text, flush=True)))(self.render())
        lines = []
        with subprocess.Popen(list(self.argv), cwd=self.cwd, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, bufsize=1) as p:
            for line in p.stdout:
                print(line, end="", flush=True)
                lines.append(line)
        if p.returncode != 0:
            raise LocalError(f"command failed ({p.returncode}): {self.render()}", "".join(lines))
        return "".join(lines)
