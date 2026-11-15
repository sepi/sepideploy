"""Actions (4.4): what happens, with all decisions made. Each type renders itself."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .config import Config
from .render import ROOT, fallback, link, sh, sh_c, write_file


class Action:
    runs_app_code: bool = False     # runs the app's own code (as `user`)

    @property
    def destructive(self) -> bool:
        """The action can destroy data that no snapshot of this plan keeps."""
        return False

    def summary(self) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

    def details(self) -> list[str]:
        """Lines shown beneath the summary in the plan (4.7)."""
        return []

    def render(self, c: Config) -> list[str]:  # pragma: no cover - overridden
        raise NotImplementedError

    def requires(self) -> tuple[str, ...]:
        return ()

    def space(self, c: Config) -> list[tuple[str, int]]:
        return []

    def undo(self, c: Config) -> list[str]:
        return []

    def undo_key(self) -> object:
        return self

    def closes(self) -> object | None:
        """The undo key whose effect this action ends as planned."""
        return None


def count_units(units) -> str:
    """`1 service, 2 timers`: what stop and start touch, in short (the names are in the details)."""
    services = sum(1 for u in units if u.endswith(".service"))
    timers = sum(1 for u in units if u.endswith(".timer"))
    parts = [f"{services} service{'' if services == 1 else 's'}"] if services else []
    parts += [f"{timers} timer{'' if timers == 1 else 's'}"] if timers else []
    return ", ".join(parts) or "nothing"


def units_by_kind(c: Config, instance: str, units):
    main = c.main_unit(instance)
    timers = [u for u in units if u.endswith(".timer")]
    services = [u for u in units if u.endswith(".service") and u != main]
    return main, timers, services


ENV_HEADER = """\
# The app's settings for instance {instance}, KEY=value per line.
# Written by the admin; sepideploy prepare only creates this file and keeps it
# root-owned and readable by the app's group (0640)."""

PGPASS_HEADER = """\
# Database credentials of instance {instance} for sepideploy (SPEC 2.8): it
# dumps and restores each database as its owner, one line per database:
# localhost:5432:<database>:<owner role>:<password>
# Root only (0600): libpq ignores the file if anyone else can read it."""


@dataclass(frozen=True)
class PrepareDirectories(Action):
    instance: str

    def summary(self):
        return "prepare instance directories"

    def render(self, c):
        i = self.instance
        etc = c.etc_dir(i)
        lines = [sh(["mkdir", "-p", c.releases_dir, f"{c.lib_root}/{c.app_name}/incoming",
                     c.instance_dir(i), c.log_dir, c.systemd_root, etc]),
                 sh(["chgrp", c.user, etc]),
                 sh(["chmod", "g+rx,o-rwx", etc])]
        if c.https_proxy or c.no_proxy:
            env = []
            if c.https_proxy:
                env += [f"https_proxy={c.https_proxy}", f"HTTPS_PROXY={c.https_proxy}"]
            if c.no_proxy:
                env += [f"no_proxy={c.no_proxy}", f"NO_PROXY={c.no_proxy}"]
            lines += write_file(f"{etc}/environment", "\n".join(env), "0640")
            lines.append(sh(["chgrp", c.user, f"{etc}/environment"]))
        for d in c.var_dirs:
            path = f"{c.instance_dir(i)}/{d}"
            lines += [sh(["mkdir", "-p", path]), sh(["chown", f"{c.user}:{c.user}", path]),
                      sh(["chmod", "g+rwx,o-rwx", path])]
        return lines


@dataclass(frozen=True)
class PrepareConfigFiles(Action):
    """The admin's files (3.1): created if missing, never overwritten; their rights always set."""
    instance: str

    def summary(self):
        return "prepare .env and pgpass: create them if missing, set their rights"

    def render(self, c):
        i = self.instance
        lines = []
        for path, owner, mode, header in ((c.env_file(i), f"root:{c.user}", "0640", ENV_HEADER),
                                          (c.pgpass(i), "root:root", "0600", PGPASS_HEADER)):
            create = write_file(path, header.format(instance=i), mode)
            # `sudo test`: the ssh user cannot look into the etc directory (o-rwx)
            lines += [f"{sh(['test', '-e', path])} || {create[0]}", *create[1:],
                      sh(["chown", owner, path]), sh(["chmod", mode, path])]
        return lines


