"""Probes (4.2): lists of read-only queries, rendered like scripts.

Every line a query prints starts with a state key (see FIELDS); one generic
parser puts its values into State. Fields are names, paths and numbers;
file contents and command output are base64.
"""

from __future__ import annotations

import base64
import json
import re
from dataclasses import dataclass, field
from typing import Callable, Sequence

from .config import Config
from .render import Raw, b64, emit, output, sh, var


def dq(expr: str) -> Raw:
    """A double-quoted shell expression, e.g. dq('$(basename "$u")')."""
    return Raw(f'"{expr}"')


def lit(s: str) -> str:
    """A literal (e.g. a configured path) quoted for the shell."""
    return sh([s], user=None)


# ---------------------------------------------------------------- state

@dataclass
class Unit:
    enabled: str
    active: str


@dataclass
class Snapshot:
    id: str
    size: int
    record: dict | None


@dataclass
class Instance:
    name: str
    current: str | None = None                                # release id
    previous: dict[str, str] = field(default_factory=dict)    # timestamp -> release id
    units: list[str] = field(default_factory=list)
    databases: list[dict] | None = None
    snapshots: dict[str, Snapshot] = field(default_factory=dict)
    server_block: bool = False
    snippet: bool = False
    include: bool = False


@dataclass
class State:
    python: tuple[str, str, str, str] | None = None           # major, minor, machine, glibc
    releases: dict[str, dict | None] = field(default_factory=dict)
    release_units: dict[str, list[str]] = field(default_factory=dict)
    release_nginx: dict[str, str] = field(default_factory=dict)
    release_manage: set[str] = field(default_factory=set)
    instances: dict[str, Instance] = field(default_factory=dict)
    units: dict[str, Unit] = field(default_factory=dict)
    manage: dict[str, tuple[int, str]] = field(default_factory=dict)
    db_sizes: dict[str, int] = field(default_factory=dict)
    extensions: dict[str, list[str]] = field(default_factory=dict)
    pgpass: str = ""                # the instance's pgpass: "present", "missing", or "" (not probed)
    pgpass_mode: str = ""           # its mode in octal, e.g. "600"
    logins: dict[str, dict] = field(default_factory=dict)   # database -> {owner, port, ok, error} (2.8)
    any_databases: dict[str, list[dict]] = field(default_factory=dict)
    du: int = 0
    df: dict[str, int] = field(default_factory=dict)
    incoming: list[str] = field(default_factory=list)

    def instance(self, name: str) -> Instance:
        return self.instances.setdefault(name, Instance(name))

    def unit(self, name: str) -> Unit:
        return self.units.get(name, Unit("", ""))

    @property
    def python_version(self) -> str:
        return f"{self.python[0]}.{self.python[1]}" if self.python else ""


def decode(s: str) -> str:
    return base64.b64decode(s).decode() if s else ""


def jdecode(s: str):
    text = decode(s)
    return json.loads(text) if text else None


def num(s: str) -> int:
    s = s.strip()
    return int(s) if s.isdigit() else 0


def release_of(target: str, c: Config) -> str | None:
    prefix = c.releases_dir.rstrip("/") + "/"
    return target[len(prefix):].strip("/") if target.startswith(prefix) else None


# ---------------------------------------------------------------- the key table

def _python(st: State, f: list[str], c: Config) -> None:
    parts = f[0].split()
    if len(parts) >= 3:
        st.python = tuple((parts + [""])[:4])


def _flag(name: str):
    return lambda st, f, c: setattr(st.instance(f[0]), name, True)


def _set(name: str, convert):
    return lambda st, f, c: setattr(st.instance(f[0]), name, convert(f[1], c))


Setter = Callable[[State, list[str], Config], None]

