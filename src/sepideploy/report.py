"""The output of a stage (4.7): one document, printed section by section, in order.

The formatting functions are pure: they take a `Style` and return lines. The
screen gets them with color (on a terminal), the stored script's header (the
record) without. `Report` prints them; nothing else prints during a stage.
"""

from __future__ import annotations

import json
import os
import shutil
import sys
import textwrap
from typing import NamedTuple, TextIO

from . import actions as A
from . import probe as P
from .operations import pending_migrations, pgpass_private
from . import __version__
from .config import Config

when = A.when


# ---------------------------------------------------------------- style

class Style:
    """Bold, dim and colors as ANSI codes, or nothing; rules up to the width."""

    CODES = {"bold": "1", "dim": "2", "red": "31", "green": "32", "yellow": "33", "cyan": "36"}

    def __init__(self, color: bool = False, width: int = 78):
        self.color = color
        self.width = width

    def __call__(self, text: str, *styles: str) -> str:
        if not self.color or not styles or not text:
            return text
        codes = ";".join(self.CODES[s] for s in styles)
        return f"\033[{codes}m{text}\033[0m"

    def rule(self, char: str = "─", used: int = 0) -> str:
        return char * max(3, self.width - used)


def use_color(mode: str = "auto", stream: TextIO | None = None) -> bool:
    """`--color=always|never`; otherwise only on a terminal without NO_COLOR (4.7)."""
    if mode in ("always", "never"):
        return mode == "always"
    stream = stream or sys.stdout
    return stream.isatty() and not os.environ.get("NO_COLOR")


def screen_style(mode: str = "auto") -> Style:
    return Style(use_color(mode), min(shutil.get_terminal_size((80, 24)).columns, 80))


PLAIN = Style()


# ---------------------------------------------------------------- facts (PROBE RESULTS)

class Fact(NamedTuple):
    label: str
    text: str
    problem: bool = False           # not as it should be: marked `!`


def unit_name(c: Config, instance: str, unit: str) -> str:
    """`myapp@x.service` → `site`, `myapp-sync@x.timer` → `sync timer`, `myapp-sync@x.service` → `sync job`."""
    if unit == c.main_unit(instance):
        return "site"
    job = unit.split("@", 1)[0].removeprefix(f"{c.app_name}-")
    return f"{job} timer" if unit.endswith(".timer") else f"{job} job"


def unit_state(u: P.Unit) -> str:
    if u.active == "active":
        return "active"
    if u.enabled in ("disabled", "masked"):
        return f"off ({u.enabled})"
    return u.active or "not installed"


