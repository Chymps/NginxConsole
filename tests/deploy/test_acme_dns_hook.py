"""The bundled certbot auth hook: publish, verify, and every refusal with a sentence.

`deploy/install.sh` installs this at `/usr/local/bin/acme-dns-hook`, so it is a program in its own
right — certbot runs it, not the app, with only CERTBOT_DOMAIN and CERTBOT_VALIDATION in the
environment. Everything here is local: a tiny HTTP server stands in for acme-dns and a script
stands in for dig, so the test never touches the real service or DNS.
"""
from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[2]
HOOK = REPO / "script" / "acme_dns_hook.py"
DOMAIN = "app.planckly.com"
TOKEN = "x" * 43
FULLDOMAIN = "abc123.auth.acme-dns.io"
REGISTRATION = {"username": "user-1", "password": "pass-1",
                "fulldomain": FULLDOMAIN, "subdomain": "abc123"}

DIG_SCRIPT = """\
import os
import sys

log = os.environ.get("STUB_DIG_LOG")
if log:
    with open(log, "a", encoding="utf-8") as handle:
        handle.write(" ".join(sys.argv[1:]) + "\\n")
with open(os.environ["STUB_DIG_OUT"], encoding="utf-8") as handle:
    sys.stdout.write(handle.read())
"""


class AcmeDns:
    """The `/update` endpoint, behaving like the real one in the way that matters."""

    def __init__(self) -> None:
        self.requests: list[dict] = []
        self.status = 200
        self.answer: dict | None = None
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self) -> None:  # noqa: N802 - BaseHTTPRequestHandler's name
                length = int(self.headers.get("Content-Length") or 0)
                body = json.loads(self.rfile.read(length) or b"{}")
                outer.requests.append({
                    "path": self.path,
                    "body": body,
                    "user": self.headers.get("X-Api-User"),
                    "key": self.headers.get("X-Api-Key"),
                    "type": self.headers.get("Content-Type"),
                })
                if outer.status != 200:
                    payload = b'{"error": "refused"}'
                else:
                    answer = outer.answer if outer.answer is not None else {"txt": body.get("txt")}
                    payload = json.dumps(answer).encode("utf-8")
                self.send_response(outer.status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(payload)))
                self.end_headers()
                self.wfile.write(payload)

            def log_message(self, *_args) -> None:
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.thread = threading.Thread(target=self.server.serve_forever, daemon=True)
        self.thread.start()

    @property
    def url(self) -> str:
        return "http://127.0.0.1:%d/update" % self.server.server_address[1]

    def close(self) -> None:
        self.server.shutdown()
        self.server.server_close()


@pytest.fixture
def acme():
    server = AcmeDns()
    yield server
    server.close()


def write_dig(tmp_path: Path) -> str:
    script = tmp_path / "dig.py"
    script.write_text(DIG_SCRIPT, encoding="utf-8")
    return '"%s" "%s"' % (sys.executable, script)


def run_hook(tmp_path: Path, *, registrations=None, registrations_raw=None,
             token: str = TOKEN, domain: str = DOMAIN, dig_text: str = TOKEN,
             dig: str | None = None, api: str | None = None, auth_ns: str | None = None,
             config: dict | None = None, extra: dict | None = None,
             timeout: float = 0.05, interval: float = 0.01) -> subprocess.CompletedProcess:
    regs = tmp_path / "registrations.json"
    if registrations_raw is not None:
        regs.write_text(registrations_raw, encoding="utf-8")
    else:
        regs.write_text(json.dumps(registrations if registrations is not None
                                   else {domain: dict(REGISTRATION)}), encoding="utf-8")
    (tmp_path / "dig.out").write_text(dig_text, encoding="utf-8")
    if config is not None:
        (tmp_path / "hook.json").write_text(json.dumps(config), encoding="utf-8")
    # A deliberately small environment, but keep the platform's own variables: OpenSSL cannot
    # build a default context on Windows without SYSTEMROOT, and PATH is what `dig` is found on.
    env = {name: os.environ[name]
           for name in ("PATH", "SYSTEMROOT", "SYSTEMDRIVE", "WINDIR") if name in os.environ}
    env.update({
        "PYTHONIOENCODING": "utf-8",
        # Keep the loopback stand-in direct even on a dev box with a system proxy configured.
        "no_proxy": "127.0.0.1,localhost",
        "CERTBOT_DOMAIN": domain,
        "CERTBOT_VALIDATION": token,
        "ACME_DNS_REGISTRATIONS": str(regs),
        "ACME_DNS_HOOK_CONFIG": str(tmp_path / "hook.json"),
        "ACME_DNS_LOCK": str(tmp_path / "hook.lock"),
        "ACME_DNS_VERIFY_TIMEOUT": str(timeout),
        "ACME_DNS_VERIFY_INTERVAL": str(interval),
        "STUB_DIG_OUT": str(tmp_path / "dig.out"),
        "STUB_DIG_LOG": str(tmp_path / "dig.log"),
    })
    if api is not None:
        env["ACME_DNS_API"] = api
    if auth_ns is not None:
        env["ACME_DNS_AUTH_NS"] = auth_ns
    env["ACME_DNS_DIG"] = dig if dig is not None else write_dig(tmp_path)
    env.update(extra or {})
    return subprocess.run([sys.executable, str(HOOK)], capture_output=True, text=True,
                          env=env, timeout=30)


