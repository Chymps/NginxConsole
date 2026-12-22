"""HTTP-level tests for the job routes, with a fake pool.

These routes had no test at all: the SSE tail and the cancel button crashed on `request.app.state`
instead of `request.app` (REVIEW 2.1/2.2), and a malformed id reached Postgres. The routes are
driven through the real ASGI app, so an attribute mistake is a failure here rather than a 500 in
the browser.
"""
from __future__ import annotations

import uuid
from types import SimpleNamespace

from fastapi.responses import RedirectResponse
from httpkit import BASE, client, config, make_app

from nginx_console.routes import changes
from nginx_console.validate import ChangeRequest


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

    async def never_disconnected():
        return False

    monkeypatch.setattr(changes.jobs, "tail", fake_tail)
    monkeypatch.setattr(changes.asyncio, "sleep", instant)

    request = SimpleNamespace(app=app, is_disconnected=never_disconnected)
    events = [event async for event in changes._stream_events(request, str(uuid.uuid4()))]
    body = "".join(events)
    assert '{"line": "early"}' in body
    assert '"reset": true' in body and "late" in body


async def test_cancelling_a_queued_job_redirects_to_its_page(monkeypatch):
    app, pool = make_app(monkeypatch)
    job_id = uuid.uuid4()
    async with client(app) as http:
        response = await http.post("/jobs/%s/cancel" % job_id, data={"totp": "123456"},
                                   headers={"Origin": BASE})
    assert response.status_code == 303
    assert response.headers["location"] == "/jobs/%s" % job_id
    assert any("UPDATE jobs SET status = 'cancelled'" in sql for sql, _ in pool.executed)


async def test_a_malformed_id_is_a_404_not_a_database_error(monkeypatch):
    app, pool = make_app(monkeypatch)
    async with client(app) as http:
        assert (await http.get("/jobs/not-a-uuid")).status_code == 404
        assert (await http.get("/jobs/not-a-uuid/stream")).status_code == 404
        assert (await http.get("/changes/not-a-uuid")).status_code == 404
    assert pool.executed == [], "a malformed id must not reach the database"


def _job_row(args, host, kind, status, ts, result=None):
    return (uuid.uuid4(), host, kind, status, 0 if status == "succeeded" else None, result,
            ts, ts, ts, "", args)


async def test_done_resumes_only_a_host_that_has_not_applied(monkeypatch):
    """api01 succeeded; a retry must not re-run `add` there and trip over its own site file."""
    app, pool = make_app(monkeypatch)
    group = uuid.uuid4()
    args = ChangeRequest(action="add", names=["influencer-voucher.planckly.com"],
                         upstream_host="localhost", port=3003, max_body="64m").as_args()
    t1 = "2026-12-22 10:00:00+00"
    t2 = "2026-12-22 10:05:00+00"
    pool.rows = [
        _job_row(args, "api01", "preview", "succeeded", t1),
        _job_row(args, "api01", "apply", "succeeded", t1),
        _job_row(args, "api02", "preview", "failed", t2,
                 {"ok": False, "error": {"code": "prereq_missing", "message": "CNAME not found"}}),
        _job_row(args, "api02", "apply", "cancelled", t2),
    ]
    seen = {}

    async def fake_start(request, change, hosts, **kwargs):
        seen["hosts"] = hosts
        seen["group"] = kwargs.get("group")
        return RedirectResponse("/changes/%s" % group, status_code=303)

    monkeypatch.setattr(changes, "_start_run", fake_start)
    async with client(app) as http:
        response = await http.post("/changes/%s/recheck" % group, data={},
                                   headers={"Origin": BASE})
    assert response.status_code == 303
    assert seen["hosts"] == ["api02"], "api01 is finished and must not be re-added"
    assert seen["group"] == str(group)


def test_pending_hosts_keep_configured_order_and_skip_applied_ones():
    rows = [
        {"host": "api02", "kind": "preview", "status": "failed"},
        {"host": "api01", "kind": "apply", "status": "succeeded"},
    ]
    assert changes._pending_hosts(rows, config()) == ["api02"]


def test_unregistered_names_ignore_finished_hosts_old_failures():
    unregistered = {"prereqs": [{"name": "old.planckly.com", "required": True,
                                 "registered": False}]}
    rows = [{"host": "api01", "result": unregistered},
            {"host": "api02", "result": {"prereqs": []}}]
    assert changes._unregistered(rows) == ["old.planckly.com"]
    assert changes._unregistered(rows, ["api02"]) == [], \
        "a finished host's old prerequisite failure must not make the operator register again"


async def test_the_run_page_shows_the_dns_setup_once_not_per_host(monkeypatch):
    app, pool = make_app(monkeypatch)
    group = uuid.uuid4()
    args = ChangeRequest(action="add", names=["influencer-voucher.planckly.com"],
                         upstream_host="localhost", port=3003, max_body="64m").as_args()
    ts = "2026-12-22 10:00:00+00"
    failed = {"ok": False, "error": {"code": "prereq_missing", "message": "1 of 1 names not ready"},
              "cert": {"mode": "issue", "cert_name": "influencer-voucher.planckly.com"},
              "vhost": {"path": "/etc/nginx/sites-available/influencer-voucher.planckly.com",
                        "action": "create"},
              "prereqs": [{"name": "influencer-voucher.planckly.com", "required": True,
                           "registered": False, "cname_ok": False, "cname_target": ""}]}
    pool.rows = [
        _job_row(args, "api01", "preview", "failed", ts, failed),
        _job_row(args, "api01", "apply", "cancelled", ts),
        _job_row(args, "api02", "preview", "cancelled", ts),
        _job_row(args, "api02", "apply", "cancelled", ts),
    ]
    async with client(app) as http:
        page = await http.get("/changes/%s" % group)
    assert page.status_code == 200
    assert page.text.count('class="card hostcard dns-shared"') == 1
    assert page.text.count("Register 1 name for me") == 1, \
        "one Register action for the change, not one per host"
    assert page.text.count("Add the DNS record") == 1, \
        "the DNS step is outside the host cards"


async def test_the_review_page_shows_one_dns_setup_for_both_hosts(monkeypatch):
    app, _pool = make_app(monkeypatch)
    form = {"names": "influencer-voucher.planckly.com", "upstream_host": "localhost",
            "port": "3003", "max_body": "64m", "hosts_requested": "1",
            "host_api01": "1", "host_api02": "1"}
    async with client(app) as http:
        page = await http.post("/sites/new", data=form, headers={"Origin": BASE})
    assert page.status_code == 200
    assert page.text.count("dns-shared") == 1
    assert page.text.count("Add the DNS record") == 1, \
        "the review page must not plan a DNS step per host"
    assert "Begin Process" in page.text


async def test_done_with_every_host_applied_does_not_start_another_run(monkeypatch):
    app, pool = make_app(monkeypatch)
    group = uuid.uuid4()
    args = ChangeRequest(action="add", names=["influencer-voucher.planckly.com"],
                         upstream_host="localhost", port=3003, max_body="64m").as_args()
    ts = "2026-12-22 10:00:00+00"
    pool.rows = [
        _job_row(args, "api01", "apply", "succeeded", ts),
        _job_row(args, "api02", "apply", "succeeded", ts),
    ]

    async def should_not_start(*args, **kwargs):
        raise AssertionError("an already-applied change must not be enqueued again")

    monkeypatch.setattr(changes, "_start_run", should_not_start)
    async with client(app) as http:
        response = await http.post("/changes/%s/recheck" % group, data={},
                                   headers={"Origin": BASE})
    assert response.status_code == 303
    assert response.headers["location"] == "/changes/%s" % group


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
