#!/usr/bin/python3
"""Back up /etc/nginx-console on the host it belongs to.

    /root/work/nginx-console/backup.py --dry-run
    /root/work/nginx-console/backup.py

Writes one archive, `<host>-<YYYY-MM-DD>.tar.gz`, into `/root/work/nginx-console/backups`,
mode 0600, holding exactly three root-only files: `config.json`, `secret.key` and
`database_url`. Losing `secret.key` makes every TOTP secret in the database unreadable, so it
is the one file that must be restorable. SQL is not in the archive: neither host has
`pg_dump`, and the database is restored by re-inviting users (DESIGN.md §8).

Archives older than --keep-days (default 30) are deleted. A same-day re-run replaces the file
rather than adding a second one, so the timer may fire twice without accumulating archives.

Deliberately not bash: this runs where bash and tar exist but nothing verifies the logic, and
its "exactly these three members" contract is worth a real test on a fake root.

Test overrides (never set in production): NC_BACKUP_ETC, NC_BACKUP_OUT, NC_BACKUP_HOST.
"""
from __future__ import annotations

import argparse
import datetime
import gzip
import io
import json
import os
import socket
import sys
import tarfile
import time

ETC = "/etc/nginx-console"
OUT = "/root/work/nginx-console/backups"
MEMBERS = ("config.json", "secret.key", "database_url")


def note(message: str) -> None:
    print(message, file=sys.stderr)


def build(etc: str, out: str, host: str, keep_days: int, *, dry_run: bool) -> dict:
    missing = [name for name in MEMBERS if not os.path.isfile(os.path.join(etc, name))]
    if missing:
        note("missing under %s: %s" % (etc, ", ".join(missing)))
        return {"ok": False, "error": {"code": "missing_source", "files": missing}}

    today = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")
    target = os.path.join(out, "%s-%s.tar.gz" % (host, today))
    size = 0
    for name in MEMBERS:
        size += os.path.getsize(os.path.join(etc, name))

    if dry_run:
        note("would write %s (0600) from %s: %s" % (target, etc, ", ".join(MEMBERS)))
        return {"ok": True, "dry_run": True, "archive": target, "members": list(MEMBERS),
                "bytes": size, "removed": [], "kept": None}

    os.makedirs(out, mode=0o700, exist_ok=True)
    # Build in memory, then one atomic replace: a timer that fires while a previous run is
    # still writing must never leave a half archive behind.
    blob = io.BytesIO()
    with gzip.GzipFile(fileobj=blob, mode="wb", mtime=0) as gz:
        with tarfile.open(fileobj=gz, mode="w") as tar:
            for name in MEMBERS:
                path = os.path.join(etc, name)
                info = tar.gettarinfo(path, arcname=name)
                info.uid = info.gid = 0
                info.uname = info.gname = "root"
                info.mode = 0o600
                with open(path, "rb") as handle:
                    tar.addfile(info, handle)
    payload = blob.getvalue()

    tmp = target + ".tmp"
    handle = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        with os.fdopen(handle, "wb") as stream:
            stream.write(payload)
        os.chmod(tmp, 0o600)
        os.replace(tmp, target)
    except BaseException:
        if os.path.exists(tmp):
            os.unlink(tmp)
        raise

    removed = []
    kept = len(payload)
    cutoff = time.time() - keep_days * 86400
    for name in sorted(os.listdir(out)):
        if not name.endswith(".tar.gz") or name == os.path.basename(target):
            continue
        path = os.path.join(out, name)
        try:
            if os.path.getmtime(path) < cutoff:
                os.unlink(path)
                removed.append(name)
        except FileNotFoundError:
            continue

    note("wrote %s (0600, %d bytes, %d members)" % (target, kept, len(MEMBERS)))
    for name in removed:
        note("removed %s (older than %d days)" % (name, keep_days))
    return {"ok": True, "dry_run": False, "archive": target, "members": list(MEMBERS),
            "bytes": kept, "removed": removed, "kept": keep_days}


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nginx-console-backup", description=__doc__)
    parser.add_argument("--etc", default=os.environ.get("NC_BACKUP_ETC", ETC))
    parser.add_argument("--out", default=os.environ.get("NC_BACKUP_OUT", OUT))
    parser.add_argument("--host", default=os.environ.get("NC_BACKUP_HOST", socket.gethostname()))
    parser.add_argument("--keep-days", type=int, default=30)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    result = build(args.etc, args.out, args.host, args.keep_days, dry_run=args.dry_run)
    if args.json:
        print(json.dumps(result, sort_keys=True))
    return 0 if result.get("ok") else 2


if __name__ == "__main__":
    sys.exit(main())
