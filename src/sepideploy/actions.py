"""Actions (4.4): what happens, with all decisions made. Each type renders itself."""

from __future__ import annotations

import json
from dataclasses import dataclass, field

from .config import Config
from .render import ROOT, fallback, link, sh, sh_c, write_file


class Action:
    @property
    def destructive(self) -> bool:
        """The action can destroy data that no snapshot of this plan keeps."""
        return False

    def summary(self) -> str:  # pragma: no cover - overridden
        raise NotImplementedError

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

    def paths(self, c: Config) -> list[str]:
        """Server paths the action writes (checked against the roots in tests)."""
        return []


def units_by_kind(c: Config, instance: str, units):
    main = c.main_unit(instance)
    timers = [u for u in units if u.endswith(".timer")]
    services = [u for u in units if u.endswith(".service") and u != main]
    return main, timers, services


@dataclass(frozen=True)
class PrepareDirectories(Action):
    instance: str

    def summary(self):
        return f"PrepareDirectories {self.instance}"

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

    def paths(self, c):
        return [c.releases_dir, c.instance_dir(self.instance), c.log_dir, c.etc_dir(self.instance)]


@dataclass(frozen=True)
class CreateRelease(Action):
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
        verb = "replace" if self.overwrite else "create"
        return f"CreateRelease {self.release} ({verb}, {len(self.wheels)} wheels)"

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

    def paths(self, c):
        return [c.release_dir(self.release), c.incoming_dir(self.release)]


@dataclass(frozen=True)
class RemoveRelease(Action):
    release: str

    @property
    def destructive(self):
        return True

    def summary(self):
        return f"RemoveRelease {self.release}"

    def render(self, c):
        return [sh(["rm", "-rf", c.release_dir(self.release)])]

    def paths(self, c):
        return [c.release_dir(self.release)]


@dataclass(frozen=True)
class WriteDatabases(Action):
    instance: str
    databases: tuple[dict, ...]

    def summary(self):
        names = ", ".join(f"{d['alias']} → {d.get('name') or d.get('path')}" for d in self.databases)
        return f"WriteDatabases {names or 'none'}"

    def render(self, c):
        return write_file(f"{c.instance_dir(self.instance)}/databases",
                          json.dumps(list(self.databases), indent=2))

    def paths(self, c):
        return [f"{c.instance_dir(self.instance)}/databases"]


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
        f"    server_name {c.nginx_server_name};\n"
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
class TestNginxSnippet(Action):
    instance: str
    release: str
    content: str
    snippet_existed: bool
    has_server_block: bool

    def summary(self):
        return f"TestNginxSnippet {self.release}" + ("" if self.has_server_block else ", with a new server block")

    def render(self, c):
        restore = _nginx_restore(c, self.instance, self.snippet_existed, not self.has_server_block)
        return (_write_nginx(c, self.instance, self.content, self.snippet_existed,
                             not self.has_server_block)
                + fallback(sh(["nginx", "-t", "-q"]), restore)
                + restore)

    def requires(self):
        return ("nginx",)

    def paths(self, c):
        return [c.snippet(self.instance), c.site_available(self.instance), c.site_enabled(self.instance)]


@dataclass(frozen=True)
class WriteNginxSnippet(Action):
    instance: str
    release: str
    content: str
    snippet_existed: bool
    create_server_block: bool

    def summary(self):
        extra = ", new server block" if self.create_server_block else ""
        return f"WriteNginxSnippet {self.release}{extra}"

    def render(self, c):
        restore = _nginx_restore(c, self.instance, self.snippet_existed, self.create_server_block)
        lines = _write_nginx(c, self.instance, self.content, self.snippet_existed,
                             self.create_server_block)
        lines += fallback(sh(["nginx", "-t", "-q"]), restore)
        if self.snippet_existed:
            lines.append(sh(["rm", "-f", f"{c.snippet(self.instance)}.bak"]))
        lines.append(sh(["systemctl", "reload", "nginx"]))
        return lines

    def requires(self):
        return ("nginx",)

    def paths(self, c):
        return [c.snippet(self.instance), c.site_available(self.instance), c.site_enabled(self.instance)]