# key -> (the State field it fills, how); "instance.<field>" are fields of Instance.
FIELDS: dict[str, tuple[str, Setter]] = {
    "python": ("python", _python),
    "release": ("releases", lambda st, f, c: st.releases.__setitem__(f[0], jdecode(f[1]))),
    "release.unit": ("release_units", lambda st, f, c: st.release_units.setdefault(f[0], []).append(f[1])),
    "release.nginx": ("release_nginx", lambda st, f, c: st.release_nginx.__setitem__(f[0], decode(f[1]))),
    "release.manage": ("release_manage", lambda st, f, c: st.release_manage.add(f[0])),
    "instance": ("instances", lambda st, f, c: st.instance(f[0])),
    "instance.current": ("instance.current", _set("current", release_of)),
    "instance.previous": ("instance.previous", lambda st, f, c: st.instance(f[0]).previous.__setitem__(
        f[1], release_of(f[2], c) or f[2].rsplit("/", 1)[-1])),
    "instance.units": ("instance.units", _set("units", lambda v, c: [u for u in decode(v).splitlines() if u])),
    "instance.databases": ("instance.databases", _set("databases", lambda v, c: jdecode(v) or [])),
    "instance.snapshot": ("instance.snapshots", lambda st, f, c: st.instance(f[0]).snapshots.__setitem__(
        f[1], Snapshot(f[1], num(f[2]), jdecode(f[3])))),
    "instance.server_block": ("instance.server_block", _flag("server_block")),
    "instance.snippet": ("instance.snippet", _flag("snippet")),
    "instance.include": ("instance.include", _flag("include")),
    "unit": ("units", lambda st, f, c: st.units.__setitem__(f[0], Unit(f[1], f[2]))),
    "manage": ("manage", lambda st, f, c: st.manage.__setitem__(f[0], (num(f[1]), decode(f[2])))),
    "db": ("db_sizes", lambda st, f, c: st.db_sizes.__setitem__(f[0], num(f[1]))),
    "pgpass": ("pgpass", lambda st, f, c: setattr(st, "pgpass", f[0])),
    "pgpass.mode": ("pgpass_mode", lambda st, f, c: setattr(st, "pgpass_mode", f[0])),
    "login": ("logins", lambda st, f, c: st.logins.__setitem__(
        f[0], {"owner": f[1], "port": f[2], "ok": f[3] == "0", "error": "" if f[3] == "0" else decode(f[4])})),
    "extension": ("extensions", lambda st, f, c: st.extensions.setdefault(f[0], []).append(f[1])),
    "anydb": ("any_databases", lambda st, f, c: st.any_databases.__setitem__(f[0], jdecode(f[1]) or [])),
    "du": ("du", lambda st, f, c: setattr(st, "du", num(f[0]))),
    "df": ("df", lambda st, f, c: st.df.__setitem__(f[0], num(f[1]))),
    "incoming": ("incoming", lambda st, f, c: st.incoming.append(f[0])),
}


def parse(output_text: str, queries: Sequence | None, c: Config) -> State:
    """Fill State from probe output. Lines with unknown keys are ignored."""
    st = State()
    for line in output_text.splitlines():
        if line.strip():
            key, *f = line.split("\t")
            if key in FIELDS:
                FIELDS[key][1](st, f + [""] * 4, c)
    return st


# ---------------------------------------------------------------- queries

class Query:
    """Read-only. Renders commands whose output lines start with keys of FIELDS."""

    runs_app_code: bool = False     # runs the app's own code (as `user`), though read-only

    def summary(self) -> str:  # pragma: no cover - overridden
        """What the query reads, in plain words: a line in PROBE, a comment in the probe (4.7)."""
        raise NotImplementedError

    def render(self, c: Config) -> list[str]:  # pragma: no cover - overridden
        raise NotImplementedError

    def provides(self, c: Config) -> set[str]:
        """The State fields this query fills, derived from the keys it prints."""
        keys = re.findall(r"printf '[^']*' ([a-z_.]+) ", "\n".join(self.render(c)) + " ")
        return {FIELDS[k][0] for k in keys}


def for_instances(c: Config, extra: str | None, body: list[str]) -> list[str]:
    """Loop over the app's instances (found by their current-release link) and `extra`; sets $x, $d."""
    prefix = c.releases_dir.rstrip("/") + "/"
    names = (f'{{ for l in {lit(c.var_root)}/*/current-release; do '
             f't=$(readlink "$l" 2>/dev/null) || continue; '
             f'case "$t" in {lit(prefix)}*) basename "$(dirname "$l")";; esac; done; '
             + (f"printf '%s\\n' {lit(extra)}; " if extra else "") + "} | sort -u")
    return ([f"for x in $({names}); do", f'    d={lit(c.var_root)}/"$x"']
            + [f"    {line}" for line in body] + ["done"])


@dataclass(frozen=True)
class Python(Query):
    def summary(self):
        return "read python3's version and platform"

    def render(self, c):
        code = ("import sys, platform; print(sys.version_info[0], sys.version_info[1], "
                "platform.machine(), platform.libc_ver()[1])")
        return [emit("python", output(sh(["python3", "-c", code], user=None)))]


