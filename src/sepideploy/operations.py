"""Operations: pure functions (config, state[, build]) -> Plan (4.4).

They never read the system or run anything themselves.
"""

from __future__ import annotations

import datetime as _dt
import json

from . import actions as A
from . import probe as P
from .build import Build
from .config import Config


class Refused(Exception):
    """The plan cannot be made; nothing runs."""


LOCAL_HOSTS = ("", "localhost", "127.0.0.1", "::1")
PG_ENGINES = ("postgresql", "postgis")
SQLITE_ENGINES = ("sqlite", "spatialite")     # GeoDjango's "spatialite" does not contain "sqlite"


def timestamp(now: _dt.datetime | None = None) -> str:
    now = now or _dt.datetime.now(_dt.timezone.utc)
    return now.strftime("%Y%m%dT%H%M%SZ")


# ---------------------------------------------------------------- probes per command

def standard_probe(c: Config, x: str | None = None) -> list[P.Query]:
    """Everything cheap about the app, its instances and the host, for every stage (4.2)."""
    queries: list[P.Query] = [P.Python(), P.Releases(), P.Instances(extra=x), P.Units(extra=x),
                              P.Incoming()]
    return queries + ([P.Logins(x), P.Sizes(x)] if x else [])


def manage_queries(c: Config, x: str, release: str | None) -> list[P.Query]:
    """The expensive queries (each starts Django), requested by the operations that need them."""
    path = c.release_dir(release) if release else f"{c.instance_dir(x)}/current-release"
    queries: list[P.Query] = []
    if release:
        queries += [P.Manage(x, path, "databases", ("shell", "-c", P.DATABASES_CODE)),
                    P.Manage(x, path, "check", ("check",)),
                    P.Manage(x, path, "migrate_plan", ("migrate", "--plan"))]
    queries.append(P.Manage(x, path, "commands", ("help", "--commands")))
    return queries


def probe_install(c: Config) -> list[P.Query]:
    return standard_probe(c)


def probe_instance(c: Config, x: str, release: str | None) -> list[P.Query]:
    return standard_probe(c, x) + manage_queries(c, x, release)


def probe_cleanup(c: Config, instances: list[str] | None = None) -> list[P.Query]:
    return standard_probe(c)


# ---------------------------------------------------------------- prepare

def prepare(c: Config, x: str) -> A.Plan:
    """3.1; also the start of update's first stage."""
    acts: list[A.Action] = [A.PrepareDirectories(x), A.PrepareConfigFiles(x)]
    if c.env_secrets:
        acts.append(A.FillSecrets(x, c.env_secrets))
    return A.Plan(acts)


# ---------------------------------------------------------------- install

def linking_instances(st: P.State, release: str) -> list[str]:
    return sorted(i.name for i in st.instances.values() if i.current == release)


def install(c: Config, st: P.State, build: Build | None, *, overwrite: bool,
            release_id: str, sha: str, dirty: bool, ts: str | None = None) -> A.Plan:
    existing = st.releases.get(release_id, "missing")
    if existing not in (None, "missing") and existing.get("sha") == sha and not dirty:
        return A.Plan(notes=[A.Note("nothing", f"{release_id} is already installed")], release=release_id)
    replacing = isinstance(existing, dict)
    if (replacing or dirty) and not overwrite:
        why = "is installed from another commit" if replacing else "would be built from a dirty tree"
        raise Refused(f"release {release_id} {why}; use --overwrite")
    assert build is not None
    record = json.dumps({"id": release_id, "type": "venv", "sha": sha, "tag": build.release.tag,
                         "version": build.version, "python": st.python_version,
                         "installed": ts or timestamp()}, indent=2)
    linked = linking_instances(st, release_id) if replacing else []
    acts: list[A.Action] = []

    # Compute stop actions
    stops = []
    for x in linked:
        units = tuple(u for u in st.instance(x).units if st.unit(u).active == "active")
        if units:
            stops.append(A.StopInstance(x, units))
    acts += stops
    
    # Install
    acts.append(A.InstallRelease(release_id, build.wheels, st.python_version, record,
                                remove_incomplete=existing is None, overwrite=replacing,
                                has_nginx=build.has_nginx, build_size=build.size))

    # Restart stopped units
    for s in stops:
        main, timers, _ = A.units_by_kind(c, s.instance, s.units)
        acts.append(A.StartInstance(s.instance, tuple(u for u in s.units if u == main or u in timers)))
    return A.Plan(acts, uploads=[(str(build.dir), c.incoming_dir(release_id))], release=release_id)


