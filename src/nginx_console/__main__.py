"""nginx-console command line: serve | migrate | admin …

`admin` runs as root on the host (see /root/work/nginx-console/bin/nginx-console-admin).
It never prints a secret: invite tokens are shown once, database URLs are never echoed.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import tempfile

from . import db, security


def _config_path() -> str:
    return os.environ.get("NGINX_CONSOLE_CONFIG") or "/etc/nginx-console/config.json"


def _database_url() -> str:
    from .config import load
    return load(_config_path()).database_url


def cmd_migrate(_args) -> int:
    version = db.migrate(_database_url(), echo=print)
    print("schema version %d" % version)
    return 0


def cmd_serve(_args) -> int:
    import uvicorn

    from .app import create_app
    from .config import load

    config = load(_config_path())
    app = create_app(config)
    host, _, port = config.listen.partition(":")
    uvicorn.run(app, host=host or "127.0.0.1", port=int(port or 9100), log_level="info",
                access_log=True, proxy_headers=False)
    return 0


def _connect():
    import psycopg
    return psycopg.connect(_database_url(), options="-c search_path=%s" % db.SCHEMA)


def cmd_invite(args) -> int:
    token = security.random_invite()
    digest = security.invite_hash(token)
    from .config import load

    sealed = security.seal(load(_config_path()).secret_key, token)
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("SELECT id, disabled FROM users WHERE username = %s", (args.username,))
        row = cur.fetchone()
        if row:
            cur.execute("""
                UPDATE users SET password_hash = NULL, totp_secret_enc = NULL,
                                 totp_enrolled_at = NULL, totp_last_step = 0,
                                 invite_hash = %s, invite_expires_at = now() + interval '24 hours',
                                 invite_token_enc = %s,
                                 disabled = false, failed_count = 0, locked_until = NULL
                 WHERE username = %s
                """, (digest, sealed, args.username))
            cur.execute("DELETE FROM sessions WHERE user_id = %s", (row[0],))
            action = "access.reset"
        else:
            cur.execute("""
                INSERT INTO users (username, role, invite_hash, invite_expires_at,
                                   invite_token_enc)
                VALUES (%s, %s, %s, now() + interval '24 hours', %s)
                """, (args.username, args.role, digest, sealed))
            action = "invite.created"
        cur.execute(
            "INSERT INTO audit (host, username, action, detail, ok) VALUES (%s,%s,%s,%s,true)",
            (args.host, args.username, action, json.dumps({"role": args.role})))
        conn.commit()
    base = args.base_url.rstrip("/")
    print("%s/%s/%s" % (base, "invite", token))
    return 0


def cmd_list(_args) -> int:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("""
            SELECT username, role, disabled, totp_enrolled_at IS NOT NULL,
                   invite_hash IS NOT NULL, last_login_at
              FROM users ORDER BY username""")
        print("%-24s %-9s %-9s %-10s %-9s %s" % ("USER", "ROLE", "DISABLED", "TOTP", "INVITED",
                                                 "LAST LOGIN"))
        for username, role, disabled, enrolled, invited, last in cur.fetchall():
            print("%-24s %-9s %-9s %-10s %-9s %s" % (
                username, role, "yes" if disabled else "no", "yes" if enrolled else "no",
                "yes" if invited else "no", last.strftime("%Y-%m-%d %H:%M") if last else "-"))
    return 0


def cmd_disable(args) -> int:
    return _set_disabled(args.username, True)


def cmd_enable(args) -> int:
    return _set_disabled(args.username, False)


def _set_disabled(username: str, disabled: bool) -> int:
    with _connect() as conn, conn.cursor() as cur:
        cur.execute("UPDATE users SET disabled = %s WHERE username = %s", (disabled, username))
        if cur.rowcount != 1:
            print("no such user: %s" % username, file=sys.stderr)
            return 1
        cur.execute("DELETE FROM sessions WHERE user_id = (SELECT id FROM users WHERE username = %s)",
                    (username,))
        conn.commit()
    print("%s %s" % (username, "disabled" if disabled else "enabled"))
    return 0


def cmd_set_db_url(args) -> int:
    """Replace /etc/nginx-console/database_url only after the new URL proves itself."""
    import psycopg

    raw = sys.stdin.readline().strip()
    if not raw:
        print("expected the new postgresql:// URL on stdin", file=sys.stderr)
        return 2
    if not raw.startswith(("postgresql://", "postgres://")):
        print("that does not look like a postgresql:// URL", file=sys.stderr)
        return 2
    try:
        with psycopg.connect(raw, connect_timeout=10) as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT 1")
                cur.fetchone()
    except Exception as exc:  # noqa: BLE001 - any failure means "do not write"
        print("the new URL does not work: %s" % exc, file=sys.stderr)
        return 1
    target = args.path
    directory = os.path.dirname(target)
    handle, tmp = tempfile.mkstemp(dir=directory, prefix=".database_url-")
    try:
        with os.fdopen(handle, "w", encoding="utf-8") as stream:
            stream.write(raw + "\n")
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise
    print("wrote %s (0600); now run: systemctl restart nginx-console" % target)
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nginx-console")
    sub = parser.add_subparsers(dest="command")

    sub.add_parser("serve")
    sub.add_parser("migrate")

    admin = sub.add_parser("admin")
    admin_sub = admin.add_subparsers(dest="admin_command")
    invite = admin_sub.add_parser("invite")
    invite.add_argument("username")
    invite.add_argument("--role", choices=["operator", "admin"], default="operator")
    invite.add_argument("--base-url", default=os.environ.get("NGINX_CONSOLE_BASE_URL",
                                                            "https://nginx.planckly.com"))
    invite.add_argument("--host", default=os.environ.get("HOSTNAME", "console"))
    admin_sub.add_parser("list")
    for name in ("disable", "enable"):
        item = admin_sub.add_parser(name)
        item.add_argument("username")
    setdb = admin_sub.add_parser("set-db-url")
    setdb.add_argument("--path", default="/etc/nginx-console/database_url")

    args = parser.parse_args(argv)
    if args.command == "serve":
        return cmd_serve(args)
    if args.command == "migrate":
        return cmd_migrate(args)
    if args.command == "admin":
        command = getattr(args, "admin_command", None)
        handlers = {"invite": cmd_invite, "list": cmd_list, "disable": cmd_disable,
                    "enable": cmd_enable, "set-db-url": cmd_set_db_url}
        if command in handlers:
            return handlers[command](args)
        admin.print_help()
        return 2
    parser.print_help()
    return 2


if __name__ == "__main__":
    sys.exit(main())
