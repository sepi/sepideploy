"""Local part of an install (3.2): release id and build. Runs only on the developer's machine."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .local import LocalCommand, LocalError


class BuildError(Exception):
    pass


@dataclass(frozen=True)
class ReleaseId:
    id: str
    sha: str
    tag: str | None
    dirty: bool


def _git(args: list[str], cwd: Path) -> str:
    r = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True)
    if r.returncode != 0:
        raise BuildError(f"git {' '.join(args)}: {r.stderr.strip()}")
    return r.stdout.strip()


def compose_id(describe: str | None, short_sha: str, python_xy: str, dirty: bool) -> tuple[str, str | None]:
    """Release id from `git describe --tags --long --abbrev=12` output (2.2)."""
    suffix = f"-py{python_xy}"
    tag = None
    if describe:
        m = re.fullmatch(r"(.+)-(\d+)-g([0-9a-f]+)", describe)
        if not m:
            raise BuildError(f"cannot parse git describe output {describe!r}")
        tag, distance = m.group(1), int(m.group(2))
        if "/" in tag:
            raise BuildError(f"tag {tag!r} contains '/'")
        base = tag if distance == 0 else f"{tag}+g{short_sha}"
    else:
        base = f"g{short_sha}"
    return base + suffix + (".dirty" if dirty else ""), tag


def release_id(workdir: Path, python_xy: str, ref: str = "HEAD") -> ReleaseId:
    sha = _git(["rev-parse", f"{ref}^{{commit}}"], workdir)
    short = sha[:12]
    try:
        describe = _git(["describe", "--tags", "--long", "--abbrev=12", sha], workdir)
    except BuildError:
        describe = None
    dirty = ref == "HEAD" and bool(_git(["status", "--porcelain", "--untracked-files=no"], workdir))
    rid, tag = compose_id(describe, short, python_xy, dirty)
    return ReleaseId(rid, sha, tag, dirty)


@dataclass(frozen=True)
class Build:
    release: ReleaseId
    dir: Path
    wheels: tuple[str, ...]
    version: str
    size: int
    has_nginx: bool
    units: tuple[str, ...]


UNIT_RE = re.compile(r".+@\.(service|timer)")
PLACEHOLDER_RE = re.compile(r"@[A-Za-z_][A-Za-z0-9_]*@")


def unit_templates(c: Config, root: Path) -> list[str]:
    """The app's unit templates in the repository root; other `*@.service|timer` are refused."""
    found = sorted(p.name for p in root.iterdir() if UNIT_RE.fullmatch(p.name))
    ok = [n for n in found if n.startswith(f"{c.app_name}@.") or
          (n.startswith(f"{c.app_name}-") and "@." in n)]
    bad = sorted(set(found) - set(ok))
    if bad:
        raise BuildError(f"unit files not named {c.app_name}@.* or {c.app_name}-<job>@.*: {', '.join(bad)}")
    if f"{c.app_name}@.service" not in ok:
        raise BuildError(f"missing main service {c.app_name}@.service")
    return ok


def check_nginx(text: str) -> None:
    bad = sorted(set(PLACEHOLDER_RE.findall(text)) - {"@instance@"})
    if bad:
        raise BuildError(f"nginx.conf: unknown placeholders {', '.join(bad)}")


def manylinux_platforms(machine: str, glibc: str) -> list[str]:
    """Platform tags whose wheels run on the server (newest first)."""
    plats: list[str] = []
    m = re.fullmatch(r"2\.(\d+)", glibc or "")
    if m:
        for minor in range(int(m.group(1)), 16, -1):
            plats.append(f"manylinux_2_{minor}_{machine}")
    plats += [f"manylinux2014_{machine}", f"manylinux2010_{machine}", f"manylinux1_{machine}"]
    return plats


def split_requirements(text: str) -> tuple[list[str], list[str]]:
    """(index requirements, direct references such as git URLs)."""
    index, direct = [], []
    for raw in text.splitlines():
        line = raw.split(" #", 1)[0].strip()
        if not line or line.startswith("#") or line.startswith("-"):
            continue
        line = line.rstrip("\\").strip()
        (direct if " @ " in line or "://" in line else index).append(line)
    return index, direct


def _run(cmd: list[str], cwd: Path) -> None:
    try:
        LocalCommand(tuple(cmd), str(cwd)).run()
    except LocalError as e:
        raise BuildError(str(e)) from None


def build(c: Config, rid: ReleaseId, server: tuple[str, str, str, str], workdir: Path) -> Build:
    major, minor, machine, glibc = server
    out = Path(c.project_dir) / "dist" / "releases" / rid.id
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    py = sys.executable
    if (workdir / c.app_name / "manage.py").exists():
        _run([py, f"{c.app_name}/manage.py", "collectstatic", "--no-input"], workdir)
    shutil.rmtree(workdir / "build", ignore_errors=True)
    _run([py, "-m", "pip", "wheel", "--no-deps", ".", "-w", str(out)], workdir)
    app_wheels = sorted(p.name for p in out.glob("*.whl"))
    if len(app_wheels) != 1:
        raise BuildError(f"expected one app wheel, found {app_wheels}")
    version = app_wheels[0].split("-")[1]

    index, direct = split_requirements((workdir / "requirements.txt").read_text())
    if index:
        reqs = out / "requirements-index.txt"
        reqs.write_text("\n".join(index) + "\n")
        cmd = [py, "-m", "pip", "download", "--no-deps", "--only-binary=:all:",
               "--python-version", f"{major}{minor}", "--implementation", "cp",
               "--abi", f"cp{major}{minor}", "--abi", "abi3", "--abi", "none"]
        for p in manylinux_platforms(machine, glibc):
            cmd += ["--platform", p]
        cmd += [*c.extra_pip_args, "-r", str(reqs), "-d", str(out)]
        try:
            _run(cmd, workdir)
        except BuildError as e:
            raise BuildError(f"{e}\n  a pinned package has no wheel for cp{major}{minor}/{machine}; "
                             "pip's output above names it") from None
        reqs.unlink()
    for req in direct:
        before = {p.name for p in out.glob("*.whl")}
        _run([py, "-m", "pip", "wheel", "--no-deps", *c.extra_pip_args, req, "-w", str(out)], workdir)
        new = sorted({p.name for p in out.glob("*.whl")} - before)
        for w in new:
            if not w.endswith("-none-any.whl"):
                raise BuildError(f"{w} was built locally but is not pure Python")

    units_dir = out / "units"
    units_dir.mkdir()
    units = unit_templates(c, workdir)
    for u in units:
        shutil.copy2(workdir / u, units_dir / u)
    nginx = workdir / "nginx.conf"
    if nginx.exists():
        check_nginx(nginx.read_text())
        shutil.copy2(nginx, out / "nginx.conf")
    (out / "BUILD").write_text(json.dumps({"id": rid.id, "sha": rid.sha, "version": version}, indent=2) + "\n")
    wheels = tuple(sorted(p.name for p in out.glob("*.whl")))
    size = sum(p.stat().st_size for p in out.rglob("*") if p.is_file())
    return Build(rid, out, wheels, version, size, nginx.exists(), tuple(units))
