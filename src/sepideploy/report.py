"""What the user sees before a stage runs: the facts the plan rests on, and the plan."""

from __future__ import annotations

from . import actions as A
from . import probe as P
from .operations import pending_migrations
from .config import Config

# The areas of facts each command shows.
AREAS = {
    "activate": ("release", "units", "databases", "snapshots", "disk", "nginx", "django"),
    "update": ("release", "units", "databases", "snapshots", "disk", "nginx", "django"),
    "rollback": ("release", "units", "snapshots"),
    "snapshot": ("databases", "snapshots", "disk"),
    "restore": ("release", "units", "databases", "snapshots", "disk"),
    "install": ("python", "releases"),
    "cleanup": ("releases", "snapshots", "incoming"),
    "upload-snapshot": ("snapshots",),
}


when = A.when


def unit_name(c: Config, instance: str, unit: str) -> str:
    """`myapp@x.service` → `site`, `myapp-sync@x.timer` → `sync timer`, `myapp-sync@x.service` → `sync job`."""
    if unit == c.main_unit(instance):
        return "site"
    job = unit.split("@", 1)[0].removeprefix(f"{c.app_name}-")
    return f"{job} timer" if unit.endswith(".timer") else f"{job} job"


def unit_state(u: P.Unit) -> str:
    if u.active == "active":
        return "active"
    if u.enabled in ("disabled", "masked"):
        return f"off ({u.enabled})"
    return u.active or "not installed"


def facts(c: Config, st: P.State, command: str, x: str, release: str | None = None) -> list[tuple[str, str]]:
    areas = AREAS.get(command, ())
    inst = st.instance(x)
    out: list[tuple[str, str]] = []
    if "python" in areas:
        out.append(("python", f"{st.python_version} on {st.python[2]}" if st.python else "python3 not found"))
    if "release" in areas:
        if inst.current:
            since = f" since {when(max(inst.previous))}" if inst.previous else ""
            text = f"running {inst.current}{since}"
        else:
            text = "no release yet (first activation)"
        rec = st.releases.get(release) if release else None
        if rec:
            text += f"; {release} installed {when(rec.get('installed'))}"
        out.append(("release", text))
    if "releases" in areas:
        complete = sorted(r for r, rec in st.releases.items() if rec)
        incomplete = sorted(r for r, rec in st.releases.items() if rec is None)
        users = {i.current for i in st.instances.values() if i.current}
        text = f"{len(complete)} installed, {len(users & set(complete))} in use"
        if incomplete:
            text += f"; incomplete: {', '.join(incomplete)}"
        out.append(("releases", text))
    if "units" in areas:
        names = inst.units or [c.main_unit(x)]
        found = [n for n in names if st.unit(n).enabled or st.unit(n).active]
        text = " · ".join(f"{unit_name(c, x, n)} {unit_state(st.unit(n))}" for n in found)
        out.append(("units", text or "none found"))
    if "databases" in areas:
        dbs = [d for d in (inst.databases or []) if d.get("engine") == "postgresql"]
        if not dbs and "databases" in st.manage:
            dbs = _settings_databases(st)
        parts = []
        for d in dbs:
            exts = ", ".join(st.extensions.get(d["name"], [])) or "no extensions"
            owner = "exists" if d.get("owner") in st.roles else "MISSING"
            parts.append(f"{d['name']}: {A.human(st.db_sizes.get(d['name'], 0))}, {exts}, owner {d.get('owner')} {owner}")
        if not st.roles:
            parts.append("PostgreSQL roles could not be read")
        out.append(("databases", " · ".join(parts) or "none"))
    if "snapshots" in areas:
        snaps = sorted(inst.snapshots)
        out.append(("snapshots", f"{len(snaps)}" + (f" (newest {when(snaps[-1])})" if snaps else "")))
    if "disk" in areas and c.var_root in st.df:
        out.append(("disk", f"{A.human(st.df[c.var_root])} free on {c.var_root}"))
    if "nginx" in areas:
        if not inst.server_block:
            text = "no server block yet (created on activation)"
        elif inst.include:
            text = "server block present, includes sepideploy's config"
        else:
            text = "server block present, but it does NOT include sepideploy's config"
        out.append(("nginx", text))
    if "django" in areas and "check" in st.manage:
        rc, _ = st.manage["check"]
        pending = pending_migrations(st)
        out.append(("django", f"check {'ok' if rc == 0 else 'FAILED'}; "
                              f"{len(pending)} migration{'' if len(pending) == 1 else 's'} pending"))
    if "incoming" in areas:
        out.append(("incoming", f"{len(st.incoming)} leftovers"))
    return out


def _settings_databases(st: P.State) -> list[dict]:
    import json
    line = next((l for l in reversed(st.manage["databases"][1].splitlines()) if l.strip().startswith("{")), "")
    try:
        return [{"name": d["NAME"], "owner": d["USER"]} for d in json.loads(line).values()
                if "postg" in d.get("ENGINE", "")]
    except (ValueError, KeyError):
        return []


def format_probe(probed: str, found: list[tuple[str, str]]) -> list[str]:
    """The probe section: where and how long, then the facts the plan rests on."""
    width = max((len(label) for label, _ in found), default=0)
    return [f"  probe: {probed}"] + [f"    {label:<{width}}  {text}" for label, text in found]


def format_plan(plan: A.Plan, dry_run: bool = False) -> list[str]:
    """The plan as shown before it runs: actions, the downtime window, then the notes.

    •  an action           !  a destructive action
    ┌ │ └  stop to start: the instance is down, nginx shows the maintenance page
    """
    lines, down = ["  DRY RUN plan" if dry_run else "  plan"], False
    for a in plan.actions:
        mark = "!" if a.destructive else "•"
        if isinstance(a, A.StopInstance):
            prefix, down = "┌ ", True
        elif isinstance(a, A.StartInstance) and down:
            prefix, down = "└ ", False
        else:
            prefix = ("│ " if down else "") + mark + " "
        tag = "  [runs app code]" if a.runs_app_code else ""
        lines.append(f"    {prefix}{a.summary()}{tag}")
    if plan.destructive:
        lines.append("    (! destroys data that no snapshot of this plan keeps)")
    if not plan.actions:
        lines.append("    nothing to do")
    if plan.notes:
        lines += ["", "  notes"] + [f"    - {n}" for n in plan.notes]
    return lines
