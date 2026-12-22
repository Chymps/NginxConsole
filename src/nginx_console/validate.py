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
# A site is the config file's basename: dots and hyphens are ordinary, slashes are not.
SITE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,199}$")
MAX_NAMES = 25

# Actions whose helper dry run checks the shared DNS prerequisite (registration + CNAME).
# The console performs that check once with the first host; every later host is told the check
# already passed, so it still verifies local credentials and the hook but does not repeat dig.
DNS_SHARED_ACTIONS = ("add", "add-names", "add-block", "issue-cert", "extract-block")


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


def check_site(value: str) -> str:
    """A site is a config file, not a domain — so `promocue.planckly.com.conf` is valid.

    Validating a site through `check_name` rejected any file still carrying the `.conf`
    suffix (the suffix rule fires: `promocue.planckly.com.conf` is not under `planckly.com`),
    which broke add-names and issue-cert on exactly the files the rename hint is about. The
    site is an opaque identifier the helper resolves (the block primary, one of its names,
    the file stem, or the stem without its last suffix); all the console must do is refuse
    anything that could escape the sites directory.
    """
    text = (value or "").strip()
    if not SITE_RE.match(text) or text.startswith("-") or ".." in text:
        raise Invalid("site", "invalid site name: %r" % value)
    return text


def check_archive(value: str) -> str:
    """A version to restore, named by the sha256 of its content.

    The console never restores by path: archive paths carry a per-host timestamp, so a path names
    one host's copy and restoring it would leave the other host serving a different file
    (VERIFY A2). The hash names the version; each host restores its own identical copy.
    """
    text = (value or "").strip().lower()
    if not re.fullmatch(r"[0-9a-f]{64}", text):
        raise Invalid("archive", "choose a version from the Previous versions list")
    return text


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
    # add | add-block | add-names | remove-names | issue-cert | edit-block | lift-shared
    # | extract-block | disable | enable | restore | register | register-adopt
    action: str
    names: list[str]
    upstream_host: str | None = None
    port: int | None = None
    max_body: str | None = None
    site: str | None = None          # the managed file to change
    block: str | None = None         # the server block to change
    archive: str | None = None       # restore: the archived file to copy back
    share: bool = False              # register: include the credentials so another host can adopt
    keep_cert: bool = False          # extract-block: move the block but keep its current lineage
    no_cert: bool = False            # add: HTTP-only proxy; the operator gets the certificate
    # Console-internal, per-host job option: another host has already checked the shared CNAME
    # for this change. It never changes what the operator fills in, and the UI strips it when
    # reconstructing the base request.
    dns_checked: bool = False
    extra: dict = field(default_factory=dict, compare=False)

    def as_args(self) -> dict:
        payload: dict = {"action": self.action, "names": self.names}
        if self.action == "extract-block":
            payload.update({"site": self.site, "block": self.block,
                            "keep_cert": bool(getattr(self, "keep_cert", False))})
        if self.action in ("lift-shared", "disable", "enable"):
            payload["site"] = self.site
        if self.action == "restore":
            payload.update({"site": self.site, "archive": self.archive})
        if self.action in ("add", "add-block"):
            payload.update({"upstream_host": self.upstream_host, "port": self.port,
                            "max_body": self.max_body})
        if self.action == "add" and self.no_cert:
            payload["no_cert"] = True
        if self.action == "add-names" and self.no_cert:
            payload["no_cert"] = True
        if self.action in ("add-block", "add-names", "remove-names", "issue-cert", "edit-block"):
            payload["site"] = self.site
        if self.action in ("add-names", "remove-names", "issue-cert", "edit-block") and self.block:
            payload["block"] = self.block
        if self.action == "edit-block":
            payload.update({"upstream_host": self.upstream_host, "port": self.port,
                            "max_body": self.max_body})
        if self.action == "register" and self.share:
            # Only the console's inline path sets this; the flag is part of the args hash so two
            # different registrations never collide on one job row.
            payload["share"] = True
        if self.dns_checked and self.action in DNS_SHARED_ACTIONS:
            payload["dns_checked"] = True
        return payload

    def canonical(self) -> str:
        return json.dumps(self.as_args(), sort_keys=True, separators=(",", ":"))

    def args_hash(self) -> str:
        return hashlib.sha256(self.canonical().encode()).hexdigest()

    @classmethod
    def from_args(cls, args: dict) -> "ChangeRequest":
        """Rebuild exactly what was stored, so a queued job cannot lose a field.

        `block` was silently dropped here once: previews on a single-block file kept
        working while every apply on a multi-block file failed with `block_required`.
        """
        return cls(
            action=str(args.get("action") or ""),
            names=list(args.get("names") or []),
            upstream_host=args.get("upstream_host"),
            port=args.get("port"),
            max_body=args.get("max_body"),
            site=args.get("site"),
            block=args.get("block"),
            archive=args.get("archive"),
            share=bool(args.get("share")),
            keep_cert=bool(args.get("keep_cert")),
            no_cert=bool(args.get("no_cert")),
            dns_checked=bool(args.get("dns_checked")),
        )


