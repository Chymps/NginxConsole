"""Local development server: a fake nginx/letsencrypt tree, a throwaway database, one admin.

Nothing here runs sudo, touches /etc/nginx, or talks to the production database. The
helper is executed directly (config `helper_sudo: false`) against `dev/fake-root/`, with
the stub binaries from `tests/helper/stub.py` standing in for certbot, nginx, systemctl,
openssl, curl and dig.

    .venv\\Scripts\\python.exe -u dev/devserver.py               # reloads when src/ changes
    .venv\\Scripts\\python.exe -u dev/devserver.py --no-reload   # a server that stays put

Then open http://127.0.0.1:9100 and sign in as `admin` / `dev-password-123`.

Reloading is on by default and watches **src/ only**: a route, the viewmodel or the inventory
restarts the process (the reloaded child imports `dev/reload_app.py`), while templates, CSS and
`app.js` are read from disk per request and need none. Watching the whole repo would be wrong —
the fake root lives inside it and the helper writes all over it, so every job would restart the
server mid-run. The one-time setup (fake root, migrations, dev users, stub environment) happens
before the reloader starts and is not repeated.
"""
from __future__ import annotations

import datetime
import json
import os
import pathlib
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "src"))

FAKE = ROOT / "dev" / "fake-root"
CONFIG = ROOT / "dev" / "config.json"
#: Overridable so a second copy can run beside a stale one (and so a busy port is not a blocker).
PORT = int(os.environ.get("NC_DEV_PORT", "9100"))
STUB = ROOT / "tests" / "helper" / "stub.py"
DEV_SECRET_KEY = "5-koC4n-6RQ_-ny9DFlhLYrQlcdfGZnhiTI3qtO5y68="  # dev only, not a host secret
DEV_TOTP = "JBSWY3DPEHPK3PXP"  # classic test vector; every dev user gets it
DEV_PASSWORD = "dev-password-123"
DATABASE_URL = os.environ.get(
    "NGINX_CONSOLE_DATABASE_URL",
    "postgresql://postgres:ncdev@127.0.0.1:55432/nginx_console")

PLANCKLY = """\
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 443 ssl;
    server_name nginx.planckly.com;
    ssl_certificate     /etc/letsencrypt/live/nginx.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/nginx.planckly.com/privkey.pem;
    client_max_body_size 64m;
    location / {
        proxy_pass http://127.0.0.1:9100;
        proxy_set_header Connection $connection_upgrade;
    }
}

server {
    listen 443 ssl;
    server_name loyalty.game.planckly.com;
    ssl_certificate     /etc/letsencrypt/live/loyalty.game.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/loyalty.game.planckly.com/privkey.pem;
    location / {
        proxy_pass http://127.0.0.1:4173;
    }
}
"""

MANAGED = """\
# managed-by: nginx-add-proxy
# promocue.planckly.com -> 127.0.0.1:8080
# Generated file. Re-run the tool rather than editing by hand.
server {{
    listen 443 ssl;
    server_name {names};

    ssl_certificate     {le}/live/{cert}/fullchain.pem;
    ssl_certificate_key {le}/live/{cert}/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;
    ssl_dhparam /etc/letsencrypt/ssl-dhparams.pem;

    server_tokens off;
    client_max_body_size 64m;
    add_header Strict-Transport-Security "max-age=31536000" always;

    location / {{
        proxy_pass http://127.0.0.1:8080;
        proxy_http_version 1.1;
        proxy_set_header Host              $host;
        proxy_set_header Connection        $connection_upgrade;
    }}
}}
"""

# More names than the overview's domains table shows at once, so its 15-row page and the
# client-side filter can be looked at locally instead of only in the Node test.
BULK_NAMES = ["bulk.planckly.com"] + ["n%02d.bulk.planckly.com" % i for i in range(1, 18)]


