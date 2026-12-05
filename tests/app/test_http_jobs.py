"""HTTP-level tests for the job routes, with a fake pool.

These routes had no test at all: the SSE tail and the cancel button crashed on `request.app.state`
instead of `request.app` (REVIEW 2.1/2.2), and a malformed id reached Postgres. The routes are
driven through the real ASGI app, so an attribute mistake is a failure here rather than a 500 in
the browser.
"""
from __future__ import annotations

import base64
import os
import sys
import time
import uuid
from types import SimpleNamespace

import httpx

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from nginx_console import auth  # noqa: E402
from nginx_console.app import create_app  # noqa: E402
from nginx_console.config import Config, Upstream  # noqa: E402
from nginx_console.routes import changes  # noqa: E402


def config() -> Config:
    return Config(
        host_id="api01", hosts=["api01", "api02"], base_url="https://nginx.planckly.com",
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
        self.pool.executed.append(" ".join(sql.split()))
        self.rowcount = self.pool.rowcount

    async def fetchone(self):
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
        return None


class FakePool:
    def __init__(self):
        self.next_row = None
        self.rows = []
        self.executed = []
        self.rowcount = 1

    def connection(self):
        return FakeConnection(self)


def make_app(monkeypatch, pool=None):
    app = create_app(config())
    pool = pool or FakePool()
    app.state.pool = pool
    principal = auth.Principal(id=str(uuid.uuid4()), username="tester", role="admin",
                               stepup_until=time.time() + 600)
    monkeypatch.setattr(auth, "require_user", lambda request: principal)

    async def noop(*args, **kwargs):
        return None

    monkeypatch.setattr(auth, "require_stepup", noop)
    monkeypatch.setattr(auth, "audit", noop)
    return app, pool


def client(app):
    return httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test")


async def test_the_stream_sends_the_lines_and_then_the_status(monkeypatch):
    app, pool = make_app(monkeypatch)
    pool.next_row = ("succeeded", "line one\nline two\n", 0)
    async with client(app) as http:
        response = await http.get("/jobs/%s/stream" % uuid.uuid4())
    assert response.status_code == 200
    assert '{"line": "line one"}' in response.text
    assert '{"line": "line two"}' in response.text
    assert '"status": "succeeded"' in response.text


async def test_the_stream_replaces_the_page_when_the_stored_tail_rolls_over(monkeypatch):
    """Past `jobs.TAIL_CHARS` the length stops growing; the stream must notice the change."""
    app, pool = make_app(monkeypatch)
    calls = []

    async def fake_tail(app_, job_id):
        calls.append(1)
        if len(calls) == 1:
            return {"status": "running", "output": "early\n", "exit_code": None}
        return {"status": "succeeded", "output": "new window\nlate\n", "exit_code": 0}

    async def instant(_seconds):
        return None

    monkeypatch.setattr(changes.jobs, "tail", fake_tail)
    monkeypatch.setattr(changes.asyncio, "sleep", instant)

    request = SimpleNamespace(app=app, is_disconnected=_never_disconnected)
    events = [event async for event in changes._stream_events(request, str(uuid.uuid4()))]
    body = "".join(events)
    assert '{"line": "early"}' in body
    assert '"reset": true' in body and "late" in body


async def _never_disconnected():
    return False


async def test_cancelling_a_queued_job_redirects_to_its_page(monkeypatch):
    app, pool = make_app(monkeypatch)
    job_id = uuid.uuid4()
    async with client(app) as http:
        response = await http.post("/jobs/%s/cancel" % job_id, data={"totp": "123456"})
    assert response.status_code == 303
    assert response.headers["location"] == "/jobs/%s" % job_id
    assert any("UPDATE jobs SET status = 'cancelled'" in sql for sql in pool.executed)


async def test_a_malformed_id_is_a_404_not_a_database_error(monkeypatch):
    app, pool = make_app(monkeypatch)
    async with client(app) as http:
        assert (await http.get("/jobs/not-a-uuid")).status_code == 404
        assert (await http.get("/jobs/not-a-uuid/stream")).status_code == 404
        assert (await http.get("/changes/not-a-uuid")).status_code == 404
    assert pool.executed == [], "a malformed id must not reach the database"


def test_an_adopt_result_does_not_drive_the_timeline():
    """The adopt job's result is a list of name rows; the timeline is built from the change's."""
    from nginx_console.validate import ChangeRequest

    result = {
        "schema": 1, "ok": True, "error": None, "action": "add-names", "dry_run": True,
        "applied": False, "site": "app.planckly.com", "block": "app.planckly.com",
        "names": {"before": ["a.planckly.com"], "after": ["a.planckly.com", "b.planckly.com"],
                  "added": ["b.planckly.com"]},
        "cert": {"mode": "reuse", "cert_name": "a.planckly.com", "foreign": False},
        "prereqs": [], "vhost": {"path": "/etc/nginx/sites-available/app.planckly.com",
                                 "action": "update", "diff": ""},
    }
    rows = [
        {"id": "1", "host": "api02", "kind": "preview", "status": "running", "exit_code": None,
         "result": None, "args": {}, "output": ""},
        {"id": "2", "host": "api02", "kind": "preview", "status": "succeeded", "exit_code": 0,
         "result": result, "args": {}, "output": ""},
        {"id": "3", "host": "api02", "kind": "adopt", "status": "succeeded", "exit_code": 0,
         "result": {"names": [{"name": "a.planckly.com"}], "target": "x"}, "args": {},
         "output": ""},
    ]
    change = ChangeRequest(action="add-names", names=["b.planckly.com"],
                           site="app.planckly.com", block="app.planckly.com")
    card = changes._cards(rows, change, config())[0]
    assert card["steps_row"]["kind"] == "preview", "the adopt result must not become the timeline"
    assert card["steps"] and any(step["key"] == "vhost" for step in card["steps"])
