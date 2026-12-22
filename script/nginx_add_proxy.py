#!/usr/bin/python3 -I
"""nginx-add-proxy — the only writer of nginx vhosts and certificates on these hosts.

Ported from the bash tool of the same name, keeping its behaviour: the marker header,
SAN-based certificate reuse, certbot with the acme-dns hook and a reload deploy hook,
an `nginx -t` gate that archives instead of deleting, reload (never restart), and a
loopback probe. Added: several names per site, `add-names`, `inventory --json`,
`--json`, a flock, and conflict detection across *all* enabled vhosts rather than
only the target file.

Nothing here is a general nginx editor: the body is one fixed template, and the only
values that reach it are a validated name list, a port, a host from the caller's
allow-list, and a body size.

Stdlib only, on purpose: this file runs from /usr/local/sbin with no site-packages.

Test seams: every external path and binary can be overridden with a NAP_* environment
variable (see `Context.from_env`). A value may contain arguments, split like a shell
would, so a test can point NAP_CERTBOT at "python stub.py". sudo's env_reset means the
console cannot set any of them.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import re
import shlex
import shutil
import signal
import socket
import subprocess
import sys
import tempfile

SCHEMA = 1
MAX_NAMES = 25
MAX_RAW_BYTES = 64 * 1024
# The console shows recent errors read-only. Two caps: a byte window so a huge file is not read,
# and a line count so the page stays small.
MAX_ERROR_TAIL_BYTES = 8 * 1024
MAX_ERROR_TAIL_LINES = 20
DEFAULT_ERROR_LOG = "/var/log/nginx/error.log"
DEFAULT_LE_LOG = "/var/log/letsencrypt/letsencrypt.log"

EXIT_OK = 0
EXIT_USAGE = 2
EXIT_PREREQ = 3
EXIT_CERTBOT = 4
EXIT_NGINX_TEST = 5
EXIT_CONFLICT = 6
EXIT_BUSY = 7
EXIT_RELOAD = 8
EXIT_UNEXPECTED = 9

MARKER = "# managed-by: nginx-add-proxy"
MARKER_LEGACY = "managed-by: nginx-add-proxy"

NAME_RE = re.compile(r"^[a-z0-9]([a-z0-9-]{0,61}[a-z0-9])?$")
HOST_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9.-]{0,63}$")
BODY_RE = re.compile(r"^[1-9][0-9]{0,5}[kKmMgG]?$")

# Byte-for-byte the template from the bash tool, with `server_name` made a list and
# __NAMES__ replacing __DOMAIN__. The body from "server {" down must stay identical.
VHOST_TEMPLATE = """\
# managed-by: nginx-add-proxy
# site: __SITE__
# names: __NAMES__
# upstream: __UPHOST__:__PORT__
# max-body: __BODY__
# cert-name: __CERTNAME__
server {
    listen 443 ssl;
    server_name __NAMES__;

    ssl_certificate     __CERT__;
    ssl_certificate_key __KEY__;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;

    server_tokens off;
    client_max_body_size __BODY__;
    add_header Strict-Transport-Security "max-age=31536000" always;

    location / {
        proxy_pass http://__UPHOST__:__PORT__;
        proxy_http_version 1.1;

        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        proxy_set_header Upgrade    $http_upgrade;
        proxy_set_header Connection $connection_upgrade;

        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }
}
"""


VHOST_HTTP_TEMPLATE = """\
server {
    listen 80;
    listen [::]:80;
    server_name __NAMES__;

    server_tokens off;
    client_max_body_size __BODY__;

    location / {
        proxy_pass http://__UPHOST__:__PORT__;
        proxy_http_version 1.1;

        proxy_set_header Host              $host;
        proxy_set_header X-Real-IP         $remote_addr;
        proxy_set_header X-Forwarded-For   $proxy_add_x_forwarded_for;
        proxy_set_header X-Forwarded-Proto $scheme;

        proxy_set_header Upgrade    $http_upgrade;
        proxy_set_header Connection "Upgrade";

        proxy_read_timeout 3600s;
        proxy_send_timeout 3600s;
    }
}
"""


class Fail(Exception):
    """Aborts the current action with an exit code and a machine-readable error.

    `data` carries whatever had already been computed (the prerequisite table, the
    vhost diff) so a failed run still returns the useful part of the envelope.
    """

    def __init__(self, code: int, error: str, message: str, data: dict | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.error = error
        self.message = message
        self.data = data or {}


class Parser(argparse.ArgumentParser):
    """argparse exits on a usage error; the JSON contract says one document on stdout."""

    def error(self, message: str) -> None:  # type: ignore[override]
        raise Fail(EXIT_USAGE, "usage", message)


class Log:
    """Everything that is not the JSON document goes to stderr."""

    def __init__(self, quiet: bool = False) -> None:
        self.quiet = quiet

    def __call__(self, message: str) -> None:
        if not self.quiet:
            print("==> %s" % message, file=sys.stderr, flush=True)

    def warn(self, message: str) -> None:
        if not self.quiet:
            print("warning: %s" % message, file=sys.stderr, flush=True)


class Context:
    """Every path and binary the tool touches, resolved once."""

    def __init__(self, env: dict[str, str]) -> None:
        def tool(key: str, default: str) -> list[str]:
            raw = env.get(key) or default
            # A seam may carry arguments ("python stub.py certbot"). posix=False keeps
            # Windows backslashes intact; strip the quotes it leaves in place.
            parts = shlex.split(raw, posix=False)
            return [p[1:-1] if len(p) > 1 and p[0] == p[-1] and p[0] in "\"'" else p
                    for p in parts]

        self.nginx_dir = env.get("NAP_NGINX_DIR", "/etc/nginx")
        self.etc_dir = env.get("NAP_ETC_DIR", "/etc")
        self.le_dir = env.get("NAP_LE_DIR", "/etc/letsencrypt")
        self.archive_dir = env.get("NAP_ARCHIVE_DIR", "/root/nginx-add-proxy")
        self.le_log = env.get("NAP_LE_LOG", DEFAULT_LE_LOG)
        self.lock_file = env.get("NAP_LOCK_FILE", "/run/nginx-add-proxy.lock")
        self.reg_file = env.get("NAP_REG_FILE", os.path.join(self.le_dir, "acme-dns", "registrations.json"))
        self.acme_hook = env.get("NAP_ACME_HOOK", "/usr/local/bin/acme-dns-hook")
        self.acme_register_url = env.get("NAP_ACME_REGISTER", "https://auth.acme-dns.io/register")
        # Seam: read the registration response from a file instead of calling acme-dns.
        # Used by the tests and the dev harness; sudo's env_reset keeps it unreachable in prod.
        self.acme_register_file = env.get("NAP_ACME_REGISTER_FILE", "")
        self.legacy = tool("NAP_LEGACY", "/usr/local/sbin/nginx-add-proxy-legacy")
        self.certbot = tool("NAP_CERTBOT", "certbot")
        # Seam: point certbot at another ACME server — "staging" (Let's Encrypt staging) or a URL
        # such as https://localhost:14000/dir for Pebble. It exists so a test host can issue a
        # *real* certificate without touching production rate limits; sudo's env_reset keeps it
        # unreachable in production.
        self.certbot_server = env.get("NAP_CERTBOT_SERVER", "").strip()
        self.nginx = tool("NAP_NGINX", "/usr/sbin/nginx")
        self.systemctl = tool("NAP_SYSTEMCTL", "systemctl")
        self.openssl = tool("NAP_OPENSSL", "openssl")
        self.curl = tool("NAP_CURL", "curl")
        self.dig = tool("NAP_DIG", "dig")
        # Set by main() from --dns-checked: the console checked the shared CNAME once on another
        # host for this change. This host still checks its local credentials and the auth hook.
        self.dns_checked = False

    @classmethod
    def from_env(cls) -> "Context":
        return cls(dict(os.environ))

    @property
    def sites_available(self) -> str:
        return os.path.join(self.nginx_dir, "sites-available")

    @property
    def sites_enabled(self) -> str:
        return os.path.join(self.nginx_dir, "sites-enabled")

    @property
    def live_dir(self) -> str:
        return os.path.join(self.le_dir, "live")

    @property
    def renewal_dir(self) -> str:
        return os.path.join(self.le_dir, "renewal")

    def site_path(self, primary: str) -> str:
        """Where a new site file goes. `include sites-enabled/*` takes any name, so the
        Debian convention is followed: no `.conf` suffix on the file we create."""
        return os.path.join(self.sites_available, primary)

    def enabled_path(self, primary: str) -> str:
        return os.path.join(self.sites_enabled, primary)

    def live_paths(self, cert_name: str) -> tuple[str, str]:
        base = os.path.join(self.live_dir, cert_name)
        return os.path.join(base, "fullchain.pem"), os.path.join(base, "privkey.pem")


def run(argv: list[str], *, timeout: float | None = None, stdin: str | None = None) -> subprocess.CompletedProcess:
    """The only place a process is started. Always an argv list, never a shell."""
    return subprocess.run(
        argv,
        input=stdin,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        timeout=timeout,
        check=False,
    )


def run_ok(argv: list[str], *, timeout: float | None = None, what: str = "") -> str:
    proc = run(argv, timeout=timeout)
    if proc.returncode != 0:
        detail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise Fail(EXIT_UNEXPECTED, "command_failed",
                   "%s failed (exit %d)%s" % (what or argv[0], proc.returncode,
                                              ": " + detail[-1] if detail else ""))
    return proc.stdout


# --------------------------------------------------------------------------- validation

def normalise_names(raw: list[str]) -> list[str]:
    """Lowercase, strip a trailing dot, de-duplicate, keep the caller's order."""
    seen: list[str] = []
    for value in raw:
        name = value.strip().lower().rstrip(".")
        if name and name not in seen:
            seen.append(name)
    return seen


def validate_name(name: str) -> None:
    if not name or len(name) > 253 or name.startswith("-"):
        raise Fail(EXIT_USAGE, "invalid_name", "invalid domain: %r" % name)
    labels = name.split(".")
    if len(labels) < 2:
        raise Fail(EXIT_USAGE, "invalid_name", "invalid domain (needs at least two labels): %s" % name)
    if labels[-1].isdigit():
        raise Fail(EXIT_USAGE, "invalid_name", "invalid domain (top label is numeric): %s" % name)
    for label in labels:
        if not NAME_RE.match(label):
            raise Fail(EXIT_USAGE, "invalid_name", "invalid domain: %s" % name)


def validate_port(value: str | int) -> int:
    text = str(value).strip()
    if not text.isdigit():
        raise Fail(EXIT_USAGE, "invalid_port", "port must be a number: %r" % value)
    port = int(text)
    if port < 1 or port > 65535:
        raise Fail(EXIT_USAGE, "invalid_port", "port out of range: %d" % port)
    return port


def validate_host(value: str) -> str:
    if not HOST_RE.match(value or ""):
        raise Fail(EXIT_USAGE, "invalid_host", "invalid upstream host: %r" % value)
    return value


def validate_body(value: str) -> str:
    if not BODY_RE.match(value or ""):
        raise Fail(EXIT_USAGE, "invalid_body", "invalid max body size: %r" % value)
    return value


# --------------------------------------------------------------------------- nginx text

def strip_comments(text: str) -> str:
    """Remove # comments and blank out quoted strings, preserving offsets/newlines."""
    out: list[str] = []
    i = 0
    quote: str | None = None
    while i < len(text):
        ch = text[i]
        if quote:
            if ch == "\\" and i + 1 < len(text):
                out.append("  ")
                i += 2
                continue
            if ch == quote:
                quote = None
                out.append(" ")
            else:
                out.append(" " if ch != "\n" else "\n")
            i += 1
            continue
        if ch in "\"'":
            quote = ch
            out.append(" ")
            i += 1
            continue
        if ch == "#":
            while i < len(text) and text[i] != "\n":
                out.append(" ")
                i += 1
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def blocks(text: str, keyword: str, gap: str = r"\s*") -> list[tuple[int, int]]:
    """Spans of `keyword <gap> { ... }` at any depth, for a comment-free text.

    `gap` is what may sit between the keyword and the brace: nothing for `server`,
    an address or a path for `location`.
    """
    spans: list[tuple[int, int]] = []
    pattern = re.compile(r"(?:^|[\s;{}])" + keyword + gap + r"\{")
    for match in pattern.finditer(text):
        start = text.index("{", match.start())
        depth = 0
        for pos in range(start, len(text)):
            if text[pos] == "{":
                depth += 1
            elif text[pos] == "}":
                depth -= 1
                if depth == 0:
                    spans.append((match.start(), pos + 1))
                    break
    return spans


def directive(block: str, name: str) -> list[str]:
    values = []
    for match in re.finditer(r"(?:^|[\s;])" + re.escape(name) + r"\s+([^;{}]+);", block):
        values.append(" ".join(match.group(1).split()))
    return values


def _parse_locations(server_body: str) -> list[dict]:
    """Every `location` with the path it matches and where it sends the request."""
    out: list[dict] = []
    for start, end in blocks(server_body, "location", gap=r"[^{};]*"):
        chunk = server_body[start:end]
        header = re.match(r"\s*location\s+([^{]*)\{", chunk)
        spec = " ".join((header.group(1) if header else "").split())
        modifier, _, path = spec.partition(" ")
        if not path:
            modifier, path = "", spec
        inner = chunk[chunk.index("{"):]
        target = (directive(inner, "proxy_pass") or directive(inner, "return")
                  or directive(inner, "root") or directive(inner, "alias")
                  or directive(inner, "try_files") or [""])[0]
        kind = next((name for name in ("proxy_pass", "return", "root", "alias", "try_files")
                     if directive(inner, name)), "")
        # The mapping as it is written in the file, for the console's tooltip: the directives inside
        # this location, which is what tells two proxied paths to the same host apart.
        detail = "\n".join(line.strip() for line in inner[1:].rsplit("}", 1)[0].splitlines()
                           if line.strip())
        out.append({"modifier": modifier, "path": path, "target": target, "kind": kind,
                    "detail": detail[:600]})
    return out


class Site:
    """One parsed vhost file."""

    def __init__(self, path: str, enabled: bool, raw: str | None = None) -> None:
        if raw is None:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                self.raw = handle.read()
        else:
            # The console renders a preview from the inventory's copy of the file, so it can show a
            # diff without reading (or being able to read) /etc/nginx.
            self.raw = raw
        self.path = path
        self.enabled = enabled
        self.clean = strip_comments(self.raw)
        self.managed = self._detect_managed()
        self.header = self._parse_header()
        self.servers = self._parse_servers()
        self.file_header_end = self._file_header_end()

    def _detect_managed(self) -> bool:
        """Whether the *header* says this tool wrote the file — not whether the words appear.

        The marker used to be searched for anywhere in the file, so a comment that merely
        mentioned it (or a copied block) made a hand-written file editable, and the two-host rig
        "managed" the production planckly file by adding the header. Only the leading comment
        block counts now.
        """
        for line in self.raw.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            if not stripped.startswith("#"):
                return False
            body = stripped[1:].strip()
            if body == MARKER_LEGACY:
                return True
        return False

    def _file_header_end(self) -> int:
        """Byte offset just after `# managed-by:` and `# site:`.

        The first block's own header starts here; without this, replacing that block
        would also delete the file header and the file would stop being `managed`.
        """
        offset = 0
        saw_marker = saw_site = False
        for line in self.raw.splitlines(keepends=True):
            stripped = line.strip()
            if stripped.startswith("# managed-by:") and not saw_site:
                saw_marker = True
                offset += len(line)
                continue
            if stripped.startswith("# site:") and saw_marker and not saw_site:
                saw_site = True
                offset += len(line)
                continue
            break
        return offset

    def _parse_header(self) -> dict[str, str]:
        info: dict[str, str] = {}
        for line in self.raw.splitlines():
            if not line.startswith("#"):
                if line.strip():
                    break
                continue
            body = line[1:].strip()
            if body.startswith("managed-by:"):
                continue
            if ":" in body:
                key, _, value = body.partition(":")
                key = key.strip()
                if key in ("site", "names", "upstream", "max-body", "cert-name"):
                    info[key] = value.strip()
            elif "->" in body:  # legacy single-line marker comment
                left, _, right = body.partition("->")
                info.setdefault("site", left.strip())
                info.setdefault("upstream", right.strip())
        if "upstream" in info and ":" in info["upstream"]:
            host, _, port = info["upstream"].rpartition(":")
            info["upstream_host"], info["upstream_port"] = host, port
        return info

    def _parse_servers(self) -> list[dict]:
        servers = []
        for start, end in blocks(self.clean, "server"):
            body = self.clean[start:end]
            names = []
            for value in directive(body, "server_name"):
                names.extend(value.split())
            cert = (directive(body, "ssl_certificate") or [""])[0]
            servers.append({
                "names": names,
                "listen": directive(body, "listen"),
                "proxy_pass": (directive(body, "proxy_pass") or [""])[0],
                "ssl_certificate": cert,
                "cert_path_exists": bool(cert) and os.path.exists(cert),
                "client_max_body_size": (directive(body, "client_max_body_size") or [""])[0],
                "locations": len(blocks(body, "location", gap=r"[^{};]*")),
                "location_list": _parse_locations(body),
                "root": (directive(body, "root") or [""])[0] or None,
                "return": (directive(body, "return") or [""])[0] or None,
            })
        return servers

    @property
    def names(self) -> list[str]:
        if self.header.get("names"):
            return self.header["names"].split()
        for server in self.servers:
            if "443" in " ".join(server["listen"]):
                return server["names"]
        return self.servers[0]["names"] if self.servers else []

    @property
    def all_names(self) -> list[str]:
        """Every server_name in the file, not only the HTTPS block.

        A shared file like `planckly` holds several sites; a name is taken if it
        appears in any of them.
        """
        seen: list[str] = []
        for server in self.servers:
            for name in server["names"]:
                if name not in seen:
                    seen.append(name)
        return seen

    @property
    def primary(self) -> str:
        return self.header.get("site") or (self.names[0] if self.names else "")

    @property
    def upstream_host(self) -> str:
        if self.header.get("upstream_host"):
            return self.header["upstream_host"]
        for server in self.servers:
            match = re.match(r"https?://([^:/]+)", server["proxy_pass"] or "")
            if match:
                return match.group(1)
        return ""

    @property
    def upstream_port(self) -> str:
        if self.header.get("upstream_port"):
            return self.header["upstream_port"]
        for server in self.servers:
            match = re.match(r"https?://[^:/]+:(\d+)", server["proxy_pass"] or "")
            if match:
                return match.group(1)
        return ""

    @property
    def cert_name(self) -> str:
        if self.header.get("cert-name"):
            return self.header["cert-name"]
        cert = next((s["ssl_certificate"] for s in self.servers if s["ssl_certificate"]), "")
        match = re.search(r"live/([^/]+)/", cert.replace("\\", "/"))
        return match.group(1) if match else ""

    @property
    def blocks_meta(self) -> list[dict]:
        """Every server block with the header lines that precede it.

        Comment offsets are preserved by strip_comments, so the raw text can be
        sliced with the same indices. A block without its own `# block:` line (a file
        the old tool wrote, or a hand-written one) is described by its own body.
        """
        out: list[dict] = []
        previous = 0
        spans = blocks(self.clean, "server")
        for index, (start, end) in enumerate(spans):
            chunk = self.raw[previous:start]
            meta: dict[str, str] = {}
            for line in chunk.splitlines():
                if not line.startswith("#"):
                    continue
                body = line[1:].strip()
                if ":" in body:
                    key, _, value = body.partition(":")
                    key = key.strip()
                    if key in ("block", "site", "names", "upstream", "max-body", "cert-name"):
                        meta[key] = value.strip()
                elif "->" in body:
                    left, _, right = body.partition("->")
                    meta.setdefault("site", left.strip())
                    meta.setdefault("upstream", right.strip())
            server = self.servers[index] if index < len(self.servers) else {"names": []}
            names = meta.get("names", "").split() or list(server.get("names") or [])
            upstream = meta.get("upstream", "")
            if ":" in upstream:
                host, _, port = upstream.rpartition(":")
            else:
                match = re.match(r"https?://([^:/]+):(\d+)", server.get("proxy_pass") or "")
                host = match.group(1) if match else "127.0.0.1"
                port = match.group(2) if match else ""
            cert = meta.get("cert-name", "")
            if not cert:
                path = server.get("ssl_certificate") or ""
                found = re.search(r"live/([^/]+)/", path.replace("\\", "/"))
                cert = found.group(1) if found else (names[0] if names else "")
            # `# site:` names the block in the legacy per-block header (`# site -> upstream`), but at
            # the top of a file it names the *file* — so it only counts as the block's name when it
            # is one of the block's names. A hand-written block in a managed file is then called
            # after its own server_name instead of after the site (`planckly`), which is what the
            # console's "Add names to …" dialogs key on.
            legacy_site = meta.get("site") if meta.get("site") in names else ""
            out.append({
                "block": meta.get("block") or legacy_site or (names[0] if names else ""),
                "names": names,
                "upstream_host": host,
                "upstream_port": int(port) if str(port).isdigit() else 0,
                "max_body": meta.get("max-body") or server.get("client_max_body_size") or "64m",
                "cert_name": cert,
                # What the simple-proxy template cannot express, for the console's block card.
                "custom": block_features(self.raw[start:end]),
                # Whether this block really has a certificate. certbot's HTTP→HTTPS redirect block
                # has none, and its cert_name falls back to the block name — so without this it
                # looked like a second user of the lineage it shares a name with, and the ownership
                # rule then refused every add-names on that file.
                "has_cert": bool(server.get("ssl_certificate")),
                "index": index,
                "start": start,
                "end": end,
                "header_start": self.file_header_end if index == 0 else previous,
            })
            previous = end
        return out

    @property
    def max_body(self) -> str:
        if self.header.get("max-body"):
            return self.header["max-body"]
        for server in self.servers:
            if server["client_max_body_size"]:
                return server["client_max_body_size"]
        return "64m"


