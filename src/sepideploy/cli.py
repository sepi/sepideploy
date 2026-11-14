"""Command line and the stage loop (4.2)."""

from __future__ import annotations

import argparse
import dataclasses
import hashlib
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
from .report import facts, format_plan, format_probe
from .transport import Transport, TransportError


@dataclass
class Context:
    config: Config
    transport: Transport
    dry_run: bool                   # probe and plan, run nothing
    yes: bool
    show_script: bool = False       # also print the probe and the script


@dataclass
class Stage:
    """A probe and an operation; `build` only for install (4.2)."""
    command: str
    instance: str
    queries: list[P.Query]
    plan: Callable[[P.State, Build | None, str], A.Plan]      # (state, build, timestamp)
    build: Callable[[P.State], Build | None] | None = None
    number: int | None = None
    release: str | None = None      # the release the stage switches to, for the facts
    facts: tuple[str, ...] = ()     # the areas of facts its plan rests on (shown under probe)


# The facts each kind of stage rests on (report.facts).
ACTIVATE_FACTS = ("release", "units", "databases", "snapshots", "disk", "nginx", "django")
INSTALL_FACTS = ("python", "releases")
ROLLBACK_FACTS = ("release", "units", "snapshots")
SNAPSHOT_FACTS = ("databases", "snapshots", "disk")
RESTORE_FACTS = ("release", "units", "databases", "snapshots", "disk")
CLEANUP_FACTS = ("releases", "snapshots", "incoming")


class Aborted(O.Refused):
    """The run was stopped before anything ran; the reason is already in the output."""


def confirm(ctx: Context, x: str, plan: A.Plan, ask: Callable[[str], str] = input) -> None:
    """The confirm section: only for plans with destructive actions (4.4)."""
    n = len(plan.destructive)
    if not n:
        return
    what = f"{n} destructive action{'' if n == 1 else 's'} (marked !)"
    print("\n  confirm")
    if x in ctx.config.protected_instances:
        print(f"    refused: {x} is in protected_instances, and the plan has {what}")
        raise Aborted("protected instance")
    if ctx.dry_run:
        print(f"    {what}; a real run asks you to type the instance name")
        return
    if ctx.yes:
        print(f"    {what}; confirmed by --yes")
        return
    print(f"    {what}. Type the instance name to run the plan; anything else aborts.")
    if ask(f"    {x}: ").strip() != x:
        print("  aborted: nothing was changed")
        raise Aborted("not confirmed")


def probe(ctx: Context, queries: list[P.Query]) -> P.State:
    text = render.probe(queries, ctx.config)
    return P.parse(ctx.transport.probe(text), queries, ctx.config)


def run_stage(ctx: Context, stage: Stage) -> A.Plan:
    """probe → [build] → plan → confirm → upload → run (4.2)."""
    started = time.monotonic()
    state = probe_stage(ctx, stage)
    probed = (f"{ctx.transport.host}: {len(stage.queries)} queries, {time.monotonic() - started:.1f} s"
              if stage.queries else "none needed")
    built = stage.build(state) if stage.build else None
    ts = O.timestamp()          # one timestamp per stage: script name, snapshot ids, links (4.2)
    plan = stage.plan(state, built, ts)
    probe_lines = format_probe(probed, facts(ctx.config, state, stage.facts, stage.instance, stage.release))
    print_summary(stage, plan, probe_lines, dry_run=ctx.dry_run)
    if not plan.actions:
        return plan
    confirm(ctx, stage.instance, plan)
    uploads = [ctx.transport.upload_command(src, dst) for src, dst in plan.uploads]
    print_uploads(uploads)
    name = script_name(stage, ts)
    text = render.script(script_header(stage, name, plan, probe_lines), plan.actions, ctx.config)
    if ctx.show_script:
        print_script(text)
    if ctx.dry_run:
        return plan
    execute(ctx, name, text, uploads)
    return plan


# ---------------------------------------------------------------- the steps of a stage

def probe_stage(ctx: Context, stage: Stage) -> P.State:
    """Run the stage's probe; a stage without queries needs no connection."""
    if not stage.queries:
        if ctx.show_script:
            print("\n  probe script: none (this stage needs no probe)")
        return P.State()
    if ctx.show_script:
        print("\n  probe script (read-only, runs before planning)\n")
        print(render.probe(stage.queries, ctx.config))
    return probe(ctx, stage.queries)


def script_name(stage: Stage, ts: str) -> str:
    """`<timestamp>-<command>-<instance>[-<stage>]` (4.2)."""
    number = f"-{stage.number}" if stage.number else ""
    return f"{ts}-{stage.command}-{stage.instance}{number}"


def script_header(stage: Stage, name: str, plan: A.Plan, found: list[str]) -> list[str]:
    """The script's header comments: command, name, the facts it was planned from, the plan."""
    return ([f"sepideploy {stage.command} --instance {stage.instance}", f"script {name}", ""]
            + [line.rstrip() for line in found] + [""] + format_plan(plan))


