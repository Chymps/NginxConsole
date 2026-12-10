#!/usr/bin/python3 -I
"""acme-dns auth hook for certbot's manual DNS-01 challenge.

Certbot runs this once per name, with CERTBOT_DOMAIN and CERTBOT_VALIDATION in the
environment. It publishes the token to that name's acme-dns account and then waits until the
authoritative nameserver answers with it, so certbot only asks the CA to validate once the
record is really there.

`deploy/install.sh` installs this as /usr/local/bin/acme-dns-hook — the path every renewal
conf records, including lineages created before the console shipped the hook. Stdlib only,
because it runs from /usr/local/bin against the host's python3.

Settings are read from the environment, then /etc/letsencrypt/acme-dns/hook.json, then the
public acme-dns service:

    ACME_DNS_REGISTRATIONS      default /etc/letsencrypt/acme-dns/registrations.json
    ACME_DNS_HOOK_CONFIG        default /etc/letsencrypt/acme-dns/hook.json
    ACME_DNS_API                default https://auth.acme-dns.io/update
    ACME_DNS_AUTH_NS            default auth.acme-dns.io
    ACME_DNS_VERIFY_TIMEOUT     default 90 seconds
    ACME_DNS_VERIFY_INTERVAL    default 5 seconds
    ACME_DNS_LOCK               default /run/acme-dns-hook.lock
    ACME_DNS_DIG                default dig

Exit 0 means the token was accepted by acme-dns and is visible on the authoritative
nameserver. Anything else stops this name's attempt; the sentence on stderr says why, and
certbot copies a failed hook's stderr into its own error.
"""
from __future__ import annotations

import json
import os
import shlex
import shutil
import subprocess
import sys
import time
import urllib.error
import urllib.request

TOKEN_LENGTH = 43
HTTP_TIMEOUT = 25

DEFAULTS = {
    "registrations": "/etc/letsencrypt/acme-dns/registrations.json",
    "hook_config": "/etc/letsencrypt/acme-dns/hook.json",
    "api": "https://auth.acme-dns.io/update",
    "auth_ns": "auth.acme-dns.io",
    "verify_timeout": 90.0,
    "verify_interval": 5.0,
    "lock": "/run/acme-dns-hook.lock",
    "dig": "dig",
}
ENV_KEYS = {
    "registrations": "ACME_DNS_REGISTRATIONS",
    "hook_config": "ACME_DNS_HOOK_CONFIG",
    "api": "ACME_DNS_API",
    "auth_ns": "ACME_DNS_AUTH_NS",
    "verify_timeout": "ACME_DNS_VERIFY_TIMEOUT",
    "verify_interval": "ACME_DNS_VERIFY_INTERVAL",
    "lock": "ACME_DNS_LOCK",
    "dig": "ACME_DNS_DIG",
}
# Only these may come from hook.json: where the file itself lives is not a setting in it.
FILE_KEYS = ("api", "auth_ns", "verify_timeout", "verify_interval")
REQUIRED_KEYS = ("username", "password", "fulldomain", "subdomain")


class Failure(Exception):
    """A refusal with the sentence a human needs in the certbot log."""


def log(message: str) -> None:
    print("acme-dns-hook: " + message, file=sys.stderr, flush=True)


def settings() -> dict:
    """Values in precedence order: environment, then hook.json, then the defaults."""
    values = dict(DEFAULTS)
    path = os.environ.get(ENV_KEYS["hook_config"]) or DEFAULTS["hook_config"]
    if os.path.isfile(path):
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError) as exc:
            raise Failure("cannot read %s: %s" % (path, exc)) from exc
        if not isinstance(data, dict):
            raise Failure("%s must hold a JSON object" % path)
        for key in FILE_KEYS:
            if key in data:
                values[key] = data[key]
    for key, variable in ENV_KEYS.items():
        if key == "hook_config":
            continue  # it is where we looked, not a value to merge
        raw = os.environ.get(variable)
        if raw:
            values[key] = raw
    try:
        values["verify_timeout"] = float(values["verify_timeout"])
        values["verify_interval"] = float(values["verify_interval"])
    except (TypeError, ValueError) as exc:
        raise Failure("verify_timeout and verify_interval must be numbers") from exc
    return values


def tool(raw: str) -> list[str]:
    """A setting may carry arguments ("python3 dig.py"); split it like a shell would."""
    parts = shlex.split(raw, posix=False)
    return [part[1:-1] if len(part) > 1 and part[0] == part[-1] and part[0] in "\"'"
            else part for part in parts]


def challenge() -> tuple[str, str]:
    domain = os.environ.get("CERTBOT_DOMAIN", "").strip().lower().rstrip(".")
    token = os.environ.get("CERTBOT_VALIDATION", "").strip()
    if not domain:
        raise Failure("CERTBOT_DOMAIN is not set — this is certbot's auth hook, not a shell command")
    if not token:
        raise Failure("CERTBOT_VALIDATION is not set for %s" % domain)
    if len(token) != TOKEN_LENGTH:
        raise Failure("the validation token for %s is %d characters; acme-dns requires exactly %d"
                      % (domain, len(token), TOKEN_LENGTH))
    return domain, token


def registrations(path: str) -> dict:
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = json.load(handle)
    except FileNotFoundError as exc:
        raise Failure("%s does not exist — no name on this host is registered with acme-dns"
                      % path) from exc
    except (OSError, ValueError) as exc:
        raise Failure("cannot read %s: %s" % (path, exc)) from exc
    if not isinstance(data, dict):
        raise Failure("%s must hold an object of name -> registration" % path)
    return data


