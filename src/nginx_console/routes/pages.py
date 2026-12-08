"""Read-only pages: overview, certificates, sites, users, audit."""
from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import auth, inventory, security
from ..config import Config

router = APIRouter()

#: Carries a freshly created invite link from the POST to the next GET of /users, for two minutes.
INVITE_COOKIE = "nc_invite"


def _render(request: Request, name: str, context: dict, status_code: int = 200):
    principal = getattr(request.state, "principal", None)
    context.setdefault("principal", principal)
    context.setdefault("tz_mode", getattr(request.state, "tz_mode", "local"))
    return request.app.state.templates.TemplateResponse(request, name, context,
                                                       status_code=status_code)


@router.post("/refresh")
async def refresh_inventory(request: Request):
    """Ask every host's console to re-run its inventory now (read-only; no step-up).

    External changes — certbot's `--nginx`, a hand edit — are only visible after the next
    snapshot. The flag is consumed by each host's inventory loop within ~2 seconds.
    """
    auth.require_user(request)
    form = await request.form()
    target = str(form.get("next") or "/")
    if not target.startswith("/") or target.startswith("//"):
        target = "/"
    for host in request.app.state.config.hosts:
        await inventory.request_refresh(request.app, host)
    return RedirectResponse(target, status_code=303)


@router.get("/certs", response_class=HTMLResponse)
async def certs(request: Request):
    auth.require_user(request)
    config: Config = request.app.state.config
    snapshots = await inventory.load_snapshots(request.app)
    rows = []
    renewals = []
    for host in config.hosts:
        snap = snapshots.get(host)
        if not snap:
            renewals.append({"host": host, "snap": None, "renewal": {}})
            continue
        renewals.append({"host": host, "snap": snap,
                         "renewal": (snap["data"] or {}).get("renewal") or {},
                         "stale": inventory.stale(snap, config)})
        for cert in (snap["data"] or {}).get("certs", []):
            rows.append({"host": host, "cert": cert, "flags": inventory.cert_flags(cert),
                         "stale": inventory.stale(snap, config)})
    return _render(request, "certs.html", {"rows": rows, "renewals": renewals,
                                           "hosts": [h for h in config.hosts]})


@router.get("/sites/new", response_class=HTMLResponse)
async def site_new(request: Request):
    auth.require_user(request)
    config: Config = request.app.state.config
    return _render(request, "site_new.html", {
        "upstreams": config.upstream_hosts, "hosts": config.hosts,
        "suffix": config.allowed_suffixes[0] if config.allowed_suffixes else "",
        "form": {}, "error": None, "crumbs_here": "add a site",
    })


@router.get("/sites/{site}/add-names")
async def site_add_names(request: Request, site: str):
    """Kept for old links: the form is a dialog on the site page now."""
    auth.require_user(request)
    return RedirectResponse("/sites/%s?add=1" % site, status_code=303)

