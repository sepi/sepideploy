"""Tests: operations → actions, rendering, probe parsing, release ids.

Nothing here contacts a server or runs a rendered script; `bash -n` only
parses the scripts.
"""

from __future__ import annotations

import argparse
import base64
import contextlib
import dataclasses
import io
import json
import re
import subprocess
import tarfile
import tempfile
import unittest
from pathlib import Path

from sepideploy import actions as A
from sepideploy import operations as O
from sepideploy import probe as P
from sepideploy import render
from sepideploy.build import (BuildError, ReleaseId, check_nginx, compose_id, manylinux_platforms,
                              split_requirements, unit_templates, Build)
from sepideploy.config import Config, ConfigError, load

APP = "myapp"
X = "staging.example.org"
TS = "20261114T100000Z"


def config(**kw) -> Config:
    return Config(app_name=APP, install_host="local", **kw)


C = config()
UNITS = [f"{APP}@.service", f"{APP}-send_mail@.service", f"{APP}-send_mail@.timer",
         f"{APP}-sync@.service", f"{APP}-sync@.timer"]
NGINX = "location / { proxy_pass http://unix:/run/@instance@/@instance@.sock; }\n"
DATABASES_OUT = json.dumps({"default": {"ENGINE": "django.contrib.gis.db.backends.postgis",
                                        "NAME": "myapp_staging", "USER": "myapp_staging", "HOST": ""}})


def b64(s: str) -> str:
    return base64.b64encode(s.encode()).decode()


def frame(tag: str, out: str | bytes = "", rc: int = 0, err: str = "") -> str:
    """One command's result as the probe's q prints it (4.8)."""
    data = out.encode() if isinstance(out, str) else out
    return (f"@cmd {tag}\tfixture\n@stdout {base64.b64encode(data).decode()}\n"
            f"@stderr {base64.b64encode(err.encode()).decode()}\n@rc {rc}\n@end {tag}\n")


def tar(files: dict[str, str]) -> bytes:
    """A `tar -cP` of the given absolute paths and contents."""
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w") as t:
        for path, text in files.items():
            data = text.encode()
            info = tarfile.TarInfo(path)
            info.size = len(data)
            t.addfile(info, io.BytesIO(data))
    return buf.getvalue()


NO_SUCH = "No such file or directory"


def probe_output(*, current=None, previous=None, units_file=None, unit_states=None,
                 databases=None, snapshots=None, releases=("v1-py311", "v2-py311"),
                 server_block=False, snippet=False, include=False, manage=True, login="0",
                 pg_version="15.8", dumps=None, tls=False,
                 migrate_plan="Planned operations:\nalerts.0012_x\n    Add field\n") -> str:
    """The probe's output for one instance X, as frames, from a description of the server."""
    rd, d = C.releases_dir, C.instance_dir(X)
    out = [frame("python", "3 11 x86_64 2.36\n"),
           frame("releases.dirs", "".join(f"{r}\n" for r in releases))]
    files = {}
    for r in releases:
        files[f"{rd}/{r}/RELEASE"] = json.dumps({"id": r, "sha": "a" * 40,
                                                 "installed": f"2026111{len(r) % 9}T000000Z"})
        files[f"{rd}/{r}/nginx.conf"] = NGINX
        files.update({f"{rd}/{r}/units/{u}": "" for u in UNITS})
    out += [frame("releases.files", tar(files)),
            frame("releases.manage", "".join(f"{r}/bin/{APP}-manage\n" for r in releases))]
    links = [f"{d}\tcurrent-release\t{C.release_dir(current)}"] if current else []
    links += [f"{d}\tprevious-release-{ts}\t{C.release_dir(r)}" for ts, r in (previous or {}).items()]
    out.append(frame("instances.links", "".join(l + "\n" for l in links)))
    inst_files = {}
    if units_file is not None:
        inst_files[f"{d}/units"] = "\n".join(units_file)
    if databases is not None:
        inst_files[f"{d}/databases"] = json.dumps(databases)
    out.append(frame("instances.files", tar(inst_files)))
    nginx = ([f"{C.nginx_root}/sites-available\t{X}"] if server_block else []) + \
            ([f"{C.nginx_root}/sepideploy\t{X}.conf"] if snippet else [])
    out.append(frame("instances.nginx", "".join(l + "\n" for l in nginx)))
    out.append(frame("instances.include", f"{C.site_available(X)}:include {C.snippet(X)}\n", 0)
               if include else frame("instances.include", "", 1))
    out.append(frame("instances.tls", f"{C.site_available(X)}\n", 0) if tls else frame("instances.tls", "", 1))
    snaps = snapshots or {}
    out += [frame("snapshots.sizes", "".join(f"1500000\t{C.snapshots_dir(X)}/{sid}\n" for sid in snaps)),
            frame("snapshots.records", tar({f"{C.snapshots_dir(X)}/{sid}/SNAPSHOT": json.dumps(rec)
                                            for sid, rec in snaps.items()})),
            frame("snapshots.dumps", "".join(f"{size}\t{C.snapshots_dir(X)}/{sid}/db/{alias}.dump\n"
                                             for (sid, alias), size in (dumps or {}).items()))]
    for name, (enabled, active) in (unit_states or {}).items():
        out += [frame(f"unit.enabled:{name}", enabled + "\n", 0 if enabled == "enabled" else 1),
                frame(f"unit.active:{name}", active + "\n", 0 if active == "active" else 3)]
    results = {"databases": "some warning\n" + DATABASES_OUT, "check": "System check identified no issues",
               "migrate_plan": migrate_plan, "commands": "check\npost_restore"}
    for name, text in results.items():
        out.append(frame(f"manage.bin:{name}", "", 0 if manage else 1))
        if manage:
            out.append(frame(f"manage:{name}", text))
    out.append(frame("pg.version", f"pg_dump (PostgreSQL) {pg_version}\n"))
    if login is None:
        out.append(frame("pgpass.mode", "", 1, f"stat: cannot stat '{C.pgpass(X)}': {NO_SUCH}"))
    else:
        out.append(frame("pgpass.mode", "600\n"))
        out.append(frame("login:myapp_staging:myapp_staging:5432", "1000000\npostgis\n")
                   if login == "0" else
                   frame("login:myapp_staging:myapp_staging:5432", "", int(login),
                         "psql: error: FATAL:  password authentication failed"))
    out += [frame("sizes.du", f"250000\t{d}/db\n250000\t{d}/media\n500000\ttotal\n"),
            frame("sizes.df", "      Avail\n99999999999\n99999999999\n"),
            frame("incoming", "")]
    return "".join(out) + "@done\n"


QUERIES = O.probe_instance(C, X, "v2-py311")


def state(**kw) -> P.State:
    return P.parse(probe_output(**kw), QUERIES, C)


def u(t: str) -> str:
    return A.instance_unit(t, X)


MAIN = u(f"{APP}@.service")
MAIL_TIMER = u(f"{APP}-send_mail@.timer")
SYNC_TIMER = u(f"{APP}-sync@.timer")
PG_DB = {"alias": "default", "engine": "postgresql", "name": "myapp_staging", "owner": "myapp_staging",
         "port": "5432"}


def of(plan, cls):
    return [a for a in plan.actions if isinstance(a, cls)]


def bash_syntax_ok(text: str) -> bool:
    return subprocess.run(["bash", "-n"], input=text, text=True, capture_output=True).returncode == 0


class ReleaseIdTest(unittest.TestCase):
    def test_tagged(self):
        self.assertEqual(compose_id("v0.2.0-0-gabc", "abc", "311", False)[0], "v0.2.0-py311")

    def test_after_tag(self):
        self.assertEqual(compose_id("v0.2.0-3-g123456789abc", "123456789abc", "311", False)[0],
                         "v0.2.0+g123456789abc-py311")

    def test_no_tag_dirty(self):
        self.assertEqual(compose_id(None, "123456789abc", "312", True)[0], "g123456789abc-py312.dirty")

    def test_slash_refused(self):
        with self.assertRaises(BuildError):
            compose_id("release/1-0-gabc", "abc", "311", False)


class BuildHelpersTest(unittest.TestCase):
    def test_requirements_split(self):
        index, direct = split_requirements(
            "django==5.0 \\\n    # via -r requirements.in\n"
            "mnhn-client @ git+https://example.org/x.git@abc\n-e .\n")
        self.assertEqual(index, ["django==5.0"])
        self.assertEqual(direct, ["mnhn-client @ git+https://example.org/x.git@abc"])

    def test_build_dir_is_absolute(self):
        """With --ref, pip runs in a temporary worktree: -w must not be relative to it."""
        from sepideploy.build import local_release_dir
        d = local_release_dir(config(project_dir="."), "v1-py311")
        self.assertTrue(d.is_absolute())
        self.assertEqual(d, Path.cwd() / "dist" / "releases" / "v1-py311")

    def test_platforms(self):
        plats = manylinux_platforms("x86_64", "2.36")
        self.assertEqual(plats[0], "manylinux_2_36_x86_64")
        self.assertIn("manylinux_2_17_x86_64", plats)
        self.assertIn("manylinux2014_x86_64", plats)

    def test_nginx_placeholders(self):
        check_nginx(NGINX)
        with self.assertRaises(BuildError):
            check_nginx("server_name @server_name@;")

    def test_unit_templates(self):
        with tempfile.TemporaryDirectory() as d:
            for n in UNITS:
                (Path(d) / n).write_text("")
            self.assertEqual(sorted(unit_templates(C, Path(d))), sorted(UNITS))
            (Path(d) / "other@.service").write_text("")
            with self.assertRaises(BuildError):
                unit_templates(C, Path(d))