def sites(ctx: Context) -> list[Site]:
    """Every vhost under sites-enabled, symlinks resolved, de-duplicated."""
    found: dict[str, Site] = {}
    enabled_dir = ctx.sites_enabled
    if not os.path.isdir(enabled_dir):
        return []
    for entry in sorted(os.listdir(enabled_dir)):
        path = os.path.join(enabled_dir, entry)
        real = os.path.realpath(path)
        if not os.path.isfile(real):
            continue
        # edit the sites-available file; the enabled entry may be a symlink (hosts) or a
        # hard link/copy (development), and `include sites-enabled/*` does not care
        available = os.path.join(ctx.sites_available, os.path.basename(path))
        if not os.path.isfile(available):
            available = real
        try:
            found[available] = Site(available, enabled=True)
        except OSError:
            continue
    return list(found.values())


def available_sites(ctx: Context) -> list[Site]:
    """Every vhost in sites-available, enabled or not.

    A disabled site used to vanish from the inventory entirely: `disable` unlinks it from
    sites-enabled, and `sites()` is the nginx-facing reader. The console has to keep showing it
    (with `enabled: false`) so an operator can enable it again. Edits still go through `sites()`:
    a file nginx does not load is not something a change should quietly rewrite.
    """
    found: dict[str, Site] = {}
    for site in sites(ctx):
        found[os.path.realpath(site.path)] = site
    directory = ctx.sites_available
    if os.path.isdir(directory):
        for entry in sorted(os.listdir(directory)):
            path = os.path.join(directory, entry)
            if not os.path.isfile(path):
                continue  # a directory named like a site is not a vhost
            real = os.path.realpath(path)
            if real in found:
                continue
            try:
                found[real] = Site(path, enabled=False)
            except OSError:
                continue
    return list(found.values())


def managed_sites(ctx: Context) -> list[Site]:
    return [site for site in sites(ctx) if site.managed]


def _site_matches(site: Site, key: str) -> bool:
    """The names `find_site` has always accepted: primary, a server_name, the file, its stem."""
    stem = os.path.basename(site.path)
    return (site.primary == key or key in site.names or stem == key
            or stem.rsplit(".", 1)[0] == key)


def find_site(ctx: Context, key: str) -> Site:
    for site in sites(ctx):
        if _site_matches(site, key):
            if not site.managed:
                raise Fail(EXIT_CONFLICT, "not_managed",
                           "%s is not a managed site — this tool will not edit it" % site.path)
            return site
    for site in available_sites(ctx):
        if _site_matches(site, key):
            raise Fail(EXIT_CONFLICT, "site_disabled",
                       "%s is disabled — enable it before changing it" % site.path)
    raise Fail(EXIT_CONFLICT, "not_managed", "no managed site matches %r" % key)


def find_available_site(ctx: Context, key: str, *, managed_only: bool = True) -> Site:
    """Find a site in sites-available, so `enable`/`disable` can see a disabled one."""
    for site in available_sites(ctx):
        if not _site_matches(site, key):
            continue
        if managed_only and not site.managed:
            raise Fail(EXIT_CONFLICT, "not_managed",
                       "%s is not a managed site — this tool will not change it" % site.path)
        return site
    raise Fail(EXIT_PREREQ, "site_missing", "no site file matches %r" % key)


def name_in_use(ctx: Context, name: str, ignore: str | None = None) -> str | None:
    # A name in a disabled file still counts: enabling that file later would collide, and the
    # file is meant to come back.
    for site in available_sites(ctx):
        if ignore and os.path.realpath(site.path) == os.path.realpath(ignore):
            continue
        if name in site.all_names:
            return site.path
    return None


# --------------------------------------------------------------------------- certificates

def cert_names(ctx: Context, fullchain: str) -> list[str]:
    """SANs (or the CN, for old certificates) of a fullchain.pem."""
    proc = run(ctx.openssl + ["x509", "-in", fullchain, "-noout", "-ext", "subjectAltName", "-subject"])
    text = proc.stdout or ""
    names = [m.strip() for m in re.findall(r"DNS:([^,\s]+)", text)]
    if not names:
        match = re.search(r"CN\s*=\s*([^,\n/]+)", text)
        if match:
            names = [match.group(1).strip()]
    return names


def cert_dates(ctx: Context, fullchain: str) -> dict[str, str]:
    proc = run(ctx.openssl + ["x509", "-in", fullchain, "-noout", "-subject", "-issuer",
                              "-serial", "-startdate", "-enddate"])
    text = proc.stdout or ""
    out: dict[str, str] = {}
    for key, pattern in (("subject", r"subject=\s*(.+)"), ("issuer", r"issuer=\s*(.+)"),
                         ("serial", r"serial=([0-9A-Fa-f]+)"),
                         ("not_before", r"notBefore=(.+)"), ("not_after", r"notAfter=(.+)")):
        match = re.search(pattern, text)
        if match:
            out[key] = match.group(1).strip()
    return out


def parse_openssl_date(value: str) -> float | None:
    """'Mar  2 12:00:00 2027 GMT' -> epoch seconds. None when unparseable."""
    import calendar
    import time

    text = " ".join(value.split())
    for fmt in ("%b %d %H:%M:%S %Y GMT", "%Y-%m-%d %H:%M:%S"):
        try:
            return float(calendar.timegm(time.strptime(text, fmt)))
        except ValueError:
            continue
    return None


def covers(sans: list[str], name: str) -> bool:
    for san in sans:
        if san == name:
            return True
        # `*.a.com` covers exactly one label in front of `a.com` (`x.a.com`), never two
        # (`x.y.a.com`) and never the bare domain. Counting dots counts labels: the wildcard
        # replaces one.
        if san.startswith("*.") and name.count(".") == san.count(".") and name.endswith(san[1:]):
            return True
    return False


def find_covering_cert(ctx: Context, names: list[str]) -> str | None:
    """Lineage name whose certificate covers *every* requested name, or None."""
    if not os.path.isdir(ctx.live_dir):
        return None
    for entry in sorted(os.listdir(ctx.live_dir)):
        fullchain, _ = ctx.live_paths(entry)
        if not os.path.isfile(fullchain):
            continue
        sans = cert_names(ctx, fullchain)
        if all(covers(sans, name) for name in names):
            return entry
    return None


