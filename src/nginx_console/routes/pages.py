"""Read-only pages: overview, certificates, sites, users, audit."""
from __future__ import annotations

import re

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import HTMLResponse, RedirectResponse

from .. import auth, inventory, security
from ..config import Config

router = APIRouter()


def _render(request: Request, name: str, context: dict, status_code: int = 200):
    principal = getattr(request.state, "principal", None)
    context.setdefault("principal", principal)
    context.setdefault("tz_mode", getattr(request.state, "tz_mode", "local"))
    return request.app.state.templates.TemplateResponse(request, name, context,
                                                       status_code=status_code)


@router.get("/", response_class=HTMLResponse)
async def overview(request: Request):
    auth.require_user(request)
    config: Config = request.app.state.config
    snapshots = await inventory.load_snapshots(request.app)
    cards = inventory.host_cards(snapshots, config)
    alerts = []
    for card in cards:
        if not card.get("seen"):
            alerts.append("%s has never published an inventory" % card["host"])
            continue
        if card["stale"]:
            alerts.append("%s last published %ds ago" % (card["host"], card["age_s"]))
        if card.get("drift"):
            alerts.append("%s has a different config.json (hash %s)"
                          % (card["host"], card["config_hash"]))
        if card.get("soonest_days") is not None and card["soonest_days"] < 30:
            alerts.append("%s has a certificate expiring in %d days"
                          % (card["host"], card["soonest_days"]))
    return _render(request, "overview.html", {"cards": cards, "alerts": alerts,
                                              "hosts": config.hosts,
                                              "config_hash": inventory.config_hash(config)})


@router.get("/certs", response_class=HTMLResponse)
async def certs(request: Request):
    auth.require_user(request)
    config: Config = request.app.state.config
    snapshots = await inventory.load_snapshots(request.app)
    rows = []
    for host in config.hosts:
        snap = snapshots.get(host)
        if not snap:
            continue
        for cert in (snap["data"] or {}).get("certs", []):
            rows.append({"host": host, "cert": cert, "flags": inventory.cert_flags(cert),
                         "stale": inventory.stale(snap, config)})
    return _render(request, "certs.html", {"rows": rows,
                                           "hosts": [h for h in config.hosts]})


@router.get("/sites", response_class=HTMLResponse)
async def sites(request: Request):
    auth.require_user(request)
    config: Config = request.app.state.config
    snapshots = await inventory.load_snapshots(request.app)
    rows = []
    for host in config.hosts:
        snap = snapshots.get(host)
        if not snap:
            continue
        for site in (snap["data"] or {}).get("sites", []):
            rows.append({"host": host, "site": site, "flags": inventory.site_flags(site)})
    return _render(request, "sites.html", {"rows": rows, "upstreams": config.upstream_hosts})


@router.get("/sites/new", response_class=HTMLResponse)
async def site_new(request: Request):
    auth.require_user(request)
    config: Config = request.app.state.config
    return _render(request, "site_new.html", {
        "upstreams": config.upstream_hosts, "hosts": config.hosts,
        "suffix": config.allowed_suffixes[0] if config.allowed_suffixes else "",
        "form": {}, "error": None,
    })


@router.get("/sites/{site}/add-names", response_class=HTMLResponse)
async def site_add_names(request: Request, site: str):
    auth.require_user(request)
    config: Config = request.app.state.config
    snapshots = await inventory.load_snapshots(request.app)
    info = None
    for host in config.hosts:
        snap = snapshots.get(host)
        if not snap:
            continue
        for row in (snap["data"] or {}).get("sites", []):
            if row.get("managed_info") and row["managed_info"].get("site") == site:
                info = {"host": host, **row["managed_info"]}
                break
        if info:
            break
    if not info:
        raise HTTPException(status_code=404, detail="no managed site %r in any snapshot" % site)
    return _render(request, "site_add_names.html", {
        "info": info, "hosts": config.hosts,
        "suffix": config.allowed_suffixes[0] if config.allowed_suffixes else "",
        "form": {}, "error": None,
    })


@router.get("/users", response_class=HTMLResponse)
async def users(request: Request):
    auth.require_admin(request)
    pool = request.app.state.pool
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT id, username, role, disabled, totp_enrolled_at, created_at,
                       last_login_at, invite_hash IS NOT NULL AS invited
                  FROM users ORDER BY username""")
            rows = await cur.fetchall()
    return _render(request, "users.html", {
        "rows": [{"id": str(r[0]), "username": r[1], "role": r[2], "disabled": r[3],
                  "enrolled": bool(r[4]), "created_at": r[5], "last_login_at": r[6],
                  "invited": r[7]} for r in rows],
        "invite": request.query_params.get("invite"),
        "message": request.query_params.get("message"),
    })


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
                INSERT INTO users (username, role, invite_hash, invite_expires_at)
                VALUES (%s, %s, %s, %s)""", (username, role, digest, expires))
            await conn.commit()
    await auth.audit(request, "invite.created", detail={"username": username, "role": role})
    base = request.app.state.config.base_url
    return RedirectResponse("/users?invite=%s/invite/%s" % (base, token), status_code=303)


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
                                 invite_hash = %s, invite_expires_at = %s
                 WHERE id = %s""",
                (security.invite_hash(token),
                 _dt.datetime.now(_dt.timezone.utc) + _dt.timedelta(hours=24), user_id))
            await cur.execute("DELETE FROM sessions WHERE user_id = %s", (user_id,))
            await conn.commit()
    await auth.audit(request, "access.reset", detail={"username": row[1]})
    base = request.app.state.config.base_url
    return RedirectResponse("/users?invite=%s/invite/%s" % (base, token), status_code=303)