@dataclass(frozen=True)
class FillSecrets(Action):
    """`env_secrets`: a random value for each variable that .env has no line for (3.1).

    The value is generated on the server while the script runs, so it appears neither
    in the script nor in its output; an existing value is never replaced.
    """
    instance: str
    names: tuple[str, ...]

    def summary(self):
        return f"fill {', '.join(self.names)} in .env with a random value, if it has none"

    def render(self, c):
        env = c.env_file(self.instance)
        lines = []
        for name in self.names:
            # a leading newline, in case the admin's last line has none
            code = f'import secrets; print("\\n{name}=" + secrets.token_urlsafe(50))'
            lines.append(f"{sh(['grep', '-q', f'^{name}=', env])} || "
                         f"{sh(['python3', '-c', code], user=None)} | {sh(['tee', '-a', env])} >/dev/null")
        return lines

    def requires(self):
        return ("python3",)


@dataclass(frozen=True)
class InstallRelease(Action):
    release: str
    wheels: tuple[str, ...]
    python: str                     # e.g. "3.11"
    record: str                     # RELEASE contents (JSON)
    remove_incomplete: bool = False
    overwrite: bool = False
    has_nginx: bool = False
    build_size: int = 0

    @property
    def destructive(self):
        return self.overwrite

    def summary(self):
        verb = "reinstall" if self.overwrite else "install"
        return f"{verb} release {self.release} ({len(self.wheels)} wheels)"

    def render(self, c):
        rel = c.release_dir(self.release)
        inc = c.incoming_dir(self.release)
        lines = []
        if self.remove_incomplete:
            lines.append(sh(["rm", "-rf", rel]))
        if self.overwrite:
            lines += [sh(["rm", "-rf", f"{rel}.old"]), sh(["mv", "-T", rel, f"{rel}.old"])]
        pip = f"{rel}/bin/pip"
        lines += [sh(["python3", "-m", "venv", rel]),
                  sh([pip, "install", "--disable-pip-version-check", "--no-index", "--no-deps",
                      *c.extra_pip_args, *(f"{inc}/{w}" for w in self.wheels)]),
                  sh([pip, "check", "--disable-pip-version-check"]),
                  sh(["ln", "-s", f"lib/python{self.python}/site-packages/{c.app_name}_static",
                      f"{rel}/static"]),
                  sh(["cp", "-r", f"{inc}/units", f"{rel}/units"])]
        if self.has_nginx:
            lines.append(sh(["cp", f"{inc}/nginx.conf", f"{rel}/nginx.conf"]))
        lines += write_file(f"{rel}/RELEASE", self.record)
        if self.overwrite:
            lines.append(sh(["rm", "-rf", f"{rel}.old"]))
        lines.append(sh(["rm", "-rf", inc]))
        return lines

    def requires(self):
        return ("python3",)

    def space(self, c):
        return [(c.lib_root, 2 * self.build_size)]

    def undo(self, c):
        rel = c.release_dir(self.release)
        if self.overwrite:
            return [sh(["rm", "-rf", rel]), sh(["mv", "-T", f"{rel}.old", rel])]
        return []


@dataclass(frozen=True)
class Delete(Action):
    """Delete releases, snapshots or upload leftovers (`cleanup`)."""
    paths: tuple[str, ...]
    what: str                       # handwritten summary, e.g. "release v1-py311 (unused)"
    is_destructive: bool = True

    @property
    def destructive(self):
        return self.is_destructive

    def summary(self):
        return f"delete {self.what}"

    def details(self):
        return list(self.paths)

    def render(self, c):
        return [sh(["rm", "-rf", *self.paths])]


@dataclass(frozen=True)
class SaveDatabaseInventory(Action):
    instance: str
    databases: tuple[dict, ...]

    def summary(self):
        names = ", ".join(f"{d['alias']} → {d.get('name') or d.get('path')}" for d in self.databases)
        return f"save database inventory (used by snapshots): {names or 'no databases'}"

    def render(self, c):
        return write_file(f"{c.instance_dir(self.instance)}/databases",
                          json.dumps(list(self.databases), indent=2))


def _nginx_restore(c: Config, instance: str, snippet_existed: bool, site_created: bool) -> list[str]:
    snip = c.snippet(instance)
    lines = [sh(["mv", "-f", f"{snip}.bak", snip]) if snippet_existed else sh(["rm", "-f", snip])]
    if site_created:
        lines += [sh(["rm", "-f", c.site_enabled(instance), c.site_available(instance)])]
    return lines


def server_block(c: Config, instance: str) -> str:
    return (
        "server {\n"
        "    listen 80;\n"
        "    listen [::]:80;\n"
        f"    server_name {c.server_name(instance)};\n"
        f"    include {c.snippet(instance)};\n"
        "}\n"
    )