@router.get("/users", response_class=HTMLResponse)
async def users(request: Request):
    principal = auth.require_admin(request)
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT id, username, role, disabled, totp_enrolled_at, created_at,
                       last_login_at, invite_hash IS NOT NULL AS invited,
                       invite_token_enc, invite_expires_at
                  FROM users ORDER BY username""")
            rows = await cur.fetchall()
    # The invite link is carried in a short-lived cookie for the page right after creation, and the
    # same token is stored sealed so the Users page can show/copy it again until it is accepted.
    invite_token = request.cookies.get(INVITE_COOKIE) or ""
    config = request.app.state.config
    import datetime as _dt
    now = _dt.datetime.now(_dt.timezone.utc)
    present = []
    for r in rows:
        token = ""
        if r[8]:
            try:
                token = security.open_sealed(config.secret_key, r[8])
            except Exception:  # noqa: BLE001 - a rotated key makes an old link unreadable
                token = ""
        present.append({
            "id": str(r[0]), "username": r[1], "role": r[2], "disabled": r[3],
            "enrolled": bool(r[4]), "created_at": r[5], "last_login_at": r[6],
            "invited": r[7],
            "invite_link": ("%s/invite/%s" % (config.base_url.rstrip("/"), token)
                            if token else ""),
            "invite_expires_at": r[9],
            "invite_expired": bool(r[9] and r[9] < now),
        })
    response = _render(request, "users.html", {
        "rows": present,
        "invite_link": ("%s/invite/%s" % (config.base_url.rstrip("/"), invite_token)
                        if invite_token else ""),
        "message": request.query_params.get("message"),
        "stepped_up": principal.stepped_up,
    })
    if invite_token:
        response.delete_cookie(INVITE_COOKIE, path="/")
    return response


def _invite_flash(response, request: Request, token: str):
    response.set_cookie(INVITE_COOKIE, token, max_age=120, httponly=True, path="/",
                        samesite="strict", secure=auth.cookie_secure(request.app.state.config))
    return response


@router.get("/audit", response_class=HTMLResponse)
async def audit_page(request: Request):
    auth.require_admin(request)
    pool = request.app.state.pool
    page = max(1, int(request.query_params.get("page", "1")))
    size = 50
    action = request.query_params.get("action") or ""
    host = request.query_params.get("host") or ""
    clauses, params = [], []
    if action:
        clauses.append("action = %s")
        params.append(action)
    if host:
        clauses.append("host = %s")
        params.append(host)
    where = ("WHERE " + " AND ".join(clauses)) if clauses else ""
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT count(*) FROM audit " + where, tuple(params))
            total = (await cur.fetchone())[0]
            await cur.execute(
                "SELECT at, host, username, action, detail, ok FROM audit " + where +
                " ORDER BY at DESC LIMIT %s OFFSET %s",
                tuple(params) + (size, (page - 1) * size))
            rows = await cur.fetchall()
    return _render(request, "audit.html", {
        "rows": [{"at": r[0], "host": r[1], "username": r[2], "action": r[3],
                  "detail": r[4], "ok": r[5]} for r in rows],
        "page": page, "pages": max(1, (total + size - 1) // size), "total": total,
        "action": action, "host": host,
    })

@router.get("/tz/{mode}")
async def set_timezone(request: Request, mode: str):
    principal = auth.require_user(request)
    chosen = "utc" if mode == "utc" else "local"
    if principal.session_id:
        pool = request.app.state.pool
        async with pool.connection() as conn:
            async with conn.cursor() as cur:
                await cur.execute("UPDATE sessions SET tz_mode = %s WHERE id = %s",
                                  (chosen, principal.session_id))
                await conn.commit()
    return RedirectResponse(request.headers.get("referer") or "/", status_code=303)


@router.post("/users/invite")
async def user_invite(request: Request):
    principal = auth.require_admin(request)
    form = await request.form()
    await auth.require_stepup(request, principal, form.get("totp"))
    username = (form.get("username") or "").strip().lower()
    role = form.get("role") if form.get("role") in ("operator", "admin") else "operator"
    if not re.match(r"^[a-z0-9._-]{3,32}$", username):
        raise HTTPException(status_code=422, detail="username must be 3-32 of a-z 0-9 . _ -")
    token = security.random_invite()
    digest = security.invite_hash(token)
    pool = request.app.state.pool
    import datetime as _dt
    expires = _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=24)
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT id FROM users WHERE username = %s", (username,))
            if await cur.fetchone():
                raise HTTPException(status_code=409, detail="that username already exists")
            await cur.execute("""
                INSERT INTO users (username, role, invite_hash, invite_expires_at,
                                   invite_token_enc)
                VALUES (%s, %s, %s, %s, %s)""",
                (username, role, digest, expires,
                 security.seal(request.app.state.config.secret_key, token)))
            await conn.commit()
    await auth.audit(request, "invite.created", detail={"username": username, "role": role})
    return _invite_flash(RedirectResponse("/users", status_code=303), request, token)


async def _target_user(request: Request, user_id: str):
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("SELECT id, username, role, disabled FROM users WHERE id = %s",
                              (user_id,))
            row = await cur.fetchone()
    if not row:
        raise HTTPException(status_code=404, detail="no such user")
    return row


async def _last_admin(pool, user_id: str) -> bool:
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT count(*) FROM users
                 WHERE role = 'admin' AND disabled = false AND id <> %s""", (user_id,))
            remaining = (await cur.fetchone())[0]
    return remaining == 0