def build_add(names: list[str] | str, upstream_host: str, port: str | int,
              max_body: str, config: Config, no_cert: bool = False) -> ChangeRequest:
    return ChangeRequest(
        action="add",
        names=check_names(names, config),
        upstream_host=check_host(upstream_host, config),
        port=check_port(port, config),
        max_body=check_body(max_body),
        no_cert=bool(no_cert),
    )


def build_add_names(site: str, names: list[str] | str, config: Config,
                    block: str | None = None, no_cert: bool = False) -> ChangeRequest:
    which = None
    if block:
        normalised = normalise_names([block])
        which = check_name(normalised[0] if normalised else block, config)
    return ChangeRequest(action="add-names", names=check_names(names, config),
                         site=check_site(site), block=which, no_cert=bool(no_cert))


def build_remove_names(site: str, names: list[str] | str, config: Config,
                       block: str | None = None) -> ChangeRequest:
    which = None
    if block:
        normalised = normalise_names([block])
        which = check_name(normalised[0] if normalised else block, config)
    return ChangeRequest(action="remove-names", names=check_names(names, config),
                         site=check_site(site), block=which)


def build_issue_cert(site: str, block: str, config: Config) -> ChangeRequest:
    """Issue the certificate a block's existing names need."""
    block_names = normalise_names([block])
    if not block_names:
        raise Invalid("block", "a block is required")
    return ChangeRequest(action="issue-cert",
                         names=[],
                         site=check_site(site),
                         block=check_name(block_names[0], config))


def build_edit_block(site: str, block: str, upstream_host: str, port: str | int,
                     max_body: str, config: Config) -> ChangeRequest:
    """Change a block's proxy target and/or body size. Only those lines are rewritten."""
    block_names = normalise_names([block])
    if not block_names:
        raise Invalid("block", "a block is required")
    return ChangeRequest(
        action="edit-block",
        names=[],
        site=check_site(site),
        block=check_name(block_names[0], config),
        upstream_host=check_host(upstream_host, config),
        port=check_port(port, config),
        max_body=check_body(max_body),
    )


def build_add_block(site: str, names: list[str] | str, upstream_host: str, port: str | int,
                    max_body: str, config: Config) -> ChangeRequest:
    """Another server block inside an existing managed file, with its own certificate."""
    return ChangeRequest(
        action="add-block",
        names=check_names(names, config),
        site=check_site(site),
        upstream_host=check_host(upstream_host, config),
        port=check_port(port, config),
        max_body=check_body(max_body),
    )


def build_register(names: list[str] | str, config: Config) -> ChangeRequest:
    """Register names with acme-dns and hand back the CNAME to create.

    Additive and reversible: no vhost, no certificate, no reload. It is here rather than on the
    CLI because the operator cannot create the DNS record until the registration exists, and the
    console showing the record is what makes adding a domain a browser action.
    """
    return ChangeRequest(action="register", names=check_names(names, config))


