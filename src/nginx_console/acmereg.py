"""acme-dns registrations, sealed in the console's own database.

A registration is an *account* at the acme-dns service: a fulldomain to point the
`_acme-challenge` CNAME at, plus the credentials the certbot hook authenticates with. There is one
per name for the whole cluster — registering independently on api01 and api02 produces two different
fulldomains, and DNS can only hold one of them.

So the host that makes the call stores the result here, sealed with the app's Fernet key (the same
key as the TOTP enrolments), and every other host *adopts* it: the app on that host reads the row,
decrypts it and pipes it to `register --adopt` on stdin, so the credentials never appear in argv, in
`ps`, or in the jobs table.
"""
from __future__ import annotations

import json

from . import security


async def save(pool, secret_key: str, name: str, payload: dict, user_id: str | None) -> None:
    blob = security.seal(secret_key, json.dumps(payload, sort_keys=True))
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                """
                INSERT INTO acme_registrations (name, payload_enc, created_by)
                     VALUES (%s, %s, %s)
                ON CONFLICT (name) DO UPDATE
                    SET payload_enc = EXCLUDED.payload_enc, updated_at = now()
                """, (name, blob, user_id))
            await conn.commit()


async def load(pool, secret_key: str, names: list[str]) -> dict[str, dict]:
    """The registrations this cluster already knows, for the names asked for."""
    if not names:
        return {}
    async with pool.connection() as conn:
        async with conn.cursor() as cur:
            await cur.execute(
                "SELECT name, payload_enc FROM acme_registrations WHERE name = ANY(%s)", (names,))
            rows = await cur.fetchall()
    out: dict[str, dict] = {}
    for name, blob in rows:
        try:
            out[name] = json.loads(security.open_sealed(secret_key, blob))
        except (security.InvalidToken, ValueError):
            continue  # a row this key cannot read is not usable; re-registering replaces it
    return out


def as_stdin(registrations: dict[str, dict]) -> str:
    """The shape `register --adopt` reads: {name: {username, password, fulldomain, subdomain}}."""
    return json.dumps(registrations, sort_keys=True)
