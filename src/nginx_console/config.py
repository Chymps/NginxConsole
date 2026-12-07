"""Console configuration: the non-secret file plus systemd's credential directory.

`/etc/nginx-console/config.json` holds everything except secrets. In production the
two secrets (`secret.key`, `database_url`) arrive through `LoadCredential`, so they
are read from `$CREDENTIALS_DIRECTORY`. For local development the same values may be
given as files next to the config or as environment variables.
"""
from __future__ import annotations

import json
import os
from dataclasses import dataclass, field

DEFAULT_CONFIG = "/etc/nginx-console/config.json"


class ConfigError(RuntimeError):
    pass


@dataclass(frozen=True)
class Upstream:
    label: str
    value: str


@dataclass(frozen=True)
class Config:
    host_id: str
    hosts: list[str]
    base_url: str
    listen: str
    helper: str
    upstream_hosts: list[Upstream]
    allowed_suffixes: list[str]
    display_timezone: str
    deny_ports: list[int]
    snapshot_interval_s: int
    apply_timeout_s: int
    preview_timeout_s: int
    helper_sudo: bool = True
    secret_key: str = field(repr=False, default="")
    database_url: str = field(repr=False, default="")
    stepup_seconds: int = 20 * 60
    session_idle_s: int = 8 * 3600
    session_absolute_s: int = 24 * 3600
    app_version: str = "0.1.0"

    @property
    def upstream_values(self) -> list[str]:
        return [host.value for host in self.upstream_hosts]

    def hash_material(self) -> dict:
        """Everything that must be equal across hosts except host_id (drift detection).

        `base_url` is deliberately absent: each host is reached at its own address (and the rig's
        two hosts differ by port), so including it made every rig page report drift forever.
        """
        return {
            "hosts": self.hosts,
            "helper": self.helper,
            "upstream_hosts": [u.value for u in self.upstream_hosts],
            "allowed_suffixes": self.allowed_suffixes,
            "deny_ports": self.deny_ports,
            "display_timezone": self.display_timezone,
        }


def _credential(name: str) -> str | None:
    directory = os.environ.get("CREDENTIALS_DIRECTORY")
    if not directory:
        return None
    path = os.path.join(directory, name)
    if not os.path.isfile(path):
        return None
    with open(path, "r", encoding="utf-8") as handle:
        return handle.read().strip()


def _read_file_or_env(path: str, env_name: str) -> str:
    value = os.environ.get(env_name)
    if value:
        return value.strip()
    if os.path.isfile(path):
        with open(path, "r", encoding="utf-8") as handle:
            return handle.read().strip()
    return ""


def _bundle_version(raw: dict) -> str:
    """The version this tree was built from: the bundle's VERSION file, not a constant.

    A hard-coded `0.1.0` made the overview's "version drift" signal impossible to trigger; the
    bundle writes the git sha it was built from, which is what the hosts can actually differ on.
    """
    for value in (os.environ.get("NGINX_CONSOLE_VERSION"), str(raw.get("app_version") or "")):
        if value:
            return value.strip()
    for path in ("/opt/nginx-console/VERSION", "VERSION"):
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8") as handle:
                return handle.read().strip()
    return "0.1.0"


def load(path: str | None = None) -> Config:
    config_path = path or os.environ.get("NGINX_CONSOLE_CONFIG") or DEFAULT_CONFIG
    if not os.path.isfile(config_path):
        raise ConfigError("config file not found: %s" % config_path)
    with open(config_path, "r", encoding="utf-8") as handle:
        raw = json.load(handle)

    directory = os.path.dirname(config_path)
    secret_key = _credential("secret.key") or _read_file_or_env(
        os.path.join(directory, "secret.key"), "NGINX_CONSOLE_SECRET_KEY")
    database_url = _credential("database_url") or _read_file_or_env(
        os.path.join(directory, "database_url"), "NGINX_CONSOLE_DATABASE_URL")
    if not secret_key:
        raise ConfigError("secret.key not found (credential, %s/secret.key, or "
                          "NGINX_CONSOLE_SECRET_KEY)" % directory)
    if not database_url:
        # A development install may start without one and take it from /setup; the marker is
        # written by that installer only, so a production host still fails closed here.
        if not os.path.isfile(os.path.join(directory, "setup_allowed")):
            raise ConfigError("database_url not found (credential, %s/database_url, or "
                              "NGINX_CONSOLE_DATABASE_URL)" % directory)

    hosts = list(raw.get("hosts") or [])
    host_id = raw.get("host_id")
    if not host_id or host_id not in hosts:
        raise ConfigError("host_id %r must be one of hosts %r" % (host_id, hosts))

    return Config(
        host_id=host_id,
        hosts=hosts,
        base_url=str(raw.get("base_url", "")).rstrip("/"),
        listen=raw.get("listen", "127.0.0.1:9100"),
        helper=raw.get("helper", "/usr/local/sbin/nginx-add-proxy"),
        upstream_hosts=[Upstream(**item) for item in raw.get("upstream_hosts", [])],
        allowed_suffixes=[s.lower().lstrip(".") for s in raw.get("allowed_suffixes", [])],
        display_timezone=raw.get("display_timezone", "UTC"),
        deny_ports=[int(p) for p in raw.get("deny_ports", [])],
        snapshot_interval_s=int(raw.get("snapshot_interval_s", 300)),
        helper_sudo=bool(raw.get("helper_sudo", True)),
        apply_timeout_s=int(raw.get("apply_timeout_s", 900)),
        preview_timeout_s=int(raw.get("preview_timeout_s", 60)),
        secret_key=secret_key,
        database_url=database_url,
        app_version=_bundle_version(raw),
    )