def _write_nginx(c: Config, instance: str, content: str, snippet_existed: bool,
                 create_site: bool) -> list[str]:
    snip = c.snippet(instance)
    lines = [sh(["mkdir", "-p", f"{c.nginx_root}/sepideploy"])]
    if snippet_existed:
        lines.append(sh(["cp", "-p", snip, f"{snip}.bak"]))
    lines += write_file(snip, content)
    if create_site:
        lines += write_file(c.site_available(instance), server_block(c, instance))
        lines.append(sh(["ln", "-s", f"../sites-available/{instance}", c.site_enabled(instance)]))
    return lines


@dataclass(frozen=True)
class NginxConfig(Action):
    """Write the instance's snippet (and a new server block) from a release and run `nginx -t`.

    With `test_only`, the previous state is restored afterwards and nginx is not reloaded:
    the activation's check before anything is stopped (3.3 step 2).
    """
    instance: str
    release: str
    content: str
    snippet_existed: bool
    create_server_block: bool
    test_only: bool = False

    def summary(self):
        extra = ", with a new server block" if self.create_server_block else ""
        if self.test_only:
            return f"test nginx config of {self.release}{extra}"
        return f"update nginx config of {self.release}{extra}, reload nginx"

    def render(self, c):
        snip = c.snippet(self.instance)
        restore = _nginx_restore(c, self.instance, self.snippet_existed, self.create_server_block)
        lines = _write_nginx(c, self.instance, self.content, self.snippet_existed, self.create_server_block)
        lines += fallback(sh(["nginx", "-t", "-q"]), restore)
        if self.test_only:
            return lines + restore
        if self.snippet_existed:
            lines.append(sh(["rm", "-f", f"{snip}.bak"]))
        return lines + [sh(["systemctl", "reload", "nginx"])]

    def requires(self):
        return ("nginx",)


@dataclass(frozen=True)
class StopInstance(Action):
    instance: str
    units: tuple[str, ...]

    def summary(self):
        return f"stop instance: {count_units(self.units)}"

    def details(self):
        return [", ".join(self.units)]

    def render(self, c):
        main, timers, services = units_by_kind(c, self.instance, self.units)
        lines = []
        if timers:
            lines.append(sh(["systemctl", "stop", *timers]))
        if services:
            lines.append(sh(["systemctl", "stop", *services]))
        if main in self.units:
            lines.append(sh(["systemctl", "stop", main]))
        return lines

    def requires(self):
        return ("systemctl",)

    def undo(self, c):
        main, timers, _ = units_by_kind(c, self.instance, self.units)
        starts = ([main] if main in self.units else []) + timers
        return [sh(["systemctl", "start", *starts])] if starts else []

    def undo_key(self):
        return ("instance", self.instance)


@dataclass(frozen=True)
class StartInstance(Action):
    instance: str
    units: tuple[str, ...]          # main service and enabled timers

    def summary(self):
        return f"start instance: {count_units(self.units)}"

    def details(self):
        return [", ".join(self.units)] if self.units else []

    def render(self, c):
        main, timers, _ = units_by_kind(c, self.instance, self.units)
        lines = []
        if main in self.units:
            lines.append(sh(["systemctl", "start", main]))
        if timers:
            lines.append(sh(["systemctl", "start", *timers]))
        return lines

    def closes(self):
        return ("instance", self.instance)


@dataclass(frozen=True)
class RestartInstance(Action):
    instance: str

    def summary(self):
        return "restart instance"

    def render(self, c):
        return [sh(["systemctl", "restart", c.main_unit(self.instance)])]


@dataclass(frozen=True)
class TakeSnapshot(Action):
    instance: str
    id: str
    databases: tuple[dict, ...]     # PostgreSQL entries of the databases file
    release: str | None
    link_dest: str | None
    record: str                     # SNAPSHOT contents (JSON)
    estimated_size: int = 0
    compress: str | None = None     # pg_dump --compress, e.g. "zstd" (PostgreSQL 16 on)

    def summary(self):
        n = len(self.databases)
        return f"take snapshot ({n} database{'' if n == 1 else 's'}, ≈{human(self.estimated_size)})"

    def details(self):
        return [self.id]

    def render(self, c):
        snap = f"{c.snapshots_dir(self.instance)}/{self.id}"
        lines = [sh(["mkdir", "-p", "-m", "0700", f"{snap}/db", f"{snap}/files"])]
        for d in self.databases:
            dump = f"{snap}/db/{d['alias']}.dump"
            compress = [f"--compress={self.compress}"] if self.compress else []    # else gzip, the default
            lines.append(sh(["pg_dump", "-Fc", *compress, *as_owner(d), "-f", dump],
                            env=pgpass_env(c, self.instance)))
        rsync = ["rsync", "-a"]
        if self.link_dest:
            rsync.append(f"--link-dest={c.snapshots_dir(self.instance)}/{self.link_dest}/files")
        sources = [f"{c.instance_dir(self.instance)}/{d}" for d in c.var_dirs]
        if sources:
            lines.append(sh([*rsync, *sources, f"{snap}/files/"]))
        lines += write_file(f"{snap}/SNAPSHOT", self.record, "0600")
        dumps = " ".join(f"db/{d['alias']}.dump" for d in self.databases)
        lines.append(sh_c(f"cd {snap} && " + (f"sha256sum {dumps} > SHA256SUMS" if dumps else ": > SHA256SUMS")))
        return lines

    def requires(self):
        return ("rsync", "sha256sum") + (("pg_dump",) if self.databases else ())

    def space(self, c):
        return [(c.instance_dir(self.instance), self.estimated_size)]


