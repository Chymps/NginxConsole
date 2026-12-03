"""The database: one pool, a tiny migration runner, and nothing else.

Plain SQL, no ORM. Every statement here is parameterised; the only string that is
ever interpolated into SQL is a file name from `migrations/`, validated by pattern.
"""
from __future__ import annotations

import hashlib
import os
import pathlib
import re

import psycopg
from psycopg import sql
from psycopg_pool import AsyncConnectionPool

SCHEMA = "nginx_console"
MIGRATION_RE = re.compile(r"^(\d{4})_[a-z0-9_]+\.sql$")
LOCK_KEY = 0x6E67_696E_7863_0001  # arbitrary, stable, console-only advisory lock


def migrations_dir() -> pathlib.Path:
    env = os.environ.get("NGINX_CONSOLE_MIGRATIONS")
    if env:
        return pathlib.Path(env)
    return pathlib.Path(__file__).resolve().parent.parent.parent / "migrations"


def migration_files() -> list[tuple[int, pathlib.Path]]:
    found = []
    for path in sorted(migrations_dir().glob("*.sql")):
        match = MIGRATION_RE.match(path.name)
        if not match:
            raise RuntimeError("bad migration file name: %s" % path.name)
        found.append((int(match.group(1)), path))
    return found


def latest_version() -> int:
    files = migration_files()
    return files[-1][0] if files else 0


def make_pool(database_url: str, *, min_size: int = 1, max_size: int = 6) -> AsyncConnectionPool:
    pool = AsyncConnectionPool(
        conninfo=database_url,
        min_size=min_size,
        max_size=max_size,
        kwargs={"options": "-c search_path=%s" % SCHEMA},
        open=False,
    )
    return pool


def connect(database_url: str) -> psycopg.Connection:
    return psycopg.connect(database_url, options="-c search_path=%s" % SCHEMA)


def migrate(database_url: str, *, echo=print) -> int:
    """Create the schema, apply missing migrations, return the resulting version.

    Takes an advisory lock first, so two hosts running `migrate` at once serialise
    instead of racing on the same file.
    """
    files = migration_files()
    with psycopg.connect(database_url, autocommit=False) as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT pg_advisory_lock(%s)", (LOCK_KEY,))
            try:
                cur.execute(sql.SQL("CREATE SCHEMA IF NOT EXISTS {}").format(sql.Identifier(SCHEMA)))
                cur.execute(sql.SQL("SET search_path TO {}").format(sql.Identifier(SCHEMA)))
                cur.execute("""
                    CREATE TABLE IF NOT EXISTS schema_migrations (
                      version    int PRIMARY KEY,
                      applied_at timestamptz NOT NULL DEFAULT now(),
                      sha256     text NOT NULL
                    )""")
                cur.execute("SELECT version FROM schema_migrations")
                applied = {row[0] for row in cur.fetchall()}
                for version, path in files:
                    if version in applied:
                        continue
                    body = path.read_text(encoding="utf-8")
                    digest = hashlib.sha256(body.encode("utf-8")).hexdigest()
                    cur.execute(body)
                    cur.execute(
                        "INSERT INTO schema_migrations (version, sha256) VALUES (%s, %s)",
                        (version, digest))
                    echo("applied %s" % path.name)
            finally:
                cur.execute("SELECT pg_advisory_unlock(%s)", (LOCK_KEY,))
        conn.commit()
    return latest_version()


def current_version(database_url: str) -> int:
    with psycopg.connect(database_url) as conn:
        with conn.cursor() as cur:
            try:
                cur.execute(
                    sql.SQL("SELECT max(version) FROM {}.schema_migrations").format(
                        sql.Identifier(SCHEMA)))
            except psycopg.errors.UndefinedTable:
                conn.rollback()
                return 0
            row = cur.fetchone()
            return int(row[0] or 0)


def check_schema(database_url: str) -> None:
    """Refuse to run against a schema that is behind the code."""
    version = current_version(database_url)
    expected = latest_version()
    if version < expected:
        raise RuntimeError(
            "database schema is at version %d, code expects %d — run "
            "'nginx-console-admin migrate'" % (version, expected))
