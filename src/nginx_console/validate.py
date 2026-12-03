"""Validation shared by the console and mirrored by the helper (tests/vectors/names.json).

The console adds two policies the helper deliberately does not have: names must sit
under one of `allowed_suffixes`, and the upstream must be one of `upstream_hosts`.
"""
from __future__ import annotations

import hashlib
import json
import re
import shlex
from dataclasses import dataclass, field

from .config import Config

NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,63}$")
BODY_RE = re.compile(r"^[1-9][0-9]{0,5}[kKmMgG]?$")
MAX_NAMES = 25


def split_command(raw: str) -> list[str]:
    """A configured command, possibly with arguments (development runs the helper
    through an interpreter). posix=False keeps Windows paths intact."""
    parts = shlex.split(raw, posix=False)
    return [p[1:-1] if len(p) > 1 and p[0] == p[-1] and p[0] in "\"'" else p for p in parts]


class Invalid(ValueError):
    def __init__(self, field_name: str, message: str) -> None:
        super().__init__(message)
        self.field = field_name
        self.message = message


def normalise_names(raw: list[str] | str) -> list[str]:
    """One name per line or comma separated, lowercased, de-duplicated, order kept."""
    if isinstance(raw, str):
        parts: list[str] = []
        for line in raw.replace(",", "\n").splitlines():
            parts.extend(line.split())
    else:
        parts = list(raw)
    seen: list[str] = []
    for value in parts:
        name = value.strip().lower().rstrip(".")
        if name and name not in seen:
            seen.append(name)
    return seen


def check_name(name: str, config: Config) -> str:
    if not name or len(name) > 253 or name.startswith("-"):
        raise Invalid("names", "invalid domain: %r" % name)
    labels = name.split(".")
    if len(labels) < 2:
        raise Invalid("names", "invalid domain: %s" % name)
    if labels[-1].isdigit():
        raise Invalid("names", "invalid domain (numeric top label): %s" % name)
    for label in labels:
        if not NAME_RE.match(label):
            raise Invalid("names", "invalid domain: %s" % name)
    if config.allowed_suffixes:
        allowed = any(name == suffix or name.endswith("." + suffix)
                      for suffix in config.allowed_suffixes)
        if not allowed:
            raise Invalid("names", "%s is not under %s" % (
                name, ", ".join(config.allowed_suffixes)))
    return name


def check_names(raw: list[str] | str, config: Config) -> list[str]:
    names = normalise_names(raw)
    if not names:
        raise Invalid("names", "at least one name is required")
    if len(names) > MAX_NAMES:
        raise Invalid("names", "at most %d names per site" % MAX_NAMES)
    return [check_name(name, config) for name in names]


def check_port(value: str | int, config: Config) -> int:
    text = str(value).strip()
    if not text.isdigit():
        raise Invalid("port", "port must be a number")
    port = int(text)
    if port < 1 or port > 65535:
        raise Invalid("port", "port must be between 1 and 65535")
    if port in config.deny_ports:
        raise Invalid("port", "port %d is reserved" % port)
    return port


def check_host(value: str, config: Config) -> str:
    if value not in config.upstream_values:
        raise Invalid("upstream_host", "upstream must be one of the configured hosts")
    if not HOST_RE.match(value):
        raise Invalid("upstream_host", "invalid upstream host")
    return value


def check_body(value: str) -> str:
    if not BODY_RE.match(value or ""):
        raise Invalid("max_body", "invalid size (for example 64m)")
    return value


@dataclass(frozen=True)
class ChangeRequest:
    action: str                      # add | add-names
    names: list[str]
    upstream_host: str | None = None
    port: int | None = None
    max_body: str | None = None
    site: str | None = None
    extra: dict = field(default_factory=dict, compare=False)

    def canonical(self) -> str:
        payload = {"action": self.action, "names": self.names}
        if self.action == "add":
            payload.update({"upstream_host": self.upstream_host, "port": self.port,
                            "max_body": self.max_body})
        else:
            payload.update({"site": self.site})
        return json.dumps(payload, sort_keys=True, separators=(",", ":"))

    def args_hash(self) -> str:
        return hashlib.sha256(self.canonical().encode()).hexdigest()

    def as_args(self) -> dict:
        payload = {"action": self.action, "names": self.names}
        if self.action == "add":
            payload.update({"upstream_host": self.upstream_host, "port": self.port,
                            "max_body": self.max_body})
        else:
            payload.update({"site": self.site})
        return payload


def build_add(names: list[str] | str, upstream_host: str, port: str | int,
              max_body: str, config: Config) -> ChangeRequest:
    return ChangeRequest(
        action="add",
        names=check_names(names, config),
        upstream_host=check_host(upstream_host, config),
        port=check_port(port, config),
        max_body=check_body(max_body),
    )


def build_add_names(site: str, names: list[str] | str, config: Config) -> ChangeRequest:
    primary = check_name(normalise_names([site])[0] if normalise_names([site]) else site, config)
    return ChangeRequest(action="add-names", names=check_names(names, config), site=primary)


def helper_argv(request: ChangeRequest, helper: str, *, dry_run: bool) -> list[str]:
    """The only place an argv for the helper is built."""
    cmd = split_command(helper)
    if request.action == "add":
        argv = cmd + ["add", request.names[0], str(request.port),
                "--host", str(request.upstream_host), "--max-body", str(request.max_body)]
        for name in request.names[1:]:
            argv += ["--alias", name]
    elif request.action == "add-names":
        argv = cmd + ["add-names", str(request.site)] + list(request.names)
    else:
        raise Invalid("action", "unknown action %r" % request.action)
    if dry_run:
        argv.append("--dry-run")
    argv.append("--json")
    return argv