# ---------------------------------------------------------------- databases (2.7)

def databases_from_settings(c: Config, st: P.State, x: str) -> tuple[dict, ...]:
    rc, out = st.manage.get("databases", (0, ""))
    if rc != 0:
        raise Refused(f"reading DATABASES failed:\n{out}")
    line = next((l for l in reversed(out.splitlines()) if l.strip().startswith("{")), None)
    if line is None:
        raise Refused(f"reading DATABASES gave no JSON:\n{out}")
    result = []
    for alias, d in json.loads(line).items():
        engine = d.get("ENGINE", "")
        if any(e in engine for e in PG_ENGINES):
            host = d.get("HOST", "")
            if host not in LOCAL_HOSTS and not host.startswith("/"):
                raise Refused(f"database {alias}: host {host!r} is not local")
            owner = d.get("USER", "")
            for other, dbs in st.any_databases.items():
                if other != x and any(o.get("name") == d["NAME"] for o in dbs):
                    raise Refused(f"database {d['NAME']} is used by instance {other}")
            entry = {"alias": alias, "engine": "postgresql", "name": d["NAME"], "owner": owner,
                     "port": str(d.get("PORT") or "5432")}
            check_login(c, st, x, entry)
            result.append(entry)
        elif any(e in engine for e in SQLITE_ENGINES):
            result.append({"alias": alias, "engine": "sqlite", "path": d.get("NAME", "")})
        else:
            raise Refused(f"database {alias}: engine {engine} is not supported")
    return tuple(result)


def pgpass_private(mode: str) -> bool:
    """libpq reads a password file only if neither group nor others have any access."""
    return mode.isdigit() and int(mode, 8) & 0o077 == 0


def check_login(c: Config, st: P.State, x: str, d: dict) -> None:
    """sepideploy works on a database only as its owner, with the instance's pgpass (2.8)."""
    pgpass, port = c.pgpass(x), d.get("port") or "5432"
    line = f"localhost:{port}:{d['name']}:{d['owner']}:<password>"
    if st.pgpass == "missing":
        raise Refused(f"{pgpass} does not exist; run prepare, then add the line\n  {line}")
    if st.pgpass_mode and not pgpass_private(st.pgpass_mode):
        raise Refused(f"{pgpass} has mode {st.pgpass_mode}, so libpq ignores it; "
                      "run prepare, which sets it to 0600")
    login = st.logins.get(d["name"])
    if login is None:
        raise Refused(f"{pgpass} has no line for database {d['name']}; add\n  {line}")
    if (login["owner"], login["port"]) != (d["owner"], port):
        raise Refused(f"{pgpass} logs in to {d['name']} as {login['owner']} on port {login['port']}, "
                      f"but the database is {d['owner']}'s on port {port}")
    if not login["ok"]:
        raise Refused(f"cannot log in to {d['name']} as {d['owner']} with {pgpass}:\n"
                      f"  {login['error'].strip() or 'no output'}")


def pg(dbs) -> tuple[dict, ...]:
    return tuple(d for d in dbs or () if d.get("engine") == "postgresql")


def pending_migrations(st: P.State) -> tuple[str, ...]:
    """The migrations listed by `manage migrate --plan`."""
    _, out = st.manage.get("migrate_plan", (0, ""))
    return tuple(l.strip() for l in out.splitlines()
                 if l.strip() and not l.startswith(" ") and "Planned operations" not in l
                 and "No planned migration" not in l)


