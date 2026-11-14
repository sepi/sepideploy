"""Rendering helpers and script assembly (4.3, 4.4).

These helpers are the only place that quotes for the shell and adds `sudo`.
"""

from __future__ import annotations

import shlex
from typing import Iterable, Sequence

ROOT = "root"


class Raw(str):
    """A shell word that is inserted as is, e.g. `"$d"/RELEASE` in a probe loop."""


def word(w) -> str:
    return str(w) if isinstance(w, Raw) else shlex.quote(str(w))


def sh(cmd: Sequence, user: str | None = ROOT, env: dict[str, str] | None = None) -> str:
    """One command. `user`: root (default), another user, or None (no sudo)."""
    words = list(cmd)
    if env:
        words = ["env", *(f"{k}={v}" for k, v in env.items()), *words]
    if user is None:
        prefix: list = []
    elif user == ROOT:
        prefix = ["sudo"]
    else:
        prefix = ["sudo", "-u", user]
    return " ".join(word(w) for w in prefix + words)


# ---------------------------------------------------------------- probe constructs

def emit(key: str, *fields) -> str:
    """Print one tab-separated probe line `<key>\\t<field>…`."""
    fmt = "\\t".join(["%s"] * (len(fields) + 1)) + "\\n"
    return f"printf '{fmt}' {word(key)} " + " ".join(word(f) for f in fields)


def output(command: str) -> Raw:
    """A probe field holding a command's output (one line)."""
    return Raw(f'"$({{ {command}; }} 2>/dev/null)"')


def b64(command: str) -> Raw:
    """A probe field holding a command's output, base64-encoded."""
    return Raw(f'"$({{ {command}; }} 2>/dev/null | base64 -w0)"')


def var(name: str, suffix: str = "") -> Raw:
    return Raw(f'"${name}"' + (shlex.quote(suffix) if suffix else ""))


def for_each(name: str, pattern: str, body: Iterable[str]) -> list[str]:
    """Loop over the entries matching `<dir>/*`; only queries use loops (4.3)."""
    directory, glob = pattern.rsplit("/", 1)
    lines = [f"for {name} in {shlex.quote(directory)}/{glob}; do",
             f'    [ -e "${name}" ] || continue']
    lines += [f"    {line}" for line in body]
    lines.append("done")
    return lines


def probe(queries: Sequence, config) -> str:
    lines = ["#!/bin/bash", "# sepideploy probe: read-only"]
    for q in queries:
        lines.append(comment(q.summary()))
        lines += q.render(config)
    return "\n".join(lines) + "\n"


def sh_c(script: str, user: str | None = ROOT) -> str:
    """A pipeline or a command needing a working directory, run by `sh -c`."""
    return sh(["sh", "-c", script], user=user)


def write_file(path: str, content: str, mode: str = "0644") -> list[str]:
    """File contents into a root-owned path, via a here-document."""
    if not content.endswith("\n"):
        content += "\n"
    delimiter = "SEPIDEPLOY_EOF"
    while delimiter in content:
        delimiter += "_"
    return [f"{sh(['install', '-m', mode, '/dev/stdin', path])} <<'{delimiter}'",
            *content.rstrip("\n").split("\n"), delimiter]


def link(target: str, path: str) -> list[str]:
    """Atomic link replacement."""
    new = f"{path}.new"
    return [sh(["rm", "-f", new]), sh(["ln", "-s", target, new]), sh(["mv", "-T", new, path])]


def fallback(command: str, otherwise: Iterable[str]) -> list[str]:
    """Run `otherwise` and abort if `command` fails."""
    lines = [f"if ! {command}; then"]
    lines += [f"    {line}" for line in otherwise]
    lines += ["    exit 1", "fi"]
    return lines


def fail_unless(test: str, message: str) -> str:
    return f"{test} || {{ echo {shlex.quote(message)} >&2; exit 1; }}"


def comment(text: str) -> str:
    return "# " + text.replace("\n", "\n# ")


def script(header: Sequence[str], actions: Sequence, config) -> str:
    """Render a stage's actions into one script (4.3).

    The preflight block and the trap are derived from the actions' declared
    requirements and undo (4.4).
    """
    lines = ["#!/bin/bash", "set -euo pipefail"]
    lines += [comment(h) for h in header]
    lines += preflight(actions, config)
    undo_stack: list[tuple[object, list[str]]] = []
    trap_set = False
    for action in actions:
        closes = action.closes()
        if closes is not None and any(key == closes for key, _ in undo_stack):
            undo_stack = [(k, u) for k, u in undo_stack if k != closes]
            lines += trap_lines(undo_stack)
            trap_set = bool(undo_stack)
        lines.append("")
        lines.append(comment(action.summary()))
        lines.append(f"echo {shlex.quote('• ' + action.summary())}")
        lines += action.render(config)
        undo = action.undo(config)
        if undo:        # announced when it runs, so the output shows what was undone
            undo_stack.append((action.undo_key(),
                               [f"echo {double_quoted('↺ undo: ' + action.summary())} >&2", *undo]))
            lines += trap_lines(undo_stack)
            trap_set = True
    if trap_set:
        lines += ["", "trap - EXIT"]
    lines += ["", "echo '✔ sepideploy: done'"]
    return "\n".join(lines) + "\n"


def double_quoted(text: str) -> str:
    """A double-quoted shell word; reads better than shlex.quote inside the trap's single quotes."""
    return '"' + "".join("\\" + ch if ch in '\\"$`' else ch for ch in text) + '"'


def trap_lines(undo_stack: list[tuple[object, list[str]]]) -> list[str]:
    if not undo_stack:
        return ["trap - EXIT"]
    commands: list[str] = []
    for _, undo in reversed(undo_stack):
        commands += undo
    return ["trap " + shlex.quote("; ".join(commands)) + " EXIT"]


def preflight(actions: Sequence, config) -> list[str]:
    commands: list[str] = []
    space: dict[str, int] = {}
    for action in actions:
        for c in action.requires():
            if c not in commands:
                commands.append(c)
        for path, size in action.space(config):
            space[path] = space.get(path, 0) + size
    if not commands and not space:
        return []
    lines = ["", comment("preflight")]
    for c in commands:
        lines.append(fail_unless(f"command -v {shlex.quote(c)} >/dev/null",
                                 f"preflight: {c} is missing"))
    for path, size in space.items():
        test = (f'[ "$(df --output=avail -B1 {shlex.quote(path)} | tail -n 1)" -ge {size} ]')
        lines.append(fail_unless(test, f"preflight: less than {size} bytes free on {path}"))
    return lines
