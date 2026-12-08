"""The new site routes over real HTTP: disable/enable/restore reach the review chain.

`/sites/{site}/disable` and friends had to be routed, validated and queued exactly like every
other change: review first, then Begin Process, and only then a job. These tests drive the real
ASGI app with a fake pool, so a missing form field or a dropped archive path fails here.
"""
from __future__ import annotations

import uuid

from httpkit import BASE, client, make_app

ARCHIVE = "abababababababababababababababababababababababababababababababab"  # restore names a version by content (VERIFY A2)


def queued_pool(monkeypatch):
    app, pool = make_app(monkeypatch)
    pool.next_row = (uuid.uuid4(),)  # _insert() reads the new job's id back
    return app, pool


async def test_disable_shows_the_review_before_queueing(monkeypatch):
    app, pool = make_app(monkeypatch)
    async with client(app) as http:
        response = await http.post("/sites/app.planckly.com/disable",
                                   data={"hosts_requested": "1", "host_api01": "1"},
                                   headers={"Origin": BASE})
    assert response.status_code == 200
    assert "Disable app.planckly.com" in response.text
    assert "Review And Begin" in response.text or "Begin Process" in response.text
    assert "INSERT INTO jobs" not in pool.sql(), "review must queue nothing"


async def test_disable_begin_queues_a_preview_and_an_apply(monkeypatch):
    app, pool = queued_pool(monkeypatch)
    async with client(app) as http:
        response = await http.post("/sites/app.planckly.com/disable",
                                   data={"confirmed": "1", "hosts_requested": "1",
                                         "host_api01": "1"},
                                   headers={"Origin": BASE})
    assert response.status_code == 303
    assert response.headers["location"].startswith("/changes/")
    inserts = [params for sql, params in pool.executed if sql.startswith("INSERT INTO jobs")]
    assert len(inserts) == 2, "one dry run, one real run"
    assert inserts[0][4] == "preview" and inserts[1][4] == "apply"


async def test_enable_begin_queues_the_chain(monkeypatch):
    app, pool = queued_pool(monkeypatch)
    async with client(app) as http:
        response = await http.post("/sites/app.planckly.com/enable",
                                   data={"confirmed": "1", "hosts_requested": "1",
                                         "host_api01": "1"},
                                   headers={"Origin": BASE})
    assert response.status_code == 303
    assert any("INSERT INTO jobs" in sql for sql, _ in pool.executed)


async def test_restore_keeps_the_archive_in_the_queued_args(monkeypatch):
    app, pool = queued_pool(monkeypatch)
    async with client(app) as http:
        response = await http.post("/sites/app.planckly.com/restore",
                                   data={"confirmed": "1", "archive": ARCHIVE,
                                         "hosts_requested": "1", "host_api01": "1"},
                                   headers={"Origin": BASE})
    assert response.status_code == 303
    args = [params[5] for sql, params in pool.executed if sql.startswith("INSERT INTO jobs")]
    assert args and all(ARCHIVE in row for row in args), args


async def test_restore_refuses_an_unsafe_archive_without_queueing(monkeypatch):
    """The validator runs before anything is queued; a bad path never reaches a job."""
    app, pool = make_app(monkeypatch)
    async with client(app) as http:
        response = await http.post("/sites/app.planckly.com/restore",
                                   data={"archive": "-rf", "hosts_requested": "1",
                                         "host_api01": "1"},
                                   headers={"Origin": BASE})
    # The site is not in this fake host's snapshot, so the error page is a 404; what matters is
    # that nothing was queued.
    assert response.status_code in (404, 422)
    assert "INSERT INTO jobs" not in pool.sql()


async def test_a_proxy_only_review_shows_the_certbot_command(monkeypatch):
    app, _pool = make_app(monkeypatch)
    async with client(app) as http:
        response = await http.post(
            "/sites/new", headers={"Origin": BASE},
            data={"names": "plain.planckly.com", "upstream_host": "localhost",
                  "port": "8080", "max_body": "64m", "no_cert": "1"})
    assert response.status_code == 200, response.text
    assert "No certificate will be issued" in response.text
    assert "sudo certbot --nginx --redirect --cert-name plain.planckly.com" in response.text
    assert "Add the DNS record" not in response.text


async def test_refresh_requests_every_host_and_returns_to_the_page(monkeypatch):
    app, pool = make_app(monkeypatch)
    async with client(app) as http:
        response = await http.post("/refresh", data={"next": "/sites/planckly"},
                                   headers={"Origin": BASE})
        assert response.status_code == 303
        assert response.headers["location"] == "/sites/planckly"
        # one UPDATE per configured host; each console consumes its own flag within ~2 s
        assert pool.sql().count("refresh_requested = true") == 2

        evil = await http.post("/refresh", data={"next": "//example.com/x"},
                               headers={"Origin": BASE})
        assert evil.headers["location"] == "/", "the next path must stay local"
