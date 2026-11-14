"""Probes (4.2): lists of queries, rendered like scripts.

A query renders read-only commands with the same helpers as the actions and
parses the lines it printed. Every line a query prints starts with the
query's key; parse() routes each line back to its query. Fields are plain
names, paths and numbers; file contents and command output are base64.
"""

from __future__ import annotations

import base64
import json
from dataclasses import dataclass, field
from typing import Sequence

from .config import Config
from .render import Raw, b64, emit, for_each, output, sh, var


def dq(expr: str) -> Raw:
    """A double-quoted shell expression, e.g. dq('$(basename "$u")')."""
    return Raw(f'"{expr}"')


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
    roles: set[str] = field(default_factory=set)
    extensions: dict[str, list[str]] = field(default_factory=dict)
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


def release_of(target: str, c: Config) -> str | None:
    prefix = c.releases_dir.rstrip("/") + "/"
    return target[len(prefix):].strip("/") if target.startswith(prefix) else None


# ---------------------------------------------------------------- queries

class Query:
    """Read-only. Renders commands and parses the lines it printed."""

    key = ""

    def describe(self) -> str:
        return type(self).__name__

    def render(self, c: Config) -> list[str]:  # pragma: no cover - overridden
        raise NotImplementedError

    def parse(self, kind: str, f: list[str], st: State, c: Config) -> None:  # pragma: no cover
        raise NotImplementedError


@dataclass(frozen=True)
class Python(Query):
    key = "python"

    def render(self, c):
        code = ("import sys, platform; print(sys.version_info[0], sys.version_info[1], "
                "platform.machine(), platform.libc_ver()[1])")
        return [emit("python", output(sh(["python3", "-c", code], user=None)))]

    def parse(self, kind, f, st, c):
        parts = (f[0] if f else "").split()
        if len(parts) >= 3:
            st.python = (parts[0], parts[1], parts[2], parts[3] if len(parts) > 3 else "")


@dataclass(frozen=True)
class Releases(Query):
    """Every release: RELEASE, unit templates, nginx.conf, whether it has `<app>-manage`."""
    key = "release"

    def render(self, c):
        i = var("id")
        body = [
            'id=$(basename "$r")',
            f'if [ -f "$r/RELEASE" ]; then {emit("release", i, b64('cat "$r/RELEASE"'))}; '
            f'else {emit("release", i, "")}; fi',
            f'for u in "$r"/units/*; do [ -e "$u" ] && {emit("release.unit", i, dq('$(basename "$u")'))}; done',
            f'[ -f "$r/nginx.conf" ] && {emit("release.nginx", i, b64('cat "$r/nginx.conf"'))}',
            f'[ -x "$r/bin/"{sh([c.app_name + "-manage"], user=None)} ] && {emit("release.manage", i)}',
            "true",
        ]
        return for_each("r", f"{c.releases_dir}/*", body)

    def parse(self, kind, f, st, c):
        if kind == "release":
            st.releases[f[0]] = json.loads(decode(f[1])) if len(f) > 1 and f[1] else None
        elif kind == "release.unit":
            st.release_units.setdefault(f[0], []).append(f[1])
        elif kind == "release.nginx":
            st.release_nginx[f[0]] = decode(f[1])
        elif kind == "release.manage":
            st.release_manage.add(f[0])


def _instance_dirs(c: Config, extra: str | None) -> list[str]:
    """Loop header over the app's instances (found by their current-release link) and `extra`."""
    prefix = c.releases_dir.rstrip("/") + "/"
    find = (f'{{ for l in {sh([c.var_root], user=None)}/*/current-release; do '
            f't=$(readlink "$l" 2>/dev/null) || continue; '
            f'case "$t" in {sh([prefix], user=None)}*) basename "$(dirname "$l")";; esac; done; '
            + (f"printf '%s\\n' {sh([extra], user=None)}; " if extra else "") + "} | sort -u")
    return [f"for x in $({find}); do", f'    d={sh([c.var_root], user=None)}/"$x"']