@dataclass(frozen=True)
class Releases(Query):
    """Every release: RELEASE, unit templates, nginx.conf, whether it has `<app>-manage`."""

    def summary(self):
        return "read the installed releases: records, unit templates, nginx configs"

    def render(self, c):
        i = var("id")
        return [f"for r in {lit(c.releases_dir)}/*; do",
                '    [ -d "$r" ] || continue',
                '    id=$(basename "$r")',
                f'    if [ -f "$r/RELEASE" ]; then {emit("release", i, b64(cat("$r/RELEASE")))}; '
                f'else {emit("release", i, "")}; fi',
                f'    for u in "$r"/units/*; do [ -e "$u" ] && {emit("release.unit", i, dq(base("$u")))}; done',
                f'    [ -f "$r/nginx.conf" ] && {emit("release.nginx", i, b64(cat("$r/nginx.conf")))}',
                f'    [ -x "$r/bin/"{lit(c.app_name + "-manage")} ] && {emit("release.manage", i)}',
                "    true",
                "done"]


def cat(path_expr: str, sudo: bool = False) -> str:
    """`cat` of a path built from shell variables, e.g. cat("$d/units")."""
    return ("sudo " if sudo else "") + f'cat "{path_expr}"'


def base(path_expr: str) -> str:
    return f'$(basename "{path_expr}")'


READLINK_L = '$(readlink "$l")'
INSTANCE_OF_F = '$(basename "$(dirname "$f")")'
OUT_B64 = '$(printf %s "$out" | base64 -w0)'


@dataclass(frozen=True)
class Instances(Query):
    """The app's instances (and `extra`): links, records, nginx files, snapshots."""
    extra: str | None = None

    def summary(self):
        return "read the instances: release links, units, database inventory, nginx files, snapshots"

    def render(self, c):
        x = var("x")
        site = f'{lit(c.nginx_root)}/sites-available/"$x"'
        snip = f'{lit(c.nginx_root)}/sepideploy/"$x".conf'
        snaps = '"$d"/snapshots'
        listing = f"sudo find {snaps} -mindepth 1 -maxdepth 1 -type d -printf '%f\\n'"
        return for_instances(c, self.extra, [
            emit("instance", x),
            f't=$(readlink "$d/current-release" 2>/dev/null) && {emit("instance.current", x, var("t"))}',
            'for l in "$d"/previous-release-*; do [ -L "$l" ] && '
            f'{emit("instance.previous", x, dq("${l##*/previous-release-}"), dq(READLINK_L))}; done',
            f'[ -f "$d/units" ] && {emit("instance.units", x, b64(cat("$d/units")))}',
            f'[ -f "$d/databases" ] && {emit("instance.databases", x, b64(cat("$d/databases")))}',
            f'[ -e {site} ] && {emit("instance.server_block", x)}',
            f'[ -e {snip} ] && {emit("instance.snippet", x)}',
            f'grep -qF "include {c.nginx_root}/sepideploy/$x.conf" {site} 2>/dev/null && {emit("instance.include", x)}',
            f"for s in $({listing} 2>/dev/null | sort); do",
            "    " + emit("instance.snapshot", x, var("s"), output(f'sudo du -sb {snaps}/"$s" | cut -f1'),
                          b64(cat("$d/snapshots/$s/SNAPSHOT", sudo=True))),
            "done",
            "true",
        ])


@dataclass(frozen=True)
class Units(Query):
    """is-enabled and is-active of every instance's units (and `extra`'s), including the unit
    names any installed release would give it."""
    extra: str | None = None

    def summary(self):
        return "read the state of the instances' systemd units"

    def render(self, c):
        names = ('{ [ -f "$d/units" ] && cat "$d/units"; '
                 f"printf '%s\\n' {lit(c.app_name)}@\"$x\".service; "
                 f'for t in {lit(c.releases_dir)}/*/units/*; do [ -e "$t" ] && t=$(basename "$t") && '
                 'printf \'%s\\n\' "${t%%@.*}@$x.${t#*@.}"; done; } | sort -u')
        state = emit("unit", var("n"),
                     output(sh(["systemctl", "is-enabled", var("n")], user=None) + " || true"),
                     output(sh(["systemctl", "is-active", var("n")], user=None) + " || true"))
        return for_instances(c, self.extra, [f"for n in $({names}); do", f"    {state}", "done"])


@dataclass(frozen=True)
class AnyDatabases(Query):
    """The databases files of all instances on the host (for the uniqueness check)."""

    def summary(self):
        return "read the database inventories of all instances on the host"

    def render(self, c):
        return [f"for f in {lit(c.var_root)}/*/databases; do",
                f'    [ -f "$f" ] && {emit("anydb", dq(INSTANCE_OF_F), b64(cat("$f")))}',
                "    true",
                "done"]