class ServerNameTest(unittest.TestCase):
    def test_instance_name_unless_configured(self):
        c = config(server_names={"prod.example.org": "example.org www.example.org"})
        self.assertEqual(c.server_name("prod.example.org"), "example.org www.example.org")
        self.assertEqual(c.server_name("staging.example.org"), "staging.example.org")
        self.assertIn("server_name staging.example.org;", A.server_block(c, "staging.example.org"))


class ConfigTest(unittest.TestCase):
    def test_load_and_override(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "pyproject.toml").write_text(
                '[project]\nname = "myapp"\n[tool.sepideploy]\nkeep_releases = 5\n'
                'var_dirs = ["media"]\n')
            Path(d, "sepideploy.local.toml").write_text('install_host = "srv"\n')
            c = load(d)
            self.assertEqual((c.app_name, c.keep_releases, c.install_host, c.var_dirs),
                             ("myapp", 5, "srv", ("media",)))

    def test_unknown_key(self):
        with tempfile.TemporaryDirectory() as d:
            Path(d, "pyproject.toml").write_text('[project]\nname = "a"\n[tool.sepideploy]\nbogus = 1\n')
            with self.assertRaises(ConfigError):
                load(d)


class ProbeTest(unittest.TestCase):
    def test_parse(self):
        st = state(current="v1-py311", previous={"20261101T000000Z": "v0-py311"},
                   units_file=[MAIN], unit_states={MAIN: ("enabled", "active")})
        self.assertEqual(st.python_version, "3.11")
        self.assertEqual(st.instance(X).current, "v1-py311")
        self.assertEqual(st.instance(X).previous, {"20261101T000000Z": "v0-py311"})
        self.assertEqual(st.unit(MAIN).active, "active")
        self.assertEqual(sorted(st.release_units["v2-py311"]), sorted(UNITS))
        self.assertIn("v2-py311", st.release_manage)
        self.assertEqual(st.extensions["myapp_staging"], ["postgis"])

    def all_queries(self):
        return (O.probe_instance(C, X, "v2-py311") + O.probe_instance(C, X, None)
                + O.probe_install(C) + O.probe_cleanup(C, [X]))

    def test_probe_scripts_parse_as_bash(self):
        text = P.render_probe(self.all_queries(), C)
        self.assertTrue(bash_syntax_ok(text), text)

    def test_probes_are_read_only(self):
        """Every command of a probe is on the allowlist (4.3, 4.8)."""
        allowed = {"python3", "find", "bash", "test", "grep", "systemctl", "df", "du", "stat", "psql", "pg_dump"}
        text = P.render_probe(self.all_queries(), C)
        self.assertTrue(text.startswith(P.PREAMBLE))
        body = text[len(P.PREAMBLE):]
        for line in body.splitlines():
            line = line.strip()
            if not line or line.startswith("#"):
                continue
            first = line.split()[0]
            self.assertIn(first, {"q", "for", "do", "done", "while", "[", "d=" + render.word(C.var_root) + '/"$x"',
                                  "echo"}, line)
            if " q " in f" {line} ":
                words = line.split(" q ", 1)[1].split() if not line.startswith("q ") else line.split()[1:]
                cmd = words[1:]                         # after the tag
                while cmd and (cmd[0] in ("sudo", "env", "-u", C.user) or "=" in cmd[0]):
                    cmd = cmd[1:]
                self.assertTrue(cmd and (cmd[0] in allowed or cmd[0].endswith(f"/{APP}-manage")), line)
        for verb in (" rm ", " mv ", " ln ", " install ", " chmod ", " chown ", " tee ", "tar -x",
                     "migrate --no-input"):
            self.assertNotIn(verb, body)
        self.assertIn("tar -cP", body)
        # var_root may hold private directories: listed as root
        self.assertIn(f"q instances.links sudo find {C.var_root} ", body)
        self.assertIn("q instances.files sudo bash -o pipefail", body)
        code = "\n".join(l for l in body.splitlines() if not l.lstrip().startswith("#"))
        unquoted = re.sub(r"'[^']*'", "''", code)
        self.assertEqual(re.findall(r"(?<![0-9&<])>(?!/dev/null|&2)", unquoted), [])
        for q in self.all_queries():
            if isinstance(q, P.Manage):
                self.assertTrue(q.args[:2] in {("shell", "-c")} or q.args in P.Manage.READ_ONLY, q.args)

    def test_file_queries_run_against_a_tree(self):
        """Queries that only read files really run, against a temporary directory."""
        with tempfile.TemporaryDirectory() as d:
            c = config(lib_root=f"{d}/lib", var_root=f"{d}/var")
            rel = Path(c.release_dir("v2-py311"))
            (rel / "units").mkdir(parents=True)
            (rel / "units" / UNITS[0]).write_text("")
            (rel / "RELEASE").write_text(json.dumps({"id": "v2-py311", "sha": "x"}))
            (rel / "nginx.conf").write_text(NGINX)
            Path(c.release_dir("broken")).mkdir()
            inst = Path(c.instance_dir(X))
            inst.mkdir(parents=True)
            (inst / "current-release").symlink_to(rel)
            (inst / "previous-release-20261101T000000Z").symlink_to(c.release_dir("v1-py311"))
            (inst / "units").write_text(MAIN + "\n")
            (inst / "databases").write_text(json.dumps([PG_DB]))
            Path(c.incoming_dir("v3-py311")).mkdir(parents=True)
            snap = Path(c.snapshots_dir(X), "20261101T000000Z-manual")
            snap.mkdir(parents=True)
            (snap / "SNAPSHOT").write_text(json.dumps({"release": "v1-py311", "databases": [PG_DB]}))
            (snap / "db").mkdir()
            (snap / "db" / "default.dump").write_bytes(b"x" * 1234)
            other = Path(c.instance_dir("other.example.org"))   # another app's instance
            other.mkdir()
            (other / "databases").write_text(json.dumps([{**PG_DB, "name": "other_db"}]))
            queries = [P.Releases(), P.Instances(), P.Incoming()]
            fakebin = Path(d, "bin")                    # sudo runs the command as the test user
            fakebin.mkdir()
            Path(fakebin, "sudo").write_text('#!/bin/sh\nexec "$@"\n')
            Path(fakebin, "sudo").chmod(0o755)
            env = {"PATH": f"{fakebin}:/usr/bin:/bin"}
            out = subprocess.run(["bash", "-s"], input=P.render_probe(queries, c), text=True,
                                 capture_output=True, cwd=d, env=env).stdout
            st = P.parse(out, queries, c)
            self.assertEqual(st.errors, {})
            self.assertEqual(st.releases["v2-py311"]["sha"], "x")
            self.assertIsNone(st.releases["broken"])
            self.assertEqual(st.release_units["v2-py311"], [UNITS[0]])
            self.assertEqual(st.release_nginx["v2-py311"], NGINX)
            i = st.instance(X)
            self.assertEqual((i.current, i.previous, i.units), ("v2-py311", {"20261101T000000Z": "v1-py311"}, [MAIN]))
            self.assertEqual(i.databases, [PG_DB])
            self.assertEqual(st.any_databases[X], [PG_DB])
            self.assertEqual(st.any_databases["other.example.org"][0]["name"], "other_db")
            self.assertNotIn("other.example.org", st.instances)        # not this app's instance
            self.assertEqual(st.incoming, [c.incoming_dir("v3-py311")])
            s = i.snapshots["20261101T000000Z-manual"]
            self.assertEqual((s.record["release"], s.size > 0, s.dumps), ("v1-py311", True, {"default": 1234}))

    def test_a_fresh_server_has_nothing_and_no_errors(self):
        with tempfile.TemporaryDirectory() as d:
            c = config(lib_root=f"{d}/lib", var_root=f"{d}/var", nginx_root=f"{d}/nginx")
            queries = [P.Releases(), P.Instances(extra=X), P.Incoming()]
            fakebin = Path(d, "bin")
            fakebin.mkdir()
            Path(fakebin, "sudo").write_text('#!/bin/sh\nexec "$@"\n')
            Path(fakebin, "sudo").chmod(0o755)
            out = subprocess.run(["bash", "-s"], input=P.render_probe(queries, c), text=True,
                                 capture_output=True, env={"PATH": f"{fakebin}:/usr/bin:/bin"}).stdout
            st = P.parse(out, queries, c)
            self.assertEqual((st.errors, st.releases, st.incoming), ({}, {}, []))
            self.assertEqual(list(st.instances), [X])

    def test_failures_are_errors_not_absence(self):
        text = probe_output().replace(frame("sizes.df", "      Avail\n99999999999\n99999999999\n"),
                                      frame("sizes.df", "", 1, "df: /var/local/django: Input/output error"))
        st = P.parse(text, QUERIES, C)
        self.assertEqual(st.errors, {"sizes.df": "df: /var/local/django: Input/output error"})
        self.assertEqual(st.df, {})                      # unknown, not 0
        from sepideploy.report import facts
        found = {f.label: f for f in facts(C, st, ("disk",), X)}
        self.assertTrue(found["disk"].problem and found["unread"].problem)

    def test_an_unfinished_probe_is_an_error(self):
        text = probe_output()
        cut = text[:text.index("@end sizes.du")]
        st = P.parse(cut, QUERIES, C)
        self.assertEqual(st.errors["sizes.du"], "the command did not finish")
        self.assertEqual(st.errors["probe"], "the probe did not finish")
        self.assertIn("sizes.df", st.errors)             # never ran: no result

    def test_result_classification(self):
        r = P.Result("t", "find x", b"", f"find: 'x': {NO_SUCH}\n", 1)
        self.assertTrue(r.nothing)
        r = P.Result("t", "find x y", b"y/a\n", f"find: 'x': {NO_SUCH}\nfind: 'y/b': Permission denied\n", 1)
        self.assertEqual((r.nothing, r.trouble), (False, ["find: 'y/b': Permission denied"]))