# ---------------------------------------------------------------- snapshots

def estimated_dump(st: P.State, x: str, d: dict) -> int:
    """The previous snapshot's dump of this alias, plus a quarter for growth; without one,
    the database's size in PostgreSQL, which (with indexes, uncompressed) is far more."""
    snaps = st.instance(x).snapshots
    for sid in sorted(snaps, reverse=True):
        if d["alias"] in snaps[sid].dumps:
            return snaps[sid].dumps[d["alias"]] * 5 // 4
    return st.db_sizes.get(d["name"], 0)


def snapshot_action(c: Config, st: P.State, x: str, dbs, label: str, ts: str) -> A.TakeSnapshot:
    inst = st.instance(x)
    sid = f"{ts}-{label}"
    if sid in inst.snapshots:
        raise Refused(f"snapshot {sid} exists already")
    link_dest = max(inst.snapshots) if inst.snapshots else None
    record = json.dumps({"instance": x, "release": inst.current, "label": label, "time": ts,
                         "databases": [{**d, "extensions": st.extensions.get(d["name"], [])}
                                       for d in pg(dbs)]}, indent=2)
    size = st.du + sum(estimated_dump(st, x, d) for d in pg(dbs))
    check_space(c, st, x, size, f"the snapshot {sid}")
    compress = "zstd" if (st.pg_dump_major or 0) >= 16 else None
    return A.TakeSnapshot(x, sid, pg(dbs), inst.current, link_dest, record, size, compress)


def check_space(c: Config, st: P.State, x: str, needed: int, what: str) -> None:
    """Refuse while planning what the preflight would refuse on the server (4.4)."""
    free = st.df.get(c.instance_dir(x))
    if free is not None and needed > free:
        raise Refused(f"{what} needs ≈{A.human(needed)} on {c.instance_dir(x)}, "
                      f"which has {A.human(free)} free")


def snapshot(c: Config, st: P.State, x: str, *, label: str = "manual", stop: bool = False,
             ts: str | None = None) -> A.Plan:
    ts = ts or timestamp()
    inst = st.instance(x)
    dbs = inst.databases or ()
    if not stop and any(d.get("engine") == "sqlite" for d in dbs):
        raise Refused("the instance uses SQLite; take the snapshot with --stop")
    for d in pg(dbs):
        check_login(c, st, x, d)
    acts: list[A.Action] = []
    active = active_units(c, st, x)
    if stop and active:
        acts.append(A.StopInstance(x, active))
    acts.append(snapshot_action(c, st, x, dbs, label, ts))
    if stop and active:
        acts.append(start_action(c, st, x, inst.units))
    return A.Plan(acts)


# ---------------------------------------------------------------- units

def active_units(c: Config, st: P.State, x: str, extra: tuple[str, ...] = ()) -> tuple[str, ...]:
    names = list(dict.fromkeys([*st.instance(x).units, *extra]))
    return tuple(n for n in names if st.unit(n).active == "active")


def start_action(c: Config, st: P.State, x: str, unit_names) -> A.StartInstance:
    main = c.main_unit(x)
    timers = tuple(u for u in unit_names if u.endswith(".timer") and st.unit(u).enabled == "enabled")
    return A.StartInstance(x, (main, *timers))


