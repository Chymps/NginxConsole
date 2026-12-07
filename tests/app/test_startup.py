"""Startup with the database down: the app comes up and the login page says why (VERIFY C).

Before this, `create_app` raised out of its lifespan and the service crash-looped; the review's
§4 fix made it serve a page instead but nothing exercised it.
"""
from __future__ import annotations

from dataclasses import replace

from httpkit import client, config

from nginx_console import db
from nginx_console.app import create_app


async def test_startup_survives_an_unreachable_database(monkeypatch):
    app = create_app(replace(config(), database_url="postgresql://x/y"))

    def unavailable(_url):
        raise RuntimeError("connection refused")

    monkeypatch.setattr(db, "make_pool", unavailable)
    async with app.router.lifespan_context(app):
        assert app.state.db_ready is False
        assert "connection refused" in app.state.db_error
        assert app.state.pool is None
        async with client(app) as http:
            page = await http.get("/login")
    assert page.status_code == 503
    assert "database is unreachable" in page.text