def execute(ctx: Context, name: str, text: str, uploads: list[LocalCommand]) -> None:
    """Store the script locally, upload, then run the script on the target."""
    c = ctx.config
    local = Path(c.project_dir) / "dist" / "scripts" / f"{name}.sh"
    local.parent.mkdir(parents=True, exist_ok=True)
    local.write_text(text)
    for u in uploads:
        u.run()
    rc = ctx.transport.run(text, f"{c.log_dir}/{name}.sh")
    if rc != 0:
        raise O.Refused(f"script failed ({rc}); see {local}")


# ---------------------------------------------------------------- output

def print_summary(stage: Stage, plan: A.Plan, found: list[str], dry_run: bool = False) -> None:
    target = f" → {stage.release}" if stage.release else ""
    print(f"{stage.command} {stage.instance}{target}")
    for line in ["", *found, "", *format_plan(plan, dry_run)]:
        print(line)


def print_uploads(uploads: list[LocalCommand]) -> None:
    for u in uploads:
        print("  upload: " + u.render())


def print_script(text: str) -> None:
    """--script: the rendered script, before it runs (or instead, in a dry run)."""
    print("\n  script\n")
    print(text)


# ---------------------------------------------------------------- install

def install_stage(ctx: Context, x: str, args, *, prepare: bool = False, number=None) -> tuple[Stage, dict]:
    c = ctx.config
    workdir = Path(c.project_dir)
    result: dict = {}

    def build_step(st: P.State) -> Build | None:
        if not st.python:
            raise O.Refused("the target has no usable python3")
        rid = release_id(workdir, st.python[0] + st.python[1], args.ref or "HEAD")
        result["release"] = rid
        rec = st.releases.get(rid.id)
        if isinstance(rec, dict) and rec.get("sha") == rid.sha and not rid.dirty:
            return None
        if not args.ref:
            return build(c, rid, st.python, workdir)
        with tempfile.TemporaryDirectory(prefix="sepideploy-") as tmp:
            tree = Path(tmp) / "tree"
            LocalCommand(("git", "worktree", "add", "--detach", str(tree), rid.sha), str(workdir)).run()
            try:
                return build(c, rid, st.python, tree)
            finally:
                LocalCommand(("git", "worktree", "remove", "--force", str(tree)), str(workdir)).run()

    def plan(st: P.State, built: Build | None, ts: str) -> A.Plan:
        rid: ReleaseId = result["release"]
        p = O.install(c, st, built, overwrite=args.overwrite, release_id=rid.id, sha=rid.sha,
                      dirty=rid.dirty, ts=ts)
        if prepare:
            p.actions.insert(0, A.PrepareDirectories(x))
        return p

    return Stage("install", x, O.probe_install(c), plan, build_step, number, facts=INSTALL_FACTS), result


# ---------------------------------------------------------------- commands

def cmd_prepare(ctx, x, args):
    run_stage(ctx, Stage("prepare", x, [], lambda st, b, ts: O.prepare(ctx.config, x)))


def cmd_install(ctx, x, args):
    stage, _ = install_stage(ctx, x, args)
    run_stage(ctx, stage)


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
    c = ctx.config
    stage, result = install_stage(ctx, x, args, prepare=True, number=1)
    run_stage(ctx, stage)
    rid = result["release"].id
    if ctx.dry_run:
        print(f"activate {x}: planned after stage 1 (install of {rid})")
        print("cleanup: planned after stage 2")
        return
    run_stage(ctx, Stage("update", x, O.probe_instance(c, x, rid),
                         lambda st, b, ts: O.activate(c, st, x, rid, ts=ts), number=2, release=rid,
                         facts=ACTIVATE_FACTS))
    cmd_cleanup(ctx, x, args)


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
    "prepare": cmd_prepare, "install": cmd_install, "activate": cmd_activate,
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
    p.add_argument("--project", default=".", help="the app's repository (default: .)")
    sub = p.add_subparsers(dest="command", required=True)

    app_wide = {"install", "cleanup", "status"}     # not about one instance; --instance is optional

    def cmd(name):
        s = sub.add_parser(name)
        s.add_argument("--instance", required=name not in app_wide,
                       help="the instance (optional: shows one instance's units)" if name == "status" else None)
        return s

    cmd("prepare")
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
        ctx = Context(c, Transport(c.install_host), args.dry_run, args.yes, show_script=args.script)
        COMMANDS[args.command](ctx, args.instance or c.app_name, args)
    except Aborted:
        return 2
    except (O.Refused, ConfigError, BuildError, TransportError, LocalError) as e:
        print(f"sepideploy: {e}", file=sys.stderr)
        return 2
    except KeyboardInterrupt:
        return 130
    return 0