class ActivateTest(unittest.TestCase):
    def test_first_activation(self):
        plan = O.activate(C, state(), X, "v2-py311", ts=TS)
        kinds = [type(a).__name__ for a in plan.actions]
        self.assertEqual(kinds, ["NginxConfig", "SaveDatabaseInventory", "TakeSnapshot", "MigrateDatabase",
                                 "SwitchRelease", "UpdateUnits", "NginxConfig", "StartInstance"])
        test, write = of(plan, A.NginxConfig)
        self.assertTrue(test.test_only and not write.test_only)
        units = of(plan, A.UpdateUnits)[0]
        self.assertEqual(units.enable, (MAIN,))                     # timers stay off
        self.assertIsNone(of(plan, A.SwitchRelease)[0].from_)
        self.assertTrue(write.create_server_block)
        self.assertTrue(any(n.kind == "hint" and "stay off: send_mail, sync" in n.text and MAIL_TIMER in n.detail
                            for n in plan.notes))
        self.assertEqual(of(plan, A.StartInstance)[0].units, (MAIN,))
        self.assertEqual(of(plan, A.MigrateDatabase)[0].pending, ("alerts.0012_x",))
        self.assertEqual(O.invariant_violations(C, plan), [])

    def test_second_activation_keeps_admin_choices(self):
        units = [u(t) for t in UNITS]
        st = state(current="v1-py311", units_file=units, databases=[PG_DB],
                   server_block=True, snippet=True, include=True,
                   unit_states={MAIN: ("enabled", "active"), MAIL_TIMER: ("disabled", "inactive"),
                                SYNC_TIMER: ("enabled", "active")},
                   snapshots={"20261101T000000Z-pre-v1-py311": {"release": "v0-py311", "databases": []}})
        plan = O.activate(C, st, X, "v2-py311", ts=TS)
        stop = of(plan, A.StopInstance)[0]
        self.assertEqual(set(stop.units), {MAIN, SYNC_TIMER})
        rep = of(plan, A.UpdateUnits)[0]
        self.assertEqual(set(rep.enable), {MAIN, SYNC_TIMER})
        self.assertNotIn(MAIL_TIMER, rep.enable)
        self.assertEqual(of(plan, A.StartInstance)[0].units, (MAIN, SYNC_TIMER))
        snap = of(plan, A.TakeSnapshot)[0]
        self.assertEqual(snap.id, f"{TS}-pre-v2-py311")
        self.assertEqual(snap.link_dest, "20261101T000000Z-pre-v1-py311")
        self.assertEqual(of(plan, A.SwitchRelease)[0].from_, "v1-py311")
        self.assertFalse(of(plan, A.NginxConfig)[-1].create_server_block)
        self.assertEqual([n.kind for n in plan.notes][:1], ["downtime"])
        self.assertEqual(O.invariant_violations(C, plan), [])

    def test_first_activation_beside_1x_templates(self):
        """1.x templates elsewhere make systemd call the new units "disabled": nobody's
        decision on a first activation, so the site is enabled and every timer is hinted."""
        units = [u(t) for t in UNITS]
        st = state(unit_states={n: ("disabled", "inactive") for n in units})
        plan = O.activate(C, st, X, "v2-py311", ts=TS)
        self.assertEqual(of(plan, A.UpdateUnits)[0].enable, (MAIN,))
        hint = next(n for n in plan.notes if n.kind == "hint" and "timers" in n.text)
        self.assertIn("send_mail, sync", hint.text)
        self.assertIn(MAIL_TIMER, hint.detail)
        later = state(current="v1-py311", units_file=units,
                      unit_states={n: ("disabled", "inactive") for n in units})
        self.assertEqual(of(O.activate(C, later, X, "v2-py311", ts=TS), A.UpdateUnits)[0].enable, ())

    def test_space_is_checked_where_the_snapshot_goes(self):
        st = state(current="v1-py311", units_file=[MAIN], databases=[PG_DB],
                   unit_states={MAIN: ("enabled", "active")})
        st.df[C.instance_dir(X)] = 1_000_000            # less than ≈1.4 MB
        st.df[C.var_root] = 10 ** 12                    # var_root's own filesystem does not count
        with self.assertRaisesRegex(O.Refused, f"needs ≈1.4 MB on {re.escape(C.instance_dir(X))}, "
                                               "which has 976.6 KB free"):
            O.activate(C, st, X, "v2-py311", ts=TS)
        st.df[C.instance_dir(X)] = 10 ** 12
        text = render.script([], O.activate(C, st, X, "v2-py311", ts=TS).actions, C)
        self.assertIn(f"df --output=avail -B1 {C.instance_dir(X)} ", text)       # the preflight too

    def test_no_snapshot_is_a_confirmed_exception(self):
        st = state(current="v1-py311", units_file=[MAIN], databases=[PG_DB],
                   unit_states={MAIN: ("enabled", "active")})
        plan = O.activate(C, st, X, "v2-py311", ts=TS, no_snapshot=True)
        self.assertEqual(of(plan, A.TakeSnapshot), [])
        migrate = of(plan, A.MigrateDatabase)[0]
        self.assertEqual((migrate.on_failure, plan.destructive), ((), [migrate]))     # confirmed
        self.assertIn("no snapshot, a failure cannot be undone", migrate.summary())
        self.assertTrue(any(n.kind == "warning" and "half migrated" in n.text for n in plan.notes))
        self.assertTrue(next(n for n in plan.notes if n.kind == "downtime").text.startswith("down for: 1 migration"))
        self.assertEqual(O.invariant_violations(C, plan), [])
        calm = O.activate(C, state(current="v1-py311", databases=[PG_DB], migrate_plan="Planned operations:\n"
                                   "  No planned migration operations.\n"), X, "v2-py311", ts=TS, no_snapshot=True)
        self.assertEqual(calm.destructive, [])          # nothing pending: nothing at risk
        from sepideploy import cli
        self.assertTrue(cli.parser().parse_args(["activate", "-i", X, "--release", "v2", "--no-snapshot"]).no_snapshot)

    def test_dumps_use_zstd_from_postgresql_16(self):
        for version, compress in (("15.8", None), ("16.4", "zstd"), ("17.0", "zstd")):
            st = state(current="v1-py311", databases=[PG_DB], pg_version=version)
            snap = of(O.activate(C, st, X, "v2-py311", ts=TS), A.TakeSnapshot)[0]
            self.assertEqual(snap.compress, compress, version)
            text = "\n".join(snap.render(C))
            self.assertEqual("--compress=zstd" in text, compress == "zstd")

    def test_dumps_are_estimated_from_the_previous_snapshot(self):
        sid = "20261101T000000Z-pre-v1-py311"
        base = dict(current="v1-py311", databases=[PG_DB],
                    snapshots={sid: {"release": "v1-py311", "databases": [PG_DB]}})
        first = of(O.activate(C, state(**base), X, "v2-py311", ts=TS), A.TakeSnapshot)[0]
        self.assertEqual(first.estimated_size, 500000 + 1000000)        # du + size in PostgreSQL
        later = of(O.activate(C, state(**base, dumps={(sid, "default"): 400000}), X, "v2-py311", ts=TS),
                   A.TakeSnapshot)[0]
        self.assertEqual(later.estimated_size, 500000 + 500000)         # du + previous dump * 5/4

    def test_tls_is_hinted_and_shown(self):
        from sepideploy.report import facts
        plan = O.activate(C, state(), X, "v2-py311", ts=TS)              # creates the server block
        hint = [n for n in plan.notes if "certbot" in n.detail]
        self.assertEqual(hint[0].detail, f"sudo certbot --nginx -d {X}")
        for tls, text, problem in ((False, "no TLS (port 80 only)", True), (True, "with TLS", False)):
            st = state(current="v1-py311", server_block=True, snippet=True, include=True, tls=tls)
            (f,) = facts(C, st, ("nginx",), X)
            self.assertEqual((text in f.text, f.problem), (True, problem))
        later = O.activate(C, state(current="v1-py311", server_block=True, snippet=True, include=True),
                           X, "v2-py311", ts=TS)
        self.assertFalse(any("certbot" in n.detail for n in later.notes))   # only for a new block

    def test_masked_unit_is_not_touched(self):
        st = state(current="v1-py311", units_file=[MAIN, MAIL_TIMER],
                   unit_states={MAIN: ("enabled", "active"), MAIL_TIMER: ("masked", "inactive")})
        rep = of(O.activate(C, st, X, "v2-py311", ts=TS), A.UpdateUnits)[0]
        self.assertNotIn(MAIL_TIMER, rep.disable)
        self.assertNotIn(MAIL_TIMER, rep.enable)

    def test_already_current(self):
        plan = O.activate(C, state(current="v2-py311"), X, "v2-py311", ts=TS)
        self.assertEqual(plan.actions, [])

    def test_refusals(self):
        with self.assertRaises(O.Refused):
            O.activate(C, state(), X, "v9-py311", ts=TS)
        for kw, why in (({"login": None}, "pgpass does not exist"),
                        ({"login": "2"}, "cannot log in to myapp_staging as myapp_staging"
                                         "(.|\n)*password authentication failed")):
            with self.assertRaisesRegex(O.Refused, why):
                O.activate(C, state(**kw), X, "v2-py311", ts=TS)
        st = state()
        st.logins.clear()
        with self.assertRaisesRegex(O.Refused, "has no line for database myapp_staging(.|\n)*"
                                               "localhost:5432:myapp_staging:myapp_staging:<password>"):
            O.activate(C, st, X, "v2-py311", ts=TS)
        st = state()
        st.logins["myapp_staging"]["owner"] = "someone_else"
        with self.assertRaisesRegex(O.Refused, "logs in to myapp_staging as someone_else"):
            O.activate(C, st, X, "v2-py311", ts=TS)
        st = state()
        st.any_databases["other.example.org"] = [PG_DB]
        with self.assertRaisesRegex(O.Refused, "used by instance"):
            O.activate(C, st, X, "v2-py311", ts=TS)
        st = state()
        st.manage["check"] = (1, "SystemCheckError")
        with self.assertRaisesRegex(O.Refused, "check failed"):
            O.activate(C, st, X, "v2-py311", ts=TS)

    def test_render(self):
        units = [u(t) for t in UNITS]
        st = state(current="v1-py311", units_file=units, databases=[PG_DB], server_block=True,
                   snippet=True, include=True, unit_states={MAIN: ("enabled", "active")})
        plan = O.activate(C, st, X, "v2-py311", ts=TS)
        text = render.script(["test"], plan.actions, C)
        self.assertTrue(bash_syntax_ok(text), text)
        self.assertIn("set -euo pipefail", text)
        self.assertIn("command -v pg_dump", text)                   # preflight
        self.assertIn(f"""trap 'echo "↺ undo: stop instance: 1 service" >&2; sudo systemctl start {MAIN}' EXIT""", text)
        self.assertIn("trap - EXIT", text)
        self.assertIn("sudo env PGPASSFILE=/usr/local/etc/django/staging.example.org/pgpass pg_dump -Fc "
                      "-w -h localhost -p 5432 -U myapp_staging -d myapp_staging -f ", text)
        self.assertNotIn("postgres ", text)                 # never the superuser (2.8)
        self.assertIn("migrate --no-input", text)
        self.assertLess(text.index("pg_dump -Fc"), text.index("migrate --no-input"))
        self.assertLess(text.index(f"systemctl stop {MAIN}"), text.index("pg_dump -Fc"))
        self.assertIn(f"ln -s {C.release_dir('v2-py311')} {C.instance_dir(X)}/current-release.new", text)
        self.assertIn(f"proxy_pass http://unix:/run/{X}/{X}.sock;", text)


