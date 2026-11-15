"""Probes (4.2, 4.8): lists of read-only commands; their results are interpreted here.

On the server, every command runs through `q <tag> <command…>`, which prints
its stdout, stderr and exit code as a frame. Each query renders its commands
and parses its own results into State. A result is found, nothing there, or
failed; failures go into `State.errors`, so nothing missing goes unnoticed.
"""

from __future__ import annotations

import base64
import io
import json
import shlex
import tarfile
from dataclasses import dataclass, field
from pathlib import PurePosixPath
from typing import Sequence

from .config import Config
from .render import sh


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
    dumps: dict[str, int] = field(default_factory=dict)     # alias -> size of db/<alias>.dump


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
    tls: bool = False               # its server block has an ssl_certificate (certbot's)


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
    pg_dump_major: int | None = None    # e.g. 16: zstd from 16 on
    logins: dict[str, dict] = field(default_factory=dict)   # database -> {owner, port, ok, error} (2.8)
    any_databases: dict[str, list[dict]] = field(default_factory=dict)
    du: int = 0
    df: dict[str, int] = field(default_factory=dict)
    incoming: list[str] = field(default_factory=list)
    errors: dict[str, str] = field(default_factory=dict)    # what could not be read: tag -> error (4.8)

    def instance(self, name: str) -> Instance:
        return self.instances.setdefault(name, Instance(name))

    def unit(self, name: str) -> Unit:
        return self.units.get(name, Unit("", ""))

    @property
    def python_version(self) -> str:
        return f"{self.python[0]}.{self.python[1]}" if self.python else ""


def release_of(target: str, c: Config) -> str | None:
    prefix = c.releases_dir.rstrip("/") + "/"
    return target[len(prefix):].strip("/") if target.startswith(prefix) else None


# ---------------------------------------------------------------- frames

PREAMBLE = r"""#!/bin/bash
# sepideploy probe: read-only (SPEC 4.8). Each command runs through q, which
# prints its stdout, stderr and exit code, base64-encoded, between @cmd and
# @end; sepideploy interprets them on the developer's machine.
export LC_ALL=C
t=$(mktemp -d) || exit 1
trap 'rm -rf "$t"' EXIT
q() {
    local tag=$1; shift
    "$@" >"$t/out" 2>"$t/err" </dev/null
    local rc=$?
    printf '@cmd %s\t%s\n@stdout %s\n@stderr %s\n@rc %s\n@end %s\n' \
        "$tag" "$*" "$(base64 -w0 <"$t/out")" "$(base64 -w0 <"$t/err")" "$rc" "$tag"
}"""


@dataclass(frozen=True)
class Result:
    """One command's result: found (rc 0), nothing there, or failed (4.8)."""
    tag: str
    command: str
    out: bytes
    err: str
    rc: int

    @property
    def stdout(self) -> str:
        return self.out.decode(errors="replace")

    @property
    def lines(self) -> list[str]:
        return [l for l in self.stdout.splitlines() if l.strip()]

    @property
    def ok(self) -> bool:
        return self.rc == 0

    @property
    def trouble(self) -> list[str]:
        """Error lines other than "No such file or directory" (LC_ALL=C)."""
        return [l for l in self.err.splitlines() if l.strip() and "No such file or directory" not in l]

    @property
    def nothing(self) -> bool:
        """Failed only because a path does not exist: nothing there."""
        return self.rc != 0 and bool(self.err.strip()) and not self.trouble

    @property
    def error(self) -> str:
        return (self.err.strip() or f"exit code {self.rc}, no error output").splitlines()[0]

    def files(self) -> dict[str, bytes]:
        """A `tar -c` stdout: absolute path -> contents of its regular files."""
        if not self.out:
            return {}
        with tarfile.open(fileobj=io.BytesIO(self.out)) as t:
            return {"/" + m.name.lstrip("/"): t.extractfile(m).read() for m in t.getmembers() if m.isfile()}