def lineages(ctx: Context) -> list[dict]:
    out: list[dict] = []
    if not os.path.isdir(ctx.live_dir):
        return out
    for entry in sorted(os.listdir(ctx.live_dir)):
        fullchain, _ = ctx.live_paths(entry)
        if not os.path.isfile(fullchain):
            continue
        info = cert_dates(ctx, fullchain)
        after = parse_openssl_date(info.get("not_after", ""))
        renew_hook = 0
        authenticator = installer = ""
        renewal = os.path.join(ctx.renewal_dir, entry + ".conf")
        if os.path.isfile(renewal):
            with open(renewal, "r", encoding="utf-8", errors="replace") as handle:
                for raw in handle:
                    line = raw.strip()
                    if line.startswith("renew_hook"):
                        renew_hook += 1
                    elif line.startswith("authenticator = "):
                        authenticator = line.split("=", 1)[1].strip()
                    elif line.startswith("installer = "):
                        installer = line.split("=", 1)[1].strip()
        out.append({
            "name": entry,
            "names": cert_names(ctx, fullchain),
            "subject": info.get("subject", ""),
            "issuer": info.get("issuer", ""),
            "serial": info.get("serial", ""),
            "not_before": info.get("not_before", ""),
            "not_after": info.get("not_after", ""),
            "days_left": int((after - _now()) // 86400) if after else None,
            "renew_hook": bool(renew_hook),
            "authenticator": authenticator,
            "installer": installer,
            "used_by": [],
        })
    return out


def _now() -> float:
    import time
    return time.time()


# --------------------------------------------------------------------------- rendering

def render_vhost(*, names: list[str], upstream_host: str, upstream_port: int, max_body: str,
                 cert: str, key: str, cert_name: str) -> str:
    return (VHOST_TEMPLATE
            .replace("__SITE__", names[0])
            .replace("__NAMES__", " ".join(names))
            .replace("__UPHOST__", upstream_host)
            .replace("__PORT__", str(upstream_port))
            .replace("__BODY__", max_body)
            .replace("__CERTNAME__", cert_name)
            .replace("__CERT__", cert)
            .replace("__KEY__", key))


def _body_template() -> str:
    """The `server { ... }` part of VHOST_TEMPLATE, unchanged."""
    return VHOST_TEMPLATE[VHOST_TEMPLATE.index("server {"):]


def render_block(*, names: list[str], upstream_host: str, upstream_port: int, max_body: str,
                 cert: str, key: str, cert_name: str, tls: bool = True) -> str:
    """One server block with the header lines that describe it.

    A file may hold several of these. Each block owns one certificate lineage, named
    after the block's primary name, covering every name in that block. `tls=False` is the
    HTTP-only variant: the console then prints the certbot command instead of issuing a
    certificate itself (ACME HTTP challenge, run by the operator).
    """
    header = (
        "# block: %s\n" % names[0]
        + "# names: %s\n" % " ".join(names)
        + "# upstream: %s:%s\n" % (upstream_host, upstream_port)
        + "# max-body: %s\n" % max_body
        + "# cert-name: %s\n" % cert_name
    )
    template = _body_template() if tls else VHOST_HTTP_TEMPLATE
    body = (template
            .replace("__NAMES__", " ".join(names))
            .replace("__UPHOST__", upstream_host)
            .replace("__PORT__", str(upstream_port))
            .replace("__BODY__", max_body)
            .replace("__CERT__", cert)
            .replace("__KEY__", key))
    return header + body


def render_redirect(names: list[str]) -> str:
    """The port-80 half of a managed site: every request goes to the same host over TLS.

    certbot writes one of these for a file it manages itself. A managed file created here had no
    other port-80 listener, so `http://newname` fell through to the default server (REVIEW 1.5).
    """
    return ("server {\n"
            "    listen 80;\n"
            "    listen [::]:80;\n"
            "    server_name %s;\n"
            "    return 301 https://$host$request_uri;\n"
            "}\n" % " ".join(names))


def render_file(*, site: str, blocks: list[dict]) -> str:
    """The whole vhost file: the marker, the site line, then one block per entry."""
    parts = ["# managed-by: nginx-add-proxy\n", "# site: %s\n" % site]
    for block in blocks:
        parts.append("\n" + render_block(**block))
        parts.append("\n" + render_redirect(block["names"]))
    return "".join(parts)


def unified_diff(old: str, new: str, path: str) -> str:
    import difflib
    return "".join(difflib.unified_diff(old.splitlines(True), new.splitlines(True),
                                        fromfile="a/" + path, tofile="b/" + path))


# --------------------------------------------------------------------------- probes

def upstream_reachable(host: str, port: int, timeout: float = 2.0) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


def probe(ctx: Context, name: str) -> dict:
    argv = ctx.curl + ["-sk", "-o", os.devnull, "-w", "%{http_code}", "--max-time", "8",
                       "--resolve", "%s:443:127.0.0.1" % name, "https://%s/" % name]
    proc = run(argv, timeout=20)
    code = (proc.stdout or "").strip() or "000"
    return {"name": name, "status": code}


# --------------------------------------------------------------------------- acme-dns

def registrations(ctx: Context) -> dict:
    try:
        with open(ctx.reg_file, "r", encoding="utf-8") as handle:
            return json.load(handle)
    except (OSError, ValueError):
        return {}


# A single dig invocation gets two seconds and one try; the subprocess itself is capped a little
# above that. Without both limits a resolver that silently drops packets lets dig's own retry loop
# (5s x 3 by default) run past the helper's subprocess timeout, and the TimeoutExpired used to
# abort the whole prerequisite check before the operator was shown the CNAME target they needed.
DNS_DIG_SECONDS = 2
DNS_TRIES = 1
DNS_LOOKUP_TIMEOUT_S = 5


def cname_lookup(ctx: Context, name: str) -> dict:
    """Look for a name's CNAME on the local resolver, then at 1.1.1.1.

    Returns target, source (who answered), answered (at least one resolver gave a real answer,
    including "no record") and problems (resolvers that did not answer). A slow or unreachable
    resolver is a problem to report, never an exception that discards the record to create:
    the registration's target is known before this check runs, and it is what the operator needs
    to see even when DNS cannot be queried from this host.
    """
    host = "_acme-challenge." + name
    problems: list[str] = []
    answered = False
    for resolver in ("", "1.1.1.1"):
        label = resolver or "the local resolver"
        argv = list(ctx.dig) + ["+short", "+time=%d" % DNS_DIG_SECONDS,
                               "+tries=%d" % DNS_TRIES, "CNAME", host]
        if resolver:
            argv.append("@" + resolver)
        try:
            proc = run(argv, timeout=DNS_LOOKUP_TIMEOUT_S)
        except subprocess.TimeoutExpired:
            problems.append("%s did not answer within %ds"
                            % (label, DNS_LOOKUP_TIMEOUT_S))
            continue
        except OSError as exc:
            problems.append("%s: %s" % (label, exc))
            continue
        lines = [line.strip().rstrip(".")
                 for line in (proc.stdout or "").splitlines()
                 if line.strip() and not line.lstrip().startswith(";")]
        if lines:
            return {"target": lines[0], "source": label, "answered": True, "problems": problems}
        if proc.returncode != 0:
            detail = [line.strip() for line in (proc.stderr or "").splitlines() if line.strip()]
            problems.append("%s failed (dig exit %d%s)"
                            % (label, proc.returncode, (": " + detail[-1]) if detail else ""))
            continue
        answered = True
    return {"target": "", "source": "", "answered": answered, "problems": problems}


def cname_target(ctx: Context, name: str) -> tuple[str, str]:
    """(target, who answered). Kept for callers that only need the resolved value."""
    found = cname_lookup(ctx, name)
    return found["target"], found["source"]


def check_prereqs(ctx: Context, names: list[str], registered: dict) -> list[dict]:
    rows = []
    for name in names:
        entry = registered.get(name)
        expected = (entry or {}).get("fulldomain", "")
        shared = bool(getattr(ctx, "dns_checked", False)) and bool(expected)
        if expected and not shared:
            found = cname_lookup(ctx, name)
        elif shared:
            found = {"target": expected, "source": "the shared change check",
                     "answered": True, "problems": []}
        else:
            found = {"target": "", "source": "", "answered": False, "problems": []}
        actual = found["target"]
        source = found["source"]
        problems = found["problems"]
        matched = bool(expected) and actual == expected.rstrip(".")
        if not entry:
            cname_check = "not_checked"
        elif shared:
            cname_check = "shared"
        elif matched:
            cname_check = "ok"
        elif actual:
            cname_check = "mismatch"
        elif found["answered"]:
            cname_check = "missing"
        else:
            cname_check = "unavailable"
        rows.append({
            "name": name,
            "required": True,
            "registered": bool(entry),
            "cname_ok": matched,
            "cname_check": cname_check,
            "cname_target": expected,
            "detail": "" if entry else "no acme-dns registration for this name",
        })
        row = rows[-1]
        if matched:
            if shared:
                row["detail"] = ("CNAME already checked once for this change; this host verified "
                                 "its local credentials and the auth hook")
            elif source and source != "the local resolver":
                if problems:
                    row["detail"] = ("resolved by %s — %s"
                                     % (source, "; ".join(problems)))
                else:
                    row["detail"] = ("resolved by %s — the local resolver had no answer yet"
                                     % source)
        elif actual:
            row["detail"] = "CNAME points at %s" % actual
        elif problems:
            if found["answered"]:
                row["detail"] = ("CNAME not found (one resolver answered no); other lookup "
                                 "failed: %s" % "; ".join(problems))
            else:
                row["detail"] = ("DNS check unavailable — %s. The record above is still the "
                                 "one to create." % "; ".join(problems))
        else:
            row["detail"] = "CNAME not found (asked the local resolver and 1.1.1.1)"
    return rows


def require_auth_hook(ctx: Context, data: dict | None = None) -> None:
    """The certbot auth hook is installed with this tool; without it nothing can be issued.

    Certbot's own message names the hook path but not the cause, and it arrives only after the
    dry run has passed and the console has started the real run. Checking here lets the review
    page say "reinstall" before anything is written or reloaded.

    The value is a command line, because certbot runs a manual hook through a shell: the seam may
    hold `python3 stub.py` in tests, while production holds one installed path.
    """
    parts = shlex.split(ctx.acme_hook or "", posix=False)
    program = parts[0] if parts else ""
    if len(program) > 1 and program[0] == program[-1] and program[0] in "\"'":
        program = program[1:-1]
    found = bool(program) and os.path.isfile(program) and os.access(program, os.X_OK)
    if not found and program and os.path.sep not in program:
        found = shutil.which(program) is not None
    if found:
        return
    raise Fail(EXIT_PREREQ, "hook_missing",
               "the acme-dns auth hook %s is missing or not executable — it is installed by "
               "deploy/install.sh; reinstall the console on this host, or point NAP_ACME_HOOK "
               "at a hook" % (ctx.acme_hook or "?"), data)


def require_prereqs(rows: list[dict], data: dict | None = None,
                    ctx: Context | None = None) -> None:
    bad = [row for row in rows if not (row["registered"] and row["cname_ok"])]
    if bad:
        raise Fail(EXIT_PREREQ, "prereq_missing",
                   "%d of %d names are not ready for issuance: %s"
                   % (len(bad), len(rows), ", ".join(row["name"] for row in bad)),
                   data)
    if ctx is not None:
        require_auth_hook(ctx, data)


# --------------------------------------------------------------------------- register

def fetch_registration(ctx: Context, name: str = "") -> dict:
    """One acme-dns registration: `{username, password, fulldomain, subdomain}`.

    NAP_ACME_REGISTER_FILE short-circuits the call, so the tests and the dev harness never
    talk to the real service. It may be a JSON file, or a directory of `<name>.json` files
    with a synthesised fallback for the dev harness. sudo's env_reset keeps it unreachable
    in production.
    """
    seam = ctx.acme_register_file
    if seam:
        path = seam
        if os.path.isdir(seam):
            candidate = os.path.join(seam, name + ".json")
            if os.path.isfile(candidate):
                path = candidate
            else:
                return {"username": "dev", "password": "dev", "subdomain": name,
                        "fulldomain": name.replace(".", "-") + ".auth.acme-dns.io"}
        with open(path, "r", encoding="utf-8") as handle:
            return json.load(handle)
    import urllib.request
    request = urllib.request.Request(ctx.acme_register_url, data=b"", method="POST")
    with urllib.request.urlopen(request, timeout=30) as response:  # noqa: S310 - https, fixed
        return json.loads(response.read().decode("utf-8"))


def write_registrations(ctx: Context, data: dict, log: Log, backup: str | None = None) -> str:
    """Replace registrations.json atomically, 0600, keeping one backup of the original."""
    import tempfile
    import time
    if backup is None:
        backup = "%s.bak-%s" % (ctx.reg_file, time.strftime("%Y%m%d%H%M%S"))
        shutil.copy2(ctx.reg_file, backup)
    directory = os.path.dirname(ctx.reg_file) or "."
    handle, tmp = tempfile.mkstemp(dir=directory, prefix=".registrations-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            json.dump(data, stream, indent=2, sort_keys=True)
            stream.write("\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, ctx.reg_file)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    log("wrote %s (%d names, backup %s)" % (ctx.reg_file, len(data), os.path.basename(backup)))
    return backup


def action_register(ctx: Context, args, log: Log) -> dict:
    """Register names with acme-dns and report the CNAME to create.

    Additive and reversible: it never touches nginx, never issues a certificate and never
    reloads. It writes one root-owned file (`registrations.json`), which is the only reason
    it needs root at all.
    """
    names: list[str] = []
    for raw in normalise_names(list(args.names)):
        validate_name(raw)
        if raw not in names:
            names.append(raw)
    if not names:
        raise Fail(EXIT_USAGE, "usage", "at least one name is required")
    if not os.path.isfile(ctx.reg_file):
        raise Fail(EXIT_PREREQ, "registrations_missing",
                   "%s does not exist — deploy/install.sh creates it on a fresh host; if it was "
                   "lost, restore it from the other host or a backup rather than starting from an "
                   "empty file" % ctx.reg_file)

    registered = registrations(ctx)
    rows = []
    for name in names:
        entry = registered.get(name) or {}
        rows.append({"name": name, "cname": "_acme-challenge." + name,
                     "target": str(entry.get("fulldomain") or ""),
                     "already_registered": bool(entry)})
    dry_run = bool(getattr(args, "dry_run", False))
    adopt = bool(getattr(args, "adopt", False))
    share = bool(getattr(args, "share", False))
    result = {"schema": SCHEMA, "ok": True, "error": None, "action": "register",
              "dry_run": dry_run, "applied": False, "adopted": adopt,
              "registrations_file": ctx.reg_file, "names": rows,
              "counts": {"before": len(registered), "after": len(registered)}}

    if adopt:
        # Another host registered the name; this one only needs the same account written locally.
        # The payload arrives on stdin, never in argv, so it never shows up in `ps`.
        incoming = _adopted(names)
        for row in rows:
            entry = incoming[row["name"]]
            registered[row["name"]] = entry
            row["target"] = str(entry.get("fulldomain") or "")
            row["already_registered"] = True
        if dry_run:
            log("%d names would adopt the shared acme-dns registration" % len(rows))
            return result
        write_registrations(ctx, registered, log)
        result["applied"] = True
        result["counts"]["after"] = len(registered)
        return result

    pending = [row for row in rows if not row["already_registered"]]
    if not pending:
        log("every name is already registered with acme-dns")
        result["applied"] = True
        _share_registrations(result, rows, registered, share)
        return result
    if dry_run:
        log("%d of %d names would be registered: %s" % (
            len(pending), len(rows), ", ".join(row["name"] for row in pending)))
        return result

    backup = None
    for row in pending:
        try:
            response = fetch_registration(ctx, row["name"])
        except Exception as exc:  # noqa: BLE001 - any failure means "do not half-write"
            raise Fail(EXIT_CERTBOT, "acme_dns_failed",
                       "acme-dns registration failed for %s: %s"
                       % (row["name"], exc)) from exc
        target = str((response or {}).get("fulldomain") or "")
        if not target:
            raise Fail(EXIT_CERTBOT, "acme_dns_failed",
                       "acme-dns returned no fulldomain for %s" % row["name"])
        registered[row["name"]] = response
        backup = write_registrations(ctx, registered, log, backup)
        row["target"] = target
        row["already_registered"] = True
        log("registered %s -> %s" % (row["name"], target))
    result["applied"] = True
    result["counts"]["after"] = len(registered)
    _share_registrations(result, rows, registered, share)
    return result


def _share_registrations(result: dict, rows: list[dict], registered: dict, share: bool) -> None:
    """`--share` puts the credentials in the JSON so the console can copy them to the other host.

    Only the console's inline registration uses it, and it is synchronous: that output is never
    written to the jobs table, so the password exists in memory and in the sealed database row.
    """
    if not share:
        return
    result["shared"] = True
    for row in rows:
        entry = registered.get(row["name"]) or {}
        if entry.get("fulldomain"):
            row["registration"] = dict(entry)


def _adopted(names: list[str]) -> dict:
    """Read `{name: registration}` from stdin: the credentials arrive on the pipe, not argv."""
    try:
        raw = sys.stdin.read() if not sys.stdin.isatty() else ""
    except OSError as exc:
        raise Fail(EXIT_USAGE, "usage", "cannot read the adopted registration: %s" % exc) from exc
    try:
        data = json.loads(raw or "{}")
    except ValueError as exc:
        raise Fail(EXIT_USAGE, "usage",
                   "the adopted registration is not valid JSON: %s" % exc) from exc
    if not isinstance(data, dict):
        raise Fail(EXIT_USAGE, "usage", "the adopted registration must be a JSON object")
    if isinstance(data.get("registrations"), dict):
        data = data["registrations"]
    out = {}
    for name in names:
        entry = data.get(name)
        if not isinstance(entry, dict) or not entry.get("fulldomain"):
            raise Fail(EXIT_PREREQ, "prereq_missing",
                       "no adopted registration was supplied for %s" % name)
        out[name] = entry
    return out


# --------------------------------------------------------------------------- locking
class Lock:
    """Non-blocking exclusive lock; a second concurrent run exits 7."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.handle = None

    def __enter__(self) -> "Lock":
        directory = os.path.dirname(self.path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
        self.handle = open(self.path, "a+")
        try:
            if os.name == "posix":
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            else:  # pragma: no cover - development on Windows only
                import msvcrt
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_NBLCK, 1)
        except OSError as exc:
            self.handle.close()
            self.handle = None
            if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
                raise Fail(EXIT_BUSY, "busy", "another nginx-add-proxy run is in progress") from exc
            raise
        return self

    def __exit__(self, *_exc) -> None:
        if self.handle is None:
            return
        try:
            if os.name == "posix":
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_UN)
            else:  # pragma: no cover
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self.handle.close()
            self.handle = None


# --------------------------------------------------------------------------- filesystem

#: Every file written since the last successful command, with what was there before.
#: A SIGTERM between writing a vhost and reloading nginx has to put these back (DESIGN §5.9).
_PENDING_WRITES: dict[str, str | None] = {}


def write_atomic(path: str, content: str, mode: int = 0o644) -> None:
    if path not in _PENDING_WRITES:
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                _PENDING_WRITES[path] = handle.read()
        except OSError:
            _PENDING_WRITES[path] = None
    directory = os.path.dirname(path)
    handle, tmp = tempfile.mkstemp(prefix=".nginx-add-proxy-", dir=directory)
    try:
        with os.fdopen(handle, "w", encoding="utf-8", newline="\n") as stream:
            stream.write(content)
        os.chmod(tmp, mode)
        os.replace(tmp, path)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def commit_writes() -> None:
    """The command succeeded: its writes are the new state, not rollback material."""
    _PENDING_WRITES.clear()


def rollback_writes() -> list[str]:
    """Undo every write since the last commit. Returns the paths that were restored."""
    restored: list[str] = []
    for path, previous in list(_PENDING_WRITES.items()):
        try:
            if previous is None:
                if os.path.exists(path):
                    os.unlink(path)
                    restored.append(path)
            else:
                # `path` is already registered, so the inner write cannot re-register it.
                write_atomic(path, previous)
                restored.append(path)
        except OSError:
            continue
    _PENDING_WRITES.clear()
    return restored


def _install_signal_handlers() -> None:
    """SIGTERM/SIGINT/SIGHUP roll back a half-applied vhost instead of leaving it behind."""
    def handler(signum, _frame):
        restored = rollback_writes()
        sys.stderr.write("\n==> interrupted (signal %d); restored %s\n"
                         % (signum, ", ".join(restored) or "nothing"))
        sys.stderr.flush()
        raise SystemExit(128 + signum)

    for name in ("SIGTERM", "SIGINT", "SIGHUP"):
        number = getattr(signal, name, None)
        if number is None:
            continue
        try:
            signal.signal(number, handler)
        except (ValueError, OSError):  # pragma: no cover - not the main thread
            continue


def archive(ctx: Context, path: str, reason: str) -> str | None:
    if not os.path.exists(path):
        return None
    os.makedirs(ctx.archive_dir, exist_ok=True)
    stamp = _stamp()
    target = os.path.join(ctx.archive_dir, "%s-%s-%s" % (reason, stamp, os.path.basename(path)))
    shutil.move(path, target)
    _touch_now(target)  # the time it was archived, not the source file's time (VERIFY A6)
    prune_archives(ctx, os.path.basename(path))
    return target


def _stamp() -> str:
    import time
    return time.strftime("%Y%m%d%H%M%S")


def enable(ctx: Context, link_name: str, target: str) -> None:
    """Symlink sites-enabled/<link_name> to `target`, keeping whatever name the file has.

    `include sites-enabled/*` loads every entry regardless of extension, so the link
    name is the file's own name — never a `primary + ".conf"` guess — and the suffix is
    only our creation convention, not a requirement.

    Falls back to a hard link, then to a copy, only where symlinks are unavailable
    (a Windows development box) — on the hosts this is always a symlink.
    """
    os.makedirs(ctx.sites_enabled, exist_ok=True)
    link = os.path.join(ctx.sites_enabled, link_name)
    if os.path.abspath(link) == os.path.abspath(target):
        return  # already the file itself (a hard-linked development tree)
    if os.path.islink(link) or os.path.exists(link):
        os.unlink(link)
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        try:
            os.link(target, link)
        except OSError:
            shutil.copy2(target, link)


def disable(ctx: Context, link_name: str) -> None:
    link = os.path.join(ctx.sites_enabled, link_name)
    if os.path.islink(link) or os.path.exists(link):
        os.unlink(link)


def enabled_link(ctx: Context, target: str) -> str | None:
    """The sites-enabled entry that loads `target`, whatever the link is called."""
    directory = ctx.sites_enabled
    if not os.path.isdir(directory):
        return None
    real = os.path.realpath(target)
    for entry in sorted(os.listdir(directory)):
        path = os.path.join(directory, entry)
        if os.path.realpath(path) == real:
            return entry
        try:
            # A development tree may hard-link instead of symlinking; samefile sees through both.
            if os.path.samefile(path, target):
                return entry
        except OSError:
            continue
    return None


def _touch_now(path: str) -> None:
    try:
        os.utime(path, None)
    except OSError:
        pass


def archive_copy(ctx: Context, path: str, reason: str) -> str:
    """Copy a vhost into the archive and return its path. `disable` keeps the original file."""
    os.makedirs(ctx.archive_dir, exist_ok=True)
    stamp = _stamp()
    name = os.path.basename(path)
    target = os.path.join(ctx.archive_dir, "%s-%s-%s" % (reason, stamp, name))
    counter = 2
    while os.path.exists(target):  # two operations in one second must not overwrite each other
        target = os.path.join(ctx.archive_dir, "%s-%s-%d-%s" % (reason, stamp, counter, name))
        counter += 1
    shutil.copy(path, target)  # data only: the archive's own mtime must be *when* it was archived
    os.chmod(target, 0o644)
    _touch_now(target)
    prune_archives(ctx, name)
    return target


def snapshot_before_write(ctx: Context, path: str, content: str | None) -> str | None:
    """A `pre-<stamp>-<file>` copy of the vhost as it was, before a change replaces it.

    Every write goes through `apply_file`, so every change verb (edit-block, remove-names,
    issue-cert, restore, add, add-names, add-block, disable/enable) leaves an undo point
    (VERIFY A6). The console lists them under *Previous versions*.
    """
    if content is None:
        return None
    os.makedirs(ctx.archive_dir, exist_ok=True)
    stamp = _stamp()
    name = os.path.basename(path)
    target = os.path.join(ctx.archive_dir, "pre-%s-%s" % (stamp, name))
    counter = 2
    while os.path.exists(target):
        target = os.path.join(ctx.archive_dir, "pre-%s-%d-%s" % (stamp, counter, name))
        counter += 1
    with open(target, "w", encoding="utf-8", newline="\n") as handle:
        handle.write(content)
    os.chmod(target, 0o644)
    _touch_now(target)
    prune_archives(ctx, name)
    return target


ARCHIVE_KEEP = 20


def prune_archives(ctx: Context, filename: str, keep: int = ARCHIVE_KEEP) -> None:
    """Retention for the flat `pre-`/`failed-`/`disabled-` copies (VERIFY B: it grew forever).

    Only flat files are pruned; a backup directory also holds the renewal file and is left alone.
    """
    try:
        rows = [row for row in site_archives(ctx, filename) if os.path.isfile(row["path"])]
    except OSError:
        return
    for row in rows[keep:]:
        try:
            os.unlink(row["path"])
        except OSError:
            continue


#: `pre-<stamp>-<file>`, `failed-<stamp>-<file>`, `disabled-<stamp>-<file>`, with an optional
#: collision counter. The captured owner is the *whole* trailing name, so `app` cannot claim
#: `my-app` (VERIFY A5).
ARCHIVE_RE = re.compile(r"^(?:failed|disabled|pre)-\d{14}(?:-\d+)?-(?P<owner>.+)$")


def _archive_owner(entry: str) -> str:
    match = ARCHIVE_RE.match(entry)
    return match.group("owner") if match else ""


def _iso_time(epoch: float) -> str:
    import datetime
    return datetime.datetime.fromtimestamp(epoch, datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def site_archives(ctx: Context, filename: str) -> list[dict]:
    """The archived copies that belong to one site file, newest first.

    Every archive name ends in the vhost's own file name (the helper writes
    `<reason>-<stamp>-<file>`), and an `add-names` backup is a directory holding the same file.
    Matching is on the final path component, never a substring, so `app` cannot claim `myapp`.
    """
    if not os.path.isdir(ctx.archive_dir):
        return []
    matches: list[str] = []
    for entry in sorted(os.listdir(ctx.archive_dir)):
        path = os.path.join(ctx.archive_dir, entry)
        if os.path.isfile(path):
            # `failed-<stamp>-<file>`, `disabled-<stamp>-<file>`, `pre-<stamp>-<file>`: the owner
            # must be the whole trailing name, so `app` cannot claim `my-app` (VERIFY A5).
            if _archive_owner(entry) == filename or entry == filename:
                matches.append(path)
            continue
        # `add-names` and `lift-shared` write a directory holding the vhost under its own name.
        inner = os.path.join(path, filename)
        if os.path.isfile(inner):
            matches.append(inner)
    rows = []
    for path in matches:
        try:
            stat = os.stat(path)
        except OSError:
            continue
        stamp = _iso_time(stat.st_mtime)
        # `mtime` is what the console renders; `time` is kept as the plain "when" field for the
        # CLI/JSON reader, so neither name is a surprise.
        rows.append({"path": path, "file": os.path.basename(path), "size": stat.st_size,
                     "mtime": stamp, "time": stamp, "mtime_epoch": stat.st_mtime,
                     "sha256": _file_sha256(path)})
    rows.sort(key=lambda row: (row["mtime_epoch"], row["path"]), reverse=True)
    for row in rows:
        row.pop("mtime_epoch", None)
    return rows


def _file_sha256(path: str) -> str:
    """The content hash of an archived vhost: how two hosts name *the same* version.

    Archive file names carry a per-host timestamp, so a path from one host means nothing on the
    other. The hash does: the console restores a version by hash, and each host copies back its
    own identical file, so the hosts cannot end up serving different configs (VERIFY A2).
    """
    import hashlib
    digest = hashlib.sha256()
    try:
        with open(path, "rb") as handle:
            for chunk in iter(lambda: handle.read(65536), b""):
                digest.update(chunk)
    except OSError:
        return ""
    return digest.hexdigest()


SHA256_RE = re.compile(r"^[0-9a-f]{64}$")


def resolve_archive(ctx: Context, value: str, filename: str) -> str:
    """Validate a restore source: inside the archive directory, and this site's own file.

    Spaces are allowed: argv is a list, never a shell, and the development checkout lives under a
    path with one. Newlines and NUL are not, and the resolved path must stay inside the archive.
    """
    text = (value or "").strip()
    if not text or text.startswith("-") or any(ch in text for ch in "\x00\r\n\t"):
        raise Fail(EXIT_USAGE, "invalid_archive", "invalid archive path")
    if SHA256_RE.match(text):
        # A version named by content: this host's own copy of it, whatever it is called here.
        for row in site_archives(ctx, filename):
            if row.get("sha256") == text:
                return os.path.realpath(row["path"])
        raise Fail(EXIT_PREREQ, "archive_missing",
                   "no archived copy of %s with that content on this host" % filename)
    candidate = text if os.path.isabs(text) else os.path.join(ctx.archive_dir, text)
    root = os.path.realpath(ctx.archive_dir)
    real = os.path.realpath(candidate)
    if not (real == root or real.startswith(root + os.sep)):
        raise Fail(EXIT_CONFLICT, "archive_outside",
                   "that archive is not under %s" % ctx.archive_dir)
    if not os.path.isfile(real):
        raise Fail(EXIT_PREREQ, "archive_missing", "no such archive: %s" % text)
    base = os.path.basename(real)
    parent = os.path.realpath(os.path.dirname(real))
    inline_backup = base == filename and parent != root  # an add-names/lift/older backup directory
    if _archive_owner(base) != filename and not inline_backup:
        raise Fail(EXIT_CONFLICT, "archive_not_for_site",
                   "%s is not an archived copy of %s" % (base, filename))
    return real


# --------------------------------------------------------------------------- actions

def check_map(ctx: Context) -> None:
    """The template needs $connection_upgrade, defined by a map block in the nginx config."""
    pattern = re.compile(r"map\s+\S+\s+\$connection_upgrade\s*\{")
    for root, _dirs, files in os.walk(ctx.nginx_dir):
        for item in files:
            path = os.path.join(root, item)
            try:
                with open(path, "r", encoding="utf-8", errors="replace") as handle:
                    if pattern.search(strip_comments(handle.read())):
                        return
            except OSError:
                continue
    raise Fail(EXIT_PREREQ, "prereq_missing",
               "no $connection_upgrade map anywhere under %s — the vhost template needs it"
               % ctx.nginx_dir)


def server_args(ctx: Context) -> list[str]:
    """`--staging`, or `--server URL`, when a test host asked for a different ACME server."""
    if not ctx.certbot_server:
        return []
    if ctx.certbot_server == "staging":
        return ["--staging"]
    return ["--server", ctx.certbot_server]


def issue(ctx: Context, names: list[str], cert_name: str, log: Log) -> tuple[str, str]:
    primary = names[0]
    argv = ctx.certbot + [
        "certonly", "--manual", "--preferred-challenges", "dns",
        "--manual-auth-hook", ctx.acme_hook,
        "--deploy-hook", "systemctl reload nginx",
        "--non-interactive",
        "--cert-name", cert_name,
    ] + server_args(ctx)
    for name in names:
        argv.extend(["-d", name])
    log("issuing a certificate for %s (%s)" % (primary, ", ".join(names)))
    proc = run(argv, timeout=600)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise Fail(EXIT_CERTBOT, "certbot_failed",
                   "certbot failed (exit %d): %s" % (proc.returncode, tail[-1] if tail else "no output"))
    fullchain, key = ctx.live_paths(cert_name)
    if not os.path.isfile(fullchain):
        raise Fail(EXIT_CERTBOT, "certbot_failed",
                   "certbot reported success but %s does not exist" % fullchain)
    return fullchain, key


def expand(ctx: Context, names: list[str], cert_name: str, log: Log) -> tuple[str, str]:
    """Add names to an existing lineage, keeping every SAN and the primary first."""
    current = cert_names(ctx, ctx.live_paths(cert_name)[0])
    ordered = [cert_name] + [n for n in current if n != cert_name]
    ordered += [n for n in names if n not in ordered]
    argv = ctx.certbot + [
        "certonly", "--manual", "--preferred-challenges", "dns",
        "--manual-auth-hook", ctx.acme_hook,
        "--deploy-hook", "systemctl reload nginx",
        "--non-interactive", "--expand",
        "--cert-name", cert_name,
    ] + server_args(ctx)
    for name in ordered:
        argv.extend(["-d", name])
    log("expanding the certificate for %s with %s" % (cert_name, ", ".join(names)))
    proc = run(argv, timeout=600)
    if proc.returncode != 0:
        tail = (proc.stderr or proc.stdout or "").strip().splitlines()
        raise Fail(EXIT_CERTBOT, "certbot_failed",
                   "certbot failed (exit %d): %s" % (proc.returncode, tail[-1] if tail else "no output"))
    return ctx.live_paths(cert_name)


def nginx_test(ctx: Context) -> dict:
    proc = run(ctx.nginx + ["-t"], timeout=60)
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return {"ok": proc.returncode == 0, "output": output}


def reload_nginx(ctx: Context) -> dict:
    proc = run(ctx.systemctl + ["reload", "nginx"], timeout=60)
    output = ((proc.stdout or "") + (proc.stderr or "")).strip()
    return {"ok": proc.returncode == 0, "output": output}


def apply_file(ctx: Context, result: dict, *, path: str, content: str,
               previous: str | None) -> None:
    """Write the vhost and pass it through the nginx -t gate, rolling back on failure.

    `path` is the file that was actually read: a managed file may be named anything that
    `include sites-enabled/*` picks up, so nothing here may rebuild the path from a name.
    """
    link_name = os.path.basename(path)
    if previous is not None and previous != content:
        # An undo point for every change, before anything is written (VERIFY A6).
        snapshot_before_write(ctx, path, previous)
    write_atomic(path, content)
    enable(ctx, link_name, path)
    test = nginx_test(ctx)
    result["nginx_test"] = test
    if test["ok"]:
        loaded = reload_nginx(ctx)
        result["reload"] = loaded
        if not loaded["ok"]:
            # DESIGN §5.6: a failed reload puts the old vhost back (exit 8), or the next reload
            # would load a change nobody could apply.
            if previous is not None:
                write_atomic(path, previous)
                enable(ctx, link_name, path)
            else:
                disable(ctx, link_name)
            result["applied"] = False
            raise Fail(EXIT_RELOAD, "reload_failed",
                       "the vhost is valid but reloading nginx failed: %s — the previous vhost "
                       "was restored" % loaded["output"], data=result)
        result["applied"] = True
        return

    # Rejected by nginx: keep it for inspection, put the previous state back.
    os.makedirs(ctx.archive_dir, exist_ok=True)
    archived = os.path.join(ctx.archive_dir, "failed-%s-%s" % (_stamp(), os.path.basename(path)))
    shutil.move(path, archived)
    disable(ctx, link_name)
    if previous is not None:
        write_atomic(path, previous)
        enable(ctx, link_name, path)
    result["archived"] = archived
    result["applied"] = False
    raise Fail(EXIT_NGINX_TEST, "nginx_test_failed",
               "nginx -t rejected the new vhost; the previous state was restored, "
               "the rejected file is in %s" % archived, data=result)


def _upstream_ok(reach: dict[tuple[str, int], bool], host: str, port: int) -> bool:
    """One probe per distinct upstream per inventory run, and a short timeout.

    Eight blocks usually share one upstream; probing each with the 2 s connect timeout turned a
    snapshot into a 40 s wait, which delayed every inventory refresh.
    """
    key = (host, int(port or 0))
    if key not in reach:
        reach[key] = upstream_reachable(host, key[1], timeout=0.4)
    return reach[key]


def _block_args(names, host, port, body, cert, key, cert_name, tls=True) -> dict:
    return {"names": names, "upstream_host": host, "upstream_port": port, "max_body": body,
            "cert": cert, "key": key, "cert_name": cert_name, "tls": tls}


def action_add(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    names = normalise_names([args.name] + list(args.alias or []))
    for name in names:
        validate_name(name)
    if len(names) > MAX_NAMES:
        raise Fail(EXIT_USAGE, "too_many_names", "at most %d names per site" % MAX_NAMES)
    port = validate_port(args.port)
    host = validate_host(args.host)
    body = validate_body(args.max_body)
    primary = names[0]

    # The file check comes first: a disabled site still owns its file (and its primary name), and
    # `add` on it is `site_exists` — the answer the CLI has always given — not `name_in_use`.
    if os.path.exists(ctx.site_path(primary)):
        raise Fail(EXIT_CONFLICT, "site_exists",
                   "%s already exists — use add-names to extend it" % ctx.site_path(primary))
    for name in names:
        holder = name_in_use(ctx, name)
        if holder:
            raise Fail(EXIT_CONFLICT, "name_in_use",
                       "%s already appears in %s" % (name, holder))
    no_cert = bool(getattr(args, "no_cert", False))
    if not no_cert:
        check_map(ctx)

    result: dict = {
        "schema": SCHEMA, "ok": True, "error": None,
        "action": "add", "dry_run": bool(args.dry_run), "applied": False,
        "site": primary,
        "names": {"before": [], "after": names, "added": names},
        "upstream": {"host": host, "port": port, "reachable": upstream_reachable(host, port)},
        "cert": {"mode": None, "cert_name": None, "foreign": False},
        "prereqs": [], "vhost": {"path": ctx.site_path(primary), "action": "create", "diff": ""},
        "warnings": [], "nginx_test": None, "reload": None, "probes": [], "archived": None,
    }

    covering = find_covering_cert(ctx, names)
    if no_cert:
        # Proxy only: the file is HTTP on port 80 until the operator obtains a certificate with
        # certbot's HTTP challenge (the console shows the exact command). No lineage, no map
        # needed — the template uses the literal `Connection "Upgrade"`.
        result["cert"] = {"mode": "none", "cert_name": primary, "foreign": False}
        cert, key = "", ""
        result["warnings"].append(
            "no certificate yet: run certbot with the HTTP challenge for %s, then nginx -t"
            % ", ".join(names))
    elif covering:
        result["cert"] = {"mode": "reuse", "cert_name": covering, "foreign": covering != primary}
        cert, key = ctx.live_paths(covering)
        log("reusing the certificate %s for %s" % (covering, ", ".join(names)))
    else:
        if os.path.isdir(os.path.join(ctx.live_dir, primary)):
            raise Fail(EXIT_CONFLICT, "lineage_conflict",
                       "a certificate lineage named %s already exists but does not cover %s"
                       % (primary, ", ".join(names)))
        result["cert"] = {"mode": "issue", "cert_name": primary, "foreign": False}
        result["prereqs"] = check_prereqs(ctx, names, registrations(ctx))
        cert, key = ctx.live_paths(primary)

    content = render_file(site=primary, blocks=[_block_args(
        names, host, port, body, cert, key, result["cert"]["cert_name"], tls=not no_cert)])
    result["vhost"]["diff"] = content

    if not no_cert and result["cert"]["mode"] in ("issue", "expand"):
        # The dry run is the check. DESIGN §5.5 puts prerequisites before the dry-run return, and
        # the console chains the real run straight after a passing dry run — so a missing record
        # has to fail here, or the chain would start a run it already knows will fail.
        require_prereqs(result["prereqs"], dict(result, ok=True, error=None), ctx=ctx)

    if args.dry_run:
        return result

    if result["cert"]["mode"] == "issue":
        require_prereqs(result["prereqs"], dict(result, ok=True, error=None), ctx=ctx)
        cert, key = issue(ctx, names, primary, log)
        content = render_file(site=primary, blocks=[_block_args(
            names, host, port, body, cert, key, primary)])
        result["vhost"]["diff"] = content

    apply_file(ctx, result, path=ctx.site_path(primary), content=content, previous=None)
    log("wrote %s" % ctx.site_path(primary))
    if no_cert:
        # HTTPS does not exist yet; probing it would only add a misleading 000.
        return result
    result["probes"] = [probe(ctx, name) for name in names]
    for item in result["probes"]:
        if item["status"] == "000":
            result["warnings"].append("no response on loopback for https://%s/" % item["name"])
    return result


def logical_blocks(site: "Site") -> list[dict]:
    """One entry per block: the TLS block and its port-80 redirect describe the same block.

    certbot writes (and `render_redirect` writes) a `listen 80` block beside the TLS one, with the
    same `server_name`. Counting it as a second block made `add-names` ask which of the two to edit.
    """
    unique: dict[str, dict] = {}
    for block in site.blocks_meta:
        if not block["names"]:
            continue
        known = unique.get(block["block"])
        if known is None or (block.get("has_cert") and not known.get("has_cert")):
            unique[block["block"]] = block
    return list(unique.values())


def _target_block(site: "Site", wanted: str | None) -> dict:
    meta = logical_blocks(site)
    if not meta:
        raise Fail(EXIT_CONFLICT, "not_managed",
                   "%s has no server block this tool is allowed to change" % site.path)
    if wanted:
        for block in meta:
            if block["block"] == wanted or wanted in block["names"]:
                return block
        raise Fail(EXIT_CONFLICT, "no_such_block", "no block %r in %s" % (wanted, site.path))
    if len(meta) == 1:
        return meta[0]
    raise Fail(EXIT_USAGE, "block_required",
               "%s holds %d blocks — name the one to extend" % (site.path, len(meta)))


def _blocks_using_lineage(ctx: Context, site: "Site", block: dict, name: str) -> list[str]:
    """Other blocks that point at this lineage — so it is not this block's to change."""
    found: list[str] = []
    for other in available_sites(ctx):
        for candidate in other.blocks_meta:
            if not candidate.get("has_cert") or candidate["cert_name"] != name:
                continue
            if other.path == site.path and candidate["index"] == block["index"]:
                continue
            found.append("%s in %s" % (candidate["block"], os.path.basename(other.path)))
    return found


def _cert_owned_by_block(ctx: Context, site: "Site", block: dict) -> bool:
    """True when this block's lineage is named after it, has it, and no other block uses it."""
    name = block["cert_name"]
    if not name or name != block["block"] or not block.get("has_cert"):
        return False
    return not _blocks_using_lineage(ctx, site, block, name)


SERVER_NAME_LINE = re.compile(r"(?m)^(\s*server_name\s+)([^;]*)(;)")


def add_names_to_block_text(text: str, names: list[str]) -> str:
    """Add names to a block's `server_name` line, and change nothing else.

    Re-rendering the block into the simple-proxy template would silently drop whatever a
    hand-written block keeps in its body — extra locations, `if` blocks, CORS headers, rewrites. The
    change is about one line, so only one line is touched and every other byte stays.
    """
    match = SERVER_NAME_LINE.search(text)
    if not match:
        raise Fail(EXIT_USAGE, "no_server_name",
                   "that block has no server_name line to add names to")
    return text[:match.start(2)] + " ".join(names) + text[match.end(2):]


def _update_header_line(raw: str, block: dict, key: str, value: str) -> str:
    """Rewrite one `# key: value` line in the header beside a block, and nothing else.

    `blocks_meta` reads a block's facts from those comments, so leaving one behind would make the
    console show the old value after the change. For the first block the chunk starts at byte 0
    (the file header); for a later block it starts at its own header, never at the file header —
    rewriting that would rename the first block.
    """
    begin = 0 if block["index"] == 0 else block["header_start"]
    stop = block["start"]
    chunk = raw[begin:stop]
    pattern = r"(?m)^# %s: .*$" % re.escape(key)
    return raw[:begin] + re.sub(pattern, "# %s: %s" % (key, value), chunk) + raw[stop:]


def _update_names_header(raw: str, block: dict, names: list[str]) -> str:
    return _update_header_line(raw, block, "names", " ".join(names))


def _update_cert_name_header(raw: str, block: dict, cert_name: str) -> str:
    return _update_header_line(raw, block, "cert-name", cert_name)


def _update_http_redirects(raw: str, old_names: list[str], new_names: list[str]) -> str:
    """Keep the file's port-80 redirect blocks in step with the new name list.

    certbot's block (and the one `render_redirect` writes) has no `ssl_certificate`, so it is not
    the block being edited — but it is the half that answers `http://`. Adding a name only to the
    443 block left the new name with no HTTP listener at all (REVIEW 1.5). certbot's block spells
    the redirect as one `if ($host = …)` per name, which cannot be extended a line at a time, so
    the block is rewritten as the plain redirect that serves every name in it.
    """
    site = Site("<memory>", enabled=True, raw=raw)
    spans = [(block["start"], block["end"]) for block in site.blocks_meta
             if not block.get("has_cert") and block["names"]
             and set(block["names"]) <= set(old_names)
             and ("return 301" in raw[block["start"]:block["end"]]
                  or "if ($host =" in raw[block["start"]:block["end"]])]
    for start, end in reversed(spans):
        raw = raw[:start] + render_redirect(new_names).rstrip("\n") + raw[end:]
    return raw


def _remove_http_redirects(raw: str, names: list[str]) -> tuple[str, list[str]]:
    """Drop the port-80 blocks that serve exactly these names, and say which went.

    Used when a block moves into its own file: its redirect belongs with it, or the old file keeps
    a block card for a name it no longer serves over TLS and the two files both claim port 80
    (VERIFY: after extraction, `planckly` still showed a chat2 card and nginx warned about a
    conflicting server name).
    """
    site = Site("<memory>", enabled=True, raw=raw)
    spans: list[tuple[int, int]] = []
    removed: list[str] = []
    for block in site.blocks_meta:
        body = raw[block["start"]:block["end"]]
        if block.get("has_cert") or not block["names"]:
            continue
        if set(block["names"]) <= set(names) and ("return 301" in body or "if ($host =" in body):
            spans.append((block["start"], block["end"]))
            removed.extend(block["names"])
    for start, end in reversed(spans):
        # take the blank line that separated the block, so the file does not grow a gap
        head = raw[:start]
        head = re.sub(r"\n\n$", "\n", head)
        raw = head + raw[end:].lstrip("\n")
    return re.sub(r"\n{3,}", "\n\n", raw), sorted(set(removed))


PORT80_LISTEN = re.compile(r"(?m)^\s*listen\s+(?:\S*:)?80\b")


def _port80_names(raw: str) -> set[str]:
    """Names some server block in this text answers on port 80: a block with no certificate (a
    redirect or a plain-http site) or a TLS block that also listens on 80."""
    site = Site("<memory>", enabled=True, raw=raw)
    found: set[str] = set()
    for block in site.blocks_meta:
        text = raw[block["start"]:block["end"]]
        if not block.get("has_cert") or PORT80_LISTEN.search(strip_comments(text)):
            found.update(block["names"])
    return found


def _ensure_http_redirect(ctx: Context, raw: str, path: str, names: list[str],
                          pending: dict[str, str] | None = None) -> tuple[str, list[str]]:
    """Append a port-80 redirect for the names nothing answers on port 80 for.

    `_update_http_redirects` only extends a redirect the file already has. A block extracted into a
    file of its own leaves its redirect behind in the old file (where it still works for the old
    names), so a name added later had no HTTP listener anywhere and `http://name` fell through to
    the default server (VERIFY A3). Names some other file already redirects are left alone: a
    second `listen 80` for the same name would only make nginx warn and pick one.

    `pending` holds files this same command is rewriting, by path, so they count as they will be.
    """
    pending = pending or {}
    covered = _port80_names(raw)
    mine = os.path.realpath(path)
    seen: set[str] = set()
    for other in available_sites(ctx):
        real = os.path.realpath(other.path)
        if real == mine:
            continue
        seen.add(real)
        covered |= _port80_names(pending.get(other.path, other.raw))
    for other_path, other_raw in pending.items():
        if os.path.realpath(other_path) not in seen and os.path.realpath(other_path) != mine:
            covered |= _port80_names(other_raw)
    missing = [name for name in names if name not in covered]
    if not missing:
        return raw, []
    return raw.rstrip("\n") + "\n\n" + render_redirect(missing), missing


def block_features(text: str) -> list[str]:
    """What a block has that the simple proxy template cannot express.

    The console shows this on the block card: it is the difference between a block this tool can
    re-render from scratch and one it must edit surgically.
    """
    features: list[str] = []
    locations = re.findall(r"(?m)^\s*location\s+(\S+)", text)
    extra = [loc for loc in locations if loc != "/"]
    if extra:
        features.append("%d extra location%s" % (len(extra), "" if len(extra) == 1 else "s"))
    if re.search(r"(?m)^\s*if\s*\(", text):
        features.append("if block%s" % ("s" if text.count("if (") > 1 else ""))
    for keyword, label in (("add_header", "add_header"), ("rewrite ", "rewrite"),
                           ("return ", "return"), ("access_log", "access_log"),
                           ("proxy_hide_header", "proxy_hide_header")):
        if keyword in text:
            features.append(label)
    return features


def action_add_names(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    site = find_site(ctx, args.site)
    block = _target_block(site, getattr(args, "block", None))
    requested = normalise_names(list(args.names))
    for name in requested:
        validate_name(name)
    current = list(block["names"])
    added = [name for name in requested if name not in current]
    if not added:
        raise Fail(EXIT_USAGE, "nothing_to_add",
                   "every requested name is already on block %s" % block["block"])
    if len(current) + len(added) > MAX_NAMES:
        raise Fail(EXIT_USAGE, "too_many_names", "at most %d names per block" % MAX_NAMES)
    for name in added:
        holder = name_in_use(ctx, name, ignore=site.path)
        if holder:
            raise Fail(EXIT_CONFLICT, "name_in_use", "%s already appears in %s" % (name, holder))
        for sibling in site.blocks_meta:
            if sibling["index"] != block["index"] and name in sibling["names"]:
                raise Fail(EXIT_CONFLICT, "name_in_use",
                           "%s is already in the block %s of the same file"
                           % (name, sibling["block"]))

    result: dict = {
        "schema": SCHEMA, "ok": True, "error": None,
        "action": "add-names", "dry_run": bool(args.dry_run), "applied": False,
        "site": site.primary, "block": block["block"],
        "names": {"before": current, "after": current + added, "added": added},
        "upstream": {"host": block["upstream_host"], "port": int(block["upstream_port"] or 0),
                     "reachable": upstream_reachable(block["upstream_host"],
                                                     int(block["upstream_port"] or 0))},
        "cert": {"mode": None, "cert_name": block["cert_name"], "foreign": False},
        "prereqs": [], "vhost": {"path": site.path, "action": "update", "diff": ""},
        "warnings": [], "nginx_test": None, "reload": None, "probes": [], "archived": None,
    }

    cert_name = block["cert_name"]
    no_cert = bool(getattr(args, "no_cert", False))
    if no_cert:
        # Add the names to the vhost only; leave the lineage alone. The console prints the
        # certbot HTTP-challenge command (or the DNS flow can be used later).
        result["cert"] = {"mode": "none", "cert_name": cert_name, "foreign": False}
        result["warnings"].append(
            "no certificate was issued: %s still does not cover %s"
            % (cert_name or "the certificate", ", ".join(added)))
    else:
        san = cert_names(ctx, ctx.live_paths(cert_name)[0]) if cert_name else []
        if san and all(covers(san, name) for name in added):
            result["cert"] = {"mode": "covered", "cert_name": cert_name, "foreign": False}
        elif _cert_owned_by_block(ctx, site, block):
            result["cert"] = {"mode": "expand", "cert_name": cert_name, "foreign": False}
            result["prereqs"] = check_prereqs(ctx, added, registrations(ctx))
        else:
            raise Fail(EXIT_CONFLICT, "cert_not_owned",
                       "the certificate %s is not owned by block %s — give the block its own "
                       "certificate (Issue Certificate on its card), then add the name"
                       % (cert_name or "?", block["block"]))

    new_names = current + added
    # One line, not a re-render: see add_names_to_block_text. The certificate is already right here
    # (expand keeps the lineage, covered needs no change), so the block needs nothing else.
    body = site.raw[block["start"]:block["end"]]
    new_raw = (site.raw[:block["start"]] + add_names_to_block_text(body, new_names)
               + site.raw[block["end"]:])
    new_raw = _update_names_header(new_raw, block, new_names)
    if not no_cert:
        # With no certificate, leave the existing port-80 redirect block alone: certbot's nginx
        # authenticator creates its own temporary listener for the challenge. A server-level
        # `return 301` for the new name would get in its way.
        new_raw = _update_http_redirects(new_raw, current, new_names)
        new_raw, redirected = _ensure_http_redirect(ctx, new_raw, site.path, new_names)
        if redirected:
            result["warnings"].append("added a port-80 redirect for %s" % ", ".join(redirected))
    result["vhost"]["diff"] = unified_diff(site.raw, new_raw, site.path)

    if result["cert"]["mode"] in ("issue", "expand"):
        require_prereqs(result["prereqs"], dict(result, ok=True, error=None), ctx=ctx)

    if args.dry_run:
        return result

    if result["cert"]["mode"] == "expand":
        backup_dir = os.path.join(ctx.archive_dir, "%s-%s" % (site.primary, _stamp()))
        os.makedirs(backup_dir, exist_ok=True)
        shutil.copy(site.path, os.path.join(backup_dir, os.path.basename(site.path)))
        _touch_now(os.path.join(backup_dir, os.path.basename(site.path)))
        renewal = os.path.join(ctx.renewal_dir, cert_name + ".conf")
        if os.path.isfile(renewal):
            shutil.copy(renewal, os.path.join(backup_dir, "renewal.conf"))
        # Expand keeps the same lineage, so the block's own certificate lines stay correct and the
        # body must not be re-rendered here either — only the server_name line moved.
        expand(ctx, added, cert_name, log)

    apply_file(ctx, result, path=site.path, content=new_raw, previous=site.raw)
    log("block %s now lists %s" % (block["block"], ", ".join(new_names)))
    result["probes"] = [probe(ctx, name) for name in new_names]
    for item in result["probes"]:
        if item["status"] == "000":
            result["warnings"].append("no response on loopback for https://%s/" % item["name"])
    return result


def action_remove_names(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    """Remove names from one block and rewrite only the lines that list them.

    The certificate is left alone: its SANs still cover the removed names, which is harmless (the
    lineage is not re-issued for fewer names unless asked). Removing the block's primary name is
    refused — that name is the block's identity and the lineage's name.
    """
    site = find_site(ctx, args.site)
    if not site.managed:
        raise Fail(EXIT_CONFLICT, "not_managed",
                   "%s was not written by this tool — edit it by hand" % site.path)
    block = _target_block(site, getattr(args, "block", None))
    requested = normalise_names(list(args.names))
    for name in requested:
        validate_name(name)
    current = list(block["names"])
    missing = [name for name in requested if name not in current]
    if missing:
        raise Fail(EXIT_USAGE, "not_on_block",
                   "%s is not on block %s" % (", ".join(missing), block["block"]))
    if block["block"] in requested or current[0] in requested:
        raise Fail(EXIT_USAGE, "primary_name",
                   "%s is the block's identity (the certificate is named after it) — extract the "
                   "block first if it must lose that name" % current[0])
    remaining = [name for name in current if name not in requested]
    if not remaining:
        raise Fail(EXIT_USAGE, "last_name",
                   "a block must keep at least one name — disable the site instead")
    result: dict = {
        "schema": SCHEMA, "ok": True, "error": None,
        "action": "remove-names", "dry_run": bool(args.dry_run), "applied": False,
        "site": site.primary, "block": block["block"],
        "names": {"before": current, "after": remaining, "removed": requested},
        "upstream": {"host": block["upstream_host"], "port": int(block["upstream_port"] or 0),
                     "reachable": upstream_reachable(block["upstream_host"],
                                                     int(block["upstream_port"] or 0))},
        "cert": {"mode": "unchanged", "cert_name": block["cert_name"], "foreign": False},
        "prereqs": [], "vhost": {"path": site.path, "action": "update", "diff": ""},
        "warnings": [], "nginx_test": None, "reload": None, "probes": [], "archived": None,
    }
    body = site.raw[block["start"]:block["end"]]
    new_raw = (site.raw[:block["start"]] + add_names_to_block_text(body, remaining)
               + site.raw[block["end"]:])
    new_raw = _update_names_header(new_raw, block, remaining)
    new_raw = _update_http_redirects(new_raw, current, remaining)
    result["vhost"]["diff"] = unified_diff(site.raw, new_raw, site.path)
    if args.dry_run:
        return result

    apply_file(ctx, result, path=site.path, content=new_raw, previous=site.raw)
    log("block %s no longer serves %s" % (block["block"], ", ".join(requested)))
    result["probes"] = [probe(ctx, name) for name in remaining]
    for item in result["probes"]:
        if item["status"] == "000":
            result["warnings"].append("no response on loopback for https://%s/" % item["name"])
    return result


def action_add_block(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    """Add another server block to a managed file, with its own certificate."""
    site = find_site(ctx, args.site)
    names = normalise_names([args.name] + list(args.alias or []))
    for name in names:
        validate_name(name)
    if len(names) > MAX_NAMES:
        raise Fail(EXIT_USAGE, "too_many_names", "at most %d names per block" % MAX_NAMES)
    primary = names[0]
    port = validate_port(args.port)
    host = validate_host(args.host)
    body = validate_body(args.max_body)

    if any(block["block"] == primary for block in site.blocks_meta):
        raise Fail(EXIT_CONFLICT, "block_exists",
                   "%s already has a block called %s — use add-names" % (site.path, primary))
    for name in names:
        holder = name_in_use(ctx, name)
        if holder:
            raise Fail(EXIT_CONFLICT, "name_in_use", "%s already appears in %s" % (name, holder))
    check_map(ctx)

    result: dict = {
        "schema": SCHEMA, "ok": True, "error": None,
        "action": "add-block", "dry_run": bool(args.dry_run), "applied": False,
        "site": site.primary, "block": primary,
        "names": {"before": [], "after": names, "added": names},
        "upstream": {"host": host, "port": port, "reachable": upstream_reachable(host, port)},
        "cert": {"mode": None, "cert_name": None, "foreign": False},
        "prereqs": [], "vhost": {"path": site.path, "action": "update", "diff": ""},
        "warnings": [], "nginx_test": None, "reload": None, "probes": [], "archived": None,
    }

    covering = find_covering_cert(ctx, names)
    if covering:
        result["cert"] = {"mode": "reuse", "cert_name": covering, "foreign": covering != primary}
        cert, key = ctx.live_paths(covering)
        log("reusing the certificate %s for the new block" % covering)
    else:
        if os.path.isdir(os.path.join(ctx.live_dir, primary)):
            raise Fail(EXIT_CONFLICT, "lineage_conflict",
                       "a lineage called %s already exists and does not cover %s"
                       % (primary, ", ".join(names)))
        result["cert"] = {"mode": "issue", "cert_name": primary, "foreign": False}
        result["prereqs"] = check_prereqs(ctx, names, registrations(ctx))
        cert, key = ctx.live_paths(primary)

    # append only: the existing blocks keep their exact text
    head = site.raw.rstrip("\n")
    block_text = render_block(names=names, upstream_host=host, upstream_port=port,
                              max_body=body, cert=cert, key=key,
                              cert_name=result["cert"]["cert_name"])
    new_raw = head + "\n\n" + block_text + "\n" + render_redirect(names)
    result["vhost"]["diff"] = unified_diff(site.raw, new_raw, site.path)

    if result["cert"]["mode"] in ("issue", "expand"):
        require_prereqs(result["prereqs"], dict(result, ok=True, error=None), ctx=ctx)

    if args.dry_run:
        return result

    if result["cert"]["mode"] == "issue":
        cert, key = issue(ctx, names, primary, log)
        block_text = render_block(names=names, upstream_host=host, upstream_port=port,
                                  max_body=body, cert=cert, key=key, cert_name=primary)
        new_raw = head + "\n\n" + block_text + "\n" + render_redirect(names)

    apply_file(ctx, result, path=site.path, content=new_raw, previous=site.raw)
    log("added block %s to %s" % (primary, site.path))
    result["probes"] = [probe(ctx, name) for name in names]
    for item in result["probes"]:
        if item["status"] == "000":
            result["warnings"].append("no response on loopback for https://%s/" % item["name"])
    return result

def action_issue_cert(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    """Issue (or renew) the certificate a block's own names need.

    This is the case `add-names` cannot express: the names are already in the block, but
    no lineage covers them — a deleted certificate, or a vhost whose ssl_certificate
    points at a lineage that was never issued.

    Only the block's two `ssl_certificate` lines change: its locations, `if` blocks and headers
    stay, and so do the file's http-level definitions. A lineage that another block also uses is
    refused rather than expanded, because that would re-issue the other blocks' names too.
    """
    site = find_site(ctx, args.site)
    block = _target_block(site, getattr(args, "block", None))
    names = list(block["names"])
    if not names:
        raise Fail(EXIT_USAGE, "nothing_to_issue",
                   "block %s has no server_name" % block["block"])
    for name in names:
        validate_name(name)
    body = site.raw[block["start"]:block["end"]]
    if not re.search(r"(?m)^\s*ssl_certificate\s", body):
        raise Fail(EXIT_CONFLICT, "no_certificate",
                   "block %s has no ssl_certificate line — a certificate cannot be added to a "
                   "block that serves no TLS" % block["block"])
    cert_name = block["cert_name"] or block["block"]
    result: dict = {
        "schema": SCHEMA, "ok": True, "error": None,
        "action": "issue-cert", "dry_run": bool(args.dry_run), "applied": False,
        "site": site.primary, "block": block["block"],
        "names": {"before": names, "after": names, "added": []},
        "upstream": {"host": block["upstream_host"], "port": int(block["upstream_port"] or 0),
                     "reachable": upstream_reachable(block["upstream_host"],
                                                     int(block["upstream_port"] or 0))},
        "cert": {"mode": None, "cert_name": cert_name, "foreign": False},
        "prereqs": [], "vhost": {"path": site.path, "action": "update", "diff": ""},
        "warnings": [], "nginx_test": None, "reload": None, "probes": [], "archived": None,
    }

    covering = find_covering_cert(ctx, names)
    live_exists = os.path.isdir(os.path.join(ctx.live_dir, cert_name))
    if covering:
        mode, chosen = "reuse", covering
    elif live_exists and not _cert_owned_by_block(ctx, site, block):
        # The block keeps somebody else's lineage (e.g. extracted with `--keep-cert`). It cannot be
        # expanded, but the block can get a lineage of its own, named after its primary — which is
        # what "give it its own certificate" means in the UI (VERIFY A7).
        own = block["block"]
        if cert_name == own:
            raise Fail(EXIT_CONFLICT, "cert_not_owned",
                       "the certificate %s is shared with %s — a second lineage with the same name "
                       "cannot be issued; give that block its own file or certificate first"
                       % (cert_name, ", ".join(_blocks_using_lineage(ctx, site, block, cert_name))
                          or "another block"))
        if os.path.isdir(os.path.join(ctx.live_dir, own)):
            raise Fail(EXIT_CONFLICT, "lineage_conflict",
                       "a lineage called %s already exists and does not cover %s"
                       % (own, ", ".join(names)))
        mode, chosen = "issue", own
    elif live_exists:
        mode, chosen = "expand", cert_name
    else:
        users = _blocks_using_lineage(ctx, site, block, cert_name)
        if users:
            raise Fail(EXIT_CONFLICT, "cert_not_owned",
                       "the lineage %s is also referenced by %s — issuing it here would not cover "
                       "that block" % (cert_name, users[0]))
        mode, chosen = "issue", cert_name
    result["cert"] = {"mode": mode, "cert_name": chosen,
                      "foreign": bool(covering and covering != cert_name)}
    if mode != "reuse":
        result["prereqs"] = check_prereqs(ctx, names, registrations(ctx))

    content = _retarget_cert(body, ctx, chosen)
    new_raw = site.raw[:block["start"]] + content + site.raw[block["end"]:]
    new_raw = _update_cert_name_header(new_raw, block, chosen)
    result["vhost"]["diff"] = unified_diff(site.raw, new_raw, site.path)

    if mode != "reuse":
        require_prereqs(result["prereqs"], dict(result, ok=True, error=None), ctx=ctx)

    if args.dry_run:
        return result

    if mode == "expand":
        expand(ctx, names, chosen, log)
    elif mode == "issue":
        issue(ctx, names, chosen, log)
    if mode != "reuse":
        # The lineage exists by now; still only the two certificate lines move.
        content = _retarget_cert(body, ctx, chosen)
        new_raw = site.raw[:block["start"]] + content + site.raw[block["end"]:]
        new_raw = _update_cert_name_header(new_raw, block, chosen)

    apply_file(ctx, result, path=site.path, content=new_raw, previous=site.raw)
    log("certificate %s now covers %s" % (chosen, ", ".join(names)))
    result["probes"] = [probe(ctx, name) for name in names]
    for item in result["probes"]:
        if item["status"] == "000":
            result["warnings"].append("no response on loopback for https://%s/" % item["name"])
    return result


def action_edit_block(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    """Change one block's upstream and/or max body, touching only the lines that carry them."""
    site = find_site(ctx, args.site)
    if not site.managed:
        raise Fail(EXIT_CONFLICT, "not_managed",
                   "%s was not written by this tool — edit it by hand, or move the block into a "
                   "managed file first" % site.path)
    block = _target_block(site, getattr(args, "block", None))
    old_host = block["upstream_host"]
    old_port = int(block["upstream_port"] or 0)
    host = validate_host(args.host)
    port = validate_port(args.port)
    body = validate_body(args.max_body)
    result: dict = {
        "schema": SCHEMA, "ok": True, "error": None,
        "action": "edit-block", "dry_run": bool(args.dry_run), "applied": False,
        "site": site.primary, "block": block["block"],
        "names": {"before": list(block["names"]), "after": list(block["names"]), "added": []},
        "upstream": {"host": host, "port": port, "reachable": upstream_reachable(host, port),
                     "before": {"host": old_host, "port": old_port}},
        "max_body": {"before": block["max_body"], "after": body},
        "cert": {"mode": "unchanged", "cert_name": block["cert_name"], "foreign": False},
        "prereqs": [], "vhost": {"path": site.path, "action": "update", "diff": ""},
        "warnings": [], "nginx_test": None, "reload": None, "probes": [], "archived": None,
    }
    if (host, port, body) == (old_host, old_port, block["max_body"]):
        raise Fail(EXIT_USAGE, "nothing_to_change",
                   "block %s already uses %s:%d and a %s body"
                   % (block["block"], host, port, body))
    current = site.raw[block["start"]:block["end"]]
    new_body = edit_block_text(current, host=host, port=port, max_body=body,
                               old_host=old_host, old_port=old_port)
    new_raw = site.raw[:block["start"]] + new_body + site.raw[block["end"]:]
    new_raw = _update_header_line(new_raw, block, "upstream", "%s:%d" % (host, port))
    new_raw = _update_header_line(new_raw, block, "max-body", body)
    result["vhost"]["diff"] = unified_diff(site.raw, new_raw, site.path)

    if args.dry_run:
        return result

    apply_file(ctx, result, path=site.path, content=new_raw, previous=site.raw)
    log("block %s now proxies to %s:%d with a %s body" % (block["block"], host, port, body))
    result["probes"] = [probe(ctx, name) for name in block["names"]]
    for item in result["probes"]:
        if item["status"] == "000":
            result["warnings"].append("no response on loopback for https://%s/" % item["name"])
    return result


# ------------------------------------------------------- disable, enable, restore (reversible)
#
# Only the sites-enabled entry moves for disable/enable; the vhost itself is never deleted and
# disable leaves a copy in the archive first. Both go through the same nginx -t gate and one
# reload as every other write, and a failure puts the link back exactly where it was.
# Restore copies an archived file over sites-available/<site> and reuses `apply_file`.

def _lifecycle_result(site: "Site", action: str, *, dry_run: bool) -> dict:
    return {
        "schema": SCHEMA, "ok": True, "error": None,
        "action": action, "dry_run": bool(dry_run), "applied": False,
        "site": site.primary, "file": os.path.basename(site.path), "enabled": site.enabled,
        "vhost": {"path": site.path, "file": os.path.basename(site.path),
                  "action": action, "summary": "", "diff": ""},
        "archive": None, "archived": None,
        "warnings": [], "nginx_test": None, "reload": None,
    }


def _gate_and_reload(ctx: Context, result: dict, *, on_failure) -> None:
    """`nginx -t`, then one reload; a failure calls `on_failure` and exits 5 or 8."""
    test = nginx_test(ctx)
    result["nginx_test"] = test
    if not test["ok"]:
        on_failure()
        result["applied"] = False
        raise Fail(EXIT_NGINX_TEST, "nginx_test_failed",
                   "nginx -t rejected the change; the previous state was restored", data=result)
    loaded = reload_nginx(ctx)
    result["reload"] = loaded
    if not loaded["ok"]:
        on_failure()
        result["applied"] = False
        raise Fail(EXIT_RELOAD, "reload_failed",
                   "the configuration is valid but reloading nginx failed: %s — the previous "
                   "state was restored" % loaded["output"], data=result)
    result["applied"] = True


def action_disable(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    """Archive a copy of the vhost and remove its sites-enabled entry. Never delete the file."""
    site = find_available_site(ctx, args.site)
    if not site.enabled:
        raise Fail(EXIT_CONFLICT, "already_disabled", "%s is already disabled" % site.path)
    link_name = enabled_link(ctx, site.path) or os.path.basename(site.path)
    result = _lifecycle_result(site, "disable", dry_run=args.dry_run)
    result["vhost"]["summary"] = (
        "Remove the sites-enabled entry %s; %s stays in sites-available."
        % (link_name, os.path.basename(site.path)))
    if args.dry_run:
        return result

    archived = archive_copy(ctx, site.path, "disabled")
    result["archived"] = archived
    disable(ctx, link_name)
    log("archived %s to %s and disabled %s" % (site.path, archived, link_name))

    def restore() -> None:
        enable(ctx, link_name, site.path)
        try:
            os.unlink(archived)  # the copy was only made for this attempt
        except OSError:
            pass
        result["archived"] = None

    _gate_and_reload(ctx, result, on_failure=restore)
    result["enabled"] = False
    return result


def action_enable(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    """Recreate the sites-enabled entry from sites-available, with the usual gate."""
    site = find_available_site(ctx, args.site)
    if site.enabled:
        raise Fail(EXIT_CONFLICT, "already_enabled", "%s is already enabled" % site.path)
    link_name = os.path.basename(site.path)
    result = _lifecycle_result(site, "enable", dry_run=args.dry_run)
    result["vhost"]["summary"] = (
        "Create the sites-enabled entry %s pointing at %s." % (link_name, site.path))
    if args.dry_run:
        return result

    enable(ctx, link_name, site.path)
    log("enabled %s" % link_name)

    def restore() -> None:
        disable(ctx, link_name)

    _gate_and_reload(ctx, result, on_failure=restore)
    result["enabled"] = True
    return result


def action_archives(ctx: Context, args: argparse.Namespace) -> dict:
    site = find_available_site(ctx, args.site, managed_only=False)
    filename = os.path.basename(site.path)
    return {"schema": SCHEMA, "ok": True, "error": None, "action": "archives",
            "site": site.primary, "file": filename, "enabled": site.enabled,
            "archives": site_archives(ctx, filename)}


def action_restore(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    """Put an archived version of this vhost back, then test and reload once."""
    site = find_available_site(ctx, args.site)
    filename = os.path.basename(site.path)
    source = resolve_archive(ctx, args.archive, filename)
    try:
        with open(source, "r", encoding="utf-8", errors="replace") as handle:
            content = handle.read()
        stat = os.stat(source)
    except OSError as exc:
        raise Fail(EXIT_UNEXPECTED, "archive_unreadable",
                   "cannot read %s: %s" % (source, exc)) from exc
    result = _lifecycle_result(site, "restore", dry_run=args.dry_run)
    stamp = _iso_time(stat.st_mtime)
    result["archive"] = {"path": source, "file": os.path.basename(source),
                         "size": stat.st_size, "mtime": stamp, "time": stamp}
    # A backup directory holds the vhost under its own name; name the *version* by its directory
    # then, so the page does not say "copy chat2 over chat2" (VERIFY B).
    if os.path.basename(source) == filename:
        version = os.path.basename(os.path.dirname(source)) or "an archived version"
    else:
        version = os.path.basename(source)
    result["vhost"]["summary"] = (
        "Restore %s over %s, test the configuration and reload once." % (version, filename))
    result["vhost"]["diff"] = unified_diff(site.raw, content, site.path)
    if args.dry_run:
        return result

    apply_file(ctx, result, path=site.path, content=content, previous=site.raw)
    # `apply_file` also makes sure the sites-enabled entry exists, so a restore of a disabled
    # file brings it back into service; the result says so.
    result["enabled"] = True
    log("restored %s from %s" % (site.path, source))
    return result


# --------------------------------------------------------------------- extract a block
#
# Move one server block into a site file of its own, keeping its body byte for byte (its locations,
# headers and comments are the reason it was hand-written) and giving it the managed metadata header
# so the console can maintain it from then on.
#
# Downtime: none, by construction. nginx keeps serving the config it loaded, so the two files are
# written, gated through `nginx -t` and only then reloaded once. If the gate fails, both files are
# put back exactly as they were and the reload never happens — the running config never changed.

def find_any_site(ctx: Context, key: str) -> "Site":
    """Like find_site, but a hand-written file is welcome — extraction is how it becomes managed."""
    for site in sites(ctx):
        stem = os.path.basename(site.path)
        if site.primary == key or key in site.names or stem == key or stem.rpartition(".")[0] == key:
            return site
    raise Fail(EXIT_PREREQ, "site_missing", "no site file matches %r" % key)


def _block_bytes(site: "Site", block: dict) -> str:
    """The block's own text, with the `# block:`/`# names:` lines that belong to it.

    For the first block those lines are the *file* header, so they are left behind — the new file
    gets its own header instead, and the old file keeps its identity.
    """
    start = block["start"] if block["index"] == 0 else block["header_start"]
    return site.raw[start:block["end"]]


SSL_CERT_LINE = re.compile(r"(\s*ssl_certificate(_key)?\s+)(\S.*?)(;.*)$")
PROXY_PASS_LINE = re.compile(r"(?m)^(\s*proxy_pass\s+)(https?://)([^/;\s]+)(.*)$")
BODY_LINE = re.compile(r"(?m)^(\s*client_max_body_size\s+)([^;]+)(;.*)$")


def edit_block_text(text: str, *, host: str, port: int, max_body: str,
                    old_host: str, old_port: int) -> str:
    """Change the proxy target and the body size in one block, and nothing else.

    Only a `proxy_pass` that points at the block's *current* upstream is rewritten: a block with
    several proxied paths (a service routing internally) must not have all of them repointed at
    one place.
    """
    old = "%s:%d" % (old_host, old_port)
    target = "%s:%d" % (host, port)

    def swap(match):
        if match.group(3) != old:
            return match.group(0)
        return match.group(1) + match.group(2) + target + match.group(4)

    matches = [match for match in PROXY_PASS_LINE.finditer(text) if match.group(3) == old]
    if not matches:
        raise Fail(EXIT_USAGE, "no_proxy_pass",
                   "no proxy_pass in that block points at %s — the block was edited by hand, "
                   "so name the target in the file" % old)
    new = PROXY_PASS_LINE.sub(swap, text)
    if BODY_LINE.search(new):
        new = BODY_LINE.sub(lambda match: match.group(1) + max_body + match.group(3), new)
    else:
        line = SERVER_NAME_LINE.search(new)
        if line is None:
            raise Fail(EXIT_USAGE, "no_body_anchor",
                       "that block has no server_name to anchor a body size at")
        new = new[:line.end()] + "\n    client_max_body_size %s;" % max_body + new[line.end():]
    return new


def _retarget_cert(text: str, ctx: Context, cert_name: str) -> str:
    """Point the block at `${cert_name}`'s lineage, touching only the two ssl_certificate lines.

    The value is matched to the first `;` rather than as `\\S+`: a certificate path may contain a
    space (the dev tree lives under `...\\Zong Infra\\...`), and a non-space match would rewrite
    only the tail of it.
    """
    fullchain, key = ctx.live_paths(cert_name)
    out = []
    for line in text.splitlines(keepends=True):
        body = line.rstrip("\r\n")
        ending = line[len(body):]
        match = SSL_CERT_LINE.match(body)
        if match:
            value = key if match.group(2) else fullchain
            body = match.group(1) + value + match.group(4)
        out.append(body + ending)
    return "".join(out)


# ------------------------------------------------------------------ lift shared directives
#
# `log_format`, `map`, `geo` and `upstream` are http-level: a site file may define them at the top,
# and blocks in that file use them. They are not part of any block, so a block cannot carry them into
# a file of its own — and copying them would duplicate the definition, which nginx refuses. The way
# out is to move each one, once, into an http-level file the console owns, which is where they belong.

HTTP_DEFINITIONS = (
    ("log_format", re.compile(r"(?m)^log_format\s+(\S+)")),
    ("map", re.compile(r"(?m)^map\s+\S+\s+(\$\w+)")),
    ("geo", re.compile(r"(?m)^geo\s+\S+\s+(\$\w+)")),
    ("upstream", re.compile(r"(?m)^upstream\s+(\S+)")),
)

SHARED_FILE = "nginx-console-shared.conf"


def top_level_definitions(raw: str) -> list[dict]:
    """Every http-level definition at brace depth 0, with its exact text.

    A directive ends at the `;` that closes it (log_format) or at the `}` that closes its block
    (map, geo, upstream). Comments directly above it are not carried: they belong to the file's
    layout, and the console's own file says where the definition came from.
    """
    out: list[dict] = []
    depth = 0
    lines = raw.splitlines(keepends=True)
    offset = 0
    current: dict | None = None
    for line in lines:
        starts = [name for name, pattern in HTTP_DEFINITIONS
                  if pattern.match(line) and depth == 0]
        if current is None and starts:
            kind = starts[0]
            pattern = dict(HTTP_DEFINITIONS)[kind]
            found = pattern.match(line)
            current = {"kind": kind, "name": found.group(1), "start": offset,
                       "end": None, "text": ""}
            depth = 0
        if current is not None:
            depth += line.count("{") - line.count("}")
            if (current["kind"] == "log_format" and ";" in line) or \
                    (current["kind"] != "log_format" and depth <= 0 and "}" in line):
                current["end"] = offset + len(line)
                current["text"] = raw[current["start"]:current["end"]]
                out.append(current)
                current = None
                depth = 0
        offset += len(line)
    return out


def shared_target(ctx: Context) -> str:
    return os.path.join(ctx.nginx_dir, "conf.d", SHARED_FILE)


def _global_definitions(ctx: Context) -> dict[str, str]:
    """Definitions already at http level: kind+name -> the text that defines them."""
    found: dict[str, str] = {}
    for entry in top_level_definitions(_global_config_text(ctx)):
        found["%s %s" % (entry["kind"], entry["name"])] = entry["text"]
    return found


def action_lift_shared(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    site = find_any_site(ctx, args.site)
    definitions = top_level_definitions(site.raw)
    result: dict = {
        "schema": SCHEMA, "ok": True, "error": None, "action": "lift-shared",
        "dry_run": bool(getattr(args, "dry_run", False)), "applied": False,
        "site": site.primary, "target": shared_target(ctx), "moved": [],
        "vhost": {"path": site.path, "action": "update", "diff": ""},
        "target_file": {"path": shared_target(ctx), "action": "update", "diff": ""},
        "warnings": [], "nginx_test": None, "reload": None, "archived": None,
    }
    if not definitions:
        raise Fail(EXIT_USAGE, "nothing_to_lift",
                   "%s defines no http-level directives a block could be using" % site.path)
    if not _http_config_included(ctx):
        raise Fail(EXIT_CONFLICT, "include_missing",
                   "%s does not include conf.d/*.conf inside http {} — add that include first, or "
                   "the lifted directives would not be loaded" % os.path.join(ctx.nginx_dir,
                                                                             "nginx.conf"))
    target = shared_target(ctx)
    existing = ""
    if os.path.isfile(target):
        with open(target, "r", encoding="utf-8", errors="replace") as handle:
            existing = handle.read()
    global_defs = _global_definitions(ctx)
    moved = []
    for entry in definitions:
        key = "%s %s" % (entry["kind"], entry["name"])
        if key in global_defs and global_defs[key] != entry["text"]:
            raise Fail(EXIT_CONFLICT, "already_global",
                       "%s is already defined at http level with different text — resolve the two "
                       "by hand rather than letting the tool pick one" % key)
        if key not in global_defs:
            moved.append(entry)
    result["moved"] = [{"kind": e["kind"], "name": e["name"]} for e in moved]
    if not moved:
        log("every directive this file defines is already at http level")
        result["applied"] = True
        return result

    header = (MARKER + "\n# site: (shared)\n"
              "# http-level directives lifted out of site files by `nginx-add-proxy lift-shared`.\n"
              "# They live here, once, instead of at the top of one site file.\n")
    body = existing.rstrip("\n") if existing else header.rstrip("\n")
    for entry in moved:
        body += "\n\n# from %s\n%s" % (os.path.basename(site.path), entry["text"].rstrip("\n"))
    new_target = body + "\n"

    keep: list[dict] = []
    new_site = ""
    cursor = 0
    for entry in definitions:
        new_site += site.raw[cursor:entry["start"]]
        cursor = entry["end"]
        if entry not in moved:
            keep.append(entry)
            new_site += entry["text"]
    new_site += site.raw[cursor:]
    new_site = re.sub(r"\n{3,}", "\n\n", new_site)

    result["vhost"]["diff"] = unified_diff(site.raw, new_site, site.path)
    result["target_file"]["diff"] = unified_diff(existing, new_target, target)
    if result["dry_run"]:
        log("would lift %d definition(s) from %s into %s" % (len(moved), site.path, target))
        return result

    backup_dir = os.path.join(ctx.archive_dir, "lift-%s" % _stamp())
    os.makedirs(backup_dir, exist_ok=True)
    shutil.copy2(site.path, os.path.join(backup_dir, os.path.basename(site.path)))
    _touch_now(os.path.join(backup_dir, os.path.basename(site.path)))
    if os.path.isfile(target):
        shutil.copy2(target, os.path.join(backup_dir, SHARED_FILE))
    result["archived"] = backup_dir

    write_atomic(target, new_target)
    try:
        write_atomic(site.path, new_site)
    except BaseException:
        write_atomic(site.path, site.raw)
        raise

    test = nginx_test(ctx)
    result["nginx_test"] = test
    if not test["ok"]:
        write_atomic(site.path, site.raw)
        if os.path.isfile(os.path.join(backup_dir, SHARED_FILE)):
            shutil.copy2(os.path.join(backup_dir, SHARED_FILE), target)
        else:
            os.unlink(target)
        raise Fail(EXIT_NGINX_TEST, "nginx_test_failed",
                   "nginx -t rejected the lifted config; both files were restored: %s"
                   % test["output"], data=result)

    loaded = reload_nginx(ctx)
    result["reload"] = loaded
    if not loaded["ok"]:
        raise Fail(EXIT_RELOAD, "reload_failed",
                   "the config is valid but reloading nginx failed: %s" % loaded["output"],
                   data=result)
    result["applied"] = True
    log("lifted %s into %s" % (", ".join("%s %s" % (e["kind"], e["name"]) for e in moved), target))
    return result


def _http_config_included(ctx: Context) -> bool:
    """True when nginx.conf includes conf.d/*.conf inside http {}."""
    conf = os.path.join(ctx.nginx_dir, "nginx.conf")
    if not os.path.isfile(conf):
        return False
    with open(conf, "r", encoding="utf-8", errors="replace") as handle:
        text = handle.read()
    # `[^;]*`, not `\S*`: an absolute path may contain spaces ("C:/Work/Zong Infra/nginx/conf.d").
    return bool(re.search(r"(?m)^\s*include\s+[^;]*conf\.d/\*\.conf\s*;", text))


def _global_config_text(ctx: Context) -> str:
    """The http-level config a moved block can still rely on: nginx.conf and conf.d/*.conf."""
    texts = []
    for path in [os.path.join(ctx.nginx_dir, "nginx.conf")]:
        if os.path.isfile(path):
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                texts.append(handle.read())
    confd = os.path.join(ctx.nginx_dir, "conf.d")
    if os.path.isdir(confd):
        for name in sorted(os.listdir(confd)):
            if name.endswith(".conf"):
                with open(os.path.join(confd, name), "r", encoding="utf-8",
                          errors="replace") as handle:
                    texts.append(handle.read())
    return "\n".join(texts)


def _http_names(raw: str) -> tuple[set[str], set[str]]:
    """The log formats and map variables a piece of config defines at http level.

    Read once per file, not once per block: a big vhost can hold thousands of server blocks, and
    rebuilding "everything outside this block" for each of them is quadratic in the file size.
    """
    entries = top_level_definitions(raw)
    return ({entry["name"] for entry in entries if entry["kind"] == "log_format"},
            {entry["name"] for entry in entries if entry["kind"] == "map"})


def _block_shared_uses(site: "Site", block: dict, log_names: set[str] | None = None,
                       map_names: set[str] | None = None) -> list[str]:
    """Directives the block uses that its own file, or a conf.d file, defines at http level.

    `log_format chatserver` and `map $http_upgrade $connection_upgrade` live at the top of a site
    file but are http-level: they are not part of any block, so a block moved out of that file keeps
    referring to them. A definition lifted into conf.d counts too — the block still uses it, and the
    site page says so after the lift.
    """
    if log_names is None or map_names is None:
        log_names, map_names = _http_names(site.raw)
    text = site.raw[block["start"]:block["end"]]
    uses: list[str] = []
    for name in sorted(log_names):
        if re.search(r"access_log\s+\S+\s+%s\b" % re.escape(name), text):
            uses.append("log_format %s" % name)
    for var in sorted(map_names):
        if var in text:
            uses.append("map %s" % var)
    return uses


def _shared_definitions(ctx: Context, site: "Site", block: dict) -> list[str]:
    """Those of the block's file-level directives that no http-level file defines yet.

    These are the ones that block a split: a moved block keeps referring to them and the new file
    fails `nginx -t` with "unknown log format". Copying them would collide with the original, so the
    move is refused with the name of the directive instead — until `lift-shared` puts it in conf.d.
    """
    global_text = _global_config_text(ctx)
    log_names, map_names = _http_names(site.raw)
    missing: list[str] = []
    for item in _block_shared_uses(site, block, log_names, map_names):
        kind, _, name = item.partition(" ")
        if kind == "map":
            # `map <source> $target {`: the variable it defines is the *second* word.
            pattern = r"(?m)^\s*map\s+\S+\s+%s\b" % re.escape(name)
        else:
            pattern = r"(?m)^\s*%s\s+%s\b" % (re.escape(kind), re.escape(name))
        if re.search(pattern, global_text):
            continue
        missing.append(item)
    return missing


def _shared_file_payload(ctx: Context) -> dict:
    """The conf.d file that `lift-shared` writes: whether it is there, and exactly what it says."""
    path = shared_target(ctx)
    exists = os.path.isfile(path)
    raw = ""
    if exists:
        with open(path, "r", encoding="utf-8", errors="replace") as handle:
            raw = handle.read()
    size = len(raw.encode("utf-8", "replace"))
    return {
        "file": SHARED_FILE,
        "path": path,
        "exists": exists,
        # A lifted directive only counts if nginx.conf loads the directory it was moved into.
        "included": _http_config_included(ctx),
        "managed": exists and raw.startswith(MARKER),
        "raw": raw[:MAX_RAW_BYTES],
        "raw_bytes": size,
        "raw_truncated": size > MAX_RAW_BYTES,
        "definitions": [{"kind": entry["kind"], "name": entry["name"]}
                        for entry in top_level_definitions(raw)],
    }


def _managed_header(primary: str, block: dict, cert_name: str) -> str:
    return (MARKER + "\n"
            "# site: %s\n"
            "# names: %s\n"
            "# upstream: %s:%s\n"
            "# max-body: %s\n"
            "# cert-name: %s\n" % (
                primary, " ".join(block["names"]), block["upstream_host"],
                block["upstream_port"], block["max_body"], cert_name))


def _rewrite_file_header(raw: str, block: dict) -> str:
    """Refresh the file header's block facts from the block that is now first.

    `blocks_meta` reads everything before the first `server {` as that block's metadata, so
    removing the first block would otherwise leave the next one described by the old names.
    """
    cut = raw.find("server {")
    if cut < 0:
        return raw
    head, tail = raw[:cut], raw[cut:]
    values = {"names": " ".join(block["names"]),
              "upstream": "%s:%s" % (block["upstream_host"], block["upstream_port"]),
              "max-body": block["max_body"],
              "cert-name": block["cert_name"]}
    for key, value in values.items():
        head = re.sub(r"(?m)^# %s: .*$" % re.escape(key), "# %s: %s" % (key, value), head)
    return head + tail


def action_extract_block(ctx: Context, args: argparse.Namespace, log: Log) -> dict:
    site = find_any_site(ctx, args.site)
    block = _target_block(site, args.block)
    names = list(block["names"])
    if not names:
        raise Fail(EXIT_USAGE, "usage", "that block has no server_name")
    for name in names:
        validate_name(name)
    primary = names[0]
    new_path = ctx.site_path(primary)
    if os.path.exists(new_path):
        raise Fail(EXIT_CONFLICT, "site_exists",
                   "%s already exists — the block cannot move there" % new_path)

    # A name may only be served from one *file*: inside this file the operator already had the
    # overlap (certbot writes a `listen 80` redirect block with the same server_name), and splitting
    # the file does not create a new conflict — nginx resolves by listen address, not by file.
    for other in sites(ctx):
        if os.path.realpath(other.path) == os.path.realpath(site.path):
            continue
        for candidate in other.blocks_meta:
            clash = [name for name in names if name in candidate["names"]]
            if clash:
                raise Fail(EXIT_CONFLICT, "name_in_use",
                           "%s already appears in %s" % (clash[0], other.path))

    owner_cert = block["cert_name"] or ""
    owned = _cert_owned_by_block(ctx, site, block)
    if owned and owner_cert == primary:
        mode = "reuse"          # the lineage is already named after the site it is moving to
    elif getattr(args, "keep_cert", False):
        mode = "keep"           # share it on purpose; the console flags the double coverage
    else:
        mode = "issue"          # give the extracted site a certificate of its own

    shared = _shared_definitions(ctx, site, block)
    if shared:
        raise Fail(EXIT_CONFLICT, "shared_definition",
                   "block %s uses %s, which %s defines outside the block — lift it to http level "
                   "first (`nginx-add-proxy lift-shared %s`, or the Shared directives panel on the "
                   "site page), or the new file cannot load it" % (
                       block["block"], ", ".join(shared), os.path.basename(site.path), site.primary))

    remaining = [b for b in site.blocks_meta if b["index"] != block["index"]]
    result: dict = {
        "schema": SCHEMA, "ok": True, "error": None, "action": "extract-block",
        "dry_run": bool(getattr(args, "dry_run", False)), "applied": False,
        "site": site.primary, "block": block["block"], "new_site": primary,
        "names": {"before": [], "after": names, "added": names},
        "upstream": {"host": block["upstream_host"], "port": int(block["upstream_port"] or 0),
                     "reachable": upstream_reachable(block["upstream_host"],
                                                     int(block["upstream_port"] or 0))},
        "cert": {"mode": mode, "cert_name": primary if mode == "issue" else owner_cert,
                 "foreign": None if mode != "issue" else bool(owner_cert)},
        "prereqs": [],
        "vhost": {"path": new_path, "action": "create", "diff": ""},
        "removed": {"path": site.path,
                    "blocks_before": len(site.blocks_meta),
                    "blocks_after": len(remaining),
                    "enabled_after": site.enabled,
                    "diff": ""},
        "warnings": [], "nginx_test": None, "reload": None, "probes": [], "archived": None,
    }

    block_text = _block_bytes(site, block)
    if mode == "issue":
        block_text = _retarget_cert(block_text, ctx, primary)
        result["prereqs"] = check_prereqs(ctx, names, registrations(ctx))
        require_prereqs(result["prereqs"], dict(result, ok=True, error=None), ctx=ctx)
        if not result["dry_run"]:
            issue(ctx, names, primary, log)
            result["cert"]["cert_name"] = primary
    if mode in ("keep", "issue"):
        # Harmless overlap, but the operator should see it: the old lineage still lists these names.
        result["warnings"].append(
            "the certificate %s still covers %s; the extracted site uses %s"
            % (owner_cert or "?", ", ".join(names), result["cert"]["cert_name"]))

    new_content = _managed_header(primary, dict(block, names=names),
                                  result["cert"]["cert_name"]) + "\n" + block_text.lstrip("\n")
    if not new_content.endswith("\n"):
        new_content += "\n"
    cut = block["start"] if block["index"] == 0 else block["header_start"]
    old_raw = re.sub(r"\n{3,}", "\n\n", site.raw[:cut] + site.raw[block["end"]:])
    # The block's port-80 redirect moves with it: otherwise the old file still lists the name
    # (and both files claim port 80, which nginx warns about).
    old_raw, moved_http = _remove_http_redirects(old_raw, names)
    after = [item for item in Site("<memory>", enabled=True, raw=old_raw).blocks_meta
             if item["names"]]
    if after:
        old_raw = _rewrite_file_header(old_raw, after[0])
    result["removed"]["blocks_after"] = len(after)
    if moved_http:
        result["warnings"].append("moved the port-80 redirect for %s with the block"
                                  % ", ".join(moved_http))
    new_content, redirected = _ensure_http_redirect(ctx, new_content, new_path, names,
                                                    pending={site.path: old_raw})
    if redirected:
        result["warnings"].append("added a port-80 redirect for %s" % ", ".join(redirected))
    result["vhost"]["diff"] = new_content
    result["removed"]["diff"] = unified_diff(site.raw, old_raw, site.path)
    if not after:
        result["warnings"].append(
            "%s has no server blocks left; it is still valid and enabled — remove it when you are "
            "ready" % os.path.basename(site.path))

    if result["dry_run"]:
        log("would move block %s of %s into %s" % (block["block"], site.path, new_path))
        return result

    # --- the write, with one nginx -t gate and one reload -----------------------------
    backup_dir = os.path.join(ctx.archive_dir, "extract-%s" % _stamp())
    os.makedirs(backup_dir, exist_ok=True)
    shutil.copy2(site.path, os.path.join(backup_dir, os.path.basename(site.path)))
    _touch_now(os.path.join(backup_dir, os.path.basename(site.path)))
    result["archived"] = backup_dir

    write_atomic(new_path, new_content)
    enable(ctx, os.path.basename(new_path), new_path)
    try:
        write_atomic(site.path, old_raw)
    except BaseException:
        write_atomic(site.path, site.raw)
        disable(ctx, os.path.basename(new_path))
        if os.path.exists(new_path):
            os.unlink(new_path)
        raise

    test = nginx_test(ctx)
    result["nginx_test"] = test
    if not test["ok"]:
        # Put both files back exactly as they were: nginx is still serving the old config, so
        # nothing was ever down, and nothing is left half-moved.
        rejected = os.path.join(backup_dir, "rejected-%s" % os.path.basename(new_path))
        shutil.move(new_path, rejected)
        disable(ctx, os.path.basename(new_path))
        write_atomic(site.path, site.raw)
        result["rejected"] = rejected
        raise Fail(EXIT_NGINX_TEST, "nginx_test_failed",
                   "nginx -t rejected the moved config; both files were restored, the rejected "
                   "one is in %s" % rejected, data=result)

    loaded = reload_nginx(ctx)
    result["reload"] = loaded
    if not loaded["ok"]:
        raise Fail(EXIT_RELOAD, "reload_failed",
                   "the config is valid but reloading nginx failed: %s" % loaded["output"],
                   data=result)
    result["applied"] = True
    log("moved block %s from %s into %s" % (block["block"], site.path, new_path))
    result["probes"] = [probe(ctx, name) for name in names]
    for item in result["probes"]:
        if item["status"] == "000":
            result["warnings"].append("no response on loopback for https://%s/" % item["name"])
    return result

def _timer_next(listing: str) -> str | None:
    """The NEXT column of `systemctl list-timers` for certbot.timer, as systemctl prints it.

    The columns are separated by two or more spaces and the date itself contains single spaces,
    so the split is on the gap, not on whitespace. A timer that is not scheduled prints no row.
    """
    for line in listing.splitlines():
        if "certbot.timer" not in line:
            continue
        columns = re.split(r"\s{2,}", line.strip())
        if columns and columns[0] and columns[0] != "NEXT":
            return columns[0]
    return None


def _renewal_payload(ctx: Context) -> dict:
    """Renewal visibility: which mechanism handles certbot renewals, and when it runs.

    certbot is packaged in several ways: the classic `certbot.timer`, the snap's
    `snap.certbot.renew.timer`, and Debian's `/etc/cron.d/certbot` (which is what a normal apt
    install uses and leaves the systemd timer inactive). Every call is optional; a host without
    systemd/certbot/cron still gets an inventory with nulls.
    """
    payload: dict = {"timer_active": None, "timer_next": None, "mechanism": "",
                     "last_log_mtime": None}
    units = ("certbot.timer", "snap.certbot.renew.timer", "certbot-renew.timer")
    inactive_unit = ""
    for unit in units:
        try:
            proc = run(ctx.systemctl + ["is-active", unit], timeout=10)
        except Exception:  # noqa: BLE001 - visibility must never fail an inventory
            continue
        states = [line.strip() for line in (proc.stdout or "").splitlines() if line.strip()]
        state = states[0] if states else ""
        if state == "active":
            payload["mechanism"] = unit
            payload["timer_active"] = True
            try:
                proc = run(ctx.systemctl + ["list-timers", unit, "--no-pager"], timeout=10)
                payload["timer_next"] = _timer_next(proc.stdout or "")
            except Exception:  # noqa: BLE001
                pass
            break
        if state in ("inactive", "failed") and not inactive_unit:
            inactive_unit = unit
    if payload["timer_active"] is None:
        cron = _renewal_cron(ctx)
        if cron:
            payload["mechanism"] = cron
            payload["timer_active"] = True
        elif inactive_unit:
            payload["mechanism"] = inactive_unit
            payload["timer_active"] = False
    try:
        payload["last_log_mtime"] = _iso_time(os.stat(ctx.le_log).st_mtime)
    except OSError:
        pass
    return payload


def _renewal_cron(ctx: Context) -> str:
    """The certbot renewal cron file, if this host uses cron instead of a systemd timer."""
    candidates = [os.path.join(ctx.etc_dir, "crontab")]
    for directory in ("cron.d", "cron.daily", "cron.weekly", "cron.monthly"):
        base = os.path.join(ctx.etc_dir, directory)
        try:
            candidates += [os.path.join(base, name) for name in sorted(os.listdir(base))]
        except OSError:
            continue
    for path in candidates:
        if not os.path.isfile(path):
            continue
        try:
            with open(path, "r", encoding="utf-8", errors="replace") as handle:
                text = handle.read(64 * 1024)
        except OSError:
            continue
        for line in text.splitlines():
            stripped = line.strip()
            if stripped.startswith("#") or "certbot" not in stripped.lower():
                continue
            if "renew" in stripped.lower():
                return "cron"
    return ""


def _first_token(value: str) -> str:
    """The path in `error_log PATH [level];`, handling a quoted path that contains spaces."""
    text = value.strip()
    if text and text[0] in "\"'":
        end = text.find(text[0], 1)
        if end > 0:
            return text[1:end]
    parts = text.split()
    return parts[0] if parts else ""


def _error_log_value(text: str) -> str:
    """An `error_log PATH [level];` line in raw config, skipping comments."""
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        match = re.match(r"error_log\s+(.+?);", stripped)
        if match:
            return _first_token(match.group(1))
    return ""


def _error_log_path(ctx: Context, site: Site) -> str:
    """The log this site's errors go to: the block's error_log, else http level, else default."""
    for block in site.blocks_meta:
        value = _error_log_value(site.raw[block["start"]:block["end"]])
        if value:
            return value
    # The file's own http-level line, if it has one. Server spans are removed from the raw text
    # (same offsets as the comment-free copy) so an inner error_log cannot be mistaken for it.
    outside = site.raw
    for start, end in reversed(blocks(site.clean, "server")):
        outside = outside[:start] + outside[end:]
    value = _error_log_value(outside)
    if value:
        return value
    value = _error_log_value(_global_config_text(ctx))
    if value:
        return value
    return DEFAULT_ERROR_LOG


def _tail_lines(path: str) -> list[str]:
    """The last few lines of a log, bounded by both a byte window and a line count."""
    try:
        with open(path, "rb") as handle:
            handle.seek(0, os.SEEK_END)
            size = handle.tell()
            start = max(0, size - MAX_ERROR_TAIL_BYTES)
            handle.seek(start)
            data = handle.read(MAX_ERROR_TAIL_BYTES)
    except OSError:
        return []
    text = data.decode("utf-8", "replace")
    if start > 0:
        # The window starts mid-line; drop that partial first line.
        cut = text.find("\n")
        if cut < 0:
            return []
        text = text[cut + 1:]
    return text.splitlines()[-MAX_ERROR_TAIL_LINES:]


def action_inventory(ctx: Context) -> dict:
    all_sites = available_sites(ctx)
    certs = lineages(ctx)
    # One SAN lookup per lineage for the whole run: every block that shares a certificate would
    # otherwise spawn openssl again (and rebuild the Context) just to read the same file.
    sans_cache: dict[str, list[str]] = {}
    for entry in certs:
        sans_cache[entry["name"]] = list(entry.get("names") or [])
    reach: dict[tuple[str, int], bool] = {}
    for cert in certs:
        cert["used_by"] = [os.path.basename(site.path) for site in all_sites
                           if site.cert_name == cert["name"]]
    test = nginx_test(ctx)
    disk_free = shutil.disk_usage(ctx.le_dir).free if os.path.isdir(ctx.le_dir) else 0
    payload = {
        "schema": SCHEMA, "ok": True, "error": None, "action": "inventory",
        "generated_at": _iso_now(),
        "nginx": {"active": _nginx_active(ctx), "version": _nginx_version(ctx),
                  "test_ok": test["ok"], "test_output": test["output"],
                  "started_at": None},
        "disk": {"letsencrypt_free_bytes": disk_free},
        "renewal": _renewal_payload(ctx),
        "certs": certs,
        # One per host, not per site: it is the http-level file the console owns.
        "shared_file": _shared_file_payload(ctx),
        "sites": [_site_payload(site, ctx, sans_cache, reach) for site in all_sites],
    }
    return payload


def _is_block_card(block: dict) -> bool:
    """A block worth a console card: TLS, or an HTTP-only proxy that has an upstream."""
    return bool(block.get("has_cert")) or bool(block.get("upstream_port"))


def _site_payload(site: Site, ctx: Context,
                  sans_cache: dict[str, list[str]] | None = None,
                  reach: dict[tuple[str, int], bool] | None = None) -> dict:
    # The console shows this verbatim: it is the file nginx actually reads. No private
    # key material can be in it (the helper only ever writes paths), but it is capped so
    # a pathological file cannot bloat the snapshot.
    body = site.raw
    # One pass over this file and over the http-level files; every block then costs only its own
    # text. Doing it per block was quadratic, and a vhost can hold thousands of server blocks.
    file_logs, file_maps = _http_names(body)
    global_logs, global_maps = _http_names(_global_config_text(ctx))
    uses_logs, uses_maps = file_logs | global_logs, file_maps | global_maps
    error_log = _error_log_path(ctx, site)
    payload = {
        "file": os.path.basename(site.path),
        "path": site.path,
        "enabled": site.enabled,
        "managed": site.managed,
        # The site page's Previous versions panel: the archived copies that belong to this file.
        "archives": site_archives(ctx, os.path.basename(site.path)),
        # Read-only recent errors: the path the config names, never another site's log.
        "error_log": error_log,
        "error_tail": _tail_lines(error_log),
        "raw": body[:MAX_RAW_BYTES],
        "raw_bytes": len(body.encode("utf-8", "replace")),
        "raw_truncated": len(body.encode("utf-8", "replace")) > MAX_RAW_BYTES,
        "managed_info": None,
        # http-level directives defined in this file: the ones that block a split until lifted
        "shared": [{"kind": entry["kind"], "name": entry["name"]}
                   for entry in top_level_definitions(body)],
        # Every block, for a hand-written file too: it is how the console can offer to move one
        # into a file of its own (which is also how a hand-written file becomes managed).
        "block_list": [
            {"block": block["block"], "names": list(block["names"]),
             "cert_name": block["cert_name"], "has_cert": bool(block.get("has_cert")),
             "custom": list(block.get("custom") or []),
             # http-level directives this block uses that its own file defines: until one is at
             # http level (lifted), the block cannot move into a file of its own.
             "shared_uses": _block_shared_uses(site, block, uses_logs, uses_maps),
             "routes": (site.servers[block["index"]]["location_list"]
                        if block["index"] < len(site.servers) else []),
             "upstream_host": block["upstream_host"],
             "upstream_port": block["upstream_port"] or None,
             "max_body": block["max_body"],
             # Whether the proxy target answers from *this* host. The console shows it on the
             # block card, so a dead upstream is visible before someone changes the site.
             "reachable": _upstream_ok(reach if reach is not None else {},
                                       block["upstream_host"],
                                       int(block["upstream_port"] or 0))}
            # A port-80 redirect is half of a block, not a card; but an HTTP-only *proxy* (a
            # proxy-only site made with --no-cert) is a real block with an upstream, so it stays.
            for block in logical_blocks(site) if _is_block_card(block)],
        "servers": [],
    }
    if site.managed:
        cert = cert_names_cache(site)
        meta = logical_blocks(site)
        info = {
            "site": site.primary,
            "names": site.names,
            "upstream_host": site.upstream_host,
            "upstream_port": int(site.upstream_port) if str(site.upstream_port).isdigit() else None,
            "max_body": site.max_body,
            "cert_name": site.cert_name,
            "cert_owned": site.cert_name == site.primary,
            "missing_in_cert": [name for name in site.names if not covers(cert, name)],
            "blocks": [
                {"block": block["block"], "names": block["names"],
                 "custom": list(block.get("custom") or []),
                 "has_cert": bool(block.get("has_cert")),
                 "shared_uses": _block_shared_uses(site, block, uses_logs, uses_maps),
                 "upstream_host": block["upstream_host"],
                 "upstream_port": block["upstream_port"] or None,
                 "max_body": block["max_body"], "cert_name": block["cert_name"],
                 "reachable": _upstream_ok(reach if reach is not None else {},
                                           block["upstream_host"],
                                           int(block["upstream_port"] or 0)),
                 "cert_owned": block["cert_name"] == block["block"],
                 "missing_in_cert": [name for name in block["names"]
                                     if not covers(names_for_block(site, block, ctx,
                                                                   sans_cache), name)],
                 "routes": (site.servers[block["index"]]["location_list"]
                            if block["index"] < len(site.servers) else [])}
                for block in meta if _is_block_card(block)
            ],
        }
        payload["managed_info"] = info
    for server in site.servers:
        payload["servers"].append({
            "names": server["names"],
            "listen": server["listen"],
            "proxy_pass": server["proxy_pass"] or None,
            "root": server["root"],
            "return": server["return"],
            "ssl_certificate": server["ssl_certificate"] or None,
            "cert_path_exists": server["cert_path_exists"],
            "locations": server["locations"],
            "location_list": server.get("location_list", []),
            "max_body": server.get("client_max_body_size") or None,
        })
    return payload


def names_for_block(site: Site, block: dict, ctx: Context | None = None,
                    cache: dict[str, list[str]] | None = None) -> list[str]:
    """SANs of the lineage this block points at, or [] when it cannot be read.

    `cache` is shared across one inventory run: several blocks usually share a lineage, and each
    lookup used to spawn `openssl` again (and rebuild the Context).
    """
    cert = block.get("cert_name") or ""
    if not cert:
        return []
    if cache is not None and cert in cache:
        return cache[cert]
    context = ctx or Context.from_env()
    fullchain = context.live_paths(cert)[0]
    names = _san_from_file(fullchain) if os.path.isfile(fullchain) else []
    if cache is not None:
        cache[cert] = names
    return names


def cert_names_cache(site: Site) -> list[str]:
    cache = getattr(site, "_cert_names", None)
    if cache is None:
        cert = next((s["ssl_certificate"] for s in site.servers if s["ssl_certificate"]), "")
        cache = _san_from_file(cert) if cert and os.path.isfile(cert) else []
        site._cert_names = cache  # type: ignore[attr-defined]
    return cache


def _san_from_file(path: str) -> list[str]:
    context = Context.from_env()
    proc = run(context.openssl + ["x509", "-in", path, "-noout", "-ext", "subjectAltName", "-subject"])
    text = proc.stdout or ""
    names = [m.strip() for m in re.findall(r"DNS:([^,\s]+)", text)]
    if not names:
        match = re.search(r"CN\s*=\s*([^,\n/]+)", text)
        if match:
            names = [match.group(1).strip()]
    return names


def _nginx_active(ctx: Context) -> bool:
    proc = run(ctx.systemctl + ["is-active", "nginx"], timeout=20)
    return (proc.stdout or "").strip() == "active"


def _nginx_version(ctx: Context) -> str:
    proc = run(ctx.nginx + ["-v"], timeout=20)
    text = (proc.stderr or "") + (proc.stdout or "")
    match = re.search(r"nginx/([0-9.]+)", text)
    return match.group(1) if match else ""


def _iso_now() -> str:
    import datetime
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


# --------------------------------------------------------------------------- CLI

def build_parser() -> argparse.ArgumentParser:
    parser = Parser(prog="nginx-add-proxy", add_help=True,
                    description="TLS reverse-proxy vhosts for the planckly hosts")
    sub = parser.add_subparsers(dest="command")

    add = sub.add_parser("add", help="create a site: certificate + vhost, nginx -t, reload")
    add.add_argument("name")
    add.add_argument("port")
    add.add_argument("--alias", action="append", default=[], metavar="NAME",
                     help="additional name for the same site (repeatable)")
    add.add_argument("--host", default="127.0.0.1")
    add.add_argument("--max-body", default="64m")
    add.add_argument("--no-cert", action="store_true",
                     help="write the HTTP-only proxy; obtain the certificate later with certbot")
    add.add_argument("--dns-checked", action="store_true", help=argparse.SUPPRESS)
    add.add_argument("--dry-run", action="store_true")
    add.add_argument("--json", action="store_true")

    addn = sub.add_parser("add-names", help="add names to one server block of a managed site")
    addn.add_argument("site")
    addn.add_argument("names", nargs="+")
    addn.add_argument("--block", help="which server block (default: the only one)")
    addn.add_argument("--no-cert", action="store_true",
                      help="add the names only; do not issue or expand a certificate")
    addn.add_argument("--dns-checked", action="store_true", help=argparse.SUPPRESS)
    addn.add_argument("--dry-run", action="store_true")
    addn.add_argument("--json", action="store_true")

    addb = sub.add_parser("add-block", help="add another server block to a managed site")
    addb.add_argument("site")
    addb.add_argument("name", help="primary name of the new block")
    addb.add_argument("port")
    addb.add_argument("--alias", action="append", default=[], metavar="NAME",
                      help="another name for the same block (repeatable)")
    addb.add_argument("--host", default="127.0.0.1")
    addb.add_argument("--max-body", default="64m")
    addb.add_argument("--dns-checked", action="store_true", help=argparse.SUPPRESS)
    addb.add_argument("--dry-run", action="store_true")
    addb.add_argument("--json", action="store_true")

    iss = sub.add_parser("issue-cert", help="issue the certificate a block's names need")
    iss.add_argument("site")
    iss.add_argument("--block", required=True, help="which server block")
    iss.add_argument("--dns-checked", action="store_true", help=argparse.SUPPRESS)
    iss.add_argument("--dry-run", action="store_true")
    iss.add_argument("--json", action="store_true")

    remn = sub.add_parser("remove-names", help="remove names from one server block")
    remn.add_argument("site")
    remn.add_argument("names", nargs="+")
    remn.add_argument("--block", help="which server block (default: the only one)")
    remn.add_argument("--dry-run", action="store_true")
    remn.add_argument("--json", action="store_true")

    eb = sub.add_parser("edit-block", help="change one block's upstream or max body")
    eb.add_argument("site")
    eb.add_argument("--block", required=True, help="which server block")
    eb.add_argument("--host", required=True, help="the upstream host")
    eb.add_argument("--port", required=True, help="the upstream port")
    eb.add_argument("--max-body", required=True, help="client_max_body_size")
    eb.add_argument("--dry-run", action="store_true")
    eb.add_argument("--json", action="store_true")

    off = sub.add_parser("disable", help="archive a managed site and remove its sites-enabled entry")
    off.add_argument("site")
    off.add_argument("--dry-run", action="store_true")
    off.add_argument("--json", action="store_true")

    on = sub.add_parser("enable", help="recreate a managed site's sites-enabled entry")
    on.add_argument("site")
    on.add_argument("--dry-run", action="store_true")
    on.add_argument("--json", action="store_true")

    versions = sub.add_parser("archives", help="list archived versions of a managed site")
    versions.add_argument("site")
    versions.add_argument("--json", action="store_true")

    back = sub.add_parser("restore", help="restore an archived version of a managed site")
    back.add_argument("site")
    back.add_argument("archive", help="a path from `archives SITE`")
    back.add_argument("--dry-run", action="store_true")
    back.add_argument("--json", action="store_true")

    lift = sub.add_parser("lift-shared",
                          help="move a site file's http-level directives into conf.d")
    lift.add_argument("site")
    lift.add_argument("--dry-run", action="store_true")
    lift.add_argument("--json", action="store_true")

    ext = sub.add_parser("extract-block",
                         help="move one server block into a managed site file of its own")
    ext.add_argument("site")
    ext.add_argument("block")
    ext.add_argument("--dry-run", action="store_true")
    ext.add_argument("--keep-cert", action="store_true")
    ext.add_argument("--dns-checked", action="store_true", help=argparse.SUPPRESS)
    ext.add_argument("--json", action="store_true")

    reg = sub.add_parser("register",
                         help="register names with acme-dns and print the CNAME to create")
    reg.add_argument("names", nargs="+")
    reg.add_argument("--dry-run", action="store_true")
    reg.add_argument("--json", action="store_true")
    reg.add_argument("--share", action="store_true",
                     help="include the credentials in the JSON, so another host can adopt them")
    reg.add_argument("--adopt", action="store_true",
                     help="write the registrations given on stdin instead of calling acme-dns")

    inv = sub.add_parser("inventory", help="read-only snapshot of nginx, certificates and sites")
    inv.add_argument("--json", action="store_true")

    test = sub.add_parser("test", help="nginx -t")
    test.add_argument("--json", action="store_true")

    sub.add_parser("list", help="managed vhosts, human readable")

    prep = sub.add_parser("prepare", help="register a name with acme-dns (forwarded to the legacy tool)")
    prep.add_argument("args", nargs=argparse.REMAINDER)

    rem = sub.add_parser("remove", help="disable and archive a vhost (forwarded to the legacy tool)")
    rem.add_argument("args", nargs=argparse.REMAINDER)
    return parser


def emit(result: dict, as_json: bool) -> None:
    if as_json:
        json.dump(result, sys.stdout, indent=2, sort_keys=False)
        sys.stdout.write("\n")
    else:
        print_human(result)


def print_human(result: dict) -> None:
    if result.get("error"):
        print("error: %s" % result["error"]["message"])
        return
    action = result.get("action")
    if action in ("add", "add-names", "add-block", "issue-cert", "edit-block", "remove-names"):
        names = result["names"]
        print("%s %s  (%s)" % (action, result["site"], "dry-run" if result["dry_run"] else "applied"))
        print("  names:    %s" % " ".join(names["after"]))
        print("  upstream: %s:%s%s" % (result["upstream"]["host"], result["upstream"]["port"],
                                       "" if result["upstream"]["reachable"] else "  (not reachable)"))
        print("  cert:     %s (%s)" % (result["cert"]["mode"], result["cert"]["cert_name"]))
        for row in result["prereqs"]:
            print("  prereq:   %-32s registered=%s cname=%s %s"
                  % (row["name"], row["registered"], row["cname_ok"], row["detail"]))
        if result["dry_run"]:
            print(result["vhost"]["diff"])
        if result["nginx_test"]:
            print("  nginx -t: %s" % ("ok" if result["nginx_test"]["ok"] else "FAILED"))
        for item in result["probes"]:
            print("  probe:    https://%s/ -> %s" % (item["name"], item["status"]))
        for warning in result["warnings"]:
            print("  warning:  %s" % warning)
    elif action == "register":
        print("register  (%s)" % ("dry-run" if result["dry_run"] else "applied"))
        for row in result["names"]:
            state = ("already registered" if row["already_registered"]
                     else ("would register" if result["dry_run"] else "not registered"))
            print("  %-34s %-18s %s" % (row["name"], state, row["target"] or "-"))
        if not result["dry_run"]:
            print("\nCreate these records at the DNS provider:\n")
            for row in result["names"]:
                if row["target"]:
                    print("    %-46s CNAME  %s" % (row["cname"], row["target"]))
    elif action in ("disable", "enable", "restore"):
        print("%s %s  (%s)" % (action, result["site"],
                               "dry-run" if result["dry_run"] else
                               ("applied" if result["applied"] else "not applied")))
        print("  vhost:    %s" % result["vhost"]["path"])
        print("  enabled:  %s" % result["enabled"])
        if result.get("archive"):
            print("  archive:  %s (%d bytes)" % (result["archive"]["path"],
                                                 result["archive"]["size"]))
        if result.get("archived"):
            print("  archived: %s" % result["archived"])
        if result["dry_run"]:
            print(result["vhost"]["diff"])
        if result["nginx_test"]:
            print("  nginx -t: %s" % ("ok" if result["nginx_test"]["ok"] else "FAILED"))
        if result["reload"]:
            print("  reload:   %s" % ("ok" if result["reload"]["ok"] else "FAILED"))
    elif action == "archives":
        print("archives for %s (%s)" % (result["site"], result["file"]))
        for row in result["archives"]:
            print("  %-40s %8d bytes  %s" % (row["file"], row["size"], row["mtime"]))
    elif action == "inventory":
        renewal = result.get("renewal") or {}
        print("nginx %s active=%s test=%s" % (result["nginx"]["version"], result["nginx"]["active"],
                                              result["nginx"]["test_ok"]))
        print("certbot.timer active=%s next=%s last log=%s"
              % (renewal.get("timer_active"), renewal.get("timer_next") or "—",
                 renewal.get("last_log_mtime") or "—"))
        print("certs:")
        for cert in result["certs"]:
            print("  %-32s %3s days  %s" % (cert["name"], cert["days_left"], " ".join(cert["names"])))
        print("sites:")
        for site in result["sites"]:
            mark = "managed" if site["managed"] else "-"
            print("  %-34s %-8s %s" % (site["file"], mark,
                                       " ".join(site["managed_info"]["names"]) if site["managed_info"] else ""))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    parser = build_parser()
    try:
        args = parser.parse_args(argv)
    except Fail as failure:
        emit({"schema": SCHEMA, "ok": False,
              "error": {"code": failure.error, "message": failure.message}}, as_json)
        return failure.code
    if not args.command:
        parser.print_help()
        return EXIT_OK

    log = Log(quiet=False)
    ctx = Context.from_env()
    ctx.dns_checked = bool(getattr(args, "dns_checked", False))
    _install_signal_handlers()

    if args.command in ("prepare", "remove"):
        argv = ctx.legacy + [args.command] + list(args.args)
        if os.name == "posix":
            try:
                os.execv(argv[0], argv)
            except OSError as exc:
                emit({"schema": SCHEMA, "ok": False,
                      "error": {"code": "legacy_missing",
                                "message": "cannot run %s: %s" % (argv[0], exc)}}, as_json)
                return EXIT_UNEXPECTED
        try:
            proc = run(argv)
        except OSError as exc:
            emit({"schema": SCHEMA, "ok": False,
                  "error": {"code": "legacy_missing",
                            "message": "cannot run %s: %s" % (argv[0], exc)}}, as_json)
            return EXIT_UNEXPECTED
        sys.stdout.write(proc.stdout or "")
        sys.stderr.write(proc.stderr or "")
        return proc.returncode

    if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0:
        result = {"schema": SCHEMA, "ok": False,
                  "error": {"code": "not_root", "message": "must run as root"}}
        emit(result, as_json)
        return EXIT_UNEXPECTED

    result: dict = {}
    try:
        if args.command == "inventory":
            if not as_json:
                emit(action_inventory(ctx), False)
                return EXIT_OK
            result = action_inventory(ctx)
        elif args.command == "test":
            test = nginx_test(ctx)
            result = {"schema": SCHEMA, "ok": test["ok"],
                      "error": None if test["ok"] else {"code": "nginx_test_failed",
                                                        "message": test["output"]},
                      "nginx_test": test}
        elif args.command == "list":
            print_list(ctx)
            return EXIT_OK
        elif args.command == "add":
            with Lock(ctx.lock_file):
                result = action_add(ctx, args, log)
        elif args.command == "add-names":
            with Lock(ctx.lock_file):
                result = action_add_names(ctx, args, log)
        elif args.command == "remove-names":
            with Lock(ctx.lock_file):
                result = action_remove_names(ctx, args, log)
        elif args.command == "add-block":
            with Lock(ctx.lock_file):
                result = action_add_block(ctx, args, log)
        elif args.command == "issue-cert":
            with Lock(ctx.lock_file):
                result = action_issue_cert(ctx, args, log)
        elif args.command == "edit-block":
            with Lock(ctx.lock_file):
                result = action_edit_block(ctx, args, log)
        elif args.command == "disable":
            with Lock(ctx.lock_file):
                result = action_disable(ctx, args, log)
        elif args.command == "enable":
            with Lock(ctx.lock_file):
                result = action_enable(ctx, args, log)
        elif args.command == "archives":
            result = action_archives(ctx, args)
        elif args.command == "restore":
            with Lock(ctx.lock_file):
                result = action_restore(ctx, args, log)
        elif args.command == "extract-block":
            with Lock(ctx.lock_file):
                result = action_extract_block(ctx, args, log)
        elif args.command == "lift-shared":
            with Lock(ctx.lock_file):
                result = action_lift_shared(ctx, args, log)
        elif args.command == "register":
            with Lock(ctx.lock_file):
                result = action_register(ctx, args, log)
        else:
            parser.print_help()
            return EXIT_USAGE
    except Fail as failure:
        result = dict(failure.data)
        result.update({"schema": SCHEMA, "ok": False,
                       "error": {"code": failure.error, "message": failure.message}})
        emit(result, as_json)
        if not as_json:
            print("error: %s" % failure.message, file=sys.stderr)
        return failure.code
    except Exception as exc:  # noqa: BLE001 - the last line of defence
        # A half-applied vhost must never be left behind: nginx -t or the reload can raise
        # (TimeoutExpired included) after apply_file wrote the file (VERIFY A8).
        rollback_writes()
        result = {"schema": SCHEMA, "ok": False,
                  "error": {"code": "unexpected", "message": "%s: %s" % (type(exc).__name__, exc)}}
        emit(result, as_json)
        return EXIT_UNEXPECTED

    commit_writes()
    emit(result, as_json)
    return EXIT_OK


def print_list(ctx: Context) -> None:
    print("%-34s %-26s %-8s %s" % ("DOMAIN", "UPSTREAM", "EXPIRES", "DAYS-LEFT"))
    for site in managed_sites(ctx):
        cert = next((s["ssl_certificate"] for s in site.servers if s["ssl_certificate"]), "")
        days = "?"
        expires = "?"
        if cert and os.path.isfile(cert):
            after = parse_openssl_date(cert_dates(ctx, cert).get("not_after", ""))
            if after:
                days = str(int((after - _now()) // 86400))
                import datetime
                expires = datetime.datetime.fromtimestamp(after, datetime.timezone.utc).strftime("%Y-%m-%d")
        print("%-34s %-26s %-8s %s" % (site.primary,
                                       "%s:%s" % (site.upstream_host, site.upstream_port),
                                       expires, days))


if __name__ == "__main__":
    sys.exit(main())
