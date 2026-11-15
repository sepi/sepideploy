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


class PlainConsole:
    """Where local commands report without a Report: their output printed as it comes."""

    def command(self, text: str) -> None:
        print("  $ " + text, flush=True)

    def foreign(self, line: str) -> None:
        print(line, flush=True)

    def line(self, text: str, *styles: str, indent: int = 2) -> None:
        print(" " * indent + text, flush=True)


PLAIN_CONSOLE = PlainConsole()


@dataclass(frozen=True)
class LocalCommand:
    argv: tuple[str, ...]
    cwd: str = "."

    def render(self) -> str:
        cmd = sh(self.argv, user=None)
        return cmd if self.cwd == "." else f"(cd {shlex.quote(self.cwd)} && {cmd})"

    def run(self, console=None, echo: Callable[[str], None] | None = None) -> str:
        """Run it: the console shows the command (or `echo` does), then the command's own
        output, as foreign output (4.7). Returns that output, which LocalError also carries."""
        console = console or PLAIN_CONSOLE
        (echo or console.command)(self.render())
        lines = []
        with subprocess.Popen(list(self.argv), cwd=self.cwd, stdout=subprocess.PIPE,
                              stderr=subprocess.STDOUT, text=True, bufsize=1) as p:
            for line in p.stdout:
                console.foreign(line.rstrip("\n"))
                lines.append(line)
        if p.returncode != 0:
            raise LocalError(f"command failed ({p.returncode}): {self.render()}", "".join(lines))
        return "".join(lines)