@dataclass(frozen=True)
class StopInstance(Action):
    instance: str
    units: tuple[str, ...]

    def summary(self):
        return f"StopInstance {self.instance} ({len(self.units)} active units)"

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
        return f"StartInstance {self.instance} ({', '.join(self.units) or 'nothing'})"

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
class RestartService(Action):
    instance: str

    def summary(self):
        return f"RestartService {self.instance}"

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

    def summary(self):
        return f"TakeSnapshot {self.id} ({len(self.databases)} databases, ≈{human(self.estimated_size)})"

    def render(self, c):
        snap = f"{c.snapshots_dir(self.instance)}/{self.id}"
        lines = [sh(["mkdir", "-p", "-m", "0700", f"{snap}/db", f"{snap}/files"])]
        for d in self.databases:
            dump = f"{snap}/db/{d['alias']}.dump"
            lines.append(f"{sh(['pg_dump', '-Fc', d['name']], user='postgres')} | {sh(['tee', dump])} >/dev/null")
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
        return [(c.var_root, self.estimated_size)]

    def paths(self, c):
        return [f"{c.snapshots_dir(self.instance)}/{self.id}"]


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
        return f"RestoreSnapshot {self.snapshot_dir.rsplit('/', 1)[-1]} into {self.instance}"

    def render(self, c):
        lines = []
        for d in c.var_dirs:
            target = f"{c.instance_dir(self.instance)}/{d}"
            lines += [sh(["mkdir", "-p", target]),
                      sh(["rsync", "-a", "--delete", f"{self.snapshot_dir}/files/{d}/", f"{target}/"]),
                      sh(["chown", "-R", f"{c.user}:{c.user}", target])]
        for d in self.databases:
            lines += restore_database(self.snapshot_dir, d)
        return lines

    def requires(self):
        return ("rsync",) + (("pg_restore", "psql") if self.databases else ())

    def space(self, c):
        return [(c.var_root, self.snapshot_size)]

    def paths(self, c):
        return [f"{c.instance_dir(self.instance)}/{d}" for d in c.var_dirs]


# Entries of `pg_restore -l` that the restore leaves out (3.5).
RESTORE_LIST_FILTER = (r"^[0-9]+; [0-9]+ [0-9]+ EXTENSION "
                       r"| COMMENT - EXTENSION "
                       r"| COMMENT - SCHEMA public "
                       r"| TABLE DATA public spatial_ref_sys ")


def restore_database(snapshot_dir: str, d: dict) -> list[str]:
    name, owner, alias = d["name"], d["owner"], d["alias"]
    tmp = f"/tmp/sepideploy-restore-{name}"
    psql = ["psql", "-X", "-v", "ON_ERROR_STOP=1"]
    lines = [sh(["install", "-o", "postgres", "-m", "0600", f"{snapshot_dir}/db/{alias}.dump", f"{tmp}.dump"]),
             sh([*psql, "-c", f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)',
                 "-c", f'CREATE DATABASE "{name}" OWNER "{owner}"',
                 "-c", f'REVOKE CONNECT, TEMPORARY ON DATABASE "{name}" FROM PUBLIC'], user="postgres")]
    ext = [arg for e in d.get("extensions", ()) for arg in ("-c", f'CREATE EXTENSION IF NOT EXISTS "{e}"')]
    lines.append(sh([*psql, "-d", name, *ext, "-c", "REVOKE CREATE ON SCHEMA public FROM PUBLIC"],
                    user="postgres"))
    lines.append(sh_c(f"pg_restore -l {tmp}.dump | grep -v -E '{RESTORE_LIST_FILTER}' > {tmp}.list",
                      user="postgres"))
    lines.append(sh(["pg_restore", "--no-owner", "--no-privileges", f"--role={owner}",
                     "--exit-on-error", "-j", "4", "-d", name, "-L", f"{tmp}.list", f"{tmp}.dump"],
                    user="postgres"))
    lines.append(sh(["rm", "-f", f"{tmp}.dump", f"{tmp}.list"]))
    return lines


@dataclass(frozen=True)
class RemoveSnapshot(Action):
    instance: str
    id: str

    @property
    def destructive(self):
        return True

    def summary(self):
        return f"RemoveSnapshot {self.instance} {self.id}"

    def render(self, c):
        return [sh(["rm", "-rf", f"{c.snapshots_dir(self.instance)}/{self.id}"])]

    def paths(self, c):
        return [f"{c.snapshots_dir(self.instance)}/{self.id}"]