def facts(c: Config, st: P.State, areas: tuple[str, ...], x: str,
          release: str | None = None) -> list[Fact]:
    """The facts of the given areas, in the order of areas as defined below."""
    inst = st.instance(x)
    out: list[Fact] = []
    if "python" in areas:
        out.append(Fact("python", f"{st.python_version} on {st.python[2]}") if st.python
                   else Fact("python", "python3 not found", True))
    if "release" in areas:
        if inst.current:
            since = f" since {when(max(inst.previous))}" if inst.previous else ""
            text = f"running {inst.current}{since}"
        else:
            text = "no release yet (first activation)"
        rec = st.releases.get(release) if release else None
        if rec:
            text += f"; {release} installed {when(rec.get('installed'))}"
        out.append(Fact("release", text))
    if "releases" in areas:
        complete = sorted(r for r, rec in st.releases.items() if rec)
        incomplete = sorted(r for r, rec in st.releases.items() if rec is None)
        users = {i.current for i in st.instances.values() if i.current}
        text = f"{len(complete)} installed, {len(users & set(complete))} in use"
        if incomplete:
            text += f"; incomplete: {', '.join(incomplete)}"
        out.append(Fact("releases", text, bool(incomplete)))
    if "units" in areas:
        names = inst.units or [c.main_unit(x)]
        found = [n for n in names if st.unit(n).enabled or st.unit(n).active]
        text = " · ".join(f"{unit_name(c, x, n)} {unit_state(st.unit(n))}" for n in found)
        out.append(Fact("units", text or "none found"))
    if "databases" in areas:
        dbs = [d for d in (inst.databases or []) if d.get("engine") == "postgresql"]
        if not dbs and "databases" in st.manage:
            dbs = _settings_databases(st)
        parts, problem = [], False
        for d in dbs:
            login = st.logins.get(d["name"])
            if login and login["ok"]:
                exts = ", ".join(st.extensions.get(d["name"], [])) or "no extensions"
                parts.append(f"{d['name']}: {A.human(st.db_sizes.get(d['name'], 0))}, {exts}, "
                             f"login as {login['owner']} ok")
            else:
                why = ("no pgpass" if st.pgpass == "missing" else
                       f"pgpass mode {st.pgpass_mode}, ignored by libpq"
                       if st.pgpass_mode and not pgpass_private(st.pgpass_mode) else
                       "no pgpass line" if login is None else "login FAILED")
                parts.append(f"{d['name']}: {why} (as {d.get('owner')})")
                problem = True
        out.append(Fact("databases", " · ".join(parts) or "none", problem))
    if "snapshots" in areas:
        snaps = sorted(inst.snapshots)
        out.append(Fact("snapshots", f"{len(snaps)}" + (f", newest {when(snaps[-1])}" if snaps else "")))
    if "disk" in areas:
        where = c.instance_dir(x)
        if where in st.df:
            text = f"{A.human(st.df[where])} free on {where}"
            if c.lib_root in st.df:
                text += f" · {A.human(st.df[c.lib_root])} on {c.lib_root}"
            out.append(Fact("disk", text))
        else:
            out.append(Fact("disk", "unknown (see below)", True))
    if "nginx" in areas:
        if not inst.server_block:
            out.append(Fact("nginx", "no server block yet (created on activation)"))
        elif inst.include and inst.tls:
            out.append(Fact("nginx", "server block present with TLS, includes sepideploy's config"))
        elif inst.include:
            out.append(Fact("nginx", "server block present, includes sepideploy's config, "
                                     "no TLS (port 80 only)", True))
        else:
            out.append(Fact("nginx", "server block present, but it does NOT include sepideploy's config", True))
    if "django" in areas:
        if "check" in st.manage:
            rc, _ = st.manage["check"]
            pending = pending_migrations(st)
            out.append(Fact("django", f"check {'ok' if rc == 0 else 'FAILED'}; "
                                      f"{len(pending)} migration{'' if len(pending) == 1 else 's'} pending",
                            rc != 0))
        elif release and not st.releases.get(release):
            out.append(Fact("django", f"unknown: {release} is not installed", True))
        else:
            where = release or "the current release"
            out.append(Fact("django", f"no manage in {where} (not a Django app)"))
    if "incoming" in areas:
        out.append(Fact("incoming", f"{len(st.incoming)} upload leftovers"))
    for tag, error in st.errors.items():       # what the probe could not read (4.8)
        out.append(Fact("unread", f"{tag}: {error}", True))
    return out


def _settings_databases(st: P.State) -> list[dict]:
    line = next((l for l in reversed(st.manage["databases"][1].splitlines()) if l.strip().startswith("{")), "")
    try:
        return [{"name": d["NAME"], "owner": d["USER"]} for d in json.loads(line).values()
                if "postg" in d.get("ENGINE", "")]
    except (ValueError, KeyError):
        return []


# ---------------------------------------------------------------- sections

def heading(s: Style, name: str, extra: str = "", tone: str | None = None) -> list[str]:
    """A blank line, then `NAME extra ─────`: UPPERCASE bold, a thin rule to the width."""
    text = name.upper() + (f" {extra}" if extra else "")
    styles = ("bold", tone) if tone else ("bold",)
    return ["", f"{s(text, *styles)} {s(s.rule('─', len(text) + 1), 'dim')}"]