@dataclass(frozen=True)
class RestoreSnapshot(Action):
    instance: str
    snapshot_dir: str               # absolute path of the snapshot (of any instance)
    databases: tuple[dict, ...]     # {alias, name, owner, extensions}: targets in the instance
    snapshot_size: int = 0

    @property
    def destructive(self):
        return True

    def summary(self):
        parts = self.snapshot_dir.rstrip("/").split("/")
        return f"restore snapshot {parts[-3]}/{parts[-1]}"

    def render(self, c):
        lines = []
        for d in c.var_dirs:
            target = f"{c.instance_dir(self.instance)}/{d}"
            lines += [sh(["mkdir", "-p", target]),
                      sh(["rsync", "-a", "--delete", f"{self.snapshot_dir}/files/{d}/", f"{target}/"]),
                      sh(["chown", "-R", f"{c.user}:{c.user}", target])]
        for d in self.databases:
            lines += restore_database(c, self.instance, self.snapshot_dir, d)
        return lines

    def requires(self):
        return ("rsync",) + (("pg_restore", "psql") if self.databases else ())

    def space(self, c):
        return [(c.instance_dir(self.instance), self.snapshot_size)]


# Entries of `pg_restore -l` that the restore leaves out (3.5).
RESTORE_LIST_FILTER = (r"^[0-9]+; [0-9]+ [0-9]+ EXTENSION "
                       r"| COMMENT - EXTENSION "
                       r"| COMMENT - SCHEMA public "
                       r"| TABLE DATA public spatial_ref_sys ")


def pgpass_env(c: Config, instance: str) -> dict[str, str]:
    """The instance's own database credentials (2.8); never a superuser."""
    return {"PGPASSFILE": c.pgpass(instance)}


def as_owner(d: dict) -> list[str]:
    """Connection options: the database's owner, over TCP to localhost, never prompting."""
    return ["-w", "-h", "localhost", "-p", str(d.get("port") or "5432"), "-U", d["owner"], "-d", d["name"]]


def restore_database(c: Config, instance: str, snapshot_dir: str, d: dict) -> list[str]:
    """As the owner: drop what it owns, then restore the dump. The database and its
    extensions (the admin's, owned by the superuser) stay (3.5)."""
    alias, owner = d["alias"], d["owner"]
    dump = f"{snapshot_dir}/db/{alias}.dump"
    listing = f"{c.snapshots_dir(instance)}/.restore-{d['name']}.list"     # root's 0700 directory
    env = pgpass_env(c, instance)
    return [sh(["psql", "-X", "-v", "ON_ERROR_STOP=1", *as_owner(d), "-c", f'DROP OWNED BY "{owner}"'], env=env),
            sh_c(f"pg_restore -l {dump} | grep -v -E '{RESTORE_LIST_FILTER}' > {listing}"),
            sh(["pg_restore", "--no-owner", "--no-privileges", "--exit-on-error", "-j", "4",
                *as_owner(d), "-L", listing, dump], env=env),
            sh(["rm", "-f", listing])]


@dataclass(frozen=True)
class UnpackSnapshot(Action):
    instance: str
    id: str

    def summary(self):
        return f"unpack uploaded snapshot {self.id}"

    def render(self, c):
        snaps = c.snapshots_dir(self.instance)
        return [sh(["mkdir", "-p", "-m", "0700", snaps]),
                sh(["tar", "-x", "-C", snaps, "-f", f"{snaps}/{self.id}.tar"]),
                sh(["chmod", "0700", f"{snaps}/{self.id}"]),
                sh_c(f"cd {snaps}/{self.id} && sha256sum -c --quiet SHA256SUMS"),
                sh(["rm", "-f", f"{snaps}/{self.id}.tar"])]

    def requires(self):
        return ("tar", "sha256sum")


