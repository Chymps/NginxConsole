"""Login, logout, invite acceptance."""
from __future__ import annotations

import asyncio
import datetime

import segno
from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import auth, security
from ..config import Config

router = APIRouter()


def _templates(request: Request):
    return request.app.state.templates


def _render(request: Request, name: str, context: dict, status_code: int = 200):
    principal = getattr(request.state, "principal", None)
    context.setdefault("principal", principal)
    context.setdefault("tz_mode", getattr(request.state, "tz_mode", "local"))
    return _templates(request).TemplateResponse(request, name, context, status_code=status_code)


@router.get("/login", response_class=HTMLResponse)
async def login_form(request: Request):
    if getattr(request.state, "principal", None):
        return RedirectResponse("/", status_code=303)
    if not getattr(request.app.state, "db_ready", True):
        return _render(request, "login.html",
                       {"error": "The database is unreachable, so nobody can sign in yet: %s"
                                 % (request.app.state.db_error or "connection failed"),
                        "username": "", "notice": None}, status_code=503)
    notice = ("Your authenticator is set up — sign in with your new password."
              if request.query_params.get("enrolled") else None)
    return _render(request, "login.html", {"error": None, "username": "", "notice": notice})


@router.post("/login")
async def login(request: Request):
    config: Config = request.app.state.config
    if not getattr(request.app.state, "db_ready", True):
        return _render(request, "login.html",
                       {"error": "The database is unreachable, so nobody can sign in yet: %s"
                                 % (request.app.state.db_error or "connection failed"),
                        "username": "", "notice": None}, status_code=503)
    form = await request.form()
    username = (form.get("username") or "").strip().lower()
    password = form.get("password") or ""
    pool = request.app.state.pool

    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id, password_hash, disabled, failed_count, locked_until, totp_enrolled_at "
                "FROM users WHERE username = %s", (username,))
            row = await cur.fetchone()
            if not row:
                # Same work as a real verification, so a missing user is not faster to probe.
                await asyncio.to_thread(security.verify_dummy)
                await auth.audit(request, "login.fail", ok=False,
                                 detail={"username": username, "reason": "unknown"})
                return _render(request, "login.html",
                               {"error": "Invalid username or password", "username": username},
                               status_code=401)
            user_id, password_hash, disabled, failed_count, locked_until, enrolled_at = row
            now = datetime.datetime.now(datetime.timezone.utc)
            if locked_until and locked_until > now:
                await auth.audit(request, "login.locked", ok=False, detail={"username": username})
                return _render(request, "login.html",
                               {"error": "This account is locked for a few minutes",
                                "username": username}, status_code=429)
            verified = False
            if not disabled:
                # Argon2 costs ~100 ms: keep it off the event loop, or a burst of logins stalls
                # every job loop on this host (REVIEW 3.4).
                verified = await asyncio.to_thread(
                    security.verify_password, password_hash, password)
            if disabled or not verified:
                failed = int(failed_count or 0) + 1
                wait = auth.lock_seconds(failed)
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
            if enrolled_at is None:
                # The password is right but the authenticator was never proved (the invite's
                # confirm step): no session until it is, or the account could sign in with a
                # second factor nobody has shown works (VERIFY A4). Checked after the password,
                # so it says nothing to someone who does not know it.
                await conn.commit()
                await auth.audit(request, "login.unenrolled", ok=False,
                                 detail={"username": username})
                return _render(request, "login.html",
                               {"error": "Finish setting up your authenticator first: open your "
                                         "invite link again and enter a code from the app",
                                "username": username}, status_code=403)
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
    # segno's SVG writer emits bytes, so a BytesIO (not StringIO) is the only thing it accepts.
    buffer = io.BytesIO()
    segno.make(uri, error="m").save(buffer, kind="svg", scale=4, border=2, xmldecl=False,
                                    svgns=True, dark="#111", light="#fff")
    return buffer.getvalue().decode("utf-8")


def _invite_page(request: Request, token: str, username: str, role: str,
                 *, secret: str | None = None, error: str | None = None, status_code: int = 200):
    """The invite's two steps: choose a password, then prove the authenticator works."""
    if secret is None:
        return _render(request, "invite.html",
                       {"token": token, "username": username, "role": role,
                        "error": error, "step": "password"}, status_code=status_code)
    uri = request.app.state.totp.provisioning_uri(secret, username, "nginx-console")
    return _render(request, "invite.html",
                   {"token": token, "username": username, "role": role, "error": error,
                    "step": "qr", "qr": _qr_svg(uri), "secret": secret},
                   status_code=status_code)


