"""Shared scaffolding for the HTTP-level tests: a real app, a fake pool, no lifespan.

The console's routes talk to Postgres through `request.app.state.pool`, so a small object with
`connection()` and a cursor is enough to drive the real ASGI app. Auth is overridden instead of
faked with cookies: these tests are about the request handling, not the session store.
"""
from __future__ import annotations

import base64
import os
import sys
import time
import uuid

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from nginx_console import auth  # noqa: E402
from nginx_console.app import create_app  # noqa: E402
from nginx_console.config import Config, Upstream  # noqa: E402

BASE = "https://nginx.planckly.com"


def config() -> Config:
    return Config(
        host_id="api01", hosts=["api01", "api02"], base_url=BASE,
        listen="127.0.0.1:9100",
        helper='"%s"' % os.path.join(ROOT, "script", "nginx_add_proxy.py"),
        upstream_hosts=[Upstream(label="This server", value="localhost")],
        allowed_suffixes=["planckly.com"], display_timezone="Europe/London",
        deny_ports=[22], snapshot_interval_s=300, apply_timeout_s=900, preview_timeout_s=60,
        secret_key=base64.urlsafe_b64encode(b"0" * 32).decode(),
    )


class FakeCursor:
    def __init__(self, pool):
        self.pool = pool
        self.rowcount = 0

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    async def execute(self, sql, params=None):
        self.pool.executed.append((" ".join(sql.split()), params))
        self.rowcount = self.pool.rowcount

    async def fetchone(self):
        if self.pool.next_rows:
            return self.pool.next_rows.pop(0)
        return self.pool.next_row

    async def fetchall(self):
        return self.pool.rows


class FakeConnection:
    def __init__(self, pool):
        self.pool = pool

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False

    def cursor(self):
        return FakeCursor(self.pool)

    async def commit(self):
        self.pool.commits += 1
        return None


class FakePool:
    def __init__(self):
        self.next_row = None
        self.next_rows = []
        self.rows = []
        self.executed = []
        self.commits = 0
        self.rowcount = 1

    def connection(self):
        return FakeConnection(self)

    def sql(self) -> str:
        return "\n".join(sql for sql, _params in self.executed)


def make_app(monkeypatch, pool=None, *, patch_stepup=True, patch_audit=True, stepped_up=True):
    app = create_app(config())
    pool = pool or FakePool()
    app.state.pool = pool
    principal = auth.Principal(id=str(uuid.uuid4()), username="tester", role="admin",
                               stepup_until=(time.time() + 600) if stepped_up else None)
    app.state.test_principal = principal
    monkeypatch.setattr(auth, "require_user", lambda request: principal)

    async def noop(*args, **kwargs):
        return None

    if patch_stepup:
        monkeypatch.setattr(auth, "require_stepup", noop)
    if patch_audit:
        monkeypatch.setattr(auth, "audit", noop)
    return app, pool


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")