def _manage(c: Config, instance: str, release: str, args: list[str]) -> str:
    return sh([c.manage_bin(c.release_dir(release)), *args], user=c.user,
              env=c.manage_environment(instance))


@dataclass(frozen=True)
class MigrateDatabase(Action):
    instance: str
    release: str
    pending: tuple[str, ...]
    on_failure: tuple[Action, ...] = ()
    no_snapshot: bool = False       # activate --no-snapshot: nothing to restore if it fails
    runs_app_code = True

    @property
    def destructive(self):
        return self.no_snapshot and bool(self.pending)

    def summary(self):
        pending = f"{len(self.pending)} pending" if self.pending else "nothing pending"
        unprotected = "; no snapshot, a failure cannot be undone" if self.destructive else ""
        return f"migrate database with {self.release} ({pending}{unprotected})"

    def details(self):
        return [", ".join(self.pending)] if self.pending else []

    def render(self, c):
        otherwise = [line for a in self.on_failure for line in a.render(c)]
        return fallback(_manage(c, self.instance, self.release, ["migrate", "--no-input"]), otherwise)


@dataclass(frozen=True)
class AdaptRestoredData(Action):
    instance: str
    release: str
    source: str
    runs_app_code = True

    def summary(self):
        return f"adapt restored data to this instance (post_restore --source {self.source})"

    def render(self, c):
        return [_manage(c, self.instance, self.release, ["post_restore", "--source", self.source])]


@dataclass(frozen=True)
class SwitchRelease(Action):
    instance: str
    from_: str | None
    to: str
    timestamp: str

    def summary(self):
        if not self.from_:
            return f"switch to release {self.to} (first activation)"
        return f"switch release {self.from_} → {self.to}"

    def render(self, c):
        d = c.instance_dir(self.instance)
        lines = []
        if self.from_:
            lines.append(sh(["ln", "-s", c.release_dir(self.from_), f"{d}/previous-release-{self.timestamp}"]))
        lines += link(c.release_dir(self.to), f"{d}/current-release")
        return lines


@dataclass(frozen=True)
class UpdateUnits(Action):
    instance: str
    release: str
    old: tuple[str, ...]            # unit names of the instance before
    templates: tuple[str, ...]      # template file names in the release's units/
    disable: tuple[str, ...]
    enable: tuple[str, ...]

    def summary(self):
        return f"update systemd units ({len(self.templates)}); enable {count_units(self.enable)}"

    def details(self):
        enabled = f"enabled: {', '.join(self.enable)}" if self.enable else "none enabled"
        return [", ".join(self.new()), enabled] if self.templates else []

    def new(self) -> tuple[str, ...]:
        return tuple(instance_unit(t, self.instance) for t in self.templates)

    def render(self, c):
        lines = []
        if self.disable:
            lines.append(sh(["systemctl", "disable", *self.disable]))
        if self.old:
            lines.append(sh(["rm", "-f", *(f"{c.systemd_root}/{u}" for u in self.old)]))
        units_dir = f"{c.release_dir(self.release)}/units"
        for t in self.templates:
            lines.append(sh(["install", "-m", "0644", f"{units_dir}/{t}",
                             f"{c.systemd_root}/{instance_unit(t, self.instance)}"]))
        lines += write_file(f"{c.instance_dir(self.instance)}/units", "\n".join(self.new()))
        lines.append(sh(["systemctl", "daemon-reload"]))
        if self.enable:
            lines.append(sh(["systemctl", "enable", *self.enable]))
        return lines

    def requires(self):
        return ("systemctl",)


def instance_unit(template: str, instance: str) -> str:
    return template.replace("@.", f"@{instance}.", 1)


def when(ts: str | None) -> str:
    """`20261101T101500Z…` → `1 Nov 2026 10:15 UTC`."""
    import datetime as _dt
    try:
        t = _dt.datetime.strptime((ts or "")[:15], "%Y%m%dT%H%M%S")
    except ValueError:
        return ts or "?"
    return f"{t.day} {t:%b %Y %H:%M} UTC"


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


@dataclass(frozen=True)
class Note:
    """What the plan says besides its actions (4.7).

    kind: `downtime` (shown after the window in PLAN), `nothing` (why the plan
    is empty), `note`, `warning` or `hint` (shown in ATTENTION).
    """
    kind: str
    text: str
    detail: str = ""                # e.g. a command to copy


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)
    uploads: list[tuple[str, str]] = field(default_factory=list)   # (local path, target path)
    notes: list[Note] = field(default_factory=list)
    release: str | None = None      # install: the release id it was planned for

    @property
    def destructive(self) -> list[Action]:
        return [a for a in self.actions if a.destructive]
