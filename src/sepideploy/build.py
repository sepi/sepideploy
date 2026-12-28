"""Local part of an install (3.2): release id and build. Runs only on the developer's machine."""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import sys
import tempfile
import zipfile
from dataclasses import dataclass
from pathlib import Path

from .config import Config
from .local import PLAIN_CONSOLE, LocalCommand, LocalError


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
    local: tuple[str, ...] = ()     # requirements built locally (git, or no wheel for the server)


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


def _run(cmd: list[str], cwd: Path, console=None) -> None:
    try:
        LocalCommand(tuple(cmd), str(cwd)).run(console)
    except LocalError as e:
        raise BuildError(str(e)) from None


def requirement_name(req: str) -> str:
    """`Foo_Bar[x]==1.0 ; python_version>"3"` → `foo-bar` (PEP 503 normalized)."""
    return re.sub(r"[-_.]+", "-", re.split(r"[\s\[=<>!~;@]", req.strip(), maxsplit=1)[0]).lower()


def without_wheel(output: str, pending: list[str]) -> str | None:
    """The requirement that pip found no wheel for ("No matching distribution found for X")."""
    m = re.search(r"No matching distribution found for (\S+)", output)
    if not m:
        return None
    name = requirement_name(m.group(1))
    return next((r for r in pending if requirement_name(r) == name), None)


def target_options(major: str, minor: str, machine: str, glibc: str) -> list[str]:
    """pip's options for the server's Python and platform (wheels only)."""
    opts = ["--only-binary=:all:", "--python-version", f"{major}{minor}", "--implementation", "cp",
            "--abi", f"cp{major}{minor}", "--abi", "abi3", "--abi", "none"]
    for p in manylinux_platforms(machine, glibc):
        opts += ["--platform", p]
    return opts


DIRECT_RE = re.compile(rb"^(Requires-Dist: [^@;\r\n]+?) @ [^\s;]+", re.M)


def without_urls(wheel: Path, dest: Path) -> None:
    """The wheel at `dest`, with direct references among its requirements (`foo @ git+https://…`)
    reduced to their names. pip never accepts another source for such a requirement, not even
    the wheel built from that URL."""
    if not zipfile.is_zipfile(wheel):       # pip will say what is wrong with it
        dest.symlink_to(wheel.resolve())
        return
    with zipfile.ZipFile(wheel) as z:
        metadata = next((n for n in z.namelist() if re.fullmatch(r"[^/]+\.dist-info/METADATA", n)), None)
        text = z.read(metadata) if metadata else b""
        if not DIRECT_RE.search(text.split(b"\n\n", 1)[0]):
            dest.symlink_to(wheel.resolve())
            return
        with zipfile.ZipFile(dest, "w", zipfile.ZIP_DEFLATED) as out:
            for item in z.infolist():
                out.writestr(item, DIRECT_RE.sub(rb"\1", text) if item.filename == metadata else z.read(item))


def check_complete(py: str, out: Path, app_wheel: str, target: list[str], workdir: Path,
                   console=None) -> None:
    """The dependency wheels must satisfy each other's requirements for the server (3.2).

    pip resolves them for the server's Python and platform against only these
    wheels, without installing anything. The app wheel is left out: its
    requirements are the entries of requirements.txt, each already a wheel here,
    and may be direct URLs that pip would fetch. Direct URLs among the
    dependencies' own requirements are checked by name only.
    """
    wheels = sorted(p for p in out.glob("*.whl") if p.name != app_wheel)
    if not wheels:
        return
    with tempfile.TemporaryDirectory(prefix="sepideploy-") as tmp:
        for w in wheels:
            without_urls(w, Path(tmp) / w.name)
        _check_resolves(py, Path(tmp), target, workdir, console)


