"""Sessions, roles, step-up and the audit writer."""
from __future__ import annotations

import datetime
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request, status

from . import security
from .config import Config

COOKIE = "__Host-nc_session"

#: Wrong passwords and wrong one-time codes count the same way (DESIGN §6.5).
LOCK_THRESHOLD = 5
MAX_LOCK_SECONDS = 15 * 60


def lock_seconds(failed: int) -> int:
    """Exponential backoff: nothing until the threshold, then 30 s doubling, capped."""
    if failed < LOCK_THRESHOLD:
        return 0
    return min(MAX_LOCK_SECONDS, 30 * (2 ** (failed - LOCK_THRESHOLD)))


def cookie_name(config) -> str:
    """`__Host-` requires Secure, and a browser only allows that over https or localhost.

    The development server runs on plain http, so it gets a plain cookie name; the
    hosts always see `__Host-nc_session`.
    """
    return COOKIE if config.base_url.startswith("https://") else "nc_session"


def cookie_secure(config) -> bool:
    return config.base_url.startswith("https://")


@dataclass
class Principal:
    id: str
    username: str
    role: str
    session_id: str | None = None
    stepup_until: float | None = None
    tz_mode: str = "local"

    @property
    def is_admin(self) -> bool:
        return self.role == "admin"

    @property
    def stepped_up(self) -> bool:
        return bool(self.stepup_until and self.stepup_until > time.time())


async def load_principal(request: Request) -> Principal | None:
    config = request.app.state.config
    token = request.cookies.get(cookie_name(config))
    if not token:
        return None
    pool = request.app.state.pool
    digest = security.token_hash(token)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                SELECT s.id, s.stepup_until, s.tz_mode, s.last_seen_at, s.expires_at,
                       u.id, u.username, u.role, u.disabled
                  FROM sessions s JOIN users u ON u.id = s.user_id
                 WHERE s.token_hash = %s
                """, (digest,))
            row = await cur.fetchone()
            if not row:
                return None
            session_id, stepup_until, tz_mode, last_seen, expires_at, user_id, username, role, \
                disabled = row
            now = datetime.datetime.now(datetime.timezone.utc)
            if disabled or expires_at <= now:
                await cur.execute("DELETE FROM sessions WHERE id = %s", (session_id,))
                await conn.commit()
                return None
            if last_seen is not None and (now - last_seen).total_seconds() > 60:
                await cur.execute("UPDATE sessions SET last_seen_at = now() WHERE id = %s",
                                  (session_id,))
                await conn.commit()
    principal = Principal(id=str(user_id), username=username, role=role,
                          session_id=str(session_id), tz_mode=tz_mode)
    if stepup_until is not None:
        principal.stepup_until = stepup_until.timestamp()
    return principal


def require_user(request: Request) -> Principal:
    principal = getattr(request.state, "principal", None)
    if principal is None:
        raise HTTPException(status_code=status.HTTP_303_SEE_OTHER,
                            headers={"Location": "/login"})
    return principal


def require_admin(request: Request) -> Principal:
    principal = require_user(request)
    if not principal.is_admin:
        raise HTTPException(status_code=403, detail="admin only")
    return principal


async def audit(request: Request, action: str, *, ok: bool = True, detail: dict | None = None,
                principal: Principal | None = None) -> None:
    config: Config = request.app.state.config
    principal = principal or getattr(request.state, "principal", None)
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO audit (host, user_id, username, action, detail, ok)
                VALUES (%s, %s, %s, %s, %s, %s)
                """,
                (config.host_id, principal.id if principal else None,
                 principal.username if principal else None,
                 action, __import__("json").dumps(detail or {}), ok))
            await conn.commit()


def origin_ok(request: Request, config: Config) -> bool:
    """SameSite=Strict plus an explicit Origin match on every non-GET."""
    if request.method in ("GET", "HEAD", "OPTIONS"):
        return True
    origin = request.headers.get("origin")
    if not origin:
        return False
    return origin.rstrip("/") == config.base_url.rstrip("/")