def switch_actions(c: Config, st: P.State, x: str, to: str, ts: str,
                   notes: list[A.Note]) -> tuple[list[A.Action], tuple[str, ...]]:
    """SwitchRelease, UpdateUnits and the nginx snippet (3.3 step 6). Returns (actions, new units)."""
    inst = st.instance(x)
    templates = tuple(sorted(st.release_units.get(to, [])))
    new = tuple(A.instance_unit(t, x) for t in templates)
    old = tuple(inst.units)
    main = c.main_unit(x)
    names = list(dict.fromkeys([*old, *new]))
    disable = tuple(n for n in names if st.unit(n).enabled == "enabled")
    enable, new_timers = [], []
    for n in new:
        state = st.unit(n).enabled
        if state == "masked":
            continue
        # On a first activation (no units yet) "disabled" is nobody's decision: a 1.x
        # template elsewhere on the unit path makes systemd answer so (2.4).
        if state == "enabled" or (n == main and (not old or state in ("", "not-found"))):
            enable.append(n)
        elif n.endswith(".timer") and n not in old:
            new_timers.append(n)
    acts: list[A.Action] = [A.SwitchRelease(x, inst.current, to, ts),
                            A.UpdateUnits(x, to, old, templates, disable, tuple(enable))]
    if to in st.release_nginx:
        content = st.release_nginx[to].replace("@instance@", x)
        acts.append(A.NginxConfig(x, to, content, inst.snippet, not inst.server_block))
        if not inst.server_block:
            names = c.server_name(x).split()
            notes.append(A.Note("hint", "the new server block serves plain HTTP on port 80; add TLS with",
                                "sudo certbot --nginx " + " ".join(f"-d {n}" for n in names)))
        if inst.server_block and not inst.include:
            notes.append(A.Note("warning", f"{c.site_available(x)} does not include {c.snippet(x)}; "
                                           "the new config takes effect only once it does"))
    if new_timers:
        jobs = ", ".join(t.split("@", 1)[0].removeprefix(f"{c.app_name}-") for t in new_timers)
        notes.append(A.Note("hint", f"new timers stay off: {jobs}; turn them on with",
                            f"sudo systemctl enable --now {' '.join(new_timers)}"))
    return acts, new


# ---------------------------------------------------------------- activate (3.3)

def activate(c: Config, st: P.State, x: str, release: str, ts: str | None = None,
             no_snapshot: bool = False) -> A.Plan:
    ts = ts or timestamp()
    rec = st.releases.get(release, "missing")
    if rec == "missing":
        raise Refused(f"release {release} is not installed")
    if rec is None:
        raise Refused(f"release {release} is incomplete; install it again")
    inst = st.instance(x)
    if inst.current == release:
        return A.Plan(notes=[A.Note("nothing", f"{x} already runs {release}")])
    django = release in st.release_manage
    acts: list[A.Action] = []
    notes: list[A.Note] = []
    dbs: tuple[dict, ...] = tuple(inst.databases or ())
    pending: tuple[str, ...] = ()
    if django:
        rc, out = st.manage.get("check", (0, ""))
        if rc != 0:
            raise Refused(f"manage check failed:\n{out}")
        dbs = databases_from_settings(c, st, x)
        pending = pending_migrations(st)
    if release in st.release_nginx:
        content = st.release_nginx[release].replace("@instance@", x)
        acts.append(A.NginxConfig(x, release, content, inst.snippet, not inst.server_block, test_only=True))
    if django:
        acts.append(A.SaveDatabaseInventory(x, dbs))
    templates = st.release_units.get(release, [])
    active = active_units(c, st, x, tuple(A.instance_unit(t, x) for t in templates))
    if active:
        acts.append(A.StopInstance(x, active))
    snap = None if no_snapshot else snapshot_action(c, st, x, dbs, f"pre-{release}", ts)
    if snap:
        acts.append(snap)
    if django and snap:
        restore = A.RestoreSnapshot(x, f"{c.snapshots_dir(x)}/{snap.id}",
                                    tuple({**d, "extensions": st.extensions.get(d["name"], [])}
                                          for d in pg(dbs)), snap.estimated_size)
        acts.append(A.MigrateDatabase(x, release, pending, (restore,)))
    elif django:                    # the one exception to "data changes after a snapshot" (4.5)
        acts.append(A.MigrateDatabase(x, release, pending, no_snapshot=True))
        if pending:
            notes.append(A.Note("warning", f"no snapshot: if one of the {len(pending)} migrations fails, the "
                                           "database stays half migrated and sepideploy cannot undo it; "
                                           "restore it from your own backup"))
    switch, new = switch_actions(c, st, x, release, ts, notes)
    acts += switch
    acts.append(start_action(c, st, x, new))
    if active:
        n = len(pending)
        snapshot = f"snapshot ≈{A.human(snap.estimated_size)}, " if snap else ""
        notes.insert(0, A.Note("downtime", f"down for: {snapshot}{n} migration{'' if n == 1 else 's'}, "
                                           "start (nginx shows the maintenance page)"))
    return A.Plan(acts, notes=notes)