@dataclass
class Results:
    """The frames of one probe run, by tag."""
    by_tag: dict[str, Result] = field(default_factory=dict)
    done: bool = False
    unfinished: list[str] = field(default_factory=list)

    def get(self, tag: str) -> Result | None:
        return self.by_tag.get(tag)

    def prefixed(self, prefix: str) -> list[Result]:
        return [r for t, r in self.by_tag.items() if t.startswith(prefix)]


def parse_frames(text: str) -> Results:
    res = Results()
    cur: dict = {}
    for line in text.splitlines():
        word, _, rest = line.partition(" ")
        if word == "@cmd":
            tag, _, command = rest.partition("\t")
            cur = {"tag": tag, "command": command}
        elif word in ("@stdout", "@stderr") and cur:
            cur[word[1:]] = base64.b64decode(rest) if rest else b""
        elif word == "@rc" and cur:
            cur["rc"] = int(rest) if rest.strip().lstrip("-").isdigit() else -1
        elif word == "@end" and cur and rest == cur["tag"]:
            res.by_tag[cur["tag"]] = Result(cur["tag"], cur["command"], cur.get("stdout", b""),
                                            cur.get("stderr", b"").decode(errors="replace"), cur.get("rc", -1))
            cur = {}
        elif line == "@done":
            res.done = True
    if cur:
        res.unfinished.append(cur["tag"])
    return res


def parse(output_text: str, queries: Sequence, c: Config) -> State:
    st = State()
    res = parse_frames(output_text)
    for q in queries:
        q.parse(res, st, c)
    for tag in res.unfinished:
        st.errors[tag] = "the command did not finish"
    if not res.done:
        st.errors["probe"] = "the probe did not finish"
    return st


# ---------------------------------------------------------------- queries

def q(tag: str, *cmd: str) -> str:
    """A command line of the probe; `tag` may contain shell variables (in double quotes)."""
    return f"q {tag} " + " ".join(cmd)


def need(res: Results, st: State, tag: str) -> Result | None:
    r = res.get(tag)
    if r is None:
        st.errors[tag] = "no result: the command did not run"
    return r


def found(res: Results, st: State, tag: str) -> Result | None:
    """The result if found; None if nothing there; None plus an error otherwise."""
    r = need(res, st, tag)
    if r is None or r.ok:
        return r
    if not r.nothing:
        st.errors[tag] = r.error
    return None


def pattern(glob: str) -> str:
    """A find pattern inside `bash -c '…'`: double-quoted, so that bash leaves the glob to find."""
    if any(ch in glob for ch in '"$`\\\''):
        raise ValueError(f"unsupported character in path pattern {glob!r}")
    return f'"{glob}"'


def tar_of(paths_cmd: str, root: bool = False) -> str:
    """A `tar -c` of the files that a `find … -print0` lists (pipefail: find's errors count)."""
    return " ".join(["sudo"] * root + ["bash", "-o", "pipefail", "-c",
                                        lit(f"{paths_cmd} -print0 | tar -cP --null -T -")])


class Query:
    """Read-only. Renders probe lines and parses their results into State (4.8)."""
    runs_app_code: bool = False     # runs the app's own code (as `user`), though read-only
    fields: tuple[str, ...] = ()    # the State fields it fills

    def summary(self) -> str:  # pragma: no cover - overridden
        """What the query reads, in plain words: a line in PROBE, a comment in the probe (4.7)."""
        raise NotImplementedError

    def render(self, c: Config) -> list[str]:  # pragma: no cover - overridden
        raise NotImplementedError

    def parse(self, res: Results, st: State, c: Config) -> None:  # pragma: no cover - overridden
        raise NotImplementedError

    def provides(self, c: Config) -> set[str]:
        return set(self.fields)


PYTHON_CODE = ("import sys, platform; print(sys.version_info[0], sys.version_info[1], "
               "platform.machine(), platform.libc_ver()[1])")