class InstallTest(unittest.TestCase):
    def build(self):
        rid = ReleaseId("v2-py311", "b" * 40, "v2", False)
        return Build(rid, Path("/tmp/dist/releases/v2-py311"), ("myapp-2-py3-none-any.whl", "django-5.whl"),
                     "2", 1000, True, tuple(UNITS))

    def test_already_installed(self):
        st = state(releases=("v2-py311",))
        st.releases["v2-py311"]["sha"] = "b" * 40
        plan = O.install(C, st, None, overwrite=False, release_id="v2-py311", sha="b" * 40, dirty=False)
        self.assertEqual(plan.actions, [])

    def test_new_release(self):
        st = state(releases=("v1-py311",))
        plan = O.install(C, st, self.build(), overwrite=False, release_id="v2-py311", sha="b" * 40, dirty=False)
        create = of(plan, A.InstallRelease)[0]
        self.assertFalse(create.destructive)
        self.assertEqual(plan.uploads, [("/tmp/dist/releases/v2-py311", C.incoming_dir("v2-py311"))])
        text = render.script(["t"], plan.actions, C)
        self.assertTrue(bash_syntax_ok(text))
        self.assertIn("--no-index --no-deps", text)
        self.assertIn(f"lib/python3.11/site-packages/{APP}_static", text)

    def test_other_sha_needs_overwrite(self):
        st = state(releases=("v2-py311",), current="v2-py311", units_file=[MAIN],
                   unit_states={MAIN: ("enabled", "active")})
        with self.assertRaises(O.Refused):
            O.install(C, st, self.build(), overwrite=False, release_id="v2-py311", sha="b" * 40, dirty=False)
        plan = O.install(C, st, self.build(), overwrite=True, release_id="v2-py311", sha="b" * 40, dirty=False)
        self.assertTrue(plan.destructive)
        self.assertEqual(of(plan, A.StopInstance)[0].units, (MAIN,))   # the running instance is stopped
        self.assertEqual([type(a).__name__ for a in plan.actions], ["StopInstance", "InstallRelease", "StartInstance"])
        text = render.script(["t"], plan.actions, C)
        self.assertIn(".old", text)
        self.assertTrue(bash_syntax_ok(text))


class RollbackRestoreTest(unittest.TestCase):
    def test_rollback(self):
        st = state(current="v2-py311", previous={"20261113T000000Z": "v1-py311"}, units_file=[MAIN],
                   unit_states={MAIN: ("enabled", "active")})
        plan = O.rollback(C, st, X, ts=TS)
        self.assertEqual(of(plan, A.SwitchRelease)[0].to, "v1-py311")
        self.assertEqual(O.invariant_violations(C, plan), [])

    def test_rollback_restore(self):
        sid = "20261113T000000Z-pre-v2-py311"
        st = state(current="v2-py311", previous={"20261113T000000Z": "v1-py311"}, units_file=[MAIN],
                   databases=[PG_DB], unit_states={MAIN: ("enabled", "active")},
                   snapshots={sid: {"release": "v1-py311",
                                    "databases": [{**PG_DB, "extensions": ["postgis"]}]}})
        plan = O.rollback(C, st, X, with_restore=True, ts=TS)
        self.assertTrue(plan.destructive)
        kinds = [type(a).__name__ for a in plan.actions]
        self.assertEqual(kinds[:3], ["StopInstance", "TakeSnapshot", "RestoreSnapshot"])
        self.assertIn("SwitchRelease", kinds)
        self.assertEqual(O.invariant_violations(C, plan), [])
        text = render.script(["t"], plan.actions, C)
        self.assertTrue(bash_syntax_ok(text))
        self.assertIn("""-U myapp_staging -d myapp_staging -c 'DROP OWNED BY "myapp_staging"'""", text)
        self.assertIn("pg_restore --no-owner --no-privileges --exit-on-error -j 4 -w -h localhost -p 5432 "
                      "-U myapp_staging -d myapp_staging -L ", text)
        for superuser_only in ("DROP DATABASE", "CREATE DATABASE", "CREATE EXTENSION", "sudo -u postgres"):
            self.assertNotIn(superuser_only, text)

    def test_restore_needs_the_snapshots_extensions(self):
        sid = "20261113T000000Z-manual"
        st = state(current="v2-py311", databases=[PG_DB],
                   snapshots={sid: {"release": "v2-py311",
                                    "databases": [{**PG_DB, "extensions": ["postgis", "hstore"]}]}})
        with self.assertRaisesRegex(O.Refused, r"lacks the extension\(s\) hstore(.|\n)*"
                                               r"""sudo -u postgres psql -d myapp_staging -c 'CREATE EXTENSION "hstore"'"""):
            O.restore(C, st, X, sid, ts=TS)

    def test_restore_needs_alias(self):
        sid = "20261113T000000Z-manual"
        st = state(current="v2-py311", databases=[],
                   snapshots={sid: {"release": "v2-py311", "databases": [PG_DB]}})
        with self.assertRaisesRegex(O.Refused, "no database for alias"):
            O.restore(C, st, X, sid, ts=TS)

    def test_snapshot_sqlite_needs_stop(self):
        st = state(databases=[{"alias": "default", "engine": "sqlite", "path": "/x/db.sqlite3"}])
        with self.assertRaises(O.Refused):
            O.snapshot(C, st, X, ts=TS)
        self.assertEqual(O.invariant_violations(C, O.snapshot(C, st, X, stop=True, ts=TS)), [])

    def test_sqlite_engines(self):
        for engine in ("django.db.backends.sqlite3", "django.contrib.gis.db.backends.spatialite"):
            st = P.State(manage={"databases": (0, json.dumps(
                {"default": {"ENGINE": engine, "NAME": "/x/db.sqlite3"}}))})
            self.assertEqual(O.databases_from_settings(C, st, X),
                             ({"alias": "default", "engine": "sqlite", "path": "/x/db.sqlite3"},))