@router.post("/users/{user_id}/disable")
async def user_disable(request: Request, user_id: str):
    principal = auth.require_admin(request)
    form = await request.form()
    await auth.require_stepup(request, principal, form.get("totp"))
    row = await _target_user(request, user_id)
    if str(row[0]) == principal.id:
        raise HTTPException(status_code=409, detail="you cannot disable yourself")
    if row[2] == "admin" and await _last_admin(request.app.state.pool, user_id):
        raise HTTPException(status_code=409, detail="that is the last enabled admin")
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("UPDATE users SET disabled = true WHERE id = %s", (user_id,))
            await cur.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
            await conn.commit()
    await auth.audit(request, "user.disable", detail={"username": row[1]})
    return RedirectResponse("/users", status_code=303)


@router.post("/users/{user_id}/enable")
async def user_enable(request: Request, user_id: str):
    principal = auth.require_admin(request)
    form = await request.form()
    await auth.require_stepup(request, principal, form.get("totp"))
    row = await _target_user(request, user_id)
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("UPDATE users SET disabled = false WHERE id = %s", (user_id,))
            await conn.commit()
    await auth.audit(request, "user.enable", detail={"username": row[1]})
    return RedirectResponse("/users", status_code=303)


@router.post("/users/{user_id}/role")
async def user_role(request: Request, user_id: str):
    """Change a role. DESIGN §6.9 lists it; nothing implemented it until the review."""
    principal = auth.require_admin(request)
    form = await request.form()
    await auth.require_stepup(request, principal, form.get("totp"))
    role = form.get("role")
    if role not in ("operator", "admin"):
        raise HTTPException(status_code=422, detail="role must be operator or admin")
    row = await _target_user(request, user_id)
    if str(row[0]) == principal.id:
        raise HTTPException(status_code=409, detail="you cannot change your own role")
    if row[2] == role:
        return RedirectResponse("/users?message=Role%20unchanged", status_code=303)
    if row[2] == "admin" and await _last_admin(request.app.state.pool, user_id):
        raise HTTPException(status_code=409, detail="that is the last enabled admin")
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("UPDATE users SET role = %s WHERE id = %s", (role, user_id))
            # A role change is a new authorization: every existing session for the user ends.
            await cur.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
            await conn.commit()
    await auth.audit(request, "user.role",
                     detail={"username": row[1], "from": row[2], "to": role})
    return RedirectResponse("/users?message=Role%20changed", status_code=303)


@router.post("/users/{user_id}/reset")
async def user_reset(request: Request, user_id: str):
    principal = auth.require_admin(request)
    form = await request.form()
    await auth.require_stepup(request, principal, form.get("totp"))
    row = await _target_user(request, user_id)
    if str(row[0]) == principal.id:
        raise HTTPException(status_code=409, detail="use your own invite link to reset yourself")
    token = security.random_invite()
    pool = request.app.state.pool
    import datetime as _dt
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                UPDATE users SET password_hash = NULL, totp_secret_enc = NULL,
                                 totp_enrolled_at = NULL, totp_last_step = 0,
                                 invite_hash = %s, invite_expires_at = %s,
                                 invite_token_enc = %s
                 WHERE id = %s""",
                (security.invite_hash(token),
                 _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=24),
                 security.seal(request.app.state.config.secret_key, token), user_id))
            await cur.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
            await conn.commit()
    await auth.audit(request, "access.reset", detail={"username": row[1]})
    return _invite_flash(RedirectResponse("/users", status_code=303), request, token)
