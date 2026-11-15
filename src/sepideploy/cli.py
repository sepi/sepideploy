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
    banner: bool = True             # the version line is still to be shown (once per command)
    confirm_each: bool = False      # update --confirm-each: ask before every stage (4.7)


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
            report: Report | None = None, chapter: str | None = None) -> None:
    """CONFIRM: last before running, for plans with destructive actions, and with
    --confirm-each for every stage (4.7)."""
    n = len(plan.destructive)
    if not n:
        if ctx.confirm_each and not ctx.dry_run:
            confirm_stage(ctx, plan, ask, report or Report(ctx.style), chapter)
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


def confirm_stage(ctx: Context, plan: A.Plan, ask: Callable[[str], str], r: Report,
                  chapter: str | None) -> None:
    """--confirm-each for a stage without destructive actions: a plain yes."""
    which = f"stage {chapter.split(' ', 1)[0]}" if chapter else "this stage"
    covers = "the plan" + (" and the script above" if ctx.show_script else " above")
    r.section("confirm")
    r.line(f"--confirm-each: run {which}, as in {covers}?")
    r.line("Type yes to run it; anything else stops here.")
    if ask(r.prompt("yes")).strip() != "yes":
        r.result(False, "STOPPED", "this stage and the following ones did not run; earlier ones did")
        raise Aborted("not confirmed")


def report_for(ctx: Context) -> Report:
    """A stage's report; only the command's first one shows the version line (4.7)."""
    r = Report(ctx.style, banner=ctx.banner)
    ctx.banner = False
    return r


def probe(ctx: Context, queries: list[P.Query]) -> P.State:
    text = P.render_probe(queries, ctx.config)
    return P.parse(ctx.transport.probe(text), queries, ctx.config)


def warn_unread(st: P.State) -> None:
    """For the listing commands, which show what they found rather than plan (4.8)."""
    for tag, error in st.errors.items():
        print(f"sepideploy: could not read {tag}: {error}", file=sys.stderr)


def stage_title(ctx: Context, stage: Stage) -> str:
    target = f" → {stage.release}" if stage.release else ""
    chapter = f" ({stage.chapter})" if stage.chapter else ""
    return f"{stage.command}: {stage.instance}{target}{chapter} on {ctx.transport.host}"


def run_stage(ctx: Context, stage: Stage) -> A.Plan:
    """probe → [build] → plan → report → confirm → upload → run (4.2, 4.7)."""
    r = report_for(ctx)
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
        r.script("probe script", "— runs now", P.render_probe(stage.queries, ctx.config))
    started = time.monotonic()
    state = probe(ctx, stage.queries) if stage.queries else P.State()
    n = len(stage.queries)
    probed = (f"probed {ctx.transport.host}: {n} {'query' if n == 1 else 'queries'}, "
              f"{time.monotonic() - started:.1f} s" if n else "nothing probed (this stage needs no probe)")
    found = facts(ctx.config, state, stage.facts, stage.instance, stage.release)
    r.found(found, probed)
    if state.errors:                # no plan from partial knowledge (4.8)
        raise O.Refused(f"the probe could not read {len(state.errors)} thing"
                        f"{'' if len(state.errors) == 1 else 's'} (unread, above)")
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
    confirm(ctx, stage.instance, plan, report=r, chapter=stage.chapter)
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
        u.run(r, echo=lambda cmd: r.line(f"↑ $ {cmd}"))
    rc = ctx.transport.run(text, f"{c.log_dir}/{name}.sh", output=r.output)
    took = f"{time.monotonic() - started:.0f} s"
    if rc != 0:
        undo = ("undo steps that ran are marked ↺ above" if undoable
                else "this plan has no undo steps; what ran before the failure stays")
        r.result(False, "FAILED", f"exit {rc} after {took}; {undo}.\nScript: {local}")
        raise Aborted(f"script failed ({rc})")
    r.result(True, f"DONE in {took}", f"script stored as {c.log_dir}/{name}.sh")


# ---------------------------------------------------------------- build and install