ICON = "◆"


def title(s: Style, text: str, dry_run: bool, mode: str | None = None, banner: bool = True) -> list[str]:
    """`◆ sepideploy vX.Y.Z`, a double rule, then the mode and what runs where. Without
    the banner (a command's later stages, 4.7) only the rule and that line.

    `mode` LOCAL is for commands that touch only this machine (build)."""
    if mode == "LOCAL":
        mode = s("[LOCAL]", "bold", "cyan")
    else:
        mode = s("[DRY RUN]", "bold", "yellow") if dry_run else s("[LIVE]", "bold", "red")
    head = [s(f"{ICON} sepideploy v{__version__}", "bold")] if banner else []
    return head + [s.rule("═"), f"{mode} {s(text, 'bold')}"]


def format_found(s: Style, found: list[Fact], probed: str) -> list[str]:
    """PROBE RESULTS: the facts, `!` for those not as they should be, then where the probe ran."""
    lines = heading(s, "probe results")
    width = max((len(f.label) for f in found), default=0)
    for f in found:
        mark = s("!", "bold", "red") + " " if f.problem else "  "
        lines.append(f"  {mark}{f.label:<{width}}  {f.text}")
    lines.append(s(f"      {probed}", "dim"))
    return lines


def format_probe(s: Style, queries: list) -> list[str]:
    """PROBE: what the probe reads, in plain words, before it runs."""
    lines = heading(s, "probe")
    for q in queries:
        tag = "  " + s("[runs app code]", "cyan") if q.runs_app_code else ""
        lines.append(f"  • {q.summary()}{tag}")
    return lines


def format_plan(s: Style, plan: A.Plan) -> list[str]:
    """PLAN: the actions with their details, the downtime window and its length, the uploads.

    •  an action           !  a destructive action
    ┌ │ └  stop to start: the instance is down, nginx shows the maintenance page
    """
    lines = heading(s, "plan")
    if not plan.actions:
        why = [n.text for n in plan.notes if n.kind == "nothing"]
        return lines + [f"  nothing to do{': ' + '; '.join(why) if why else ''}"]
    down = False
    for a in plan.actions:
        mark = s("!", "bold", "red") if a.destructive else "•"
        if isinstance(a, A.StopInstance):
            bar, mark, down = "", s("┌", "yellow"), True
        elif isinstance(a, A.StartInstance) and down:
            bar, mark, down = "", s("└", "yellow"), False
        else:
            bar = s("│", "yellow") + " " if down else ""
        tag = "  " + s("[runs app code]", "cyan") if a.runs_app_code else ""
        lines.append(f"  {bar}{mark} {a.summary()}{tag}")
        inside = s("│", "yellow") + " " if down else ""      # the stop's details are in the window
        for d in a.details():
            lines += [f"  {inside}    {s(w, 'dim')}" for w in wrap(d, s.width - 8)]
        if isinstance(a, A.StartInstance) and not down:
            lines += [f"    {s(n.text, 'yellow')}" for n in plan.notes if n.kind == "downtime"]
    if plan.destructive:
        lines.append(s("  (! destroys data that no snapshot of this plan keeps)", "dim"))
    for src, dst in plan.uploads:
        lines += [f"  ↑ upload {src}", f"      {s('→ ' + dst, 'dim')}"]
    return lines


def wrap(text: str, width: int) -> list[str]:
    """Wrap at spaces only: paths and unit names stay whole."""
    return textwrap.wrap(text, max(30, width), break_long_words=False, break_on_hyphens=False) or [""]


MARKS = {"warning": ("▲ warning:", "yellow"), "hint": ("→ hint:", "cyan"), "note": ("• note:", None)}