@dataclass(frozen=True)
class Instances(Query):
    """The app's instances: links, units file, databases file."""
    extra: str | None = None
    key = "instance"

    def render(self, c):
        x = var("x")
        body = [
            emit("instance", x),
            f't=$(readlink "$d/current-release" 2>/dev/null) && {emit("instance.current", x, var("t"))}',
            f'for l in "$d"/previous-release-*; do [ -L "$l" ] && '
            f'{emit("instance.previous", x, dq("${l##*/previous-release-}"), dq('$(readlink "$l")'))}; done',
            f'[ -f "$d/units" ] && {emit("instance.units", x, b64('cat "$d/units"'))}',
            f'[ -f "$d/databases" ] && {emit("instance.databases", x, b64('cat "$d/databases"'))}',
            "true",
        ]
        head = _instance_dirs(c, self.extra)
        return head + [f"    {line}" for line in body] + ["done"]

    def parse(self, kind, f, st, c):
        inst = st.instance(f[0])
        if kind == "instance.current":
            inst.current = release_of(f[1], c)
        elif kind == "instance.previous":
            inst.previous[f[1]] = release_of(f[2], c) or f[2].rsplit("/", 1)[-1]
        elif kind == "instance.units":
            inst.units = [u for u in decode(f[1]).splitlines() if u.strip()]
        elif kind == "instance.databases":
            inst.databases = json.loads(decode(f[1]) or "[]")


@dataclass(frozen=True)
class AnyDatabases(Query):
    """The databases files of all instances on the host (for the uniqueness check)."""
    key = "anydb"

    def render(self, c):
        return for_each("f", f"{c.var_root}/*", [
            f'[ -f "$f/databases" ] && {emit("anydb", dq('$(basename "$f")'), b64('cat "$f/databases"'))}',
            "true"])

    def parse(self, kind, f, st, c):
        st.any_databases[f[0]] = json.loads(decode(f[1]) or "[]")


def _unit_state_lines(name: Raw) -> str:
    return emit("unit", name,
                output(sh(["systemctl", "is-enabled", name], user=None) + " || true"),
                output(sh(["systemctl", "is-active", name], user=None) + " || true"))


@dataclass(frozen=True)
class UnitStates(Query):
    """is-enabled and is-active of an instance's units and, optionally, of R's units for it."""
    instance: str
    release: str | None = None
    key = "unit"

    def render(self, c):
        d = c.instance_dir(self.instance)
        inst = sh([self.instance], user=None)
        sources = [f"[ -f {sh([d + '/units'], user=None)} ] && cat {sh([d + '/units'], user=None)}",
                   f"printf '%s\\n' {sh([c.main_unit(self.instance)], user=None)}"]
        if self.release:
            units = sh([c.release_dir(self.release) + "/units"], user=None)
            sources.append(f'for t in {units}/*; do [ -e "$t" ] && t=$(basename "$t") && '
                           f'printf \'%s\\n\' "${{t%%@.*}}@"{inst}".${{t#*@.}}"; done')
        names = "{ " + "; ".join(sources) + "; } | sort -u"
        return [f"for n in $({names}); do", f"    {_unit_state_lines(var('n'))}", "done"]

    def parse(self, kind, f, st, c):
        st.units[f[0]] = Unit(f[1] if len(f) > 1 else "", f[2] if len(f) > 2 else "")


@dataclass(frozen=True)
class AllUnitStates(Query):
    """Unit states of every instance of the app, from their units files."""
    key = "unit"

    def render(self, c):
        return _instance_dirs(c, None) + [
            f'    [ -f "$d/units" ] || continue',
            f'    while read -r n; do [ -n "$n" ] && {_unit_state_lines(var("n"))}; done < "$d/units"',
            "done"]

    parse = UnitStates.parse


@dataclass(frozen=True)
class Nginx(Query):
    instance: str
    key = "nginx"

    def render(self, c):
        site, snip = c.site_available(self.instance), c.snippet(self.instance)
        x = self.instance
        return [f"[ -e {sh([site], user=None)} ] && {emit('nginx.server_block', x)}",
                f"[ -e {sh([snip], user=None)} ] && {emit('nginx.snippet', x)}",
                f"{sh(['grep', '-qF', 'include ' + snip, site], user=None)} 2>/dev/null && {emit('nginx.include', x)}",
                "true"]

    def parse(self, kind, f, st, c):
        setattr(st.instance(f[0]), kind.split(".", 1)[1], True)


@dataclass(frozen=True)
class Manage(Query):
    """A read-only management command of the release at `release_path`."""
    instance: str
    release_path: str
    name: str
    args: tuple[str, ...]
    key = "manage"

    READ_ONLY = {("check",), ("migrate", "--plan"), ("help", "--commands")}

    def describe(self):
        return f"Manage {self.name}"

    def render(self, c):
        binary = c.manage_bin(self.release_path)
        cmd = sh([binary, *self.args], user=c.user, env=c.manage_environment(self.instance))
        return [f"if [ -x {sh([binary], user=None)} ]; then",
                f"    out=$({cmd} 2>&1); rc=$?",
                f"    {emit('manage', self.name, var('rc'), dq('$(printf %s \"$out\" | base64 -w0)'))}",
                "fi"]

    def parse(self, kind, f, st, c):
        st.manage[f[0]] = (int(f[1]), decode(f[2]) if len(f) > 2 else "")