def build_at(c: Config, rid: ReleaseId, server: tuple, ref: str | None, console=None) -> Build:
    """Build the working tree, or the commit `ref` in a temporary worktree (3.2)."""
    workdir = Path(c.project_dir)
    if not ref:
        return build(c, rid, server, workdir, console)
    with tempfile.TemporaryDirectory(prefix="sepideploy-") as tmp:
        tree = Path(tmp) / "tree"
        LocalCommand(("git", "worktree", "add", "--detach", str(tree), rid.sha), str(workdir)).run(console)
        try:
            return build(c, rid, server, tree, console)
        finally:
            LocalCommand(("git", "worktree", "remove", "--force", str(tree)), str(workdir)).run(console)


def cmd_build(ctx, x, args):
    """Build a release locally, as install would, and stop: nothing is uploaded (5.1)."""
    c = ctx.config
    offline = args.python is not None
    where = f"for Python {args.python}/{args.machine}, glibc {args.glibc}" if offline else \
        f"for {ctx.transport.host}"
    r = report_for(ctx)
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
        built = build_at(c, rid, server, args.ref, r)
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
        return build_at(c, rid, st.python, args.ref, r)

    def plan(st: P.State, built: Build | None, ts: str) -> A.Plan:
        rid = rids[-1]
        p = O.install(c, st, built, overwrite=args.overwrite, release_id=rid.id, sha=rid.sha,
                      dirty=rid.dirty, ts=ts)
        if prepare:
            p.actions[:0] = O.prepare(c, x).actions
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
                         lambda st, b, ts: O.activate(c, st, x, args.release, ts=ts,
                                                      no_snapshot=args.no_snapshot),
                         release=args.release, facts=ACTIVATE_FACTS))


def cmd_rollback(ctx, x, args):
    c = ctx.config
    run_stage(ctx, Stage("rollback", x, O.probe_instance(c, x, None),
                         lambda st, b, ts: O.rollback(c, st, x, to=args.to, with_restore=args.restore, ts=ts),
                         facts=ROLLBACK_FACTS))


def cmd_create_snapshot(ctx, x, args):
    c = ctx.config
    run_stage(ctx, Stage("create-snapshot", x, O.probe_instance(c, x, None),
                         lambda st, b, ts: O.snapshot(c, st, x, label=args.label, stop=args.stop, ts=ts),
                         facts=SNAPSHOT_FACTS))


