"""Connect the database from the browser: first run, and a deliberate change later.

The development installer can start the console before a database URL exists (`--no-db`); the
service then comes up, says why sign-in is unavailable, and this page takes the URL. The same page
lets an admin replace the URL later, with a TOTP step-up.

Who may use it:

- first run: ``/setup?token=…`` with the one-time token the installer wrote to
  ``/etc/nginx-console/setup_token`` (only while the database is *not* usable);
- later: a signed-in **admin**, from ``/setup``, with a fresh TOTP code.

The page is only mounted when the installer's ``setup_allowed`` marker exists, so a production
host behaves exactly as before. The URL is tested and migrations are applied **before** it is
written or the live pool is replaced — a typo cannot take a working console down.
"""
from __future__ import annotations

import asyncio
import hmac
import json
import os
import re
import tempfile
from pathlib import Path

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse

from .. import auth, db, jobs, security
from ..app import start_background
from ..config import DEFAULT_CONFIG

router = APIRouter()

MARKER = "setup_allowed"
TOKEN = "setup_token"
DB_FILE = "database_url"
USERNAME_RE = re.compile(r"^[a-z0-9](?:[a-z0-9_.-]{0,30}[a-z0-9])?$")


def _directory() -> Path:
    path = os.environ.get("NGINX_CONSOLE_CONFIG", DEFAULT_CONFIG)
    return Path(path).parent


def _read(name: str) -> str:
    try:
        return (_directory() / name).read_text(encoding="utf-8").strip()
    except OSError:
        return ""


def _enabled() -> bool:
    return (_directory() / MARKER).is_file()


def _write_database_url(url: str) -> None:
    """Atomic, group-writable: the service user must be able to do this from /setup."""
    directory = _directory()
    handle, tmp = tempfile.mkstemp(dir=directory, prefix=".database_url-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(url + "\n")
        os.chmod(tmp, 0o660)
        os.replace(tmp, directory / DB_FILE)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise


def _prepare(url: str) -> None:
    """Apply migrations and check the schema, off the event loop. Raises on any failure."""
    db.migrate(url, echo=lambda *_args: None)
    db.check_schema(url)


async def _count_users(pool) -> int:
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT count(*) FROM users")
            row = await cur.fetchone()
            return int(row[0])


async def _first_admin(pool, host: str, username: str, secret_key: str) -> str:
    """Mint one admin invite on an empty database; return the invite URL path."""
    token = security.random_invite()
    digest = security.invite_hash(token)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                INSERT INTO users (username, role, invite_hash, invite_expires_at,
                                   invite_token_enc)
                VALUES (%s, 'admin', %s, now() + interval '24 hours', %s)
                """, (username, digest, security.seal(secret_key, token)))
            await cur.execute(
                "INSERT INTO audit (host, username, action, detail, ok) "
                "VALUES (%s, %s, 'invite.created', %s, true)",
                (host, username, json.dumps({"role": "admin", "via": "setup"})))
        await conn.commit()
    return "/invite/" + token


def _mode(request: Request, supplied: str) -> str:
    """`token`, `admin`, or "" (not allowed)."""
    if not _enabled():
        return ""
    if getattr(request.app.state, "db_ready", False):
        principal = getattr(request.state, "principal", None)
        return "admin" if principal is not None and principal.is_admin else ""
    expected = _read(TOKEN)
    if expected and supplied and hmac.compare_digest(supplied, expected):
        return "token"
    return ""


def _render(request: Request, *, error: str = "", mode: str, token: str = "",
            status_code: int = 200):
    return request.app.state.templates.TemplateResponse(
        request, "setup.html",
        {"principal": getattr(request.state, "principal", None),
         "tz_mode": "local", "error": error, "mode": mode, "token": token,
         "db_ready": bool(getattr(request.app.state, "db_ready", False)),
         "db_error": getattr(request.app.state, "db_error", ""),
         "base_url": request.app.state.config.base_url.rstrip("/")},
        status_code=status_code)


@router.get("/setup", response_class=HTMLResponse)
async def setup_form(request: Request):
    token = request.query_params.get("token", "")
    mode = _mode(request, token)
    if not mode:
        # Not available, wrong token, or not an admin: do not advertise that the page exists.
        raise HTTPException(status_code=404, detail="no such page")
    return _render(request, mode=mode, token=token)


@router.post("/setup", response_class=HTMLResponse)
async def setup_save(request: Request):
    form = await request.form()
    token = str(form.get("token") or "")
    if not _enabled():
        raise HTTPException(status_code=404, detail="no such page")
    mode = _mode(request, token)
    if not mode:
        if getattr(request.app.state, "db_ready", False):
            raise HTTPException(status_code=404, detail="no such page")
        raise HTTPException(status_code=403,
                            detail="this setup link is not valid any more — use the installer, or "
                                   "a fresh token")
    if mode == "admin":
        principal = getattr(request.state, "principal", None)
        try:
            await auth.require_stepup(request, principal, form.get("totp"))
        except HTTPException as exc:
            return _render(request, mode=mode, token="", status_code=exc.status_code,
                           error=str(exc.detail))

    url = str(form.get("database_url") or "").strip()
    username = str(form.get("username") or "admin").strip().lower()
    if not url.startswith(("postgresql://", "postgres://")) or len(url) < 12:
        return _render(request, mode=mode, token=token, status_code=400,
                       error="That does not look like a PostgreSQL URL "
                             "(postgresql://user:password@host:5432/database).")
    if not USERNAME_RE.match(username):
        return _render(request, mode=mode, token=token, status_code=400,
                       error="The first admin name may use a-z, 0-9, dot, dash and underscore.")

    try:
        await asyncio.to_thread(_prepare, url)
        pool = db.make_pool(url)
        await pool.open()
        await asyncio.to_thread(db.check_schema, url)
    except Exception as exc:  # noqa: BLE001 - show the database's own words, change nothing
        if "pool" in locals() and pool is not None:
            await pool.close()
        return _render(request, mode=mode, token=token, status_code=400,
                       error="The database was not changed: %s: %s" % (type(exc).__name__, exc))

    try:
        _write_database_url(url)
    except OSError as exc:
        await pool.close()
        return _render(request, mode=mode, token=token, status_code=500,
                       error="Could not write %s: %s" % (_directory() / DB_FILE, exc))

    invite = ""
    try:
        if await _count_users(pool) == 0:
            invite = await _first_admin(pool, request.app.state.config.host_id, username,
                                        request.app.state.config.secret_key)
    except Exception as exc:  # noqa: BLE001 - the database is connected; say what failed
        return _render(request, mode=mode, token=token, status_code=500,
                       error="The database is connected, but creating the first admin failed: "
                             "%s: %s" % (type(exc).__name__, exc))

    old = getattr(request.app.state, "pool", None)
    request.app.state.pool = pool
    request.app.state.db_ready = True
    request.app.state.db_error = ""
    try:
        await jobs.recover(request.app)
    except Exception:  # noqa: BLE001 - recovery is housekeeping; do not reject the database
        pass
    start_background(request.app)
    if old is not None:
        await old.close()
    try:  # first run is done; the token must not keep working
        (_directory() / TOKEN).unlink(missing_ok=True)
    except OSError:
        pass
    base = request.app.state.config.base_url.rstrip("/")
    return request.app.state.templates.TemplateResponse(
        request, "setup_done.html",
        {"principal": None, "tz_mode": "local", "base_url": base,
         "invite": (base + invite) if invite else "",
         "changed": mode == "admin"})