@router.get("/invite/{token}", response_class=HTMLResponse)
async def invite_form(request: Request, token: str):
    digest = security.invite_hash(token)
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT username, role, invite_expires_at, password_hash, totp_secret_enc "
                "FROM users WHERE invite_hash = %s AND disabled = false", (digest,))
            row = await cur.fetchone()
    if not row:
        return _render(request, "login.html",
                       {"error": "This invite link is no longer valid", "username": ""},
                       status_code=404)
    username, role, expires, password_hash, secret_enc = row
    if expires and expires < datetime.datetime.now(datetime.timezone.utc):
        return _render(request, "login.html",
                       {"error": "This invite link has expired", "username": ""}, status_code=410)
    if password_hash and secret_enc:
        # The password is set but no code has been proved yet: show the QR again rather than
        # starting over or consuming the invite (REVIEW 3.2). Closing the tab is now harmless.
        return _invite_page(request, token, username, role,
                            secret=request.app.state.totp.decrypt(secret_enc))
    return _invite_page(request, token, username, role)


@router.post("/invite/{token}")
async def invite_accept(request: Request, token: str):
    form = await request.form()
    password = form.get("password") or ""
    confirm = form.get("password_confirm") or ""
    digest = security.invite_hash(token)
    pool = request.app.state.pool
    totp = request.app.state.totp

    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id, username, role, invite_expires_at, password_hash, totp_secret_enc "
                "FROM users WHERE invite_hash = %s AND disabled = false", (digest,))
            row = await cur.fetchone()
            if not row:
                raise HTTPException(status_code=404, detail="invite not valid")
            user_id, username, role, expires, password_hash, secret_enc = row
            if expires and expires < datetime.datetime.now(datetime.timezone.utc):
                raise HTTPException(status_code=410, detail="invite expired")
            if password_hash and secret_enc:
                # Already this far: never regenerate the secret (a scanned QR would stop working).
                return RedirectResponse("/invite/%s" % token, status_code=303)
            if len(password) < 12:
                return _invite_page(request, token, username, role,
                                    error="Use at least 12 characters", status_code=400)
            if password != confirm:
                return _invite_page(request, token, username, role,
                                    error="The two passwords do not match", status_code=400)
            secret = totp.new_secret()
            hashed = await asyncio.to_thread(security.hash_password, password)
            await cur.execute(
                """
                UPDATE users SET password_hash = %s, totp_secret_enc = %s,
                                 totp_enrolled_at = NULL, failed_count = 0, locked_until = NULL
                 WHERE id = %s
                """,
                (hashed, totp.encrypt(secret), user_id))
            await conn.commit()

    await auth.audit(request, "invite.password_set", detail={"username": username})
    return _invite_page(request, token, username, role, secret=secret)


@router.post("/invite/{token}/confirm")
async def invite_confirm(request: Request, token: str):
    """Prove the authenticator works. Only now is the invite consumed."""
    form = await request.form()
    code = form.get("code") or ""
    digest = security.invite_hash(token)
    pool = request.app.state.pool
    totp = request.app.state.totp

    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT id, username, role, invite_expires_at, password_hash, totp_secret_enc, "
                "totp_last_step FROM users WHERE invite_hash = %s AND disabled = false", (digest,))
            row = await cur.fetchone()
            if not row or not row[4] or not row[5]:
                raise HTTPException(status_code=404, detail="invite not valid")
            user_id, username, role, expires, _password, secret_enc, last_step = row
            if expires and expires < datetime.datetime.now(datetime.timezone.utc):
                raise HTTPException(status_code=410, detail="invite expired")
            secret = totp.decrypt(secret_enc)
            wait = await auth.locked_for(request, str(user_id))
            if wait:
                return _invite_page(request, token, username, role, secret=secret,
                                    error="Too many wrong codes — try again in %d seconds" % wait,
                                    status_code=429)
            step = totp.verify(secret, code, int(last_step or 0))
            if step is None:
                # Wrong codes here count toward the same lockout as a wrong password, so the
                # six digits cannot be walked through by whoever holds the link.
                wait = await auth.record_failure(request, str(user_id))
                await auth.audit(request, "invite.confirm_fail", ok=False,
                                 detail={"username": username, "locked_s": wait or None})
                return _invite_page(request, token, username, role, secret=secret,
                                    error="That code is not valid — try the next one",
                                    status_code=403)
            await cur.execute(
                """
                UPDATE users SET totp_last_step = %s, totp_enrolled_at = now(),
                                 invite_hash = NULL, invite_expires_at = NULL,
                                 invite_token_enc = NULL,
                                 failed_count = 0, locked_until = NULL
                 WHERE id = %s
                """, (step, user_id))
            await conn.commit()

    await auth.audit(request, "invite.confirmed", detail={"username": username})
    return RedirectResponse("/login?enrolled=1", status_code=303)