DATABASES_CODE = ("import json; from django.conf import settings; "
                  "print(json.dumps({a: {k: d.get(k) or '' for k in ('ENGINE', 'NAME', 'USER', 'HOST')} "
                  "for a, d in settings.DATABASES.items()}))")


@dataclass(frozen=True)
class Cluster(Query):
    """PostgreSQL: database sizes, roles, extensions per database."""
    key = "pg"

    def render(self, c):
        def psql(sql, db=None):
            return sh(["psql", "-X", "-tA", *(["-d", Raw('"$n"')] if db else []), "-c", sql], user="postgres")
        sizes = psql("select datname || chr(9) || pg_database_size(datname) from pg_database where not datistemplate")
        return ["if command -v psql >/dev/null; then",
                f"    {sizes} 2>/dev/null | while IFS=$'\\t' read -r n s; do {emit('pg.db', var('n'), var('s'))}; done",
                f"    {psql('select rolname from pg_roles')} 2>/dev/null | while read -r r; do {emit('pg.role', var('r'))}; done",
                f"    for n in $({psql('select datname from pg_database where not datistemplate and datallowconn')} 2>/dev/null); do",
                f"        {psql("select extname from pg_extension where extname <> 'plpgsql'", db=True)} 2>/dev/null | while read -r e; do {emit('pg.extension', var('n'), var('e'))}; done",
                "    done",
                "fi"]

    def parse(self, kind, f, st, c):
        if kind == "pg.db":
            st.db_sizes[f[0]] = int(f[1] or 0)
        elif kind == "pg.role":
            st.roles.add(f[0])
        elif kind == "pg.extension":
            st.extensions.setdefault(f[0], []).append(f[1])


@dataclass(frozen=True)
class Snapshots(Query):
    instance: str
    key = "snapshot"

    def render(self, c):
        snaps = c.snapshots_dir(self.instance)
        listing = sh(["find", snaps, "-mindepth", "1", "-maxdepth", "1", "-type", "d", "-printf", "%f\\n"])
        return [f"for s in $({listing} 2>/dev/null | sort); do",
                "    " + emit("snapshot", self.instance, var("s"),
                              output(sh(["du", "-sb", Raw(sh([snaps], user=None) + '/"$s"')]) + " | cut -f1"),
                              b64(sh(["cat", Raw(sh([snaps], user=None) + '/"$s"/SNAPSHOT')]))),
                "done"]

    def parse(self, kind, f, st, c):
        rec = decode(f[3]) if len(f) > 3 else ""
        st.instance(f[0]).snapshots[f[1]] = Snapshot(f[1], int(f[2] or 0), json.loads(rec) if rec else None)


@dataclass(frozen=True)
class Sizes(Query):
    """du of the instance's var_dirs; free space on lib_root and var_root."""
    instance: str
    key = "size"

    def render(self, c):
        dirs = [f"{c.instance_dir(self.instance)}/{d}" for d in c.var_dirs] or ["/nonexistent"]
        lines = [emit("size.du", output(sh(["du", "-scb", *dirs]) + " | tail -n 1 | cut -f1"))]
        for p in (c.lib_root, c.var_root):
            lines.append(emit("size.df", p, output(sh(["df", "--output=avail", "-B1", p], user=None) + " | tail -n 1")))
        return lines

    def parse(self, kind, f, st, c):
        if kind == "size.du":
            st.du = int(f[0]) if f and f[0].isdigit() else 0
        else:
            st.df[f[0]] = int(f[1]) if len(f) > 1 and f[1].strip().isdigit() else 0


@dataclass(frozen=True)
class Incoming(Query):
    key = "incoming"

    def render(self, c):
        return for_each("i", f"{c.lib_root}/{c.app_name}/incoming/*", [emit("incoming", var("i"))])

    def parse(self, kind, f, st, c):
        st.incoming.append(f[0])


# ---------------------------------------------------------------- parsing

def parse(output_text: str, queries: Sequence[Query], c: Config) -> State:
    st = State()
    by_key = {q.key: q for q in queries}
    for line in output_text.splitlines():
        if not line.strip():
            continue
        kind, *f = line.split("\t")
        q = by_key.get(kind.split(".", 1)[0])
        if q is not None:
            q.parse(kind, f, st, c)
    return st