def format_attention(s: Style, notes: list[A.Note]) -> list[str]:
    """ATTENTION: warnings, hints and notes; empty if there are none."""
    shown = sorted((n for n in notes if n.kind in MARKS), key=lambda n: list(MARKS).index(n.kind))
    if not shown:
        return []
    lines = heading(s, "attention")
    for n in shown:
        label, tone = MARKS[n.kind]
        indent = " " * (len(label) + 3)
        body = wrap(n.text, s.width - len(indent))
        lines.append(f"  {s(label, tone) if tone else label} {body[0]}")
        lines += [indent + b for b in body[1:]]
        if n.detail:
            lines.append(indent + n.detail)
    return lines


def format_script(s: Style, label: str, about: str, text: str) -> list[str]:
    """A script under its heading, closed by a dim rule, unindented so it can be copied."""
    return heading(s, label, about) + [text.rstrip("\n"), s(s.rule(), "dim")]


def record(command_line: str, script_name: str, title_text: str, found: list[Fact], probed: str,
           plan: A.Plan) -> list[str]:
    """The stored script's header comments: the document up to ATTENTION, without color."""
    lines = [command_line, f"script {script_name}", "", *title(PLAIN, title_text, dry_run=False)]
    lines += format_found(PLAIN, found, probed) + format_plan(PLAIN, plan) + format_attention(PLAIN, plan.notes)
    return [line.rstrip() for line in lines]


# ---------------------------------------------------------------- the printer

OWN_MARKS = ("• ", "✔ ", "↺ ")      # what the script itself echoes (render.script, the trap)

class Report:
    """Prints a stage's document in order (4.7)."""

    def __init__(self, style: Style = PLAIN, out: TextIO | None = None, banner: bool = True):
        self.s = style
        self.out = out
        self.banner = banner            # the version line, once per command
        self.started = False

    def print(self, lines: list[str]) -> None:
        out = self.out or sys.stdout
        for line in lines:
            print(line, file=out)
        out.flush()

    def title(self, text: str, dry_run: bool, mode: str | None = None) -> None:
        gap = [""] if self.started or not self.banner else []
        self.print(gap + title(self.s, text, dry_run, mode, self.banner))
        self.started = True

    def probe(self, queries: list) -> None:
        self.print(format_probe(self.s, queries))

    def found(self, found: list[Fact], probed: str) -> None:
        self.print(format_found(self.s, found, probed))

    def section(self, name: str, extra: str = "", tone: str | None = None) -> None:
        self.print(heading(self.s, name, extra, tone))

    def line(self, text: str, *styles: str, indent: int = 2) -> None:
        self.print([" " * indent + self.s(text, *styles)])

    def command(self, text: str) -> None:
        """A local command (build, upload), before its output: sepideploy's line, not muted."""
        self.print([f"  $ {text}"])

    def foreign(self, line: str) -> None:
        """Output of another tool (build, upload, the script's commands): muted behind the gutter."""
        self.print([f"  {self.s('│', 'dim')} {self.s(line, 'dim')}"])

    def plan(self, plan: A.Plan) -> None:
        self.print(format_plan(self.s, plan) + format_attention(self.s, plan.notes))

    def script(self, label: str, about: str, text: str) -> None:
        self.print(format_script(self.s, label, about, text))

    def output(self, line: str) -> None:
        """A line of the script's output on the target: its own lines (• an action, ✔ done,
        ↺ undo) as they are, the commands' output muted."""
        if line.startswith(OWN_MARKS):
            self.print([f"  {self.s('│', 'dim')} {line}"])
        else:
            self.foreign(line)

    def prompt(self, x: str) -> str:
        return f"  {self.s(x, 'bold')}: "

    def result(self, ok: bool, word: str, text: str = "", tone: str | None = None) -> None:
        mark = "✔" if ok else "✘"
        tone = tone or ("green" if ok else "red")
        first, *rest = (text or "").splitlines() or [""]
        self.print(["", self.s(f"{mark} {word}", "bold", tone) + (f" — {first}" if first else ""),
                    *(f"  {line}" for line in rest)])
