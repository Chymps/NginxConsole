"""Login, logout, invite acceptance."""
from __future__ import annotations

import datetime

import segno
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import auth, security
from ..config import Config

router = APIRouter()

LOCK_THRESHOLD = 5
MAX_LOCK_SECONDS = 15 * 60


def _templates(request: Request):
    return request.app.state.templates


def _render(request: Request, name: str, context: dict, status_code: int = 200):
    principal = getattr(request.state, "principal", None)
    context.setdefault("principal", principal)
    context.setdefault("tz_mode", getattr(request.state, "tz_mode", "local"))
    return _templates(request).TemplateResponse(request, name, context, status_code=status_code)


async def _lock_seconds(failed: int) -> int:
    if failed < LOCK_THRESHOLD:
        return 0
    return min(MAX_LOCK_SECONDS, 30 * (2 ** (failed - LOCK_THRESHOLD)))


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request):
    if getattr(request.state, "principal", None):
        return RedirectResponse("/", status_code=303)
    return _render(request, "login.html", {"error": None, "username": ""})


@router.post("/login")
async def login(request: Request):
    config: Config = request.app.state.config
    if not auth.origin_ok(request, config):
        await auth.audit(request, "login.fail", ok=False, detail={"reason": "origin"})
        raise HTTPException(status_code=403, detail="bad origin")

    form = await request.form()
    username = (form.get("username") or "").strip().lower()
    password = form.get("password") or ""
    pool = request.app.state.pool

    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id, password_hash, disabled, failed_count, locked_until "
                "FROM users WHERE username = %s", (username,))
            row = await cur.fetchone()
            if not row:
                security.verify_dummy()
                await auth.audit(request, "login.fail", ok=False,
                                 detail={"username": username, "reason": "unknown"})
                return _render(request, "login.html",
                               {"error": "Invalid username or password", "username": username},
                               status_code=401)
            user_id, password_hash, disabled, failed_count, locked_until = row
            now = datetime.datetime.now(datetime.timezone.utc)
            if locked_until and locked_until > now:
                await auth.audit(request, "login.locked", ok=False, detail={"username": username})
                return _render(request, "login.html",
                               {"error": "This account is locked for a few minutes",
                                "username": username}, status_code=429)
            if disabled or not security.verify_password(password_hash, password):
                failed = int(failed_count or 0) + 1
                wait = await _lock_seconds(failed)
                await cur.execute(
                    "UPDATE users SET failed_count = %s, locked_until = "
                    "CASE WHEN %s > 0 THEN now() + (%s || ' seconds')::interval ELSE NULL END "
                    "WHERE id = %s", (failed, wait, str(wait), user_id))
                await conn.commit()
                await auth.audit(request, "login.fail", ok=False,
                                 detail={"username": username, "failed": failed})
                error = "Invalid username or password"
                if wait:
                    error = "Too many failures — try again in %d seconds" % wait
                return _render(request, "login.html", {"error": error, "username": username},
                               status_code=401 if not wait else 429)
        await conn.commit()

    token = await auth.create_session(request, str(user_id))
    await auth.touch_login(request, str(user_id))
    principal = auth.Principal(id=str(user_id), username=username, role="operator")
    await auth.audit(request, "login.ok", principal=principal)
    response = RedirectResponse("/", status_code=303)
    response.set_cookie(auth.cookie_name(config), token, httponly=True,
                        secure=auth.cookie_secure(config), samesite="strict",
                        path="/", max_age=config.session_absolute_s)
    return response


@router.post("/logout")
async def logout(request: Request):
    principal = getattr(request.state, "principal", None)
    if principal and principal.session_id:
        pool = request.app.state.pool
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("DELETE FROM sessions WHERE id = %s", (principal.session_id,))
                await conn.commit()
        await auth.audit(request, "logout")
    response = RedirectResponse("/login", status_code=303)
    response.delete_cookie(auth.cookie_name(request.app.state.config), path="/")
    return response


def _qr_svg(uri: str) -> str:
    import io
    buffer = io.StringIO()
    segno.make(uri, error="m").save(buffer, kind="svg", scale=4, border=2, xmldecl=False,
                                    svgns=True, dark="#111", light="#fff")
    return buffer.getvalue()


@router.get("/invite/{token}", response_class=HTMLResponse)
async def invite_form(request: Request, token: str):
    digest = security.invite_hash(token)
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT username, role, invite_expires_at FROM users "
                "WHERE invite_hash = %s AND disabled = false", (digest,))
            row = await cur.fetchone()
    if not row:
        return _render(request, "login.html",
                       {"error": "This invite link is no longer valid", "username": ""},
                       status_code=404)
    username, role, expires = row
    if expires and expires < datetime.datetime.now(datetime.timezone.utc):
        return _render(request, "login.html",
                       {"error": "This invite link has expired", "username": ""}, status_code=410)
    return _render(request, "invite.html", {"token": token, "username": username, "role": role,
                                            "error": None, "step": "password"})


@router.post("/invite/{token}")
async def invite_accept(request: Request, token: str):
    config: Config = request.app.state.config
    if not auth.origin_ok(request, config):
        raise HTTPException(status_code=403, detail="bad origin")
    form = await request.form()
    password = form.get("password") or ""
    confirm = form.get("password_confirm") or ""
    digest = security.invite_hash(token)
    pool = request.app.state.pool
    totp = request.app.state.totp

    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id, username, role, invite_expires_at FROM users "
                "WHERE invite_hash = %s AND disabled = false", (digest,))
            row = await cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="invite not valid")
            user_id, username, role, expires = row
            if expires and expires < datetime.datetime.now(datetime.timezone.utc):
                raise HTTPException(status_code=410, detail="invite expired")
            if len(password) < 12:
                return _render(request, "invite.html",
                               {"token": token, "username": username, "role": role,
                                "error": "Use at least 12 characters", "step": "password"},
                               status_code=400)
            if password != confirm:
                return _render(request, "invite.html",
                               {"token": token, "username": username, "role": role,
                                "error": "The two passwords do not match", "step": "password"},
                               status_code=400)
            secret = totp.new_secret()
            await cur.execute(
                """
                UPDATE users SET password_hash = %s, totp_secret_enc = %s,
                                 totp_enrolled_at = now(), invite_hash = NULL,
                                 invite_expires_at = NULL, failed_count = 0, locked_until = NULL
                 WHERE id = %s
                """,
                (security.hash_password(password), totp.encrypt(secret), user_id))
            await conn.commit()

    principal = auth.Principal(id=str(user_id), username=username, role=role)
    await auth.audit(request, "invite.accepted", principal=principal)
    uri = totp.provisioning_uri(secret, username, "nginx-console")
    return _render(request, "invite.html",
                   {"token": token, "username": username, "role": role, "error": None,
                    "step": "qr", "qr": _qr_svg(uri), "secret": secret})