class CleanupTest(unittest.TestCase):
    def test_keeps_linked_and_newest(self):
        st = P.State()
        for i, r in enumerate(["r1", "r2", "r3", "r4", "r5"]):
            st.releases[r] = {"installed": f"2026010{i}T000000Z"}
        st.releases["broken"] = None
        st.instance(X).current = "r1"
        for i in range(12):
            st.instance(X).snapshots[f"2026010{i:02d}T000000Z-pre-x"] = P.Snapshot("", 0, None)
        st.instance(X).snapshots["20260101T000000Z-manual"] = P.Snapshot("", 0, None)
        plan = O.cleanup(C, st)
        removed = {p for a in of(plan, A.Delete) for p in a.paths}
        self.assertEqual({p for p in removed if "/releases/" in p},
                         {C.release_dir("r2"), C.release_dir("broken")})
        snaps = {p for p in removed if "/snapshots/" in p}
        self.assertEqual(len(snaps), 2)
        self.assertFalse(any(p.endswith("-manual") for p in snaps))
        self.assertEqual(O.invariant_violations(C, plan), [])


STATE_FIELDS = {f.name for f in dataclasses.fields(P.State)}
INSTANCE_FIELDS = {f.name for f in dataclasses.fields(P.Instance)} - {"name"}


def recording(st: P.State, read: set[str]) -> P.State:
    """A copy of `st` that records which State and Instance fields are read."""

    class RecInstance(P.Instance):
        def __getattribute__(self, n):
            if n in INSTANCE_FIELDS:
                read.add(f"instance.{n}")
            return super().__getattribute__(n)

    class RecState(P.State):
        def __getattribute__(self, n):
            if n in STATE_FIELDS:
                read.add(n)
            return super().__getattribute__(n)

        def instance(self, name):
            insts = super().__getattribute__("instances")
            i = insts.get(name)
            if not isinstance(i, RecInstance):
                i = RecInstance(**dataclasses.asdict(i)) if i else RecInstance(name)
                if i.snapshots:
                    i.snapshots = {k: P.Snapshot(**v) for k, v in i.snapshots.items()}
                insts[name] = i
            return i

    rs = RecState(**{f: getattr(st, f) for f in STATE_FIELDS})
    for name in list(st.instances):
        rs.instance(name)
    return rs


class ProbeCoverageTest(unittest.TestCase):
    """No operation reads state that the queries of its stage do not provide (4.2)."""

    def check(self, queries, plan_fn, **state_kw):
        read: set[str] = set()
        plan = plan_fn(recording(state(**state_kw), read))      # a refusal would hide reads
        self.assertTrue(plan.actions, "scenario plans nothing")
        provided = set().union(*(q.provides(C) for q in queries))
        self.assertEqual(read - provided, set(), "read but not probed")

    SECOND = dict(current="v1-py311", previous={"20261101T000000Z": "v0-py311"},
                  units_file=[MAIN, MAIL_TIMER], databases=[PG_DB], server_block=True, snippet=True,
                  include=True, unit_states={MAIN: ("enabled", "active")},
                  snapshots={"20261101T000000Z-pre-v1-py311": {"release": "v1-py311",
                                                              "databases": [PG_DB]}})

    def test_activate(self):
        q = O.probe_instance(C, X, "v2-py311")
        for kw in ({}, self.SECOND):
            self.check(q, lambda st: O.activate(C, st, X, "v2-py311", ts=TS), **kw)

    ROLLBACK = {**SECOND, "current": "v2-py311", "previous": {"20261101T000000Z": "v1-py311"}}

    def test_rollback(self):
        q = O.probe_instance(C, X, None)
        self.check(q, lambda st: O.rollback(C, st, X, ts=TS), **self.ROLLBACK)
        self.check(q, lambda st: O.rollback(C, st, X, with_restore=True, ts=TS), **self.ROLLBACK)

    def test_snapshot_and_restore(self):
        q = O.probe_instance(C, X, None)
        self.check(q, lambda st: O.snapshot(C, st, X, stop=True, ts=TS), **self.SECOND)
        self.check(q, lambda st: O.restore(C, st, X, "20261101T000000Z-pre-v1-py311", relink=True, ts=TS),
                   **self.SECOND)

    def test_install(self):
        built = InstallTest().build()
        q = O.probe_install(C)
        for rid in ("v1-py311", "v3-py311"):                     # overwrite a linked release / a new one
            self.check(q, lambda st: O.install(C, st, built, overwrite=True, release_id=rid,
                                               sha="b" * 40, dirty=False, ts=TS), **self.SECOND)

    def test_cleanup(self):
        many = {**self.SECOND, "releases": ("v1-py311", "v2-py311", "v3-py311", "v4-py311", "v5-py311")}
        self.check(O.probe_cleanup(C), lambda st: O.cleanup(C, st), **many)

    def test_a_missing_query_is_caught(self):
        q = [x for x in O.probe_instance(C, X, None) if not isinstance(x, P.Units)]
        with self.assertRaises(AssertionError):
            self.check(q, lambda st: O.rollback(C, st, X, ts=TS), **self.ROLLBACK)


class StageTimestampTest(unittest.TestCase):
    def test_one_timestamp_per_stage(self):
        """Script name, snapshot id and previous-release link share the stage's timestamp."""
        from sepideploy import cli
        seen = {}

        def plan(st, built, ts):
            seen["plan"] = ts
            return O.activate(C, st, X, "v2-py311", ts=ts)

        class FakeTransport:
            host = "fake-host"

            def probe(self, text):
                return probe_output(current="v1-py311", units_file=[MAIN],
                                    unit_states={MAIN: ("enabled", "active")})

            def upload_command(self, src, dst):
                raise AssertionError("no uploads expected")

        ctx = cli.Context(C, FakeTransport(), dry_run=True, yes=True)
        stage = cli.Stage("activate", X, QUERIES, plan)
        with contextlib.redirect_stdout(io.StringIO()):
            result = cli.run_stage(ctx, stage)      # dry run: nothing is uploaded or run
        ts = seen["plan"]
        self.assertTrue(cli.script_name(stage, ts).startswith(ts))
        self.assertEqual(of(result, A.TakeSnapshot)[0].id, f"{ts}-pre-v2-py311")
        self.assertEqual(of(result, A.SwitchRelease)[0].timestamp, ts)


class PathsTest(unittest.TestCase):
    def test_paths_outside_roots_are_found(self):
        plan = A.Plan([A.Delete(("/home/someone/data",), "a path outside the roots")])
        self.assertEqual(len(O.invariant_violations(C, plan)), 1)


class FactsTest(unittest.TestCase):
    def test_activate_facts(self):
        from sepideploy.report import facts
        st = state(current="v1-py311", previous={"20261101T101500Z": "v0-py311"},
                   units_file=[MAIN, MAIL_TIMER], databases=[PG_DB], server_block=True, include=True, tls=True,
                   unit_states={MAIN: ("enabled", "active"), MAIL_TIMER: ("disabled", "inactive")})
        from sepideploy.cli import ACTIVATE_FACTS
        found = facts(C, st, ACTIVATE_FACTS, X, "v2-py311")
        self.assertFalse(any(f.problem for f in found))
        f = {f.label: f.text for f in found}
        self.assertIn("running v1-py311 since 1 Nov 2026 10:15 UTC", f["release"])
        self.assertEqual(f["units"], "site active · send_mail timer off (disabled)")
        self.assertIn("myapp_staging", f["databases"])
        self.assertIn("login as myapp_staging ok", f["databases"])
        self.assertEqual(f["django"], "check ok; 1 migration pending")
        self.assertIn("includes sepideploy's config", f["nginx"])

    def test_django_fact_of_a_release_not_installed(self):
        from sepideploy.report import facts
        (f,) = facts(C, state(manage=False, releases=("v1-py311",)), ("django",), X, "v2-py311")
        self.assertEqual((f.text, f.problem), ("unknown: v2-py311 is not installed", True))
        (f,) = facts(C, state(manage=False), ("django",), X, "v2-py311")
        self.assertEqual(f.text, "no manage in v2-py311 (not a Django app)")

    def test_failed_logins_are_reported(self):
        from sepideploy.report import facts
        for kw, text in (({"login": "2"}, "login FAILED"), ({"login": None}, "no pgpass")):
            (f,) = facts(C, state(databases=[PG_DB], **kw), ("databases",), X)
            self.assertIn(f"myapp_staging: {text} (as myapp_staging)", f.text)
            self.assertTrue(f.problem)