# ---------------------------------------------------------------- restore (3.5)

def restore_actions(c: Config, st: P.State, x: str, source: str, sid: str,
                    relink: bool, ts: str, notes: list[A.Note]) -> list[A.Action]:
    snap = st.instance(source).snapshots.get(sid)
    if snap is None or snap.record is None:
        raise Refused(f"snapshot {sid} of {source} not found")
    target_dbs = {d["alias"]: d for d in pg(st.instance(x).databases)}
    for t in target_dbs.values():       # the pre-restore snapshot covers all of them
        check_login(c, st, x, t)
    restore_dbs = []
    for d in snap.record.get("databases", []):
        t = target_dbs.get(d["alias"])
        if t is None:
            raise Refused(f"{x} has no database for alias {d['alias']}")
        missing = [e for e in d.get("extensions", []) if e not in st.extensions.get(t["name"], [])]
        if missing:     # the owner cannot create extensions; the admin does, as superuser (2.8)
            creates = " ".join(f"-c 'CREATE EXTENSION \"{e}\"'" for e in missing)
            raise Refused(f"database {t['name']} lacks the extension(s) {', '.join(missing)} of the snapshot; "
                          f"the admin creates them:\n  sudo -u postgres psql -d {t['name']} {creates}")
        restore_dbs.append({**t, "extensions": d.get("extensions", [])})
    rel = snap.record.get("release")
    if relink and (not rel or not st.releases.get(rel)):
        raise Refused(f"release {rel} of snapshot {sid} is not installed")
    inst = st.instance(x)
    acts: list[A.Action] = []
    active = active_units(c, st, x)
    if active:
        acts.append(A.StopInstance(x, active))
    pre = snapshot_action(c, st, x, inst.databases or (), "pre-restore", ts)
    check_space(c, st, x, pre.estimated_size + snap.size, f"the pre-restore snapshot and the restore of {sid}")
    acts.append(pre)
    acts.append(A.RestoreSnapshot(x, f"{c.snapshots_dir(source)}/{sid}", tuple(restore_dbs), snap.size))
    target_release = rel if relink else inst.current
    if target_release and "post_restore" in st.manage.get("commands", (1, ""))[1].split():
        acts.append(A.AdaptRestoredData(x, target_release, source))
    units = inst.units
    if relink and rel != inst.current:
        switch, units = switch_actions(c, st, x, rel, ts, notes)
        acts += switch
    acts.append(start_action(c, st, x, units))
    origin = "" if source == x else f" of {source}"
    notes.insert(0, A.Note("warning", f"the data is replaced by the snapshot{origin} from {A.when(sid)}; "
                                      "changes made since then are lost (a pre-restore snapshot is taken first)"))
    return acts


def restore(c: Config, st: P.State, x: str, sid: str, *, source: str | None = None,
            relink: bool = False, ts: str | None = None) -> A.Plan:
    notes: list[A.Note] = []
    acts = restore_actions(c, st, x, source or x, sid, relink, ts or timestamp(), notes)
    return A.Plan(acts, notes=notes)


# ---------------------------------------------------------------- rollback (3.4)