def _check_resolves(py: str, out: Path, target: list[str], workdir: Path, console) -> None:
    deps = sorted(str(p) for p in out.glob("*.whl"))
    cmd = [py, "-m", "pip", "install", "--dry-run", "--ignore-installed", "--no-index",
           "--find-links", str(out), "--disable-pip-version-check", "-q", *target, *deps]
    try:
        LocalCommand(tuple(cmd), str(workdir)).run(console, echo=lambda text: (console or PLAIN_CONSOLE).command(
            "pip install --dry-run … (do the wheels satisfy each other's requirements?)"))
    except LocalError as e:
        m = re.search(r"No matching distribution found for (\S+)", e.output)
        if not m:
            raise BuildError(f"the collected wheels do not resolve for the server:\n{e.output.strip()}") from None
        req = re.search(r"requirement \S+ \(from ([^)]+)\)", e.output)
        by = f" (required by {req.group(1)})" if req else ""
        raise BuildError(f"{m.group(1)}{by} is not pinned in requirements.txt, so the release would lack it.\n"
                         f"  Add it to requirements.in, or, for setuptools or pip, let pip-compile pin them "
                         f"(allow-unsafe = true under [tool.pip-tools] in pyproject.toml).") from None


def not_pure_message(wheel: str, req: str, python: str, machine: str) -> str:
    """Case 3 of 3.2: a package without a wheel for the server that compiles code."""
    tag = f"cp{python.replace('.', '')}/{machine}"
    local = f"{sys.version_info[0]}.{sys.version_info[1]}"
    return (f"{wheel} was built locally but is not pure Python, so it runs only here "
            f"(Python {local}), not on the server ({tag}).\n"
            f"  Either pin a version of {requirement_name(req)} that publishes a wheel for {tag} "
            f"(or one of the packages requiring it, if that is what pins it),\n"
            f"  or run sepideploy from a venv on Python {python}, so that the local build is for "
            f"the server's Python (e.g. `uv venv --python {python}`).")


def local_release_dir(c: Config, release: str) -> Path:
    """dist/releases/<id> of the project, absolute: with --ref the build's commands run
    in a temporary worktree, where a relative path would point into that worktree."""
    return (Path(c.project_dir) / "dist" / "releases" / release).resolve()


def build(c: Config, rid: ReleaseId, server: tuple[str, str, str, str], workdir: Path,
          console=None) -> Build:
    """The build (3.2); `console` shows its commands and, muted, their output (4.7)."""
    major, minor, machine, glibc = server
    out = local_release_dir(c, rid.id)
    if out.exists():
        shutil.rmtree(out)
    out.mkdir(parents=True)
    py = sys.executable
    if (workdir / c.app_name / "manage.py").exists():
        _run([py, f"{c.app_name}/manage.py", "collectstatic", "--no-input"], workdir, console)
    shutil.rmtree(workdir / "build", ignore_errors=True)
    _run([py, "-m", "pip", "wheel", "--no-deps", ".", "-w", str(out)], workdir, console)
    app_wheels = sorted(p.name for p in out.glob("*.whl"))
    if len(app_wheels) != 1:
        raise BuildError(f"expected one app wheel, found {app_wheels}")
    version = app_wheels[0].split("-")[1]

    index, direct = split_requirements((workdir / "requirements.txt").read_text())
    pending, local = list(index), []
    target = target_options(major, minor, machine, glibc)
    cmd = [py, "-m", "pip", "download", "--no-deps", *target]
    reqs = out / "requirements-index.txt"
    while pending:
        # Wheels for the server; a package without one is built locally instead (3.2).
        reqs.write_text("\n".join(pending) + "\n")
        try:
            LocalCommand(tuple([*cmd, *c.extra_pip_args, "-r", str(reqs), "-d", str(out)]),
                         str(workdir)).run(console)
            break
        except LocalError as e:
            req = without_wheel(e.output, pending)
            if req is None:
                raise BuildError(str(e)) from None
            (console or PLAIN_CONSOLE).line(f"{req} has no wheel for cp{major}{minor}/{machine}: "
                                            "building it locally")
            pending.remove(req)
            local.append(req)
    reqs.unlink(missing_ok=True)
    for req in local + direct:
        before = {p.name for p in out.glob("*.whl")}
        _run([py, "-m", "pip", "wheel", "--no-deps", *c.extra_pip_args, req, "-w", str(out)], workdir, console)
        new = sorted({p.name for p in out.glob("*.whl")} - before)
        for w in new:
            if not w.endswith("-none-any.whl"):
                raise BuildError(not_pure_message(w, req, f"{major}.{minor}", machine))

    check_complete(py, out, app_wheels[0], target, workdir, console)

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
    return Build(rid, out, wheels, version, size, nginx.exists(), tuple(units), tuple(local + direct))