def build_fake_root() -> None:
    nginx = FAKE / "nginx"
    le = FAKE / "letsencrypt"
    for path in (nginx / "sites-available", nginx / "sites-enabled", nginx / "conf.d",
                 le / "live", le / "renewal", le / "acme-dns", FAKE / "archive"):
        path.mkdir(parents=True, exist_ok=True)
    # A real host's nginx.conf includes conf.d/*.conf inside http {}, before the sites: that is where
    # `lift-shared` puts http-level directives, so the harness has to have one too.
    (nginx / "nginx.conf").write_text(
        "events {}\nhttp {\n    include %s;\n    include %s;\n}\n" % (
            (nginx / "conf.d" / "*.conf").as_posix(),
            (nginx / "sites-enabled" / "*").as_posix()), encoding="utf-8")

    (nginx / "sites-available" / "planckly").write_text(
        PLANCKLY.replace("/etc/letsencrypt", str(le)), encoding="utf-8")
    link = nginx / "sites-enabled" / "planckly"
    if link.exists() or link.is_symlink():
        link.unlink()
    try:
        os.symlink(nginx / "sites-available" / "planckly", link)
    except OSError:
        os.link(nginx / "sites-available" / "planckly", link)

    # Days from today, not fixed dates: the fixture keeps showing one expired, one expiring
    # inside the 30-day warning and three healthy certificates however long from now it runs.
    certs = {
        "nginx.planckly.com": (["nginx.planckly.com"], 89),
        "loyalty.game.planckly.com": (["loyalty.game.planckly.com"], 55),
        "promocue.planckly.com": (["promocue.planckly.com", "www.promocue.planckly.com"], 17),
        "api2.planckly.com": (["api2.planckly.com"], 63),
        "chat2.planckly.com": (["chat2.planckly.com"], -40),
        "bulk.planckly.com": (BULK_NAMES, 45),
    }
    today = datetime.date.today()
    for name, (sans, days) in certs.items():
        not_after = (today + datetime.timedelta(days=days)).strftime("%b %d %H:%M:%S %Y GMT")
        live = le / "live" / name
        live.mkdir(parents=True, exist_ok=True)
        (live / "fullchain.pem").write_text("stub certificate\n", encoding="utf-8")
        (live / "privkey.pem").write_text("SECRET\n", encoding="utf-8")
        (live / "fullchain.pem.json").write_text(
            json.dumps({"sans": sans, "cn": name, "not_after": not_after}), encoding="utf-8")
        renewal = le / "renewal" / (name + ".conf")
        renewal.parent.mkdir(parents=True, exist_ok=True)
        renewal.write_text("renew_hook = systemctl reload nginx\n", encoding="utf-8")

    # app.* is ready to issue; shop.* is deliberately left unregistered so the
    # prerequisite table has something real to show.
    registered = {
        "promocue.planckly.com": "promocue.auth.acme-dns.io",
        "www.promocue.planckly.com": "www-promocue.auth.acme-dns.io",
        "app.planckly.com": "app.auth.acme-dns.io",
        "www.app.planckly.com": "www-app.auth.acme-dns.io",
        "api.planckly.com": "api.auth.acme-dns.io",
        # the second block the smoke adds to app.planckly.com; `demo.planckly.com` stays
        # unregistered on purpose, so the "this needs you" step keeps something to show
        "shop.app.planckly.com": "shop-app.auth.acme-dns.io",
    }
    (le / "acme-dns" / "registrations.json").write_text(json.dumps(
        {name: {"fulldomain": target} for name, target in registered.items()}), encoding="utf-8")
    (FAKE / "cname.json").write_text(json.dumps(registered), encoding="utf-8")

    # one managed site, so the Sites page has something to extend
    (nginx / "sites-available" / "promocue.planckly.com.conf").write_text(
        MANAGED.format(names="promocue.planckly.com www.promocue.planckly.com", le=str(le),
                       cert="promocue.planckly.com"), encoding="utf-8")
    link = nginx / "sites-enabled" / "promocue.planckly.com.conf"
    if link.exists() or link.is_symlink():
        link.unlink()
    try:
        os.symlink(nginx / "sites-available" / "promocue.planckly.com.conf", link)
    except OSError:
        os.link(nginx / "sites-available" / "promocue.planckly.com.conf", link)

    # a second managed site, with 18 names on one block: the domains table pages at 15
    (nginx / "sites-available" / "bulk.planckly.com").write_text(
        MANAGED.format(names=" ".join(BULK_NAMES), le=str(le), cert="bulk.planckly.com"),
        encoding="utf-8")
    link = nginx / "sites-enabled" / "bulk.planckly.com"
    if link.exists() or link.is_symlink():
        link.unlink()
    try:
        os.symlink(nginx / "sites-available" / "bulk.planckly.com", link)
    except OSError:
        os.link(nginx / "sites-available" / "bulk.planckly.com", link)


def write_config() -> None:
    CONFIG.parent.mkdir(parents=True, exist_ok=True)
    CONFIG.write_text(json.dumps({
        "host_id": "dev",
        "hosts": ["dev"],
        "base_url": "http://127.0.0.1:%d" % PORT,
        "listen": "127.0.0.1:%d" % PORT,
        "helper": '"%s" "%s"' % (sys.executable, ROOT / "script" / "nginx_add_proxy.py"),
        "helper_sudo": False,
        "upstream_hosts": [
            {"label": "localhost (this host)", "value": "localhost"},
            {"label": "192.168.1.5 (api01)", "value": "192.168.1.5"},
            {"label": "192.168.1.4 (api02)", "value": "192.168.1.4"},
        ],
        "allowed_suffixes": ["planckly.com"],
        "display_timezone": "Europe/London",
        "deny_ports": [22, 25, 5432, 5433, 9100],
        "snapshot_interval_s": 60,
        "apply_timeout_s": 300,
        "preview_timeout_s": 120,
        "app_version": "dev",
    }, indent=2), encoding="utf-8")


