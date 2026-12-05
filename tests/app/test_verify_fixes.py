"""Console half of the fixes from VERIFY-2026-12-05.

A1  the overview's stat tiles were blank: the layout replaced the page's `counts` with the
    sidebar's two-key nav counts.
A2  a restore ran on one host and the hosts silently drifted apart.
A4  an invited user who set a password but never proved the authenticator could sign in.
"""
from __future__ import annotations

import uuid

from httpkit import BASE, client, make_app
from test_site_management_view import ARCHIVE, config, site_page, site_row, snapshot

from nginx_console import auth, inventory, security, viewmodel
from nginx_console.routes import browse

SHA = ARCHIVE["sha256"]


def two_host_model(row01: dict, row02: dict) -> viewmodel.Model:
    cfg = config()
    snapshots = {"api01": snapshot("api01", row01), "api02": snapshot("api02", row02)}
    cards = inventory.host_cards(snapshots, cfg, {})
    return viewmodel.build(snapshots, cfg, cards, [])


# ---------------------------------------------------------------- A1: overview numbers


async def test_the_overview_tiles_show_the_page_counts_not_the_nav_counts(monkeypatch):
    app, _pool = make_app(monkeypatch)
    principal = app.state.test_principal

    async def load_principal(request):
        return principal

    async def nav(app_):
        return [{"key": "app.planckly.com", "label": "app.planckly.com", "hosts": ["api01"],
                 "managed": True}], {"sites": 1, "managed": 1}

    model = two_host_model(site_row(), site_row())
    model.counts.update({"domains": 7, "certs": 5, "expiring": 2, "expired": 1})

    async def build_model(request):
        return model

    monkeypatch.setattr(auth, "load_principal", load_principal)
    monkeypatch.setattr(viewmodel, "nav", nav)
    monkeypatch.setattr(browse, "build_model", build_model)
    async with client(app) as http:
        response = await http.get("/")
    assert response.status_code == 200, response.text[:500]
    page = response.text
    for number, label in ((7, "domains"), (5, "certificates"), (2, "expiring"), (1, "expired")):
        assert "<b>%d</b><span>%s" % (number, label) in page, label
    assert "1 site<" in page, "the sidebar still uses the nav count"


# ---------------------------------------------------------------- A2: drift and versions


def test_identical_hosts_do_not_drift():
    site = two_host_model(site_row(), site_row()).sites[0]
    assert site.drift_hosts == []
    assert "The hosts disagree" not in site_page(site)


def test_a_different_file_on_one_host_is_flagged_on_the_page_and_the_overview():
    other = dict(site_row(), raw="server { listen 443; }\n", raw_bytes=23)
    model = two_host_model(site_row(), other)
    site = model.sites[0]
    assert site.drift_hosts == ["api01", "api02"]
    assert "The hosts disagree" in site_page(site)
    assert any("differs between api01 and api02" in alert for alert in model.alerts)


def test_a_version_on_every_host_is_one_restorable_row_for_all_hosts():
    copy02 = dict(ARCHIVE, path="/root/nginx-add-proxy/pre-20260101000009-app.planckly.com",
                  file="pre-20260101000009-app.planckly.com")
    site = two_host_model(site_row(archives=[ARCHIVE]), site_row(archives=[copy02])).sites[0]
    [version] = site.versions
    assert version["hosts"] == ["api01", "api02"] and version["restorable"]
    page = site_page(site)
    assert 'name="archive" value="%s"' % SHA in page
    assert 'name="host_api01" value="1"' in page and 'name="host_api02" value="1"' in page


def test_a_version_on_one_host_only_cannot_be_restored():
    site = two_host_model(site_row(archives=[ARCHIVE]), site_row()).sites[0]
    [version] = site.versions
    assert not version["restorable"] and version["missing"] == ["api02"]
    page = site_page(site)
    assert "not on api02" in page
    assert 'name="archive" value="%s"' % SHA not in page


async def test_the_restore_route_refuses_a_path(monkeypatch):
    app, pool = make_app(monkeypatch)
    rendered = {}

    async def render_site(request, site, **kwargs):
        rendered.update(kwargs)
        from fastapi.responses import HTMLResponse
        return HTMLResponse("refused", status_code=kwargs.get("status_code", 200))

    monkeypatch.setattr(browse, "render_site", render_site)
    async with client(app) as http:
        response = await http.post(
            "/sites/app.planckly.com/restore",
            data={"archive": "/root/nginx-add-proxy/pre-20260101000000-app.planckly.com",
                  "confirmed": "1", "hosts_requested": "1", "host_api01": "1"},
            headers={"Origin": BASE})
    assert response.status_code == 422
    assert "Previous versions" in rendered["restore_error"]
    assert "INSERT INTO jobs" not in pool.sql()


# ---------------------------------------------------------------- A4: enrolment before sign-in


def login_row(enrolled):
    return (uuid.uuid4(), security.hash_password("correct horse battery"), False, 0, None,
            enrolled)


async def test_an_unconfirmed_account_cannot_sign_in(monkeypatch):
    app, pool = make_app(monkeypatch)
    pool.next_rows = [login_row(None)]
    async with client(app) as http:
        response = await http.post("/login", data={"username": "newuser",
                                                   "password": "correct horse battery"},
                                   headers={"Origin": BASE})
    assert response.status_code == 403
    assert "invite link" in response.text
    assert "INSERT INTO sessions" not in pool.sql(), "no session before the code is proved"


async def test_a_wrong_password_on_an_unconfirmed_account_says_nothing_about_it(monkeypatch):
    app, pool = make_app(monkeypatch)
    pool.next_rows = [login_row(None)]
    async with client(app) as http:
        response = await http.post("/login", data={"username": "newuser", "password": "nope"},
                                   headers={"Origin": BASE})
    assert response.status_code == 401
    assert "invite link" not in response.text


async def test_a_wrong_invite_code_counts_toward_lockout(monkeypatch):
    app, pool = make_app(monkeypatch)
    blob = app.state.totp.encrypt(app.state.totp.new_secret())
    pool.next_rows = [(str(uuid.uuid4()), "newuser", "operator", None, "hash", blob, 0)]
    async with client(app) as http:
        response = await http.post("/invite/tok/confirm", data={"code": "000000"},
                                   headers={"Origin": BASE})
    assert response.status_code == 403
    assert "UPDATE users SET failed_count" in pool.sql()