def registration_for(known: dict, domain: str, path: str) -> dict:
    entry = known.get(domain)
    if not isinstance(entry, dict):
        names = ", ".join(sorted(known)) or "none"
        raise Failure("%s is not registered with acme-dns (known in %s: %s)"
                      % (domain, path, names))
    missing = [key for key in REQUIRED_KEYS if not str(entry.get(key) or "").strip()]
    if missing:
        raise Failure("the acme-dns registration for %s is incomplete (missing %s)"
                      % (domain, ", ".join(missing)))
    return entry


class Lock:
    """Wait until no other hook run is publishing; two certbot runs can overlap."""

    def __init__(self, path: str) -> None:
        self.path = path
        self.handle = None

    def __enter__(self) -> "Lock":
        directory = os.path.dirname(self.path)
        if directory and not os.path.isdir(directory):
            os.makedirs(directory, exist_ok=True)
        try:
            self.handle = open(self.path, "a+")
            if os.name == "posix":
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_EX)
            else:  # pragma: no cover - development on Windows only
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_LOCK, 1)
        except OSError as exc:
            if self.handle is not None:
                self.handle.close()
                self.handle = None
            raise Failure("cannot take the lock %s: %s" % (self.path, exc)) from exc
        return self

    def __exit__(self, *_exc) -> None:
        if self.handle is None:
            return
        try:
            if os.name == "posix":
                import fcntl
                fcntl.flock(self.handle, fcntl.LOCK_UN)
            else:  # pragma: no cover - development on Windows only
                import msvcrt
                self.handle.seek(0)
                msvcrt.locking(self.handle.fileno(), msvcrt.LK_UNLCK, 1)
        finally:
            self.handle.close()
            self.handle = None


def publish(api: str, entry: dict, token: str, domain: str) -> None:
    """Write the token to this name's acme-dns record and insist it was accepted."""
    payload = json.dumps({"subdomain": entry["subdomain"], "txt": token}).encode("utf-8")
    request = urllib.request.Request(
        api, data=payload, method="POST",
        headers={"Content-Type": "application/json",
                 "X-Api-User": str(entry["username"]),
                 "X-Api-Key": str(entry["password"])})
    try:
        with urllib.request.urlopen(request, timeout=HTTP_TIMEOUT) as response:
            body = response.read().decode("utf-8", "replace")
    except urllib.error.HTTPError as exc:
        detail = exc.read().decode("utf-8", "replace").strip()[:300]
        raise Failure("acme-dns refused the update for %s: HTTP %s%s"
                      % (domain, exc.code, (": " + detail) if detail else "")) from exc
    except urllib.error.URLError as exc:
        raise Failure("cannot reach %s for %s: %s" % (api, domain, exc.reason)) from exc
    except OSError as exc:
        raise Failure("cannot reach %s for %s: %s" % (api, domain, exc)) from exc
    try:
        answer = json.loads(body)
    except ValueError as exc:
        raise Failure("acme-dns answered for %s with something that is not JSON" % domain) from exc
    if not isinstance(answer, dict) or str(answer.get("txt", "")) != token:
        raise Failure("acme-dns did not accept the token for %s" % domain)


def txt_visible(dig: list[str], auth_ns: str, fulldomain: str, token: str) -> bool:
    argv = dig + ["+short", "+time=3", "+tries=1", "TXT", "@" + auth_ns, fulldomain]
    try:
        proc = subprocess.run(argv, capture_output=True, text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError) as exc:
        raise Failure("cannot run %s to verify the record: %s" % (dig[0], exc)) from exc
    return token in (proc.stdout or "")


def verify(dig: list[str], values: dict, fulldomain: str, token: str, domain: str) -> None:
    """Poll the authoritative nameserver, never a recursive resolver: no TTL wait."""
    if not dig:
        raise Failure("ACME_DNS_DIG is empty; set it to dig or install dnsutils")
    if os.path.sep not in dig[0] and shutil.which(dig[0]) is None:
        raise Failure("cannot verify %s: %r is not installed (install dnsutils or set "
                      "ACME_DNS_DIG)" % (fulldomain, dig[0]))
    deadline = time.monotonic() + values["verify_timeout"]
    while True:
        if txt_visible(dig, values["auth_ns"], fulldomain, token):
            return
        remaining = deadline - time.monotonic()
        if remaining <= 0:
            raise Failure("the token for %s is not visible on %s after %ds"
                          % (domain, values["auth_ns"], int(values["verify_timeout"])))
        time.sleep(min(values["verify_interval"], remaining))


def main(argv: list[str]) -> int:
    if any(item in ("-h", "--help") for item in argv):
        print(__doc__.strip())
        return 0
    try:
        domain, token = challenge()
        values = settings()
        known = registrations(values["registrations"])
        entry = registration_for(known, domain, values["registrations"])
        with Lock(values["lock"]):
            publish(values["api"], entry, token, domain)
            log("published %s on %s" % (domain, entry["fulldomain"]))
            verify(tool(values["dig"]), values, entry["fulldomain"], token, domain)
            log("verified against the authoritative nameserver %s" % values["auth_ns"])
            return 0
    except Failure as exc:
        log(str(exc))
        return 1
    except KeyboardInterrupt:  # pragma: no cover - certbot terminates the hook
        return 1


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