def rollback(c: Config, st: P.State, x: str, *, to: str | None = None, with_restore: bool = False,
             ts: str | None = None) -> A.Plan:
    ts = ts or timestamp()
    inst = st.instance(x)
    if not inst.previous:
        raise Refused(f"{x} has no previous release")
    key = to or max(inst.previous)
    target = inst.previous.get(key)
    if target is None:
        raise Refused(f"{x} has no previous-release-{key}")
    if not st.releases.get(target):
        raise Refused(f"release {target} is not installed; rebuild it with install --ref")
    notes: list[A.Note] = []
    if with_restore:
        sids = [s for s in inst.snapshots if s.startswith(f"{key}-")]
        if not sids:
            raise Refused(f"no snapshot was taken at {key}")
        return A.Plan(restore_actions(c, st, x, x, sids[0], True, ts, notes), notes=notes)
    acts: list[A.Action] = []
    active = active_units(c, st, x)
    if active:
        acts.append(A.StopInstance(x, active))
    switch, new = switch_actions(c, st, x, target, ts, notes)
    acts += switch
    acts.append(start_action(c, st, x, new))
    notes.insert(0, A.Note("note", "only the code goes back; the data keeps the newer database schema "
                                   "(use --restore to go back to the snapshot taken before the switch)"))
    return A.Plan(acts, notes=notes)


# ---------------------------------------------------------------- cleanup (3.6)

def cleanup(c: Config, st: P.State) -> A.Plan:
    linked = {i.current for i in st.instances.values() if i.current}
    complete = {r: rec for r, rec in st.releases.items() if rec}
    newest = sorted(complete, key=lambda r: complete[r].get("installed", ""), reverse=True)
    keep = set(newest[: c.keep_releases]) | linked
    acts: list[A.Action] = [
        A.Delete((c.release_dir(r),), f"release {r} ({'incomplete' if st.releases[r] is None else 'unused'})")
        for r in sorted(st.releases) if r not in keep]
    for inst in st.instances.values():
        auto = sorted(s for s in inst.snapshots if "-pre-" in s)
        for sid in auto[: max(0, len(auto) - c.keep_snapshots)]:
            acts.append(A.Delete((f"{c.snapshots_dir(inst.name)}/{sid}",),
                                 f"snapshot {inst.name}/{sid} (beyond keep_snapshots)", is_destructive=False))
    if st.incoming:
        acts.append(A.Delete(tuple(st.incoming), f"upload leftovers in incoming/ ({len(st.incoming)})",
                                  is_destructive=False))
    return A.Plan(acts, notes=[] if acts else [A.Note("nothing", "no unused releases, old snapshots or leftovers")])


# ---------------------------------------------------------------- invariants (4.5), for tests

def invariant_violations(c: Config, plan: A.Plan) -> list[str]:
    problems = []
    stopped: set[str] = set()
    snapshotted: set[str] = set()
    for a in plan.actions:
        if isinstance(a, A.StopInstance):
            stopped.add(a.instance)
        elif isinstance(a, A.StartInstance):
            stopped.discard(a.instance)
        elif isinstance(a, A.TakeSnapshot):
            snapshotted.add(a.instance)
        elif isinstance(a, (A.RestoreSnapshot, A.MigrateDatabase)):
            if a.instance not in snapshotted and not getattr(a, "no_snapshot", False):
                problems.append(f"{type(a).__name__}({a.instance}) without a snapshot")
        for p in script_paths(a.render(c)):
            if not any(p == r or p.startswith(r.rstrip("/") + "/") for r in c.roots) \
                    and not p.startswith(("/tmp/sepideploy-", "/dev/")):
                problems.append(f"{type(a).__name__} uses {p} outside the roots")
    for x in stopped:
        problems.append(f"StopInstance({x}) without StartInstance")
    return problems


def script_paths(lines: list[str]) -> list[str]:
    """Absolute paths in the command words of rendered lines (here-document bodies skipped)."""
    import re
    import shlex
    paths, heredoc = [], None
    for line in lines:
        if heredoc:
            heredoc = None if line == heredoc else heredoc
            continue
        m = re.search(r"<<'([A-Z_]+)'$", line)
        if m:
            heredoc = m.group(1)
        try:
            words = shlex.split(line.replace("<<", " "))
        except ValueError:
            continue
        for w in words:
            w = w.split("=", 1)[1] if w.startswith("--") and "=" in w else w
            if w.startswith("/") and "/" in w[1:]:
                paths.append(w)
    return paths