def export_env() -> None:
    quoted = lambda p: '"%s"' % p  # noqa: E731
    stub = "%s %s" % (quoted(sys.executable), quoted(STUB))
    (FAKE / "acme-register").mkdir(parents=True, exist_ok=True)
    os.environ.update({
        "NGINX_CONSOLE_CONFIG": str(CONFIG),
        "NGINX_CONSOLE_SECRET_KEY": DEV_SECRET_KEY,
        "NGINX_CONSOLE_DATABASE_URL": DATABASE_URL,
        "NGINX_CONSOLE_MIGRATIONS": str(ROOT / "migrations"),
        "PYTHONPATH": str(ROOT / "src"),
        "NAP_NGINX_DIR": str(FAKE / "nginx"),
        "NAP_LE_DIR": str(FAKE / "letsencrypt"),
        "NAP_ARCHIVE_DIR": str(FAKE / "archive"),
        "NAP_LOCK_FILE": str(FAKE / "nginx-add-proxy.lock"),
        "NAP_REG_FILE": str(FAKE / "letsencrypt" / "acme-dns" / "registrations.json"),
        "NAP_CERTBOT": "%s certbot" % stub,
        "NAP_NGINX": "%s nginx" % stub,
        "NAP_SYSTEMCTL": "%s systemctl" % stub,
        "NAP_OPENSSL": "%s openssl" % stub,
        "NAP_CURL": "%s curl" % stub,
        "NAP_DIG": "%s dig" % stub,
        "NAP_LEGACY": "%s legacy" % stub,
        # The hook the host installs; the stub certbot never runs it, but the helper's dry run
        # refuses to plan a certificate when it is missing. Quoted: the checkout can live under a
        # path with a space, and the helper reads this one as a shell command line.
        "NAP_ACME_HOOK": '"%s"' % (ROOT / "script" / "acme_dns_hook.py"),
        "NAP_STUB_CNAME": str(FAKE / "cname.json"),
        # Dev DNS: a name with no explicit record above answers from the registrations the helper
        # wrote, so Register then Done actually gets you through. Real DNS is the only authority
        # anywhere else; here there is no resolver to ask.
        "NAP_STUB_REGISTRATIONS": str(FAKE / "letsencrypt" / "acme-dns" / "registrations.json"),
        "NAP_STUB_LOG": str(FAKE / "stub-log.jsonl"),
        # acme-dns registrations are answered from this directory instead of the real service;
        # a directory means "<name>.json" per name, with a synthesised fallback (dev only).
        "NAP_ACME_REGISTER_FILE": str(FAKE / "acme-register"),
    })


def ensure_users() -> None:
    import psycopg

    from nginx_console import db, security
    from nginx_console.config import load

    config = load(str(CONFIG))
    db.migrate(config.database_url, echo=lambda *_: None)
    totp = security.Totp(config.secret_key)
    with psycopg.connect(config.database_url,
                         options="-c search_path=%s" % db.SCHEMA) as conn, conn.cursor() as cur:
        for username, role in (("admin", "admin"), ("operator", "operator")):
            cur.execute("SELECT id FROM users WHERE username = %s", (username,))
            if await_exists(cur):
                continue
            cur.execute("""
                INSERT INTO users (username, role, password_hash, totp_secret_enc,
                                   totp_enrolled_at, failed_count, locked_until)
                VALUES (%s, %s, %s, %s, now(), 0, NULL)""",
                (username, role, security.hash_password(DEV_PASSWORD),
                 totp.encrypt(DEV_TOTP)))
            print("created %s (%s)" % (username, role))
        conn.commit()


def await_exists(cur) -> bool:
    return cur.fetchone() is not None


def main() -> int:
    reload = "--no-reload" not in sys.argv[1:]
    if sys.platform == "win32":
        # psycopg async connections cannot run on the Proactor loop (development only)
        import asyncio
        asyncio.set_event_loop_policy(asyncio.WindowsSelectorEventLoopPolicy())
    if os.environ.get("NGINX_CONSOLE_KEEP_FAKE") != "1":
        import shutil
        shutil.rmtree(FAKE, ignore_errors=True)
    if not FAKE.exists():
        build_fake_root()
        print("built %s" % FAKE)
    write_config()
    export_env()
    ensure_users()
    import uvicorn

    from nginx_console.app import create_app
    from nginx_console.config import load

    config = load(str(CONFIG))
    print("""
  nginx-console (dev)
  -------------------
  url       http://127.0.0.1:%d
  users     admin / %s      operator / %s
  totp      %s   add it to any authenticator (manual entry, time based),
            or print a code with:
              .venv/Scripts/python.exe -c "import pyotp; print(pyotp.TOTP('%s').now())"
  config    %s
  fake root %s
  reload    %s
""" % (PORT, DEV_PASSWORD, DEV_PASSWORD, DEV_TOTP, DEV_TOTP, CONFIG, FAKE,
       "on (src/ only; --no-reload to stop)" if reload else "off"))
    if reload:
        # The reloader needs an import string, not an app object; dev/reload_app.py builds it
        # from the config this process has already exported. Only src/ is watched: the fake
        # root lives in the repo and the helper writes all over it, which would restart the
        # server on every job.
        uvicorn.run("reload_app:app", app_dir=str(ROOT / "dev"), host="127.0.0.1", port=PORT,
                    log_level="info", reload=True, reload_dirs=[str(ROOT / "src")])
    else:
        uvicorn.run(create_app(config), host="127.0.0.1", port=PORT, log_level="info")
    return 0


if __name__ == "__main__":
    sys.exit(main())
