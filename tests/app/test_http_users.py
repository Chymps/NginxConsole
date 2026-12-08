"""Role change, the invite-link flash, and the unticked-host validation (REVIEW 3.5-3.8)."""
from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException
from httpkit import BASE, client, config, make_app

from nginx_console.routes.changes import _selected_hosts
from nginx_console.validate import ChangeRequest


async def test_changing_a_role_updates_it_and_ends_that_users_sessions(monkeypatch):
    app, pool = make_app(monkeypatch, patch_audit=False)
    target = str(uuid.uuid4())
    pool.next_rows = [(target, "bob", "operator", False)]
    async with client(app) as http:
        response = await http.post("/users/%s/role" % target, data={"role": "admin"},
                                   headers={"Origin": BASE})
    assert response.status_code == 303
    sql = pool.sql()
    assert "UPDATE users SET role" in sql
    assert "DELETE FROM sessions WHERE user_id" in sql
    assert "INSERT INTO audit" in sql


async def test_you_cannot_change_your_own_role(monkeypatch):
    app, pool = make_app(monkeypatch)
    me = app.state.test_principal.id
    pool.next_rows = [(me, "tester", "admin", False)]
    async with client(app) as http:
        response = await http.post("/users/%s/role" % me, data={"role": "operator"},
                                   headers={"Origin": BASE})
    assert response.status_code == 409


async def test_an_unknown_role_is_refused(monkeypatch):
    app, pool = make_app(monkeypatch)
    async with client(app) as http:
        response = await http.post("/users/%s/role" % uuid.uuid4(), data={"role": "root"},
                                   headers={"Origin": BASE})
    assert response.status_code == 422


async def test_an_invite_link_is_flashed_not_put_in_the_url(monkeypatch):
    app, pool = make_app(monkeypatch, patch_audit=False)
    pool.next_rows = [None]  # the username is free
    async with client(app) as http:
        response = await http.post("/users/invite",
                                   data={"username": "newbie", "role": "operator"},
                                   headers={"Origin": BASE})
        assert response.status_code == 303
        assert response.headers["location"] == "/users"
        assert "invite=" not in response.headers["location"], \
            "a live token must not travel in the URL"
        cookie = response.headers["set-cookie"]
        assert "nc_invite=" in cookie
        token = cookie.split("nc_invite=")[1].split(";")[0]
        insert = next(params for sql, params in pool.executed
                      if sql.startswith("INSERT INTO users"))
        assert "invite_token_enc" in pool.sql()
        assert len(insert) == 5
        assert insert[4] != token.encode(), "the stored token is sealed, not plaintext"
        from nginx_console import security
        assert security.open_sealed(config().secret_key, insert[4]) == token
        http.cookies.set("nc_invite", token)
        page = await http.get("/users")
    assert page.status_code == 200
    assert ("/invite/%s" % token) in page.text, "the link is shown once, on the next page"
    assert "nc_invite=" in page.headers.get("set-cookie", ""), "and then cleared"


def test_unticking_every_host_is_an_error_not_a_silent_all():
    with pytest.raises(HTTPException) as raised:
        _selected_hosts({"hosts_requested": "1"}, config())
    assert raised.value.status_code == 422
    # A programmatic caller that sends no host fields at all still means "the configured hosts".
    assert _selected_hosts({}, config()) == ["api01", "api02"]


async def test_register_works_from_a_console_outside_the_change(monkeypatch):
    """An LB can land the click on a host that is not in the change; that must still finish.

    The credentials are sealed in the shared database and an adopt job goes to every host in the
    change (all of them in this case). Before VERIFY A9 this was a 409 the user could not resolve.
    """
    app, pool = make_app(monkeypatch)
    args = ChangeRequest(action="add-names", names=["new.planckly.com"],
                         site="app.planckly.com", block="app.planckly.com").as_args()
    group = uuid.uuid4()
    pool.rows = [(uuid.uuid4(), "api02", "preview", "succeeded", 0, {"prereqs": []},
                  None, None, None, "", args)]
    async with client(app) as http:
        response = await http.post("/changes/%s/register" % group, data={},
                                   headers={"Origin": BASE})
    assert not (response.status_code == 409
                and "does not include" in response.text), \
        "a host outside the change must not be refused"
    assert response.status_code in (303, 409, 502), response.status_code


async def test_user_forms_offer_a_totp_field_when_the_window_is_closed(monkeypatch):
    """The invite/role/disable/reset forms require step-up; a popup now collects the code."""
    app, pool = make_app(monkeypatch, stepped_up=False)
    pool.rows = [(uuid.uuid4(), "bob", "operator", False, None, None, None, False, None, None)]
    async with client(app) as http:
        page = await http.get("/users")
    assert page.status_code == 200
    assert page.text.count('name="totp"') == 1, "one field, inside the shared dialog"
    assert page.text.count('data-totp="1"') == 4, "role, disable, reset and invite"
    assert page.text.count("needs-totp") >= 4, "the actions carry the red tint"
    assert 'id="totp-dialog"' in page.text
    assert "/static/js/users-totp.js" in page.text
    assert "20-minute change window is closed" in page.text

    app, pool = make_app(monkeypatch, stepped_up=True)
    pool.rows = [(uuid.uuid4(), "bob", "operator", False, None, None, None, False, None, None)]
    async with client(app) as http:
        page = await http.get("/users")
    assert 'name="totp"' not in page.text, "inside the window, no code is asked"
    assert 'data-totp="1"' not in page.text
    assert 'id="totp-dialog"' not in page.text
    assert "needs-totp" not in page.text


async def test_users_page_can_show_the_invite_link_again(monkeypatch):
    """Until the invite is accepted, the same token is shown behind a per-user button."""
    import datetime

    from nginx_console import security

    app, pool = make_app(monkeypatch, stepped_up=True)
    expires = datetime.datetime.now(datetime.timezone.utc) + datetime.timedelta(hours=12)
    sealed = security.seal(config().secret_key, "tok-again")
    pool.rows = [(uuid.uuid4(), "newbie", "operator", False, None, None, None, True,
                  sealed, expires)]
    async with client(app) as http:
        page = await http.get("/users")
    assert page.status_code == 200
    assert "Invite Link" in page.text
    assert 'data-dialog="invite-' in page.text
    assert "/invite/tok-again" in page.text
    assert 'data-copy="' in page.text and "Copy invite link" in page.text
    assert "Works until the invite is accepted" in page.text
