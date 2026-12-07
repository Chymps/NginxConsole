"""The FastAPI application: middleware, template environment, lifespan."""
from __future__ import annotations

import asyncio
import datetime
import json
import logging
import zoneinfo
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.staticfiles import StaticFiles
from fastapi.templating import Jinja2Templates

from . import auth, db, inventory, jobs, security
from .config import Config

log = logging.getLogger("nginx_console")

HERE = Path(__file__).resolve().parent
STATIC_DIR = HERE / "static"
TEMPLATE_DIR = HERE / "templates"

SECURITY_HEADERS = {
    "Content-Security-Policy": "default-src 'self'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "same-origin",
}


def to_display(value: datetime.datetime | None, tz_mode: str, config: Config):
    if value is None:
        return ""
    if value.tzinfo is None:
        value = value.replace(tzinfo=datetime.timezone.utc)
    zone = datetime.timezone.utc
    if tz_mode == "local":
        try:
            zone = zoneinfo.ZoneInfo(config.display_timezone)
        except zoneinfo.ZoneInfoNotFoundError:
            zone = datetime.timezone.utc
    return value.astimezone(zone).strftime("%Y-%m-%d %H:%M")


def human_age(seconds: int | None) -> str:
    if seconds is None:
        return "never"
    if seconds < 90:
        return "%ds ago" % seconds
    if seconds < 5400:
        return "%dm ago" % (seconds // 60)
    if seconds < 172800:
        return "%dh ago" % (seconds // 3600)
    return "%dd ago" % (seconds // 86400)


def start_background(app: FastAPI) -> None:
    """Start the job and inventory loops once, after the database is usable.

    First run: the lifespan starts them. A /setup later can bring the database up while the app
    is already serving, so the route calls this too; the flag makes it idempotent.
    """
    if getattr(app.state, "background_started", False):
        return
    app.state.background_started = True
    app.state.tasks = [asyncio.create_task(jobs.loop(app)),
                       asyncio.create_task(inventory.loop(app))]


def create_app(config: Config) -> FastAPI:
    @asynccontextmanager
    async def lifespan(app: FastAPI):
        app.state.config = config
        app.state.totp = security.Totp(config.secret_key)
        app.state.db_ready = False
        app.state.db_error = ""
        app.state.pool = None
        app.state.tasks = []
        app.state.background_started = False
        if not config.database_url:
            # /setup will take it. The page is only enabled by the development installer's marker.
            app.state.db_error = "No database is configured yet — open /setup to connect one."
        else:
            try:
                app.state.pool = db.make_pool(config.database_url)
                await app.state.pool.open()
                db.check_schema(config.database_url)
                app.state.db_ready = True
            except Exception as exc:  # noqa: BLE001 - DESIGN §6.4: come up and say what is wrong
                log.exception("database unavailable at startup")
                app.state.db_error = "%s: %s" % (type(exc).__name__, exc)
        if app.state.db_ready:
            await jobs.recover(app)
            start_background(app)
        log.info("nginx-console %s started on %s", config.app_version, config.host_id)
        try:
            yield
        finally:
            for task in getattr(app.state, "tasks", []):
                task.cancel()
            if app.state.pool is not None:
                await app.state.pool.close()

    app = FastAPI(title="nginx-console", lifespan=lifespan, docs_url=None, redoc_url=None,
                  openapi_url=None)
    app.state.config = config
    app.state.totp = security.Totp(config.secret_key)

    templates = Jinja2Templates(directory=str(TEMPLATE_DIR))
    templates.env.filters["display"] = lambda value, mode="utc": to_display(value, mode, config)
    templates.env.filters["age"] = human_age
    app.state.templates = templates

    app.mount("/static", StaticFiles(directory=str(STATIC_DIR)), name="static")

    @app.middleware("http")
    async def security_and_session(request: Request, call_next):
        # DESIGN §6.5: every state-changing request must carry an Origin that matches base_url.
        # This is the one place it is enforced; a route cannot forget it.
        if not auth.origin_ok(request, config):
            if getattr(app.state, "db_ready", True):
                await auth.audit(request, "request.origin_rejected", ok=False,
                                 detail={"method": request.method, "path": request.url.path,
                                         "origin": request.headers.get("origin")})
            response = templates.TemplateResponse(
                request, "error.html",
                {"code": 403,
                 "detail": "this request did not come from the console — reload the page and "
                           "try again",
                 "principal": None, "tz_mode": "local"},
                status_code=403)
            for key, value in SECURITY_HEADERS.items():
                response.headers.setdefault(key, value)
            return response
        principal = None
        if getattr(app.state, "db_ready", True):
            principal = await auth.load_principal(request)
        request.state.principal = principal
        request.state.config = config
        request.state.tz_mode = principal.tz_mode if principal else "local"
        request.state.nav_sites = []
        request.state.nav_counts = {}
        # The sidebar needs site keys on every rendered page, including the error page a POST comes
        # back with (a 409/422 used to say "All sites · 0 sites"), but never for the static files or
        # the SSE poll.
        wants_nav = (principal is not None
                     and not request.url.path.startswith("/static")
                     and not request.url.path.endswith("/stream"))
        if wants_nav:
            from . import viewmodel
            request.state.nav_sites, request.state.nav_counts = await viewmodel.nav(app)
        response = await call_next(request)
        for key, value in SECURITY_HEADERS.items():
            response.headers.setdefault(key, value)
        if request.url.path not in ("/login", "/static/app.css"):
            response.headers.setdefault("Cache-Control", "no-store")
        return response

    @app.exception_handler(HTTPException)
    async def http_exception(request: Request, exc: HTTPException):  # noqa: ANN001
        location = (exc.headers or {}).get("Location")
        if location:
            return RedirectResponse(location, status_code=303)
        templates = request.app.state.templates
        return templates.TemplateResponse(
            request, "error.html",
            {"code": exc.status_code, "detail": exc.detail,
             "principal": getattr(request.state, "principal", None),
             "tz_mode": getattr(request.state, "tz_mode", "utc")},
            status_code=exc.status_code)

    from .routes import auth_routes, browse, changes, pages, setup
    app.include_router(auth_routes.router)
    app.include_router(setup.router)
    # pages before browse: /sites/new must win over /sites/{site_key}
    app.include_router(pages.router)
    app.include_router(browse.router)
    app.include_router(changes.router)

    @app.get("/favicon.ico")
    async def favicon() -> Response:
        return Response(status_code=204)

    return app


def json_dumps(value) -> str:  # used by templates that show raw JSON
    return json.dumps(value, indent=2, sort_keys=False)


__all__ = ["create_app", "to_display", "human_age", "HTMLResponse"]