@dataclass(frozen=True)
class Manage(Query):
    """A read-only management command of the release at `release_path`."""
    instance: str
    release_path: str
    name: str
    args: tuple[str, ...]

    READ_ONLY = {("check",), ("migrate", "--plan"), ("help", "--commands")}
    runs_app_code = True
    SUMMARIES = {"databases": "read the databases in the settings of {r}",
                 "check": "run manage check with {r}",
                 "migrate_plan": "list the pending migrations of {r} (migrate --plan)",
                 "commands": "list the management commands of {r}"}

    def summary(self):
        r = self.release_path.rstrip("/").rsplit("/", 1)[-1]
        r = "the current release" if r == "current-release" else r
        return self.SUMMARIES.get(self.name, f"run manage {self.name} with {{r}}").format(r=r)

    def render(self, c):
        binary = c.manage_bin(self.release_path)
        cmd = sh([binary, *self.args], user=c.user, env=c.manage_environment(self.instance))
        return [f"if [ -x {lit(binary)} ]; then",
                f"    out=$({cmd} 2>&1); rc=$?",
                f"    {emit('manage', self.name, var('rc'), dq(OUT_B64))}",
                "fi"]


DATABASES_CODE = ("import json; from django.conf import settings; "
                  "print(json.dumps({a: {k: str(d.get(k) or '') for k in ('ENGINE', 'NAME', 'USER', 'HOST', 'PORT')} "
                  "for a, d in settings.DATABASES.items()}))")


@dataclass(frozen=True)
class Logins(Query):
    """Log in to each database in the instance's pgpass as its owner (2.8): size, extensions.

    No superuser: the credentials are the instance's own, so only its databases are reached.
    """
    instance: str

    def summary(self):
        return "log in to the instance's databases as their owners (pgpass): sizes, extensions"

    def render(self, c):
        f = lit(c.pgpass(self.instance))
        n, u, p = var("n"), var("u"), var("p")

        def psql(sql):
            return (f'sudo env PGPASSFILE={f} psql -X -w -tA -h localhost -p "$p" -U "$u" -d "$n" '
                    f'-c {lit(sql)} </dev/null')
        return [f"if sudo test -f {f}; then",
                f"    {emit('pgpass', 'present')}",
                f"    {emit('pgpass.mode', output(f'sudo stat -c %a {f}'))}",
                f"    sudo grep -v '^[[:space:]]*#' {f} | while IFS=: read -r h p n u rest; do",
                '        [ -n "$n" ] && [ "$n" != "*" ] || continue',
                '        [ "$p" = "*" ] || [ -z "$p" ] && p=5432',
                f"        out=$({psql('select pg_database_size(current_database())')} 2>&1); rc=$?",
                f"        {emit('login', n, u, p, var('rc'), dq(OUT_B64))}",
                '        if [ "$rc" = 0 ]; then',
                f"            {emit('db', n, dq('$out'))}",
                # built-in extensions such as plpgsql have OIDs below 16384 (FirstNormalObjectId)
                f"            {psql('select extname from pg_extension where oid >= 16384')} 2>/dev/null"
                f" | while read -r e; do {emit('extension', n, var('e'))}; done",
                "        fi",
                "    done",
                "else",
                f"    {emit('pgpass', 'missing')}",
                "fi"]


@dataclass(frozen=True)
class Sizes(Query):
    """du of the instance's var_dirs; free space on lib_root and var_root."""
    instance: str

    def summary(self):
        return "measure the instance's var dirs, read the free disk space"

    def render(self, c):
        dirs = [f"{c.instance_dir(self.instance)}/{d}" for d in c.var_dirs] or ["/nonexistent"]
        return [emit("du", output(sh(["du", "-scb", *dirs]) + " | tail -n 1 | cut -f1"))] + [
            emit("df", p, output(sh(["df", "--output=avail", "-B1", p], user=None) + " | tail -n 1"))
            for p in (c.lib_root, c.var_root)]


@dataclass(frozen=True)
class Incoming(Query):
    def summary(self):
        return "list upload leftovers in incoming/"

    def render(self, c):
        return [f"for i in {lit(c.lib_root + '/' + c.app_name + '/incoming')}/*; do",
                f'    [ -e "$i" ] && {emit("incoming", var("i"))}',
                "    true",
                "done"]
