"""Configuration: `[tool.sepideploy]` in pyproject.toml, overridden by sepideploy.local.toml (5.3)."""

from __future__ import annotations

import re
import tomllib
from dataclasses import dataclass, field, fields
from pathlib import Path


class ConfigError(Exception):
    pass


@dataclass(frozen=True)
class Config:
    app_name: str
    install_host: str | None = None
    server_names: dict = field(default_factory=dict)   # instance -> nginx server_name, if not its name
    lib_root: str = "/usr/local/lib/django"
    etc_root: str = "/usr/local/etc/django"
    var_root: str = "/var/local/django"
    log_root: str = "/var/log/sepideploy"
    systemd_root: str = "/usr/local/lib/systemd/system"
    nginx_root: str = "/etc/nginx"
    var_dirs: tuple[str, ...] = ("db", "media")
    user: str = "www-data"
    manage_env: dict = field(default_factory=lambda: {"DJANGO_CONFIGURATION": "Prod"})
    keep_releases: int = 3
    keep_snapshots: int = 10
    protected_instances: tuple[str, ...] = ()
    extra_pip_args: tuple[str, ...] = ()
    env_secrets: tuple[str, ...] = ()   # .env variables prepare fills with a random value (3.1)
    https_proxy: str | None = None
    no_proxy: str | None = None
    project_dir: str = "."

    # Paths (2.1). All server paths derive from the six roots.
    @property
    def roots(self) -> tuple[str, ...]:
        return (self.lib_root, self.etc_root, self.var_root, self.log_root,
                self.systemd_root, self.nginx_root)

    @property
    def releases_dir(self) -> str:
        return f"{self.lib_root}/{self.app_name}/releases"

    def release_dir(self, release: str) -> str:
        return f"{self.releases_dir}/{release}"

    def incoming_dir(self, release: str) -> str:
        return f"{self.lib_root}/{self.app_name}/incoming/{release}"

    def instance_dir(self, instance: str) -> str:
        return f"{self.var_root}/{instance}"

    def etc_dir(self, instance: str) -> str:
        return f"{self.etc_root}/{instance}"

    def env_file(self, instance: str) -> str:
        return f"{self.etc_dir(instance)}/.env"

    def pgpass(self, instance: str) -> str:
        """The instance's database credentials, written by the admin (2.8)."""
        return f"{self.etc_dir(instance)}/pgpass"

    def snapshots_dir(self, instance: str) -> str:
        return f"{self.instance_dir(instance)}/snapshots"

    @property
    def log_dir(self) -> str:
        return f"{self.log_root}/{self.app_name}"

    def server_name(self, instance: str) -> str:
        """nginx `server_name` of a new server block: the instance's name (an FQDN by
        convention), unless `server_names` gives other or additional names."""
        return self.server_names.get(instance, instance)

    def main_unit(self, instance: str) -> str:
        return f"{self.app_name}@{instance}.service"

    def site_available(self, instance: str) -> str:
        return f"{self.nginx_root}/sites-available/{instance}"

    def site_enabled(self, instance: str) -> str:
        return f"{self.nginx_root}/sites-enabled/{instance}"

    def snippet(self, instance: str) -> str:
        return f"{self.nginx_root}/sepideploy/{instance}.conf"

    def manage_bin(self, release_dir: str) -> str:
        return f"{release_dir}/bin/{self.app_name}-manage"

    def manage_environment(self, instance: str) -> dict[str, str]:
        return {"DJANGO_INSTANCE": instance, **{k: str(v) for k, v in self.manage_env.items()}}


_TUPLE_KEYS = {"var_dirs", "protected_instances", "extra_pip_args", "env_secrets"}


def _read_toml(path: Path) -> dict:
    with path.open("rb") as f:
        return tomllib.load(f)


def load(project_dir: str | Path = ".") -> Config:
    project_dir = Path(project_dir)
    pyproject = project_dir / "pyproject.toml"
    if not pyproject.exists():
        raise ConfigError(f"{pyproject} not found")
    data = _read_toml(pyproject)
    values = dict(data.get("tool", {}).get("sepideploy", {}))
    local = project_dir / "sepideploy.local.toml"
    if local.exists():
        values.update(_read_toml(local))
    if "app_name" not in values:
        name = data.get("project", {}).get("name")
        if not name:
            raise ConfigError("app_name is not set and pyproject.toml has no [project] name")
        values["app_name"] = name
    known = {f.name for f in fields(Config)}
    unknown = set(values) - known
    if unknown:
        raise ConfigError(f"unknown configuration keys: {', '.join(sorted(unknown))}")
    for key in _TUPLE_KEYS & set(values):
        values[key] = tuple(values[key])
    bad = [n for n in values.get("env_secrets", ()) if not re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", n)]
    if bad:
        raise ConfigError(f"env_secrets: not variable names: {', '.join(bad)}")
    values["project_dir"] = str(project_dir)
    return Config(**values)
