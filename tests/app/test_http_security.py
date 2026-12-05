"""Security controls the design promises: Origin on every POST, step-up lockout, invite enrolment.

Before this, only `/login` and `/invite` checked `Origin`; an admin invite could be created from a
page on another site (REVIEW 3.1). A wrong one-time code was neither audited nor counted (3.3), and
an invite was consumed before the authenticator was proved (3.2).
"""
from __future__ import annotations

import uuid

import pyotp
from httpkit import BASE, client, make_app


async def test_a_post_without_an_origin_is_refused(monkeypatch):
    app, pool = make_app(monkeypatch, patch_audit=False)
    async with client(app) as http:
        response = await http.post("/logout")
    assert response.status_code == 403
    assert "did not come from the console" in response.text
    assert any("request.origin_rejected" in str(params) for _sql, params in pool.executed)


async def test_a_post_from_another_origin_is_refused_before_the_route_runs(monkeypatch):
    app, pool = make_app(monkeypatch)
    job_id = uuid.uuid4()
    async with client(app) as http:
        response = await http.post("/jobs/%s/cancel" % job_id, data={"totp": "123456"},
                                   headers={"Origin": "https://evil.example"})
    assert response.status_code == 403
    assert not any("cancelled" in sql for sql, _params in pool.executed), \
        "the route must not run when the origin does not match"


async def test_a_matching_origin_reaches_the_route(monkeypatch):
    app, pool = make_app(monkeypatch)
    job_id = uuid.uuid4()
    async with client(app) as http:
        response = await http.post("/jobs/%s/cancel" % job_id, data={"totp": "123456"},
                                   headers={"Origin": BASE})
    assert response.status_code == 303


async def test_a_wrong_stepup_code_is_audited_and_counts_toward_lockout(monkeypatch):
    app, pool = make_app(monkeypatch, patch_stepup=False, patch_audit=False, stepped_up=False)
    pool.next_row = (None,)  # not locked, no TOTP secret, no failed count
    async with client(app) as http:
        response = await http.post("/jobs/%s/cancel" % uuid.uuid4(), data={"totp": "000000"},
                                   headers={"Origin": BASE})
    assert response.status_code == 403
    assert "not valid" in response.text
    sql = pool.sql()
    assert "UPDATE users SET failed_count" in sql, "a wrong code must count, like a wrong password"
    assert "INSERT INTO audit" in sql, "and it must be audited"


async def test_setting_the_password_does_not_consume_the_invite(monkeypatch):
    """The invite stays open until a code is proved, so closing the tab is recoverable."""
    app, pool = make_app(monkeypatch, patch_audit=False)
    pool.next_rows = [(uuid.uuid4(), "newuser", "operator", None, None, None)]
    async with client(app) as http:
        response = await http.post(
            "/invite/tok",
            data={"password": "correct horse battery", "password_confirm": "correct horse battery"},
            headers={"Origin": BASE})
    assert response.status_code == 200
    assert 'action="/invite/tok/confirm"' in response.text
    sql = pool.sql()
    assert "totp_enrolled_at = NULL" in sql
    assert "invite_hash = NULL" not in sql, "the invite must survive until the code is confirmed"


async def test_a_pending_invite_shows_the_qr_again(monkeypatch):
    app, pool = make_app(monkeypatch)
    secret = app.state.totp.new_secret()
    blob = app.state.totp.encrypt(secret)
    pool.next_rows = [("newuser", "operator", None, "hash", blob)]
    async with client(app) as http:
        response = await http.get("/invite/tok")
    assert response.status_code == 200
    assert "Confirm" in response.text
    assert secret in response.text, "the same secret, not a new one"


async def test_confirming_one_code_enrols_and_consumes_the_invite(monkeypatch):
    app, pool = make_app(monkeypatch, patch_audit=False)
    secret = app.state.totp.new_secret()
    blob = app.state.totp.encrypt(secret)
    user_id = str(uuid.uuid4())
    pool.next_rows = [(user_id, "newuser", "operator", None, "hash", blob, 0)]
    code = pyotp.TOTP(secret).now()
    async with client(app) as http:
        response = await http.post("/invite/tok/confirm", data={"code": code},
                                   headers={"Origin": BASE})
    assert response.status_code == 303
    assert response.headers["location"] == "/login?enrolled=1"
    sql = pool.sql()
    assert "totp_enrolled_at = now()" in sql and "invite_hash = NULL" in sql


async def test_a_wrong_first_code_is_refused_and_keeps_the_invite(monkeypatch):
    app, pool = make_app(monkeypatch)
    secret = app.state.totp.new_secret()
    blob = app.state.totp.encrypt(secret)
    pool.next_rows = [(str(uuid.uuid4()), "newuser", "operator", None, "hash", blob, 0)]
    async with client(app) as http:
        response = await http.post("/invite/tok/confirm", data={"code": "000000"},
                                   headers={"Origin": BASE})
    assert response.status_code == 403
    assert "not valid" in response.text
    assert "invite_hash = NULL" not in pool.sql()