@dataclass(frozen=True)
class Python(Query):
    fields = ("python",)

    def summary(self):
        return "read python3's version and platform"

    def render(self, c):
        return [q("python", "python3", "-c", lit(PYTHON_CODE))]

    def parse(self, res, st, c):
        r = need(res, st, "python")
        if r is None or r.rc == 127:            # no python3: the build step refuses
            return
        parts = r.stdout.split()
        if r.ok and len(parts) >= 3:
            st.python = tuple((parts + [""])[:4])
        else:
            st.errors["python"] = r.error


@dataclass(frozen=True)
class Releases(Query):
    """Every release: RELEASE, unit templates, nginx.conf, whether it has `<app>-manage`."""
    fields = ("releases", "release_units", "release_nginx", "release_manage")

    def summary(self):
        return "read the installed releases: records, unit templates, nginx configs"

    def render(self, c):
        rd = c.releases_dir
        return [q("releases.dirs", "find", lit(rd), "-mindepth 1 -maxdepth 1 -type d -printf '%f\\n'"),
                q("releases.files", tar_of(f"find {lit(rd)} -mindepth 2 -maxdepth 2 "
                                           r"\( -name RELEASE -o -name nginx.conf -o -name units \)")),
                q("releases.manage", "find", lit(rd), "-mindepth 3 -maxdepth 3",
                  "-path", lit(f"*/bin/{c.app_name}-manage"), "-perm -u+x -printf '%P\\n'")]

    def parse(self, res, st, c):
        dirs = found(res, st, "releases.dirs")
        if dirs is None:                        # no releases directory yet: no releases
            return
        for name in dirs.lines:
            st.releases[name] = None            # incomplete until its RELEASE is read
        files = found(res, st, "releases.files")
        for path, data in (files.files() if files else {}).items():
            rel = PurePosixPath(path).relative_to(c.releases_dir)
            rid, rest = rel.parts[0], rel.parts[1:]
            if rest == ("RELEASE",):
                try:
                    st.releases[rid] = json.loads(data) or None
                except ValueError:
                    st.releases[rid] = None
            elif rest == ("nginx.conf",):
                st.release_nginx[rid] = data.decode()
            elif len(rest) == 2 and rest[0] == "units":
                st.release_units.setdefault(rid, []).append(rest[1])
        manage = found(res, st, "releases.manage")
        for line in manage.lines if manage else []:
            st.release_manage.add(line.split("/", 1)[0])


