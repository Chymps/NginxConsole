"""The /setup page: first-run database connection, and a deliberate change later."""
from __future__ import annotations

import base64
import json

import pytest
from httpkit import BASE, FakePool, client, config

from nginx_console import auth
from nginx_console.app import create_app
from nginx_console.config import ConfigError, load


def _app(*, db_ready: bool = False):
    app = create_app(config())
    app.state.db_ready = db_ready
    app.state.db_error = "" if db_ready else "no database yet"
    app.state.pool = None
    app.state.background_started = False
    app.state.tasks = []
    return app


@pytest.fixture
def setup_dir(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("NGINX_CONSOLE_CONFIG", str(config_path))
    (tmp_path / "setup_allowed").write_text("", encoding="utf-8")
    (tmp_path / "setup_token").write_text("tok-123", encoding="utf-8")
    return tmp_path


def _fake_pool(monkeypatch):
    class Pool(FakePool):
        async def open(self):
            return None

        async def close(self):
            return None

    pool = Pool()
    monkeypatch.setattr("nginx_console.routes.setup.db.make_pool", lambda url: pool)
    monkeypatch.setattr("nginx_console.routes.setup.db.check_schema", lambda url: None)
    monkeypatch.setattr("nginx_console.routes.setup._prepare", lambda url: None)

    async def count(pool_):
        return 0

    async def invite(pool_, host, username, secret_key):
        return "/invite/one-time"

    async def recover(app):
        return None

    monkeypatch.setattr("nginx_console.routes.setup._count_users", count)
    monkeypatch.setattr("nginx_console.routes.setup._first_admin", invite)
    monkeypatch.setattr("nginx_console.routes.setup.jobs.recover", recover)
    monkeypatch.setattr("nginx_console.routes.setup.start_background", lambda app: None)
    return pool


async def test_setup_is_hidden_without_the_installer_marker(tmp_path, monkeypatch):
    config_path = tmp_path / "config.json"
    config_path.write_text("{}", encoding="utf-8")
    monkeypatch.setenv("NGINX_CONSOLE_CONFIG", str(config_path))
    async with client(_app()) as http:
        assert (await http.get("/setup?token=x")).status_code == 404
        assert (await http.post("/setup", data={"token": "x", "database_url": "postgresql://a/b"},
                                headers={"Origin": BASE})).status_code == 404


async def test_first_run_needs_the_token_and_installs_the_database(setup_dir, monkeypatch):
    pool = _fake_pool(monkeypatch)
    app = _app()
    async with client(app) as http:
        assert (await http.get("/setup?token=wrong")).status_code == 404
        page = await http.get("/setup?token=tok-123")
        assert page.status_code == 200
        assert "Connect the database" in page.text

        bad = await http.post("/setup", headers={"Origin": BASE},
                              data={"token": "wrong", "database_url": "postgresql://a/b"})
        assert bad.status_code == 403, "a bad token must not reach the database"
        assert not (setup_dir / "database_url").exists()

        saved = await http.post(
            "/setup", headers={"Origin": BASE},
            data={"token": "tok-123",
                  "database_url": "postgresql://user:pw@db:5432/nginx_console",
                  "username": "admin"})
        assert saved.status_code == 200, saved.text
        assert "Create the first admin" in saved.text
        assert "/invite/one-time" in saved.text
        assert (setup_dir / "database_url").read_text().strip() == \
            "postgresql://user:pw@db:5432/nginx_console"
        assert app.state.db_ready is True
        assert app.state.pool is pool
        assert not (setup_dir / "setup_token").exists(), "the first-run token must be spent"
        assert (setup_dir / "setup_allowed").exists(), "admin changes stay possible"


async def test_a_database_that_does_not_validate_changes_nothing(setup_dir, monkeypatch):
    _fake_pool(monkeypatch)

    def refuse(url):
        raise RuntimeError("connection refused")

    monkeypatch.setattr("nginx_console.routes.setup._prepare", refuse)
    app = _app()
    async with client(app) as http:
        page = await http.post(
            "/setup", headers={"Origin": BASE},
            data={"token": "tok-123",
                  "database_url": "postgresql://user:pw@bad:5432/nginx_console"})
    assert page.status_code == 400
    assert "connection refused" in page.text
    assert not (setup_dir / "database_url").exists()
    assert app.state.db_ready is False
    assert (setup_dir / "setup_token").exists(), "a failed attempt must not spend the token"


async def test_an_admin_can_switch_the_database_later(setup_dir, monkeypatch):
    pool = _fake_pool(monkeypatch)
    app = _app(db_ready=True)

    class OldPool(FakePool):
        async def close(self):
            return None

    app.state.pool = OldPool()
    principal = auth.Principal(id="1", username="root", role="admin", stepup_until=None)
    app.state.test_principal = principal

    async def current(_request):
        return principal

    async def noop(*_args, **_kwargs):
        return None

    monkeypatch.setattr(auth, "load_principal", current)
    monkeypatch.setattr(auth, "require_stepup", noop)
    async with client(app) as http:
        page = await http.get("/setup")
        assert page.status_code == 200
        assert "Change the database" in page.text
        saved = await http.post(
            "/setup", headers={"Origin": BASE},
            data={"database_url": "postgresql://user:pw@db:5432/nginx_console",
                  "totp": "123456"})
    assert saved.status_code == 200, saved.text
    assert "Database switched" in saved.text
    assert app.state.db_ready is True
    assert app.state.pool is pool


def test_config_accepts_a_missing_database_only_with_the_marker(tmp_path):
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "host_id": "dev", "hosts": ["dev"], "base_url": "http://127.0.0.1:9100",
        "upstream_hosts": [], "allowed_suffixes": ["example.com"]}), encoding="utf-8")
    (tmp_path / "secret.key").write_text(
        base64.urlsafe_b64encode(b"0" * 32).decode(), encoding="utf-8")
    with pytest.raises(ConfigError):
        load(str(path))
    (tmp_path / "setup_allowed").write_text("", encoding="utf-8")
    cfg = load(str(path))
    assert cfg.database_url == ""
