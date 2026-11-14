"""Command line and the stage loop (4.2)."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
import os
import re
import shlex
import sys
import tarfile
import tempfile
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Callable

from . import actions as A
from . import operations as O
from . import probe as P
from . import render
from .build import Build, BuildError, ReleaseId, build, release_id
from .config import Config, ConfigError, load
from .local import LocalCommand, LocalError
from .report import PLAIN, Report, Style, facts, record, screen_style
from .transport import Transport, TransportError


@dataclass
class Context:
    config: Config
    transport: Transport
    dry_run: bool                   # probe and plan, run nothing
    yes: bool
    show_script: bool = False       # also print the probe and the script
    style: Style = PLAIN            # the screen's style (4.7)


@dataclass
class Stage:
    """A probe and an operation; `build` only for install (4.2)."""
    command: str
    instance: str
    queries: list[P.Query]
    plan: Callable[[P.State, Build | None, str], A.Plan]      # (state, build, timestamp)
    build: Callable[[P.State, Report], Build | None] | None = None
    number: int | None = None
    release: str | None = None      # the release the stage switches to, for the title and facts
    facts: tuple[str, ...] = ()     # the areas of facts its plan rests on (PROBE RESULTS)
    chapter: str | None = None      # e.g. "1/3 install" in update (4.7)


# The facts each kind of stage rests on (report.facts).
ACTIVATE_FACTS = ("release", "units", "databases", "snapshots", "disk", "nginx", "django")
INSTALL_FACTS = ("python", "releases")
ROLLBACK_FACTS = ("release", "units", "snapshots")
SNAPSHOT_FACTS = ("databases", "snapshots", "disk")
RESTORE_FACTS = ("release", "units", "databases", "snapshots", "disk")
CLEANUP_FACTS = ("releases", "snapshots", "incoming")


class Aborted(Exception):
    """The stage stopped; the reason is already in the output (RESULT)."""


def plural(n: int, word: str) -> str:
    return f"{n} {word}{'' if n == 1 else 's'}"


def confirm(ctx: Context, x: str, plan: A.Plan, ask: Callable[[str], str] = input,
            report: Report | None = None) -> None:
    """CONFIRM: last before running, only for plans with destructive actions (4.7)."""
    n = len(plan.destructive)
    if not n:
        return
    r = report or Report(ctx.style)
    what = plural(n, "destructive action") + " (! above)"
    covers = what + (", and the script above" if ctx.show_script else "")
    r.section("confirm", tone="red")
    if x in ctx.config.protected_instances:
        r.line(f"{x} is in protected_instances, and the plan has {what}")
        r.result(False, "REFUSED", "protected instance; nothing was changed")
        raise Aborted("protected instance")
    if ctx.dry_run:
        r.line(f"{covers}; a real run asks you to type the instance name")
        return
    if ctx.yes:
        r.line(f"{covers}; confirmed by --yes")
        return
    r.line(f"{covers}.")
    r.line("Type the instance name to run the plan; anything else aborts.")
    if ask(r.prompt(x)).strip() != x:
        r.result(False, "ABORTED", "nothing was changed")
        raise Aborted("not confirmed")


def probe(ctx: Context, queries: list[P.Query]) -> P.State:
    text = render.probe(queries, ctx.config)
    return P.parse(ctx.transport.probe(text), queries, ctx.config)


def stage_title(ctx: Context, stage: Stage) -> str:
    target = f" → {stage.release}" if stage.release else ""
    chapter = f" ({stage.chapter})" if stage.chapter else ""
    return f"{stage.command}: {stage.instance}{target}{chapter} on {ctx.transport.host}"


def run_stage(ctx: Context, stage: Stage) -> A.Plan:
    """probe → [build] → plan → report → confirm → upload → run (4.2, 4.7)."""
    r = Report(ctx.style)
    r.title(stage_title(ctx, stage), ctx.dry_run)
    try:
        return stage_document(ctx, stage, r)
    except O.Refused as e:
        r.result(False, "REFUSED", f"{e}; nothing was changed")
        raise Aborted(str(e)) from None
    except (TransportError, LocalError, BuildError) as e:
        r.result(False, "FAILED", str(e))
        raise Aborted(str(e)) from None


def stage_document(ctx: Context, stage: Stage, r: Report) -> A.Plan:
    if stage.queries:                         # before it runs: shown even if the target is unreachable
        r.probe(stage.queries)
    if ctx.show_script and stage.queries:
        r.script("probe script", "— runs now", render.probe(stage.queries, ctx.config))
    started = time.monotonic()
    state = probe(ctx, stage.queries) if stage.queries else P.State()
    n = len(stage.queries)
    probed = (f"probed {ctx.transport.host}: {n} {'query' if n == 1 else 'queries'}, "
              f"{time.monotonic() - started:.1f} s" if n else "nothing probed (this stage needs no probe)")
    found = facts(ctx.config, state, stage.facts, stage.instance, stage.release)
    r.found(found, probed)
    built = stage.build(state, r) if stage.build else None
    ts = O.timestamp()          # one timestamp per stage: script name, snapshot ids, links (4.2)
    plan = stage.plan(state, built, ts)
    r.plan(plan)
    if not plan.actions:
        r.result(True, "NOTHING TO DO", "nothing was uploaded or run")
        return plan
    name = script_name(stage, ts)
    header = record(f"sepideploy {stage.command} --instance {stage.instance}", name,
                    stage_title(ctx, stage), found, probed, plan)
    text = render.script(header, plan.actions, ctx.config)
    if ctx.show_script:
        r.script("script", f"{name}.sh — " + ("not run (dry run)" if ctx.dry_run else "runs next"), text)
    confirm(ctx, stage.instance, plan, report=r)
    if ctx.dry_run:
        r.result(True, "DRY RUN", "nothing was uploaded or run", tone="yellow")
        return plan
    undoable = any(a.undo(ctx.config) for a in plan.actions)
    execute(ctx, name, text, [ctx.transport.upload_command(src, dst) for src, dst in plan.uploads], r,
            undoable)
    return plan


# ---------------------------------------------------------------- the steps of a stage

def script_name(stage: Stage, ts: str) -> str:
    """`<timestamp>-<command>-<instance>[-<stage>]` (4.2)."""
    number = f"-{stage.number}" if stage.number else ""
    return f"{ts}-{stage.command}-{stage.instance}{number}"


def execute(ctx: Context, name: str, text: str, uploads: list[LocalCommand], r: Report,
            undoable: bool = False) -> None:
    """RUN and RESULT: store the script locally, upload, then run the script on the target."""
    c = ctx.config
    local = Path(c.project_dir) / "dist" / "scripts" / f"{name}.sh"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(text)
    started = time.monotonic()
    r.section("run")
    for u in uploads:
        u.run(echo=lambda cmd: r.line(f"↑ $ {cmd}", "dim"))
    rc = ctx.transport.run(text, f"{c.log_dir}/{name}.sh", output=r.output)
    took = f"{time.monotonic() - started:.0f} s"
    if rc != 0:
        undo = ("undo steps that ran are marked ↺ above" if undoable
                else "this plan has no undo steps; what ran before the failure stays")
        r.result(False, "FAILED", f"exit {rc} after {took}; {undo}.\nScript: {local}")
        raise Aborted(f"script failed ({rc})")
    r.result(True, f"DONE in {took}", f"script stored as {c.log_dir}/{name}.sh")


# ---------------------------------------------------------------- build and install

def build_at(c: Config, rid: ReleaseId, server: tuple, ref: str | None) -> Build:
    """Build the working tree, or the commit `ref` in a temporary worktree (3.2)."""
    workdir = Path(c.project_dir)
    if not ref:
        return build(c, rid, server, workdir)
    with tempfile.TemporaryDirectory(prefix="sepideploy-") as tmp:
        tree = Path(tmp) / "tree"
        LocalCommand(("git", "worktree", "add", "--detach", str(tree), rid.sha), str(workdir)).run()
        try:
            return build(c, rid, server, tree)
        finally:
            LocalCommand(("git", "worktree", "remove", "--force", str(tree)), str(workdir)).run()


def cmd_build(ctx, x, args):
    """Build a release locally, as install would, and stop: nothing is uploaded (5.1)."""
    c = ctx.config
    offline = args.python is not None
    where = f"for Python {args.python}/{args.machine}, glibc {args.glibc}" if offline else \
        f"for {ctx.transport.host}"
    r = Report(ctx.style)
    r.title(f"build: {c.app_name} {where}", ctx.dry_run, mode="LOCAL")
    try:
        if offline:
            if not args.glibc or not re.fullmatch(r"3\.\d+", args.python):
                raise O.Refused("offline build needs --python 3.X and --glibc 2.Y "
                                "(without the glibc, newer manylinux wheels would be refused)")
            major, _, minor = args.python.partition(".")
            server = (major, minor, args.machine, args.glibc)
        else:
            queries = [P.Python()]
            r.probe(queries)
            st = probe(ctx, queries)
            r.found(facts(c, st, ("python",), x), f"probed {ctx.transport.host}: 1 query")
            if not st.python:
                raise O.Refused("the target has no usable python3")
            server = st.python
        rid = release_id(Path(c.project_dir), server[0] + server[1], args.ref or "HEAD")
        r.section("build", rid.id)
        built = build_at(c, rid, server, args.ref)
    except (O.Refused, TransportError, LocalError, BuildError) as e:
        r.result(False, "FAILED", str(e))
        raise Aborted(str(e)) from None
    local = f"; built locally: {', '.join(built.local)}" if built.local else ""
    r.result(True, f"BUILT {rid.id}",
             f"{len(built.wheels)} wheels, {A.human(built.size)} in {built.dir}{local}")


# ---------------------------------------------------------------- install

def install_stage(ctx: Context, x: str, args, *, prepare: bool = False, number=None,
                  chapter=None) -> Stage:
    c = ctx.config
    workdir = Path(c.project_dir)
    rids: list[ReleaseId] = []      # the build step's release id, for the plan

    def build_step(st: P.State, r: Report) -> Build | None:
        if not st.python:
            raise O.Refused("the target has no usable python3")
        rid = release_id(workdir, st.python[0] + st.python[1], args.ref or "HEAD")
        rids.append(rid)
        rec = st.releases.get(rid.id)
        if isinstance(rec, dict) and rec.get("sha") == rid.sha and not rid.dirty:
            return None
        r.section("build", rid.id)
        return build_at(c, rid, st.python, args.ref)

    def plan(st: P.State, built: Build | None, ts: str) -> A.Plan:
        rid = rids[-1]
        p = O.install(c, st, built, overwrite=args.overwrite, release_id=rid.id, sha=rid.sha,
                      dirty=rid.dirty, ts=ts)
        if prepare:
            p.actions.insert(0, A.PrepareDirectories(x))
        return p

    return Stage("install", x, O.probe_install(c), plan, build_step, number, facts=INSTALL_FACTS,
                 chapter=chapter)


# ---------------------------------------------------------------- commands

def cmd_prepare(ctx, x, args):
    run_stage(ctx, Stage("prepare", x, [], lambda st, b, ts: O.prepare(ctx.config, x)))


def cmd_install(ctx, x, args):
    run_stage(ctx, install_stage(ctx, x, args))


def cmd_activate(ctx, x, args):
    c = ctx.config
    run_stage(ctx, Stage("activate", x, O.probe_instance(c, x, args.release),
                         lambda st, b, ts: O.activate(c, st, x, args.release, ts=ts),
                         release=args.release, facts=ACTIVATE_FACTS))


def cmd_rollback(ctx, x, args):
    c = ctx.config
    run_stage(ctx, Stage("rollback", x, O.probe_instance(c, x, None),
                         lambda st, b, ts: O.rollback(c, st, x, to=args.to, with_restore=args.restore, ts=ts),
                         facts=ROLLBACK_FACTS))


def cmd_snapshot(ctx, x, args):
    c = ctx.config
    run_stage(ctx, Stage("snapshot", x, O.probe_instance(c, x, None),
                         lambda st, b, ts: O.snapshot(c, st, x, label=args.label, stop=args.stop, ts=ts),
                         facts=SNAPSHOT_FACTS))


def cmd_restore(ctx, x, args):
    c = ctx.config
    run_stage(ctx, Stage("restore", x, O.probe_instance(c, x, None),
                         lambda st, b, ts: O.restore(c, st, x, args.snapshot, source=args.source,
                                                     relink=args.relink, ts=ts),
                         facts=RESTORE_FACTS))


def cmd_cleanup(ctx, x, args):
    c = ctx.config
    run_stage(ctx, Stage("cleanup", x, O.probe_cleanup(c), lambda st, b, ts: O.cleanup(c, st),
                         facts=CLEANUP_FACTS))


def cmd_update(ctx, x, args):
    """Three stages, each a chapter of its own (4.7)."""
    c = ctx.config
    rid = run_stage(ctx, install_stage(ctx, x, args, prepare=True, number=1, chapter="1/3 install")).release
    if ctx.dry_run:
        r = Report(ctx.style)
        r.title(f"update: {x} → {rid} (2/3 activate, 3/3 cleanup) on {ctx.transport.host}", True)
        r.line("planned only after stage 1 has run: their probes need the installed release")
        return
    run_stage(ctx, Stage("update", x, O.probe_instance(c, x, rid),
                         lambda st, b, ts: O.activate(c, st, x, rid, ts=ts), number=2, release=rid,
                         facts=ACTIVATE_FACTS, chapter="2/3 activate"))
    run_stage(ctx, Stage("cleanup", x, O.probe_cleanup(c), lambda st, b, ts: O.cleanup(c, st),
                         number=3, facts=CLEANUP_FACTS, chapter="3/3 cleanup"))


def cmd_restart(ctx, x, args):
    run_stage(ctx, Stage("restart", x, [], lambda st, b, ts: A.Plan([A.RestartInstance(x)])))


def cmd_status(ctx, x, args):
    c = ctx.config
    st = probe(ctx, [P.Releases(), P.Instances(extra=x), P.Units(extra=x)])
    print(f"releases of {c.app_name}:")
    for r, rec in sorted(st.releases.items()):
        state = rec.get("installed", "?") if rec else "INCOMPLETE"
        print(f"  {r:40} {state:18} {', '.join(O.linking_instances(st, r))}")
    for inst in sorted(st.instances.values(), key=lambda i: i.name):
        print(f"instance {inst.name}: current {inst.current or '-'}, {len(inst.previous)} previous")
        if inst.name == x:
            for u in inst.units:
                s = st.unit(u)
                print(f"  {u:60} {s.enabled or '-':10} {s.active or '-'}")


def cmd_snapshots(ctx, x, args):
    st = probe(ctx, [P.Instances(extra=x)])
    for sid, s in sorted(st.instance(x).snapshots.items()):
        rel = (s.record or {}).get("release") or "-"
        print(f"  {sid:50} {rel:30} {A.human(s.size)}")


def cmd_manage(ctx, x, args):
    c = ctx.config
    argv = args.args[1:] if args.args[:1] == ["--"] else args.args
    cmd = render.sh([c.manage_bin(f"{c.instance_dir(x)}/current-release"), *argv],
                    user=c.user, env=c.manage_environment(x))
    if ctx.dry_run:
        print(cmd)
        return
    raise SystemExit(ctx.transport.interactive(cmd, tty=sys.stdin.isatty()))


def cmd_download_snapshot(ctx, x, args):
    c = ctx.config
    out = Path(c.project_dir) / "dist" / "snapshots" / x / f"{args.snapshot}.tar"
    cmd = render.sh(["tar", "-c", "-C", c.snapshots_dir(x), args.snapshot])
    if ctx.dry_run:
        print(f"{cmd} > {out}")
        return
    out.parent.mkdir(parents=True, exist_ok=True)
    if ctx.transport.capture(cmd, out) != 0:
        raise O.Refused("download failed")
    verify_tar(out, args.snapshot)
    print(f"saved and verified {out}")


def verify_tar(path: Path, sid: str) -> None:
    with tarfile.open(path) as t:
        sums = t.extractfile(f"{sid}/SHA256SUMS").read().decode().splitlines()
        for line in filter(None, sums):
            digest, name = line.split(maxsplit=1)
            f = t.extractfile(f"{sid}/{name.strip()}")
            h = hashlib.sha256()
            for chunk in iter(lambda: f.read(1 << 20), b""):
                h.update(chunk)
            if h.hexdigest() != digest:
                raise O.Refused(f"checksum mismatch for {name}")


def cmd_upload_snapshot(ctx, x, args):
    c = ctx.config
    path = Path(args.file)
    sid = path.name[:-4] if path.name.endswith(".tar") else path.name
    verify_tar(path, sid)

    def plan(st, b, ts):
        if sid in st.instance(x).snapshots:
            raise O.Refused(f"snapshot {sid} exists already")
        return A.Plan([A.UnpackSnapshot(x, sid)], uploads=[(str(path), f"{c.snapshots_dir(x)}/{sid}.tar")])

    run_stage(ctx, Stage("upload-snapshot", x, [P.Instances(extra=x)], plan, facts=("snapshots",)))


COMMANDS = {
    "prepare": cmd_prepare, "build": cmd_build, "install": cmd_install, "activate": cmd_activate,
    "rollback": cmd_rollback, "snapshot": cmd_snapshot, "snapshots": cmd_snapshots,
    "restore": cmd_restore, "download-snapshot": cmd_download_snapshot,
    "upload-snapshot": cmd_upload_snapshot, "cleanup": cmd_cleanup, "update": cmd_update,
    "restart": cmd_restart, "manage": cmd_manage, "status": cmd_status,
}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(prog="sepideploy")
    p.add_argument("-n", "--dry-run", action="store_true", help="probe and print the plan; run nothing")
    p.add_argument("--script", action="store_true", help="also print the probe and the script")
    p.add_argument("--yes", action="store_true")
    p.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                   help="color the output (default: only on a terminal without NO_COLOR)")
    p.add_argument("--project", default=".", help="the app's repository (default: .)")
    sub = p.add_subparsers(dest="command", required=True)

    app_wide = {"build", "install", "cleanup", "status"}     # not about one instance; --instance is optional

    def cmd(name):
        s = sub.add_parser(name)
        s.add_argument("-i", "--instance", required=name not in app_wide,
                       help="the instance (optional: shows one instance's units)" if name == "status" else None)
        return s

    cmd("prepare")
    s = cmd("build")
    s.add_argument("--ref")
    s.add_argument("--python", help="build offline for this server Python, e.g. 3.13 (needs --glibc)")
    s.add_argument("--machine", default="x86_64", help="with --python: the server's machine (default: x86_64)")
    s.add_argument("--glibc", help="with --python: the server's glibc, e.g. 2.36")
    s.add_argument("--extra-pip-args", default="")
    for name in ("install", "update"):
        s = cmd(name)
        s.add_argument("--ref")
        s.add_argument("--overwrite", action="store_true")
        s.add_argument("--extra-pip-args", default="")
    cmd("activate").add_argument("--release", required=True)
    s = cmd("rollback")
    s.add_argument("--to")
    s.add_argument("--restore", action="store_true")
    s = cmd("snapshot")
    s.add_argument("--label", default="manual")
    s.add_argument("--stop", action="store_true")
    cmd("snapshots")
    s = cmd("restore")
    s.add_argument("snapshot")
    s.add_argument("--from", dest="source")
    s.add_argument("--relink", action="store_true")
    cmd("download-snapshot").add_argument("snapshot")
    cmd("upload-snapshot").add_argument("file")
    cmd("cleanup")
    cmd("restart")
    cmd("manage").add_argument("args", nargs=argparse.REMAINDER)
    cmd("status")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        c = load(args.project)
        extra = shlex.split(getattr(args, "extra_pip_args", "") or "")
        if extra:
            c = dataclasses.replace(c, extra_pip_args=tuple(extra))
        ctx = Context(c, Transport(c.install_host), args.dry_run, args.yes, show_script=args.script,
                      style=screen_style(args.color))
        COMMANDS[args.command](ctx, args.instance or c.app_name, args)
    except Aborted:
        return 2
    except (O.Refused, ConfigError, BuildError, TransportError, LocalError) as e:
        print(f"sepideploy: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    except BrokenPipeError:             # output piped into e.g. `head`, which stopped reading
        os.dup2(os.open(os.devnull, os.O_WRONLY), sys.stdout.fileno())
        return 141
    return 0