@dataclass(frozen=True)
class Instances(Query):
    """The app's instances (and `extra`): links, records, nginx files, snapshots; and the
    database inventories of every instance on the host, for the uniqueness check."""
    extra: str | None = None
    fields = ("instances", "instance.current", "instance.previous", "instance.units",
              "instance.databases", "instance.snapshots", "instance.server_block",
              "instance.snippet", "instance.include", "instance.tls", "any_databases",
              "instance.snapshots.dumps")

    def summary(self):
        return "read the instances: release links, units, database inventory, nginx files, snapshots"

    def render(self, c):
        vr, nr = lit(c.var_root), c.nginx_root
        return [
            # as root: var_root may hold private directories of other apps or older deployments
            q("instances.links", "sudo", "find", vr, "-mindepth 2 -maxdepth 2 -type l",
              r"\( -name current-release -o -name 'previous-release-*' \)", "-printf '%h\\t%f\\t%l\\n'"),
            q("instances.files", tar_of(f"find {vr} -mindepth 2 -maxdepth 2 -type f "
                                        r"\( -name units -o -name databases \)", root=True)),
            q("instances.nginx", "find", lit(f"{nr}/sites-available"), lit(f"{nr}/sepideploy"),
              "-mindepth 1 -maxdepth 1 -printf '%h\\t%f\\n'"),
            q("instances.include", "grep", "-r", "-o", "-E",
              lit(f"include {nr}/sepideploy/[^;[:space:]]+\\.conf"), lit(f"{nr}/sites-available")),
            q("instances.tls", "grep", "-r", "-l", "-E", lit("^[[:space:]]*ssl_certificate[[:space:]]"),
              lit(f"{nr}/sites-available")),
            q("snapshots.sizes", "sudo", "find", vr, "-mindepth 3 -maxdepth 3 -type d",
              "-path", lit(f"{c.var_root}/*/snapshots/*"), "-exec du -sbl {} +"),
            q("snapshots.records", tar_of(f"find {vr} -mindepth 4 -maxdepth 4 -type f "
                                          f"-path {pattern(c.var_root + '/*/snapshots/*/SNAPSHOT')}", root=True)),
            q("snapshots.dumps", "sudo", "find", vr, "-mindepth 5 -maxdepth 5 -type f",
              "-path", lit(f"{c.var_root}/*/snapshots/*/db/*.dump"), "-printf '%s\\t%p\\n'"),
        ]

    def parse(self, res, st, c):
        links = found(res, st, "instances.links")
        rows = [l.split("\t") for l in links.lines] if links else []
        names = {PurePosixPath(d).name for d, n, t in rows if n == "current-release" and release_of(t, c)}
        names |= {self.extra} if self.extra else set()
        for name in sorted(names):
            st.instance(name)
        for d, n, t in rows:
            x = PurePosixPath(d).name
            if x not in names:
                continue
            if n == "current-release":
                st.instance(x).current = release_of(t, c)
            elif n.startswith("previous-release-"):
                st.instance(x).previous[n.removeprefix("previous-release-")] = \
                    release_of(t, c) or t.rstrip("/").rsplit("/", 1)[-1]
        files = found(res, st, "instances.files")
        for path, data in (files.files() if files else {}).items():
            p = PurePosixPath(path)
            x = p.parent.name
            if p.name == "databases":
                try:
                    dbs = json.loads(data) or []
                except ValueError:
                    st.errors[f"instances.files:{path}"] = "not JSON"
                    continue
                st.any_databases[x] = dbs
                if x in names:
                    st.instance(x).databases = dbs
            elif p.name == "units" and x in names:
                st.instance(x).units = [u for u in data.decode().splitlines() if u.strip()]
        nginx = need(res, st, "instances.nginx")
        if nginx is not None and nginx.rc != 0 and nginx.trouble:
            st.errors["instances.nginx"] = nginx.trouble[0]
        for line in nginx.lines if nginx else []:     # one of the two directories may be missing
            d, f = line.split("\t")
            if PurePosixPath(d).name == "sites-available" and f in names:
                st.instance(f).server_block = True
            elif f.endswith(".conf") and f[:-5] in names:
                st.instance(f[:-5]).snippet = True
        include = need(res, st, "instances.include")
        if include is not None and include.rc not in (0, 1) and not include.nothing:
            st.errors["instances.include"] = include.error      # grep: 1 means no match
        for line in include.lines if include else []:
            site, _, directive = line.partition(":")
            x = PurePosixPath(site).name
            if x in names and directive == f"include {c.snippet(x)}":
                st.instance(x).include = True
        tls = need(res, st, "instances.tls")
        if tls is not None and tls.rc not in (0, 1) and not tls.nothing:
            st.errors["instances.tls"] = tls.error              # grep: 1 means no match
        for line in tls.lines if tls else []:
            x = PurePosixPath(line).name
            if x in names:
                st.instance(x).tls = True
        sizes = found(res, st, "snapshots.sizes")
        size_of = {}
        for line in sizes.lines if sizes else []:
            size, _, path = line.partition("\t")
            size_of[path.rstrip("/")] = int(size) if size.isdigit() else 0
        records = found(res, st, "snapshots.records")
        record_of = {str(PurePosixPath(p).parent): data for p, data in (records.files() if records else {}).items()}
        for path in sorted(size_of):
            p = PurePosixPath(path)
            x, sid = p.parent.parent.name, p.name
            if x not in names:
                continue
            try:
                record = json.loads(record_of[path]) if path in record_of else None
            except ValueError:
                record = None
            st.instance(x).snapshots[sid] = Snapshot(sid, size_of[path], record)
        dumps = found(res, st, "snapshots.dumps")
        for line in dumps.lines if dumps else []:
            size, _, path = line.partition("\t")
            p = PurePosixPath(path)                     # …/<instance>/snapshots/<sid>/db/<alias>.dump
            x, sid = p.parents[3].name, p.parents[1].name
            snap = st.instances[x].snapshots.get(sid) if x in names else None
            if snap is not None and size.isdigit():
                snap.dumps[p.stem] = int(size)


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
class Units(Query):
    """is-enabled and is-active of every instance's units (and `extra`'s), including the unit
    names any installed release would give it. A loop: the names depend on what is there."""
    extra: str | None = None
    fields = ("units",)

    def summary(self):
        return "read the state of the instances' systemd units"

    def render(self, c):
        names = ('{ [ -f "$d/units" ] && cat "$d/units"; '
                 f"printf '%s\\n' {lit(c.app_name)}@\"$x\".service; "
                 f'for t in {lit(c.releases_dir)}/*/units/*; do [ -e "$t" ] && t=$(basename "$t") && '
                 'printf \'%s\\n\' "${t%%@.*}@$x.${t#*@.}"; done; } | sort -u')
        return for_instances(c, self.extra, [
            f"for n in $({names}); do",
            '    q "unit.enabled:$n" systemctl is-enabled "$n"',
            '    q "unit.active:$n" systemctl is-active "$n"',
            "done"])

    def parse(self, res, st, c):
        # is-enabled and is-active exit non-zero for "disabled", "inactive", "not-found":
        # their stdout is the answer; an unknown unit answers on stderr only.
        for r in res.prefixed("unit.enabled:"):
            name = r.tag.split(":", 1)[1]
            st.units[name] = Unit(r.stdout.strip(), st.unit(name).active)
        for r in res.prefixed("unit.active:"):
            name = r.tag.split(":", 1)[1]
            st.units[name] = Unit(st.unit(name).enabled, r.stdout.strip())