async def claim_totp(request: Request, principal: Principal, code: str) -> bool:
    """Verify a code and claim its step. One code, one use, both hosts."""
    pool = request.app.state.pool
    totp = request.app.state.totp
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT totp_secret_enc, totp_last_step FROM users WHERE id = %s",
                (principal.id,))
            row = await cur.fetchone()
            if not row or not row[0]:
                return False
            secret, last_step = totp.decrypt(row[0]), int(row[1] or 0)
            step = totp.verify(secret, code, last_step)
            if step is None:
                return False
            await cur.execute(
                "UPDATE users SET totp_last_step = %s WHERE id = %s AND totp_last_step < %s",
                (step, principal.id, step))
            if cur.rowcount != 1:
                await conn.rollback()
                return False
            await conn.commit()
    await open_stepup(request, principal)
    return True


async def open_stepup(request: Request, principal: Principal, seconds: int | None = None) -> None:
    config = request.app.state.config
    pool = request.app.state.pool
    seconds = seconds or config.stepup_seconds
    if not principal.session_id:
        return
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE sessions SET stepup_until = now() + (%s || ' seconds')::interval "
                "WHERE id = %s", (str(int(seconds)), principal.session_id))
            await conn.commit()
    principal.stepup_until = time.time() + seconds


async def require_stepup(request: Request, principal: Principal, form_code: str | None) -> None:
    """A state-changing request: inside the window, or a fresh code."""
    if principal.stepped_up:
        return
    wait = await locked_for(request, principal.id)
    if wait:
        await audit(request, "stepup.locked", ok=False, detail={"locked_s": wait})
        raise HTTPException(status_code=403,
                            detail="too many failed codes — try again in %d seconds" % wait)
    if not form_code:
        raise HTTPException(status_code=403, detail="a TOTP code is required for this action")
    if not await claim_totp(request, principal, form_code):
        wait = await record_failure(request, principal.id)
        await audit(request, "stepup.fail", ok=False, detail={"locked_s": wait or None})
        detail = "that code is not valid (or was already used)"
        if wait:
            detail += " — too many failures, locked for %d seconds" % wait
        raise HTTPException(status_code=403, detail=detail)


async def locked_for(request: Request, user_id: str) -> int:
    """Seconds left on this account's lockout, 0 when it is free."""
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT locked_until FROM users WHERE id = %s", (user_id,))
            row = await cur.fetchone()
    if not row or row[0] is None:
        return 0
    left = (row[0] - datetime.datetime.now(datetime.timezone.utc)).total_seconds()
    return max(0, int(left))


async def record_failure(request: Request, user_id: str) -> int:
    """Count one failed credential attempt and lock after the threshold.

    Returns the lock in seconds (0 when the account is not locked yet).
    """
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT failed_count FROM users WHERE id = %s", (user_id,))
            row = await cur.fetchone()
            failed = int((row[0] if row else 0) or 0) + 1
            wait = lock_seconds(failed)
            await cur.execute(
                "UPDATE users SET failed_count = %s, locked_until = "
                "CASE WHEN %s > 0 THEN now() + (%s || ' seconds')::interval ELSE NULL END "
                "WHERE id = %s", (failed, wait, str(wait), user_id))
            await conn.commit()
    return wait


async def create_session(request: Request, user_id: str) -> str:
    config: Config = request.app.state.config
    pool = request.app.state.pool
    token = security.new_token()
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO sessions (user_id, token_hash, expires_at)
                VALUES (%s, %s, now() + (%s || ' seconds')::interval)
                """,
                (user_id, security.token_hash(token), str(config.session_absolute_s)))
            await conn.commit()
    return token


async def drop_sessions(request: Request, user_id: str) -> None:
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
            await conn.commit()


async def touch_login(request: Request, user_id: str) -> None:
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE users SET last_login_at = now(), failed_count = 0, locked_until = NULL "
                "WHERE id = %s", (user_id,))
            await conn.commit()