class CommandLineTest(unittest.TestCase):
    def test_instance_required_except_app_wide(self):
        from sepideploy import cli
        p = cli.parser()
        for argv in (["prepare"], ["activate", "--release", "v2"], ["restore-snapshot", "S"], ["restart"]):
            with self.assertRaises(SystemExit), contextlib.redirect_stderr(io.StringIO()):
                p.parse_args(argv)
        for argv in (["build"], ["install"], ["cleanup"]):
            self.assertFalse(hasattr(p.parse_args(argv), "instance"))
        self.assertIsNone(p.parse_args(["status"]).instance)

    def test_status_without_instance_asks_about_none(self):
        from sepideploy import cli
        seen = []

        class Fake:
            host = "fake"

            def probe(self, text):
                seen.append(text)
                return probe_output(releases=("v1-py311",))

        args = cli.parser().parse_args(["status"])
        with contextlib.redirect_stdout(io.StringIO()) as out, contextlib.redirect_stderr(io.StringIO()):
            cli.cmd_status(cli.Context(C, Fake(), False, False), C.app_name, args)
        self.assertNotIn(f"printf '%s\\n' {C.app_name};", seen[0])   # no extra instance "myapp"
        self.assertNotIn(f"instance {C.app_name}:", out.getvalue())

    def test_every_command_and_option_has_help(self):
        from sepideploy import cli
        p = cli.parser()
        sub = next(a for a in p._actions if isinstance(a, argparse._SubParsersAction))
        self.assertEqual(set(sub.choices), set(cli.COMMANDS))
        for name, s in sub.choices.items():
            self.assertTrue(s.description, name)
            for a in s._actions:
                if not isinstance(a, argparse._HelpAction):
                    self.assertTrue(a.help, f"{name} {a.dest}")

    def test_dry_run_flags(self):
        from sepideploy import cli
        p = cli.parser()
        a = p.parse_args(["--dry-run", "prepare", "--instance", X])
        self.assertEqual((a.dry_run, a.script, a.command), (True, False, "prepare"))
        a = p.parse_args(["-n", "--script", "activate", "--release", "v2", "--instance", X])
        self.assertEqual((a.dry_run, a.script, a.command), (True, True, "activate"))
        self.assertEqual(p.parse_args(["prepare", "-i", X]).instance, X)

    def test_script_option_prints_both_scripts_with_headings(self):
        import contextlib
        import io
        from sepideploy import cli

        class Fake:
            host = "fake"

            def probe(self, text):
                return probe_output(current="v1-py311", units_file=[MAIN],
                                    unit_states={MAIN: ("enabled", "active")})

            def upload_command(self, src, dst):
                raise AssertionError

        out = io.StringIO()
        ctx = cli.Context(C, Fake(), dry_run=True, yes=True, show_script=True)
        with contextlib.redirect_stdout(out):
            cli.run_stage(ctx, cli.Stage("activate", X, QUERIES, lambda st, b, ts: O.activate(C, st, X, "v2-py311", ts=ts)))
        text = out.getvalue()
        order = ["◆ sepideploy v", "═\n[DRY RUN] activate: staging.example.org on fake\n",
                 "\nPROBE ─", "  • read python3's version and platform", "\nPROBE SCRIPT — runs now", "# sepideploy probe: read-only",
                 "\nPROBE RESULTS ─", "probed fake: ", "\nPLAN ─", "\nATTENTION ─", "\nSCRIPT ", "set -euo pipefail", "\n✔ DRY RUN — nothing"]
        positions = [text.index(t) for t in order]
        self.assertEqual(positions, sorted(positions))
        self.assertNotIn("\033[", text)                  # no color unless asked for

    def test_version_line_once_per_command(self):
        from sepideploy import cli

        class Fake:
            host = "fake"

            def probe(self, text):
                return probe_output(current="v1-py311", units_file=[MAIN],
                                    unit_states={MAIN: ("enabled", "active")})

        ctx = cli.Context(C, Fake(), dry_run=True, yes=True)
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            for n in (1, 2):
                cli.run_stage(ctx, cli.Stage("update", X, QUERIES,
                                             lambda st, b, ts: O.activate(C, st, X, "v2-py311", ts=ts),
                                             chapter=f"{n}/3 activate"))
        text = out.getvalue()
        self.assertEqual(text.count("◆ sepideploy v"), 1)
        self.assertTrue(text.startswith("◆ sepideploy v"))
        rule = "═" * 78
        self.assertIn(f"\n\n{rule}\n[DRY RUN] update: {X} (2/3 activate) on fake\n", text)
        self.assertEqual(text.count(rule), 2)               # one per chapter

    def test_stage_without_queries_does_not_probe(self):
        from sepideploy import cli

        class NoConnection:
            host = "never"

            def probe(self, text):
                raise AssertionError("probed although the stage has no queries")

        ctx = cli.Context(C, NoConnection(), dry_run=True, yes=True)
        cli.run_stage(ctx, cli.Stage("prepare", X, [], lambda st, b, ts: O.prepare(C, X)))


class ConfirmTest(unittest.TestCase):
    PLAN = A.Plan([A.RestoreSnapshot(X, "/var/local/django/beta/snapshots/S", ())])

    def run_confirm(self, answer=None, **ctx_kw):
        import contextlib
        import io
        from sepideploy import cli
        c = ctx_kw.pop("config", C)
        ctx = cli.Context(c, None, ctx_kw.get("dry_run", False), ctx_kw.get("yes", False),
                          show_script=ctx_kw.get("show_script", False))
        asked = []
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                cli.confirm(ctx, X, self.PLAN, ask=lambda p: asked.append(p) or answer)
                result = "ok"
            except cli.Aborted:
                result = "aborted"
        return result, out.getvalue(), asked

    def test_right_name_runs(self):
        result, out, asked = self.run_confirm(answer=X)
        self.assertEqual(result, "ok")
        self.assertIn("\nCONFIRM ─", out)
        self.assertIn("1 destructive action (! above).", out)
        self.assertEqual(asked, [f"  {X}: "])

    def test_names_the_scripts_it_covers(self):
        _, out, _ = self.run_confirm(dry_run=True, show_script=True)
        self.assertIn("1 destructive action (! above), and the script above; a real run asks", out)

    def run_confirm_each(self, answer, dry_run=False):
        from sepideploy import cli
        ctx = cli.Context(C, None, dry_run, False, confirm_each=True)
        asked, out = [], io.StringIO()
        with contextlib.redirect_stdout(out):
            try:
                cli.confirm(ctx, X, A.Plan([A.RestartInstance(X)]), ask=lambda p: asked.append(p) or answer,
                            chapter="2/3 activate")
                result = "ok"
            except cli.Aborted:
                result = "stopped"
        return result, out.getvalue(), asked

    def test_confirm_each_asks_for_yes(self):
        result, out, asked = self.run_confirm_each("yes")
        self.assertEqual((result, asked), ("ok", ["  yes: "]))
        self.assertIn("--confirm-each: run stage 2/3, as in the plan above?", out)
        result, out, _ = self.run_confirm_each("y")
        self.assertEqual(result, "stopped")
        self.assertIn("✘ STOPPED — this stage and the following ones did not run; earlier ones did", out)
        result, _, asked = self.run_confirm_each(None, dry_run=True)
        self.assertEqual((result, asked), ("ok", []))           # a dry run asks nothing

    def test_confirm_each_contradicts_yes(self):
        from sepideploy import cli
        with tempfile.TemporaryDirectory() as d:
            Path(d, "pyproject.toml").write_text('[project]\nname = "myapp"\n')
            with contextlib.redirect_stderr(io.StringIO()) as err:
                rc = cli.main(["--yes", "--project", d, "update", "-i", X, "--confirm-each"])
        self.assertEqual(rc, 2)
        self.assertIn("contradict", err.getvalue())

    def test_wrong_name_aborts(self):
        result, out, _ = self.run_confirm(answer="staging")
        self.assertEqual(result, "aborted")
        self.assertIn("✘ ABORTED — nothing was changed", out)

    def test_protected_refuses_without_asking(self):
        result, out, asked = self.run_confirm(answer=X, config=config(protected_instances=(X,)))
        self.assertEqual((result, asked), ("aborted", []))
        self.assertIn("is in protected_instances", out)

    def test_yes_and_dry_run_do_not_ask(self):
        for kw, text in (({"yes": True}, "confirmed by --yes"), ({"dry_run": True}, "a real run asks")):
            result, out, asked = self.run_confirm(**kw)
            self.assertEqual((result, asked), ("ok", []))
            self.assertIn(text, out)

    def test_no_section_without_destructive_actions(self):
        import contextlib
        import io
        from sepideploy import cli
        out = io.StringIO()
        with contextlib.redirect_stdout(out):
            cli.confirm(cli.Context(C, None, False, False), X, A.Plan([A.RestartInstance(X)]),
                        ask=lambda p: self.fail("asked"))
        self.assertEqual(out.getvalue(), "")