@dataclass(frozen=True)
class Manage(Query):
    """A read-only management command of the release at `release_path`."""
    instance: str
    release_path: str
    name: str
    args: tuple[str, ...]
    fields = ("manage",)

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
        return [q(f"manage.bin:{self.name}", "test", "-x", lit(binary)),
                f"[ -x {lit(binary)} ] && " + q(f"manage:{self.name}", cmd)]

    def parse(self, res, st, c):
        binary = need(res, st, f"manage.bin:{self.name}")
        if binary is None or not binary.ok:     # no manage in this release: not a Django app
            return
        r = need(res, st, f"manage:{self.name}")
        if r is not None:
            st.manage[self.name] = (r.rc, r.stdout + r.err)


DATABASES_CODE = ("import json; from django.conf import settings; "
                  "print(json.dumps({a: {k: str(d.get(k) or '') for k in ('ENGINE', 'NAME', 'USER', 'HOST', 'PORT')} "
                  "for a, d in settings.DATABASES.items()}))")


@dataclass(frozen=True)
class Logins(Query):
    """Log in to each database in the instance's pgpass as its owner (2.8): size, extensions.

    No superuser: the credentials are the instance's own, so only its databases are reached.
    A loop: one login per line of the file.
    """
    instance: str
    fields = ("pgpass", "pgpass_mode", "logins", "db_sizes", "extensions", "pg_dump_major")

    def summary(self):
        return "log in to the instance's databases as their owners (pgpass): sizes, extensions"

    def render(self, c):
        f = lit(c.pgpass(self.instance))
        return [q("pg.version", "pg_dump", "--version"),
                q("pgpass.mode", "sudo", "stat", "-c", "%a", f),
                "while IFS=: read -r host port db user rest; do",
                '    [ -n "$db" ] && [ "$db" != "*" ] || continue',
                '    [ "$port" = "*" ] || [ -z "$port" ] && port=5432',
                f'    q "login:$db:$user:$port" sudo env PGPASSFILE={f} psql -X -w -tA -h localhost '
                '-p "$port" -U "$user" -d "$db" '
                "-c 'select pg_database_size(current_database())' "
                # built-in extensions such as plpgsql have OIDs below 16384 (FirstNormalObjectId)
                "-c 'select extname from pg_extension where oid >= 16384'",
                f"done < <(sudo grep -v '^[[:space:]]*#' {f} 2>/dev/null)"]

    def parse(self, res, st, c):
        version = need(res, st, "pg.version")       # "pg_dump (PostgreSQL) 16.4"
        if version is not None and version.ok:
            major = version.stdout.split()[-1].split(".")[0] if version.stdout.split() else ""
            st.pg_dump_major = int(major) if major.isdigit() else None
        mode = need(res, st, "pgpass.mode")
        if mode is None:
            return
        if mode.nothing:
            st.pgpass = "missing"
            return
        if not mode.ok:
            st.errors["pgpass.mode"] = mode.error
            return
        st.pgpass, st.pgpass_mode = "present", mode.stdout.strip()
        for r in res.prefixed("login:"):
            db, owner, port = r.tag.split(":", 1)[1].rsplit(":", 2)
            st.logins[db] = {"owner": owner, "port": port, "ok": r.ok, "error": "" if r.ok else r.err}
            if r.ok and r.lines:
                size, *exts = r.lines
                st.db_sizes[db] = int(size) if size.strip().isdigit() else 0
                st.extensions[db] = [e.strip() for e in exts]


