"""Inventory snapshots and the flags the UI derives from them.

Each instance publishes its own host's inventory into `host_snapshots`; any instance
therefore renders both hosts. The row is also the heartbeat.
"""
from __future__ import annotations

import asyncio
import hashlib
import json
import logging

from . import helper
from .config import Config
from .validate import split_command

log = logging.getLogger("nginx_console.inventory")

EXPIRY_WARN_DAYS = 30
STALE_FACTOR = 3


def config_hash(config: Config) -> str:
    payload = json.dumps(config.hash_material(), sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(payload.encode()).hexdigest()[:16]


async def snapshot_host(app, host: str) -> dict | None:
    config: Config = app.state.config
    if host != config.host_id:
        return None
    argv = split_command(config.helper) + ["inventory", "--json"]
    run = await helper.run(config, argv, timeout=120)
    payload = run.result if isinstance(run.result, dict) else None
    ok = bool(payload and payload.get("ok"))
    error = None
    if not ok:
        error = (payload or {}).get("error", {}).get("message") if payload else run.error
        error = error or "inventory failed"
    async with app.state.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO host_snapshots (host, taken_at, ok, error, data, app_version,
                                            config_hash, refresh_requested)
                VALUES (%s, now(), %s, %s, %s, %s, %s, false)
                ON CONFLICT (host) DO UPDATE
                   SET taken_at = now(), ok = EXCLUDED.ok, error = EXCLUDED.error,
                       data = EXCLUDED.data, app_version = EXCLUDED.app_version,
                       config_hash = EXCLUDED.config_hash, refresh_requested = false
                """,
                (host, ok, error, json.dumps(payload) if payload else None,
                 config.app_version, config_hash(config)))
            await conn.commit()
    return payload


async def request_refresh(app, host: str) -> None:
    async with app.state.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "UPDATE host_snapshots SET refresh_requested = true WHERE host = %s", (host,))
            await conn.commit()


async def load_snapshots(app) -> dict[str, dict]:
    async with app.state.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                SELECT host, taken_at, ok, error, data, app_version, config_hash,
                       extract(epoch FROM (now() - taken_at)) AS age_s
                  FROM host_snapshots""")
            rows = await cur.fetchall()
    out: dict[str, dict] = {}
    for host, taken_at, ok, error, data, version, cfg_hash, age_s in rows:
        out[host] = {"host": host, "taken_at": taken_at, "ok": ok, "error": error,
                     "data": data or {"certs": [], "sites": [], "nginx": {}},
                     "app_version": version, "config_hash": cfg_hash,
                     "age_s": int(age_s or 0)}
    return out


def stale(snapshot: dict, config: Config) -> bool:
    return snapshot["age_s"] > STALE_FACTOR * config.snapshot_interval_s


def host_cards(snapshots: dict[str, dict], config: Config,
               queue: dict[str, dict[str, int]] | None = None) -> list[dict]:
    """One row per configured host, with the summary the overview renders."""
    queue = queue or {}
    cards = []
    for host in config.hosts:
        pending = queue.get(host, {})
        snap = snapshots.get(host)
        if not snap:
            cards.append({"host": host, "seen": False,
                          "queued": pending.get("queued", 0),
                          "running": pending.get("running", 0)})
            continue
        data = snap["data"] or {}
        certs = data.get("certs", [])
        soonest = min((c.get("days_left") for c in certs
                       if isinstance(c.get("days_left"), int)), default=None)
        cards.append({
            "host": host,
            "seen": True,
            "ok": snap["ok"],
            "error": snap["error"],
            "age_s": snap["age_s"],
            "stale": stale(snap, config),
            "nginx": data.get("nginx", {}),
            "certs": len(certs),
            "sites": len(data.get("sites", [])),
            # The http-level file a lift writes: present on this host, and does nginx.conf load it.
            "shared_file": data.get("shared_file") or {},
            "soonest_days": soonest,
            "version": snap["app_version"],
            "config_hash": snap["config_hash"],
            "drift": snap["config_hash"] != config_hash(config),
            "queued": pending.get("queued", 0),
            "running": pending.get("running", 0),
        })
    return cards


def cert_flags(cert: dict) -> list[str]:
    flags = []
    days = cert.get("days_left")
    if isinstance(days, int):
        if days < 0:
            flags.append("expired")
        elif days < EXPIRY_WARN_DAYS:
            flags.append("expiring")
    # A renew_hook is only required for certbot's manual authenticator (the console's ACME DNS
    # certificates). certbot --nginx stores authenticator/installer = nginx and renews + reloads
    # itself, so "no renew hook" there was a false alarm on every ordinary certificate.
    if cert.get("authenticator") == "manual" and not cert.get("renew_hook"):
        flags.append("no renew hook")
    if not cert.get("used_by"):
        flags.append("orphan")
    return flags


def site_flags(site: dict) -> list[str]:
    flags = []
    info = site.get("managed_info") or {}
    if site.get("managed") and not info.get("cert_owned"):
        flags.append("shared cert")
    for server in site.get("servers", []):
        if server.get("ssl_certificate") and not server.get("cert_path_exists"):
            flags.append("cert missing")
            break
    if info.get("missing_in_cert"):
        flags.append("names not in cert")
    return flags


async def wants_refresh(app, host: str) -> bool:
    """Consume the refresh flag: set by a finished apply, cleared by the reader."""
    async with app.state.pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute("""
                UPDATE host_snapshots SET refresh_requested = false
                 WHERE host = %s AND refresh_requested
                 RETURNING 1""", (host,))
            got = await cur.fetchone()
            await conn.commit()
    return bool(got)


async def loop(app) -> None:
    """Snapshot on the interval, and immediately whenever an apply asks for it."""
    config: Config = app.state.config
    loop_time = asyncio.get_running_loop()
    last = 0.0
    while True:
        try:
            due = loop_time.time() - last >= config.snapshot_interval_s
            if due or await wants_refresh(app, config.host_id):
                await snapshot_host(app, config.host_id)
                last = loop_time.time()
        except asyncio.CancelledError:
            raise
        except Exception:  # noqa: BLE001 - a snapshot must never kill the loop
            log.exception("inventory snapshot failed")
        try:
            await asyncio.sleep(2)
        except asyncio.CancelledError:
            raise