def cmd_restore_snapshot(ctx, x, args):
    c = ctx.config
    run_stage(ctx, Stage("restore-snapshot", x, O.probe_instance(c, x, None),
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
        r = report_for(ctx)
        r.title(f"update: {x} → {rid} (2/3 activate, 3/3 cleanup) on {ctx.transport.host}", True)
        r.line("planned only after stage 1 has run: their probes need the installed release")
        return
    run_stage(ctx, Stage("update", x, O.probe_instance(c, x, rid),
                         lambda st, b, ts: O.activate(c, st, x, rid, ts=ts, no_snapshot=args.no_snapshot),
                         number=2, release=rid,
                         facts=ACTIVATE_FACTS, chapter="2/3 activate"))
    run_stage(ctx, Stage("cleanup", x, O.probe_cleanup(c), lambda st, b, ts: O.cleanup(c, st),
                         number=3, facts=CLEANUP_FACTS, chapter="3/3 cleanup"))


def cmd_restart(ctx, x, args):
    run_stage(ctx, Stage("restart", x, [], lambda st, b, ts: A.Plan([A.RestartInstance(x)])))


def cmd_status(ctx, x, args):
    c = ctx.config
    x = args.instance                   # optional: without it, no instance in particular
    st = probe(ctx, [P.Releases(), P.Instances(extra=x), P.Units(extra=x)])
    warn_unread(st)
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


def cmd_list_snapshots(ctx, x, args):
    st = probe(ctx, [P.Instances(extra=x)])
    warn_unread(st)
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
    "rollback": cmd_rollback, "create-snapshot": cmd_create_snapshot, "list-snapshots": cmd_list_snapshots,
    "restore-snapshot": cmd_restore_snapshot, "download-snapshot": cmd_download_snapshot,
    "upload-snapshot": cmd_upload_snapshot, "cleanup": cmd_cleanup, "update": cmd_update,
    "restart": cmd_restart, "manage": cmd_manage, "status": cmd_status,
}


# Each command: (one line for the command list, the description shown by `<command> -h`).
HELP = {
    "prepare": ("create an instance's directories",
                "Create the instance's directories, and its .env and pgpass if missing, and set their "
                "permissions (spec 3.1). Safe to run again: it never changes the files' contents. "
                "Filling them in, and the PostgreSQL role, database and extensions, are the admin's."),
    "build": ("build a release locally, without installing it",
              "Build a release into dist/releases/<id>/ exactly as install would, then stop: "
              "nothing is uploaded (spec 3.2). The server's Python is probed, unless --python "
              "and --glibc give it, which needs no server at all."),
    "install": ("build a release and install it on the server",
                "Build a release locally and install it under releases/<id>/ on the server "
                "(spec 3.2). A release is shared by all instances; no instance uses it until "
                "activate."),
    "update": ("prepare, install, activate and clean up, in three stages",
               "prepare + install, then activate the new release, then cleanup (spec 3.7). "
               "Each stage is planned from its own probe and confirmed on its own."),
    "activate": ("switch an instance to an installed release",
                 "Switch the instance to release R (spec 3.3): stop it, take a snapshot, migrate, "
                 "switch links, units and nginx config, start it. A failed migration restores "
                 "the snapshot."),
    "rollback": ("switch an instance back to a previous release",
                 "Switch back to the release before the last switch, or the one of --to (spec 3.4). "
                 "Only the code goes back, unless --restore also restores the data."),
    "create-snapshot": ("take a snapshot of an instance's var data",
                 "Dump the instance's databases and copy its var dirs into snapshots/<id>/ (spec 3.5)."),
    "list-snapshots": ("list an instance's snapshots", "List the instance's snapshots: id, release, size."),
    "restore-snapshot": ("restore a snapshot into an instance",
                "Replace the instance's data with snapshot S (spec 3.5), of this instance or, with "
                "--from, of another one. A pre-restore snapshot is taken first."),
    "download-snapshot": ("copy a snapshot from the server to this machine",
                          "Save snapshot S as dist/snapshots/<instance>/S.tar and verify its checksums."),
    "upload-snapshot": ("copy a snapshot from this machine to the server",
                        "Upload a snapshot .tar (from download-snapshot) into the instance's snapshots."),
    "cleanup": ("delete unused releases, old snapshots and upload leftovers",
                "Delete releases beyond keep_releases that no instance runs, automatic snapshots "
                "beyond keep_snapshots, and leftovers in incoming/ (spec 3.6)."),
    "restart": ("restart an instance's main service", "Restart the instance's main service."),
    "manage": ("run a Django management command against an instance",
               "Run <app>-manage of the instance's current release as the app's user, e.g. "
               "`sepideploy manage -i X -- createsuperuser` (with a terminal if you have one)."),
    "status": ("show releases, instances and units", "Show the installed releases and the instances "
               "that run them; with --instance, also that instance's units and their state."),
}


def parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(
        prog="sepideploy",
        description="Deploy a Python web app to a bare Linux server: immutable releases, several\n"
                    "instances, a var data snapshot before every switch. Every command shows what\n"
                    "it reads and plans before anything runs.",
        epilog="examples:\n"
               "  sepideploy -n --script update -i staging.example.org   show everything, run nothing\n"
               "  sepideploy update -i staging.example.org\n"
               "  sepideploy install -h                                  help of one command",
        formatter_class=argparse.RawDescriptionHelpFormatter)
    p.add_argument("-n", "--dry-run", action="store_true",
                   help="probe and print the plan; upload and run nothing")
    p.add_argument("--script", action="store_true",
                   help="also print the probe script and the script, before they run")
    p.add_argument("--yes", action="store_true",
                   help="confirm destructive plans without asking (protected_instances still refuse)")
    p.add_argument("--color", choices=("auto", "always", "never"), default="auto",
                   help="color the output (default auto: only on a terminal without NO_COLOR)")
    p.add_argument("--project", default=".", metavar="DIR",
                   help="the app's repository, with pyproject.toml (default: .)")
    sub = p.add_subparsers(dest="command", required=True, metavar="<command>",
                           title="commands", description="run `sepideploy <command> -h` for its options")

    app_wide = {"build", "install", "cleanup"}      # about the whole app: no --instance

    def cmd(name):
        summary, description = HELP[name]
        s = sub.add_parser(name, help=summary, description=description)
        if name == "status":
            s.add_argument("-i", "--instance", help="also show this instance's units")
        elif name not in app_wide:
            s.add_argument("-i", "--instance", required=True,
                           help="the instance, e.g. staging.example.org (there is no default)")
        return s

    def build_options(s):
        s.add_argument("--ref", metavar="REF",
                       help="build this branch, tag or commit (in a temporary worktree) "
                            "instead of the working tree")
        s.add_argument("--extra-pip-args", default="", metavar="ARGS",
                       help="appended to every pip call, e.g. \"--proxy http://proxy:3128\"")

    cmd("prepare")
    s = cmd("build")
    build_options(s)
    s.add_argument("--python", metavar="3.X", help="build offline for this server Python (needs --glibc)")
    s.add_argument("--glibc", metavar="2.Y", help="with --python: the server's glibc version")
    s.add_argument("--machine", default="x86_64", help="with --python: the server's machine (default: x86_64)")
    def no_snapshot(s):
        s.add_argument("--no-snapshot", action="store_true",
                       help="migrate without taking a snapshot first: a failed migration cannot be undone; "
                            "asks for confirmation, refused for protected_instances")

    for name in ("install", "update"):
        s = cmd(name)
        build_options(s)
        if name == "update":
            no_snapshot(s)
            s.add_argument("--confirm-each", action="store_true",
                           help="show each stage's final plan and ask before running it")
        s.add_argument("--overwrite", action="store_true",
                       help="reinstall a release that exists from another commit or would be built "
                            "from a dirty tree (stops the instances running it meanwhile)")
    s = cmd("activate")
    s.add_argument("--release", required=True, metavar="R", help="the installed release to switch to (see status)")
    no_snapshot(s)
    s = cmd("rollback")
    s.add_argument("--to", metavar="TS", help="the timestamp of a previous-release-TS link "
                                              "(default: the newest)")
    s.add_argument("--restore", action="store_true",
                   help="also restore the snapshot taken at that switch (data go back too)")
    s = cmd("create-snapshot")
    s.add_argument("--label", default="manual", help="part of the snapshot id (default: manual)")
    s.add_argument("--stop", action="store_true",
                   help="stop the instance during the snapshot, for a consistent copy of the files")
    cmd("list-snapshots")
    s = cmd("restore-snapshot")
    s.add_argument("snapshot", metavar="S", help="the snapshot id (see list-snapshots)")
    s.add_argument("--from", dest="source", metavar="INSTANCE",
                   help="take the snapshot from this instance, e.g. prod's for staging")
    s.add_argument("--relink", action="store_true",
                   help="also switch to the release the snapshot was taken with")
    cmd("download-snapshot").add_argument("snapshot", metavar="S", help="the snapshot id (see list-snapshots)")
    cmd("upload-snapshot").add_argument("file", metavar="FILE", help="a snapshot .tar from download-snapshot")
    cmd("cleanup")
    cmd("restart")
    cmd("manage").add_argument("args", nargs=argparse.REMAINDER, metavar="-- ARGS",
                               help="the management command and its arguments, after --")
    cmd("status")
    return p


def main(argv: list[str] | None = None) -> int:
    args = parser().parse_args(argv)
    try:
        c = load(args.project)
        extra = shlex.split(getattr(args, "extra_pip_args", "") or "")
        if extra:
            c = dataclasses.replace(c, extra_pip_args=tuple(extra))
        if args.yes and getattr(args, "confirm_each", False):
            raise ConfigError("--yes and --confirm-each contradict each other")
        ctx = Context(c, Transport(c.install_host), args.dry_run, args.yes, show_script=args.script,
                      style=screen_style(args.color), confirm_each=getattr(args, "confirm_each", False))
        COMMANDS[args.command](ctx, getattr(args, "instance", None) or c.app_name, args)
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