class FormatPlanTest(unittest.TestCase):
    def test_downtime_window_marks_and_notes(self):
        from sepideploy.report import PLAIN, format_attention, format_plan
        st = state(current="v1-py311", units_file=[MAIN], databases=[PG_DB], server_block=True,
                   snippet=True, include=False, unit_states={MAIN: ("enabled", "active")})
        plan = O.activate(C, st, X, "v2-py311", ts=TS)
        lines = format_plan(PLAIN, plan)
        self.assertEqual(lines[:2], ["", "PLAN " + "─" * 73])
        stop = next(i for i, l in enumerate(lines) if "stop instance" in l)
        start = next(i for i, l in enumerate(lines) if "start instance" in l)
        self.assertTrue(lines[stop].startswith("  ┌ ") and lines[start].startswith("  └ "))
        self.assertTrue(all(l.startswith("  │ ") for l in lines[stop + 1:start]))
        self.assertTrue(lines[2].startswith("  • "))
        self.assertIn("[runs app code]", next(l for l in lines if "migrate database" in l))
        self.assertIn("alerts.0012_x", lines[lines.index(next(l for l in lines if "migrate database" in l)) + 1])
        down = next(i for i, l in enumerate(lines) if "down for:" in l)
        self.assertTrue(lines[down].startswith("    down for: snapshot"))
        self.assertTrue(all(l.startswith("      ") for l in lines[start + 1:down]))   # start's details
        attention = format_attention(PLAIN, plan.notes)
        self.assertTrue(attention[2].startswith("  ▲ warning: "))

    def test_nothing_to_do(self):
        from sepideploy.report import PLAIN, format_plan
        plan = O.activate(C, state(current="v2-py311"), X, "v2-py311", ts=TS)
        self.assertEqual(format_plan(PLAIN, plan)[-1], f"  nothing to do: {X} already runs v2-py311")

    def test_destructive_mark(self):
        from sepideploy.report import PLAIN, format_plan
        lines = format_plan(PLAIN, A.Plan([A.Delete(("/usr/local/lib/django/myapp/releases/x",), "release x (unused)")]))
        self.assertTrue(lines[2].startswith("  ! delete release x"))
        self.assertIn("destroys data", lines[-1])

    def test_foreign_output_is_muted(self):
        from sepideploy.report import Report, Style
        out = io.StringIO()
        r = Report(Style(color=True), out=out)
        for line in ("• take snapshot (1 database, ≈1.4 MB)", "pg_dump: warning: x", "↺ undo: stop instance"):
            r.output(line)
        own, foreign, undo = out.getvalue().splitlines()
        self.assertIn(" • take snapshot", own)
        self.assertIn("\033[2mpg_dump: warning: x\033[0m", foreign)
        self.assertIn(" ↺ undo", undo)
        from sepideploy.local import LocalCommand
        seen = []

        class Console:
            command = staticmethod(lambda text: seen.append(("$", text)))
            foreign = staticmethod(lambda line: seen.append(("|", line)))

        LocalCommand(("printf", "a\\nb\\n")).run(Console())
        self.assertEqual(seen, [("$", "printf 'a\\nb\\n'"), ("|", "a"), ("|", "b")])

    def test_color_only_when_asked(self):
        from sepideploy.report import Style, format_plan, use_color
        plan = A.Plan([A.Delete(("/usr/local/lib/django/myapp/releases/x",), "release x (unused)")])
        colored = "\n".join(format_plan(Style(color=True), plan))
        self.assertIn("\033[1;31m!\033[0m", colored)
        self.assertEqual((use_color("always"), use_color("never")), (True, False))
        self.assertFalse(use_color("auto", io.StringIO()))


class PrepareFilesTest(unittest.TestCase):
    """Runs prepare's script in bash, with all roots in a temporary directory and sudo
    stubbed (chown and chgrp do nothing, everything else runs as the test user)."""

    def run_prepare(self, d: str) -> Config:
        c = config(env_secrets=("DJANGO_SECRET_KEY",),
                   **{k: f"{d}/{k}" for k in ("lib_root", "etc_root", "var_root", "log_root",
                                              "systemd_root", "nginx_root")})
        bin_dir = Path(d, "bin")
        bin_dir.mkdir(exist_ok=True)
        (bin_dir / "sudo").write_text('#!/bin/bash\ncase "$1" in chown|chgrp) exit 0;; esac\nexec "$@"\n')
        (bin_dir / "sudo").chmod(0o755)
        text = render.script([], O.prepare(c, X).actions, c)
        r = subprocess.run(["bash", "-c", text], capture_output=True, text=True,
                           env={"PATH": f"{bin_dir}:/usr/bin:/bin"})
        self.assertEqual(r.returncode, 0, r.stderr)
        return c

    def test_creates_missing_files_and_keeps_existing_ones(self):
        with tempfile.TemporaryDirectory() as d:
            etc = Path(d, "etc_root", X)
            etc.mkdir(parents=True)
            (etc / ".env").write_text("DJANGO_SECRET_KEY=admin's\n")
            (etc / ".env").chmod(0o644)
            c = self.run_prepare(d)
            self.assertEqual((etc / ".env").read_text(), "DJANGO_SECRET_KEY=admin's\n")   # kept
            self.assertEqual((etc / ".env").stat().st_mode & 0o777, 0o640)
            pgpass = Path(c.pgpass(X))
            self.assertIn("localhost:5432:<database>:<owner role>:<password>", pgpass.read_text())
            self.assertEqual(pgpass.stat().st_mode & 0o777, 0o600)
            pgpass.write_text("localhost:5432:db:owner:secret\n")
            self.run_prepare(d)                             # again: contents stay
            self.assertEqual(pgpass.read_text(), "localhost:5432:db:owner:secret\n")

    def test_existence_is_tested_as_root(self):
        text = "\n".join(A.PrepareConfigFiles(X).render(C))
        self.assertIn(f"sudo test -e /usr/local/etc/django/{X}/.env || sudo install -m 0640", text)

    def test_secrets_are_generated_on_the_server_once(self):
        with tempfile.TemporaryDirectory() as d:
            c = self.run_prepare(d)
            env = Path(c.env_file(X))
            lines = [l for l in env.read_text().splitlines() if l.startswith("DJANGO_SECRET_KEY=")]
            self.assertEqual(len(lines), 1)
            key = lines[0].split("=", 1)[1]
            self.assertGreaterEqual(len(key), 50)
            self.assertRegex(key, r"^[A-Za-z0-9_-]+$")
            self.assertNotIn(key, render.script([], O.prepare(c, X).actions, c))
            self.run_prepare(d)                             # again: the key stays
            self.assertEqual([l for l in env.read_text().splitlines() if l.startswith("DJANGO_SECRET_KEY=")],
                             lines)
        with tempfile.TemporaryDirectory() as d2:
            other = Path(self.run_prepare(d2).env_file(X)).read_text()
            self.assertNotIn(key, other)                     # every instance its own

    def test_prepare_plan_and_update(self):
        self.assertEqual([type(a).__name__ for a in O.prepare(C, X).actions],
                         ["PrepareDirectories", "PrepareConfigFiles"])
        c = config(env_secrets=("DJANGO_SECRET_KEY",))
        self.assertEqual(O.prepare(c, X).actions[-1].summary(),
                         "fill DJANGO_SECRET_KEY in .env with a random value, if it has none")
        with tempfile.TemporaryDirectory() as d:
            Path(d, "pyproject.toml").write_text('[project]\nname = "myapp"\n[tool.sepideploy]\n'
                                                 'env_secrets = ["DJANGO_SECRET_KEY", "not a name"]\n')
            with self.assertRaisesRegex(ConfigError, "not variable names: not a name"):
                load(d)

    def test_readable_pgpass_is_refused(self):
        st = state()
        st.pgpass_mode = "644"
        with self.assertRaisesRegex(O.Refused, "has mode 644, so libpq ignores it; run prepare"):
            O.activate(C, st, X, "v2-py311", ts=TS)
        self.assertEqual([O.pgpass_private(m) for m in ("600", "400", "640", "604")],
                         [True, True, False, False])


class LoginsQueryTest(unittest.TestCase):
    """Runs the Logins query in bash, with sudo and psql replaced by stubs."""

    PSQL = r"""#!/bin/bash
for a; do case "$prev" in -U) u=$a;; esac; prev=$a; done
[ "$u" = good ] || { echo "FATAL:  password authentication failed for user $u" >&2; exit 2; }
for a; do case "$prev" in -c) case "$a" in *size*) echo 4096;; *extname*) echo postgis;; esac;; esac; prev=$a; done
"""

    def run_query(self, pgpass: str | None) -> P.State:
        with tempfile.TemporaryDirectory() as d:
            c = config(etc_root=f"{d}/etc")
            bin_dir = Path(d, "bin")
            bin_dir.mkdir()
            (bin_dir / "sudo").write_text('#!/bin/bash\nexec "$@"\n')
            (bin_dir / "psql").write_text(self.PSQL)
            for f in bin_dir.iterdir():
                f.chmod(0o755)
            if pgpass is not None:
                Path(c.etc_dir(X)).mkdir(parents=True)
                Path(c.pgpass(X)).write_text(pgpass)
                Path(c.pgpass(X)).chmod(0o600)
            text = P.render_probe([P.Logins(X)], c)
            out = subprocess.run(["bash", "-c", text], capture_output=True, text=True,
                                 env={"PATH": f"{bin_dir}:/usr/bin:/bin"}).stdout
            return P.parse(out, [P.Logins(X)], c)

    def test_logs_in_with_each_line(self):
        st = self.run_query("# comment\nlocalhost:5432:app_db:good:secret\n"
                            "localhost:*:other_db:bad:wrong\n*:*:*:good:catch-all\n")
        self.assertEqual((st.pgpass, st.pgpass_mode), ("present", "600"))
        self.assertEqual(st.logins["app_db"], {"owner": "good", "port": "5432", "ok": True, "error": ""})
        self.assertEqual((st.db_sizes["app_db"], st.extensions["app_db"]), (4096, ["postgis"]))
        bad = st.logins["other_db"]
        self.assertEqual((bad["port"], bad["ok"]), ("5432", False))
        self.assertIn("password authentication failed", bad["error"])
        self.assertNotIn("other_db", st.db_sizes)
        self.assertNotIn("*", st.logins)                # a wildcard database names no database

    def test_missing_file(self):
        self.assertEqual(self.run_query(None).pgpass, "missing")