@dataclass(frozen=True)
class ExtractSnapshot(Action):
    instance: str
    id: str

    def summary(self):
        return f"ExtractSnapshot {self.id}"

    def render(self, c):
        snaps = c.snapshots_dir(self.instance)
        return [sh(["mkdir", "-p", "-m", "0700", snaps]),
                sh(["tar", "-x", "-C", snaps, "-f", f"{snaps}/{self.id}.tar"]),
                sh(["chmod", "0700", f"{snaps}/{self.id}"]),
                sh_c(f"cd {snaps}/{self.id} && sha256sum -c --quiet SHA256SUMS"),
                sh(["rm", "-f", f"{snaps}/{self.id}.tar"])]

    def requires(self):
        return ("tar", "sha256sum")

    def paths(self, c):
        return [f"{c.snapshots_dir(self.instance)}/{self.id}"]


def _manage(c: Config, instance: str, release: str, args: list[str]) -> str:
    return sh([c.manage_bin(c.release_dir(release)), *args], user=c.user,
              env=c.manage_environment(instance))


@dataclass(frozen=True)
class Migrate(Action):
    instance: str
    release: str
    pending: tuple[str, ...]
    on_failure: tuple[Action, ...] = ()

    def summary(self):
        return f"Migrate with {self.release} ({len(self.pending)} pending: {', '.join(self.pending) or 'none'})"

    def render(self, c):
        otherwise = [line for a in self.on_failure for line in a.render(c)]
        return fallback(_manage(c, self.instance, self.release, ["migrate", "--no-input"]), otherwise)


@dataclass(frozen=True)
class PostRestore(Action):
    instance: str
    release: str
    source: str

    def summary(self):
        return f"PostRestore --source {self.source}"

    def render(self, c):
        return [_manage(c, self.instance, self.release, ["post_restore", "--source", self.source])]


@dataclass(frozen=True)
class SwitchRelease(Action):
    instance: str
    from_: str | None
    to: str
    timestamp: str

    def summary(self):
        return f"SwitchRelease {self.from_ or '(none)'} → {self.to}"

    def render(self, c):
        d = c.instance_dir(self.instance)
        lines = []
        if self.from_:
            lines.append(sh(["ln", "-s", c.release_dir(self.from_), f"{d}/previous-release-{self.timestamp}"]))
        lines += link(c.release_dir(self.to), f"{d}/current-release")
        return lines

    def paths(self, c):
        return [f"{c.instance_dir(self.instance)}/current-release"]


@dataclass(frozen=True)
class ReplaceUnits(Action):
    instance: str
    release: str
    old: tuple[str, ...]            # unit names of the instance before
    templates: tuple[str, ...]      # template file names in the release's units/
    disable: tuple[str, ...]
    enable: tuple[str, ...]

    def summary(self):
        return f"ReplaceUnits {len(self.templates)} units; enable {', '.join(self.enable) or 'none'}"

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

    def paths(self, c):
        return [f"{c.systemd_root}/{u}" for u in self.new()] + [f"{c.instance_dir(self.instance)}/units"]


@dataclass(frozen=True)
class CleanIncoming(Action):
    leftovers: tuple[str, ...]

    def summary(self):
        return f"CleanIncoming {len(self.leftovers)} leftovers"

    def render(self, c):
        return [sh(["rm", "-rf", *self.leftovers])] if self.leftovers else []

    def paths(self, c):
        return list(self.leftovers)


def instance_unit(template: str, instance: str) -> str:
    return template.replace("@.", f"@{instance}.", 1)


def human(n: int) -> str:
    for unit in ("B", "KB", "MB", "GB", "TB"):
        if n < 1024 or unit == "TB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024
    return str(n)


@dataclass
class Plan:
    actions: list[Action] = field(default_factory=list)
    uploads: list[tuple[str, str]] = field(default_factory=list)   # (local path, target path)
    notes: list[str] = field(default_factory=list)

    @property
    def destructive(self) -> list[Action]:
        return [a for a in self.actions if a.destructive]

    def summary(self) -> list[str]:
        return [a.summary() for a in self.actions] + self.notes
