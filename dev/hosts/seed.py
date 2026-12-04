"""Seed the one login the two-host test uses. Idempotent: a second boot changes nothing."""
from __future__ import annotations

import os
import sys

sys.path.insert(0, "/opt/nginx-console/src")

import psycopg  # noqa: E402

from nginx_console import security  # noqa: E402

PASSWORD = "dev-password-123"
TOTP = "JBSWY3DPEHPK3PXP"  # the classic test vector, same as the single-host harness


def main() -> int:
    url = os.environ["DATABASE_URL"]
    secret_key = open("/etc/nginx-console/secret.key", encoding="utf-8").read().strip()
    totp = security.Totp(secret_key)
    with psycopg.connect(url, options="-c search_path=nginx_console") as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM users WHERE username = 'admin'")
            if cur.fetchone():
                print("  [seed] admin already exists")
                return 0
            cur.execute(
                """
                INSERT INTO users (username, role, password_hash, totp_secret_enc,
                                   totp_enrolled_at, totp_last_step)
                     VALUES ('admin', 'admin', %s, %s, now(), 0)
                """, (security.hash_password(PASSWORD), totp.encrypt(TOTP)))
        conn.commit()
    print("  [seed] admin / %s, totp %s" % (PASSWORD, TOTP))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