class BuildCommandTest(unittest.TestCase):
    def test_offline_build_needs_glibc(self):
        from sepideploy import cli
        args = cli.parser().parse_args(["build", "--python", "3.13"])
        out = io.StringIO()
        ctx = cli.Context(C, None, dry_run=False, yes=False)
        with contextlib.redirect_stdout(out), self.assertRaises(cli.Aborted):
            cli.cmd_build(ctx, C.app_name, args)
        self.assertIn("[LOCAL] build: myapp for Python 3.13/x86_64", out.getvalue())
        self.assertIn("✘ FAILED — offline build needs --python 3.X and --glibc 2.Y", out.getvalue())

    def test_target_options(self):
        from sepideploy.build import target_options
        opts = target_options("3", "13", "x86_64", "2.36")
        self.assertEqual(opts[:3], ["--only-binary=:all:", "--python-version", "313"])
        self.assertIn("manylinux_2_36_x86_64", opts)

    def test_incomplete_wheels_are_named(self):
        from sepideploy import build as B
        from sepideploy.local import LocalError

        def failing(self, console=None, echo=None):
            raise LocalError("command failed (1)",
                             "ERROR: Could not find a version that satisfies the requirement setuptools "
                             "(from django-cms) (from versions: none)\n"
                             "ERROR: No matching distribution found for setuptools\n")
        with tempfile.TemporaryDirectory() as d:
            (Path(d) / "django_cms-5.0.6-py3-none-any.whl").write_bytes(b"")
            orig = B.LocalCommand.run
            B.LocalCommand.run = failing
            try:
                with self.assertRaises(B.BuildError) as e:
                    B.check_complete("python3", Path(d), "myapp-1.0-py3-none-any.whl", [], Path(d))
            finally:
                B.LocalCommand.run = orig
        self.assertIn("setuptools (required by django-cms) is not pinned", str(e.exception))
        self.assertIn("allow-unsafe = true", str(e.exception))


class UrlRequirementsTest(unittest.TestCase):
    """A dependency that requires another one by URL (django-shop → django-angular)."""

    def wheel(self, d: str, name: str, *requires: str) -> Path:
        import zipfile
        p = Path(d) / f"{name}-1.0-py3-none-any.whl"
        info = f"{name}-1.0.dist-info"
        with zipfile.ZipFile(p, "w") as z:
            z.writestr(f"{info}/METADATA", f"Metadata-Version: 2.1\nName: {name}\nVersion: 1.0\n" +
                       "".join(f"Requires-Dist: {r}\n" for r in requires) + "\nSee foo @ https://x\n")
            z.writestr(f"{info}/WHEEL", "Wheel-Version: 1.0\nRoot-Is-Purelib: true\nTag: py3-none-any\n")
            z.writestr(f"{info}/RECORD", "")
        return p

    def test_urls_are_reduced_to_names(self):
        import zipfile
        from sepideploy.build import without_urls
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as e:
            w = self.wheel(d, "shop", 'angular @ git+https://example.org/a ; python_version > "3"', "six>=1")
            without_urls(w, Path(e) / w.name)
            text = zipfile.ZipFile(Path(e) / w.name).read("shop-1.0.dist-info/METADATA").decode()
            self.assertIn('Requires-Dist: angular ; python_version > "3"\nRequires-Dist: six>=1\n', text)
            plain = self.wheel(d, "plain", "six>=1")
            without_urls(plain, Path(e) / plain.name)
            self.assertTrue((Path(e) / plain.name).is_symlink())

    def test_resolves_with_the_wheel_or_names_it_missing(self):
        import sys
        from sepideploy import build as B
        if subprocess.run([sys.executable, "-m", "pip", "--version"], capture_output=True).returncode:
            self.skipTest("no pip")
        with tempfile.TemporaryDirectory() as d:
            self.wheel(d, "shop", "angular @ git+https://example.org/a")
            with self.assertRaisesRegex(B.BuildError, "angular .*is not pinned"):
                B.check_complete(sys.executable, Path(d), "app.whl", [], Path(d))
            self.wheel(d, "angular")
            B.check_complete(sys.executable, Path(d), "app.whl", [], Path(d))


class WithoutWheelTest(unittest.TestCase):
    OUTPUT = ("ERROR: Ignored the following yanked versions: 2.0b1, 2.0.0, 2.0.1\n"
              "ERROR: Could not find a version that satisfies the requirement svglib==1.5.1 "
              "(from versions: 0.9.0b0, 1.6.0, 2.0.2)\n"
              "ERROR: No matching distribution found for svglib==1.5.1\n")

    def test_names_the_pending_requirement(self):
        from sepideploy.build import without_wheel
        pending = ["django==6.0.2", "svglib==1.5.1", "tinycss2==1.4.0"]
        self.assertEqual(without_wheel(self.OUTPUT, pending), "svglib==1.5.1")

    def test_other_failures_are_not_guessed(self):
        from sepideploy.build import without_wheel
        self.assertIsNone(without_wheel("ERROR: THESE PACKAGES DO NOT MATCH THE HASHES", ["svglib==1.5.1"]))
        self.assertIsNone(without_wheel(self.OUTPUT, ["django==6.0.2"]))

    def test_not_pure_says_what_to_do(self):
        from sepideploy.build import not_pure_message
        text = not_pure_message("lxml-5.0-cp314-cp314-linux_x86_64.whl", "lxml==5.0", "3.11", "x86_64")
        self.assertIn("pin a version of lxml that publishes a wheel for cp311/x86_64", text)
        self.assertIn("venv on Python 3.11", text)

    def test_names_are_normalized(self):
        from sepideploy.build import requirement_name
        self.assertEqual(requirement_name('Foo_Bar.baz[x]==1.0 ; python_version > "3"'), "foo-bar-baz")


class RenderTest(unittest.TestCase):
    def test_sh(self):
        self.assertEqual(render.sh(["ls", "a b"]), "sudo ls 'a b'")
        self.assertEqual(render.sh(["x"], user=None), "x")
        self.assertEqual(render.sh(["x"], user="www-data", env={"A": "1"}), "sudo -u www-data env A=1 x")

    def test_write_file_heredoc(self):
        lines = render.write_file("/etc/x", "a $HOME `b`\nSEPIDEPLOY_EOF\n")
        text = "\n".join(lines)
        self.assertIn("<<'SEPIDEPLOY_EOF_'", text)
        self.assertTrue(bash_syntax_ok(text))

    def test_double_quoted(self):
        word = render.double_quoted('a "b" $x `y` \\')
        out = subprocess.run(["bash", "-c", f"printf %s {word}"], capture_output=True, text=True).stdout
        self.assertEqual(out, 'a "b" $x `y` \\')

    def test_preflight_finds_sbin_commands_like_sudo_does(self):
        """nginx in /usr/sbin: not on the ssh user's PATH, but on sudo's secure_path."""
        with tempfile.TemporaryDirectory() as d:
            sbin, bin_dir = Path(d, "sbin"), Path(d, "bin")
            sbin.mkdir()
            bin_dir.mkdir()
            (sbin / "nginx").write_text("#!/bin/sh\n")
            (bin_dir / "sudo").write_text(f'#!/bin/sh\nPATH="{sbin}:$PATH" exec "$@"\n')
            for f in (sbin / "nginx", bin_dir / "sudo"):
                f.chmod(0o755)
            check = render.preflight([A.NginxConfig(X, "r", "", False, False)], C)
            r = subprocess.run(["bash", "-c", "\n".join(check)], capture_output=True, text=True,
                               env={"PATH": f"{bin_dir}:/usr/bin:/bin"})
            self.assertEqual((r.returncode, r.stderr), (0, ""))

    def test_trap_stack(self):
        acts = [A.StopInstance(X, (MAIN,)), A.SwitchRelease(X, "a", "b", TS), A.StartInstance(X, (MAIN,))]
        text = render.script([], acts, C)
        trap = text.index("trap '")
        self.assertLess(trap, text.index("# switch release"))
        self.assertIn("↺ undo: stop instance", text[trap:text.index("\n", trap)])
        self.assertIn("sudo systemctl start", text[trap:text.index("\n", trap)])
        between = text[text.index("# switch release"):text.index("# start instance")]
        self.assertIn("trap - EXIT", between)             # cleared before the planned start


if __name__ == "__main__":
    unittest.main()