@dataclass(frozen=True)
class Sizes(Query):
    """du of the instance's var_dirs; free space for releases (lib_root) and where the
    instance's data and snapshots go (its own directory, which may be a mount of its own)."""
    instance: str
    fields = ("du", "df")

    def summary(self):
        return "measure the instance's var dirs, read the free disk space"

    def render(self, c):
        dirs = [f"{c.instance_dir(self.instance)}/{d}" for d in c.var_dirs]
        return ([q("sizes.du", "sudo", "du", "-scb", *map(lit, dirs))] if dirs else []) + \
               [q("sizes.df", "df", "--output=avail", "-B1", lit(c.lib_root), lit(c.instance_dir(self.instance)))]

    def parse(self, res, st, c):
        if c.var_dirs:
            du = need(res, st, "sizes.du")
            if du is not None:
                if du.rc != 0 and du.trouble:
                    st.errors["sizes.du"] = du.trouble[0]
                else:                           # a missing var dir counts as 0
                    total = du.lines[-1].split("\t")[0] if du.lines else "0"
                    st.du = int(total) if total.isdigit() else 0
        df = found(res, st, "sizes.df")
        if df is not None:
            values = df.lines[1:]                 # after the "Avail" header
            if len(values) == 2 and all(v.strip().isdigit() for v in values):
                st.df = {c.lib_root: int(values[0]), c.instance_dir(self.instance): int(values[1])}
            else:
                st.errors["sizes.df"] = f"unexpected output: {df.stdout.strip()!r}"
        elif "sizes.df" not in st.errors:
            st.errors["sizes.df"] = "df found nothing"


@dataclass(frozen=True)
class Incoming(Query):
    fields = ("incoming",)

    def summary(self):
        return "list upload leftovers in incoming/"

    def render(self, c):
        return [q("incoming", "find", lit(f"{c.lib_root}/{c.app_name}/incoming"),
                  "-mindepth 1 -maxdepth 1 -printf '%p\\n'")]

    def parse(self, res, st, c):
        r = found(res, st, "incoming")
        st.incoming = r.lines if r else []


def render_probe(queries: Sequence[Query], c: Config) -> str:
    lines = [PREAMBLE]
    for query in queries:
        lines += ["", "# " + query.summary()]
        lines += query.render(c)
    lines += ["", "echo @done"]
    return "\n".join(lines) + "\n"