def helper_argv(request: ChangeRequest, helper: str, *, dry_run: bool) -> list[str]:
    """The only place an argv for the helper is built."""
    cmd = split_command(helper)
    if request.action == "register":
        argv = cmd + ["register"] + list(request.names)
        if getattr(request, "share", False):
            argv += ["--share"]
    elif request.action == "register-adopt":
        # The credentials do not travel in argv; the console pipes them in on stdin.
        argv = cmd + ["register"] + list(request.names) + ["--adopt"]
    elif request.action == "add":
        argv = cmd + ["add", request.names[0], str(request.port),
                      "--host", str(request.upstream_host), "--max-body", str(request.max_body)]
        for name in request.names[1:]:
            argv += ["--alias", name]
        if request.no_cert:
            argv += ["--no-cert"]
    elif request.action == "add-block":
        argv = cmd + ["add-block", str(request.site), request.names[0], str(request.port),
                      "--host", str(request.upstream_host), "--max-body", str(request.max_body)]
        for name in request.names[1:]:
            argv += ["--alias", name]
    elif request.action == "add-names":
        argv = cmd + ["add-names", str(request.site)] + list(request.names)
        if request.block:
            argv += ["--block", request.block]
        if request.no_cert:
            argv += ["--no-cert"]
    elif request.action == "remove-names":
        argv = cmd + ["remove-names", str(request.site)] + list(request.names)
        if request.block:
            argv += ["--block", request.block]
    elif request.action == "issue-cert":
        argv = cmd + ["issue-cert", str(request.site), "--block", str(request.block)]
    elif request.action == "edit-block":
        argv = cmd + ["edit-block", str(request.site), "--block", str(request.block),
                      "--host", str(request.upstream_host), "--port", str(request.port),
                      "--max-body", str(request.max_body)]
    elif request.action == "extract-block":
        argv = cmd + ["extract-block", str(request.site), str(request.block)]
        if getattr(request, "keep_cert", False):
            argv += ["--keep-cert"]
    elif request.action == "lift-shared":
        argv = cmd + ["lift-shared", str(request.site)]
    elif request.action in ("disable", "enable"):
        argv = cmd + [request.action, str(request.site)]
    elif request.action == "restore":
        argv = cmd + ["restore", str(request.site), str(request.archive)]
    else:
        raise Invalid("action", "unknown action %r" % request.action)
    if getattr(request, "dns_checked", False) and request.action in DNS_SHARED_ACTIONS:
        argv.append("--dns-checked")
    if dry_run:
        argv.append("--dry-run")
    argv.append("--json")
    return argv

def build_extract_block(site: str, block: str, keep_cert: bool, config: Config) -> ChangeRequest:
    """Move one server block into its own file.

    The block is an opaque identifier the helper resolves against the file it parses (a domain, or
    `_` for a default server), so it is not validated as a domain here — only as something that
    cannot escape the file: no whitespace, no newlines, nothing that starts with `-`.
    """
    text = (block or "").strip()
    if not text or len(text) > 253 or any(ch.isspace() for ch in text) or text.startswith("-"):
        raise Invalid("block", "invalid block name: %r" % block)
    return ChangeRequest(action="extract-block", names=[], site=check_site(site), block=text,
                         keep_cert=bool(keep_cert))

def build_lift_shared(site: str, config: Config) -> ChangeRequest:
    """Move the http-level directives a site file defines into conf.d, once."""
    return ChangeRequest(action="lift-shared", names=[], site=check_site(site))


def build_disable(site: str, config: Config) -> ChangeRequest:
    """Take a managed site out of sites-enabled, archiving a copy first. Reversible."""
    return ChangeRequest(action="disable", names=[], site=check_site(site))


def build_enable(site: str, config: Config) -> ChangeRequest:
    """Put a managed site back into sites-enabled from sites-available."""
    return ChangeRequest(action="enable", names=[], site=check_site(site))


def build_restore(site: str, archive: str, config: Config) -> ChangeRequest:
    """Copy one archived version of a managed vhost back over the live file."""
    return ChangeRequest(action="restore", names=[], site=check_site(site),
                         archive=check_archive(archive))
