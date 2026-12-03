#!/usr/bin/python3 -I
"""nginx-rename-site — drop the `.conf` suffix from existing vhost files.

`include /etc/nginx/sites-enabled/*` loads every entry whatever its name, so the suffix
is only a convention. This tool rewrites that convention on a host that has it: it
renames `sites-available/<name>.conf` to `sites-available/<name>`, repoints
`sites-enabled/<name>.conf` to `sites-enabled/<name>`, and puts both back if
`nginx -t` rejects the result. The file contents are never touched.

Run it on each host, dry-run first:

    sudo /usr/local/sbin/nginx-rename-site --dry-run
    sudo /usr/local/sbin/nginx-rename-site --apply

    --dry-run     print the plan, change nothing (the default)
    --apply       do it
    --site NAME   only this file (repeatable); NAME may be given with or without .conf
    --no-reload   run nginx -t but do not reload
    --json        machine-readable result on stdout

Exit codes: 0 ok · 2 usage · 5 nginx -t failed (rolled back) · 6 conflict · 7 busy · 8 reload failed.
"""
from __future__ import annotations

import argparse
import errno
import json
import os
import shlex
import subprocess
import sys

SCHEMA = 1


class Fail(Exception):
    def __init__(self, code: int, error: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.error = error
        self.message = message


class Context:
    def __init__(self, env: dict[str, str]) -> None:
        def tool(key: str, default: str) -> list[str]:
            raw = env.get(key) or default
            parts = shlex.split(raw, posix=False)
            return [p[1:-1] if len(p) > 1 and p[0] == p[-1] and p[0] in "\"'" else p
                    for p in parts]

        self.nginx_dir = env.get("NAP_NGINX_DIR", "/etc/nginx")
        self.lock_file = env.get("NAP_LOCK_FILE", "/run/nginx-add-proxy.lock")
        self.nginx = tool("NAP_NGINX", "/usr/sbin/nginx")
        self.systemctl = tool("NAP_SYSTEMCTL", "systemctl")

    @property
    def available(self) -> str:
        return os.path.join(self.nginx_dir, "sites-available")

    @property
    def enabled(self) -> str:
        return os.path.join(self.nginx_dir, "sites-enabled")


def run(argv: list[str]) -> subprocess.CompletedProcess:
    return subprocess.run(argv, stdout=subprocess.PIPE, stderr=subprocess.PIPE, text=True,
                          check=False)


def nginx_test(ctx: Context) -> tuple[bool, str]:
    proc = run(ctx.nginx + ["-t"])
    return proc.returncode == 0, ((proc.stdout or "") + (proc.stderr or "")).strip()


def plan(ctx: Context, only: list[str]) -> list[dict]:
    """Every entry that still carries the suffix, with what it would become."""
    wanted = {name[:-5] if name.endswith(".conf") else name for name in only}
    out: list[dict] = []
    if not os.path.isdir(ctx.enabled):
        return out
    for entry in sorted(os.listdir(ctx.enabled)):
        if not entry.endswith(".conf"):
            continue
        stem = entry[: -len(".conf")]
        if wanted and stem not in wanted and entry not in only:
            continue
        source = os.path.join(ctx.available, entry)
        target = os.path.join(ctx.available, stem)
        item = {"from": entry, "to": stem, "status": "ready", "detail": ""}
        if not os.path.isfile(source):
            item.update(status="skip", detail="no such file in sites-available")
        elif os.path.exists(target):
            item.update(status="conflict", detail="%s already exists" % stem)
        elif os.path.exists(os.path.join(ctx.enabled, stem)):
            item.update(status="conflict", detail="sites-enabled/%s already exists" % stem)
        out.append(item)
    return out


def lock(path: str):
    """The same lock the helper takes, so a rename cannot race an add."""
    directory = os.path.dirname(path)
    if directory and not os.path.isdir(directory):
        os.makedirs(directory, exist_ok=True)
    handle = open(path, "a+")
    try:
        if os.name == "posix":
            import fcntl
            fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        else:  # pragma: no cover - development on Windows
            import msvcrt
            msvcrt.locking(handle.fileno(), msvcrt.LK_NBLCK, 1)
    except OSError as exc:
        handle.close()
        if exc.errno in (errno.EACCES, errno.EAGAIN, errno.EWOULDBLOCK):
            raise Fail(7, "busy", "another nginx tool run is in progress") from exc
        raise
    return handle


def link_to(ctx: Context, stem: str) -> None:
    link = os.path.join(ctx.enabled, stem)
    target = os.path.join(ctx.available, stem)
    if os.path.islink(link) or os.path.exists(link):
        os.unlink(link)
    try:
        os.symlink(target, link)
    except (OSError, NotImplementedError):
        try:
            os.link(target, link)
        except OSError:
            import shutil
            shutil.copy2(target, link)


def apply_one(ctx: Context, item: dict) -> dict:
    source = os.path.join(ctx.available, item["from"])
    target = os.path.join(ctx.available, item["to"])
    old_link = os.path.join(ctx.enabled, item["from"])
    os.rename(source, target)
    if os.path.islink(old_link) or os.path.exists(old_link):
        os.unlink(old_link)
    link_to(ctx, item["to"])
    ok, output = nginx_test(ctx)
    if ok:
        return {"from": item["from"], "to": item["to"], "status": "renamed"}
    # put everything back exactly as it was
    new_link = os.path.join(ctx.enabled, item["to"])
    if os.path.islink(new_link) or os.path.exists(new_link):
        os.unlink(new_link)
    os.rename(target, source)
    link_to(ctx, item["from"])
    nginx_test(ctx)
    raise Fail(5, "nginx_test_failed",
               "nginx -t rejected the rename of %s; it was rolled back: %s"
               % (item["from"], output.splitlines()[-1] if output else ""))


def main(argv: list[str] | None = None) -> int:
    argv = list(sys.argv[1:] if argv is None else argv)
    as_json = "--json" in argv
    parser = argparse.ArgumentParser(prog="nginx-rename-site")
    parser.add_argument("--apply", action="store_true", help="do it (default is a dry run)")
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--site", action="append", default=[], metavar="NAME")
    parser.add_argument("--no-reload", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    ctx = Context(dict(os.environ))

    result: dict = {"schema": SCHEMA, "ok": True, "error": None, "dry_run": not args.apply,
                    "renamed": [], "skipped": [], "conflicts": []}
    try:
        if os.name == "posix" and hasattr(os, "geteuid") and os.geteuid() != 0:
            raise Fail(2, "not_root", "must run as root")
        items = plan(ctx, args.site)
        if not items:
            result["note"] = "no file carries the .conf suffix"
            return report(result, as_json)

        handle = lock(ctx.lock_file) if args.apply else None
        try:
            for item in items:
                if item["status"] == "ready" and args.apply:
                    result["renamed"].append(apply_one(ctx, item))
                elif item["status"] == "ready":
                    result["renamed"].append({"from": item["from"], "to": item["to"],
                                              "status": "would rename"})
                elif item["status"] == "conflict":
                    result["conflicts"].append(item)
                else:
                    result["skipped"].append(item)
        finally:
            if handle is not None:
                handle.close()

        if args.apply and result["renamed"] and not args.no_reload:
            proc = run(ctx.systemctl + ["reload", "nginx"])
            result["reload"] = {"ok": proc.returncode == 0,
                                "output": ((proc.stdout or "") + (proc.stderr or "")).strip()}
            if proc.returncode != 0:
                raise Fail(8, "reload_failed", "reloading nginx failed: %s"
                           % result["reload"]["output"])
        return report(result, as_json)
    except Fail as failure:
        result.update({"ok": False, "error": {"code": failure.error, "message": failure.message}})
        report(result, as_json)
        return failure.code


def report(result: dict, as_json: bool) -> int:
    if as_json:
        json.dump(result, sys.stdout, indent=2)
        sys.stdout.write("\n")
        return 0 if result.get("ok") else 1
    if result.get("error"):
        print("error: %s" % result["error"]["message"], file=sys.stderr)
        return 1
    if result.get("note"):
        print(result["note"])
    for row in result.get("renamed", []):
        print("%-12s %s -> %s" % (row["status"], row["from"], row["to"]))
    for row in result.get("skipped", []):
        print("%-12s %s (%s)" % ("skipped", row["from"], row["detail"]))
    for row in result.get("conflicts", []):
        print("%-12s %s (%s)" % ("conflict", row["from"], row["detail"]))
    if not result.get("renamed"):
        print("nothing to rename")
    elif result.get("dry_run"):
        print("\nthis was a dry run — re-run with --apply to rename")
    if result.get("reload"):
        print("reload: %s" % ("ok" if result["reload"]["ok"] else "FAILED"))
    return 0 if result.get("ok") else 1


if __name__ == "__main__":
    sys.exit(main())