def test_publishes_and_verifies_against_the_authoritative_nameserver(tmp_path, acme):
    result = run_hook(tmp_path, api=acme.url, auth_ns="auth.example.net")
    assert result.returncode == 0, result.stderr
    assert acme.requests == [{
        "path": "/update",
        "body": {"subdomain": "abc123", "txt": TOKEN},
        "user": "user-1",
        "key": "pass-1",
        "type": "application/json",
    }]
    asked = (tmp_path / "dig.log").read_text(encoding="utf-8")
    assert "+short" in asked and "TXT" in asked
    assert "@auth.example.net" in asked and FULLDOMAIN in asked
    assert "published app.planckly.com on %s" % FULLDOMAIN in result.stderr
    assert "verified against the authoritative nameserver auth.example.net" in result.stderr


def test_a_name_with_no_registration_lists_the_ones_that_have_one(tmp_path, acme):
    result = run_hook(tmp_path, api=acme.url,
                      registrations={"other.planckly.com": dict(REGISTRATION)})
    assert result.returncode == 1
    assert acme.requests == []
    assert "app.planckly.com is not registered with acme-dns" in result.stderr
    assert "other.planckly.com" in result.stderr


def test_an_incomplete_registration_names_the_missing_field(tmp_path, acme):
    incomplete = dict(REGISTRATION, password="")
    result = run_hook(tmp_path, api=acme.url, registrations={DOMAIN: incomplete})
    assert result.returncode == 1
    assert acme.requests == []
    assert "incomplete (missing password)" in result.stderr


def test_a_malformed_registrations_file_is_reported_not_guessed_at(tmp_path, acme):
    result = run_hook(tmp_path, api=acme.url, registrations_raw="{not json")
    assert result.returncode == 1
    assert "cannot read" in result.stderr and "registrations.json" in result.stderr


def test_a_short_token_is_refused_before_anything_is_published(tmp_path, acme):
    result = run_hook(tmp_path, api=acme.url, token="too-short")
    assert result.returncode == 1
    assert acme.requests == []
    assert "acme-dns requires exactly 43" in result.stderr


def test_missing_certbot_variables_are_refused(tmp_path, acme):
    result = run_hook(tmp_path, api=acme.url, extra={"CERTBOT_DOMAIN": ""})
    assert result.returncode == 1
    assert "CERTBOT_DOMAIN is not set" in result.stderr


def test_a_rejected_update_reports_the_http_status(tmp_path, acme):
    acme.status = 403
    result = run_hook(tmp_path, api=acme.url)
    assert result.returncode == 1
    assert "HTTP 403" in result.stderr


def test_an_unexpected_answer_is_not_treated_as_published(tmp_path, acme):
    acme.answer = {"txt": "somebody-elses-token"}
    result = run_hook(tmp_path, api=acme.url)
    assert result.returncode == 1
    assert "did not accept the token" in result.stderr


def test_a_token_that_never_appears_on_the_nameserver_fails(tmp_path, acme):
    result = run_hook(tmp_path, api=acme.url, dig_text="")
    assert result.returncode == 1
    assert "is not visible on auth.acme-dns.io" in result.stderr


def test_a_missing_dig_is_reported_immediately(tmp_path, acme):
    missing = '"%s"' % (tmp_path / "no-such-dig")
    result = run_hook(tmp_path, api=acme.url, dig=missing)
    assert result.returncode == 1
    assert "cannot run" in result.stderr and "no-such-dig" in result.stderr


def test_hook_json_can_point_the_hook_at_another_acme_dns(tmp_path, acme):
    result = run_hook(tmp_path, dig_text=TOKEN,
                      config={"api": acme.url, "auth_ns": "ns.internal"})
    assert result.returncode == 0, result.stderr
    assert len(acme.requests) == 1
    assert "@ns.internal" in (tmp_path / "dig.log").read_text(encoding="utf-8")


def test_the_environment_overrides_hook_json(tmp_path, acme):
    result = run_hook(tmp_path, api=acme.url, auth_ns="env.internal",
                      config={"api": "http://127.0.0.1:9/update", "auth_ns": "file.internal"})
    assert result.returncode == 0, result.stderr
    assert "@env.internal" in (tmp_path / "dig.log").read_text(encoding="utf-8")
