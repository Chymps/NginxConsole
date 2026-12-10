"""Fake-root fixtures for the helper tests.

Every test runs the real `script/nginx_add_proxy.py` as a subprocess against a
throwaway tree: no /etc/nginx, no /etc/letsencrypt, no certbot, no network. The
external programs are the stubs in `stub.py`, reached through the NAP_* seams.
"""
import json
import os
import subprocess
import sys

import pytest

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
HELPER = os.path.join(ROOT, "script", "nginx_add_proxy.py")
STUB = os.path.join(HERE, "stub.py")
RENEW_HOOK = "renew_hook = systemctl reload nginx\n"

PLANCKLY = """\
# Define connection upgrade mapping for WebSockets
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

server {
    listen 80;
    server_name nginx.planckly.com;
    return 301 https://$host$request_uri;
}

server {
    listen 443 ssl;
    server_name nginx.planckly.com;

    ssl_certificate     /etc/letsencrypt/live/nginx.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/nginx.planckly.com/privkey.pem;
    include /etc/letsencrypt/options-ssl-nginx.conf;

    client_max_body_size 64m;

    location = /healthz {
        access_log off;
        default_type text/plain;
        return 200 "ok\\n";
    }

    location / {
        proxy_pass http://127.0.0.1:9000;
        proxy_http_version 1.1;
        proxy_set_header Host $host;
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

LEGACY_MANAGED = """\
# managed-by: nginx-add-proxy
# old.planckly.com -> 127.0.0.1:8080
# Generated file. Re-run the tool rather than editing by hand.
server {
    listen 443 ssl;
    server_name old.planckly.com;

    ssl_certificate     /etc/letsencrypt/live/old.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/old.planckly.com/privkey.pem;
    client_max_body_size 10m;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header Connection $connection_upgrade;
    }
}
"""


class Env:
    def __init__(self, root):
        self.root = str(root)
        self.nginx = os.path.join(self.root, "nginx")
        self.le = os.path.join(self.root, "letsencrypt")
        self.archive = os.path.join(self.root, "archive")
        self.lock = os.path.join(self.root, "run", "nginx-add-proxy.lock")
        self.log = os.path.join(self.root, "stub-log.jsonl")
        self.cname = os.path.join(self.root, "cname.json")
        # The host installs certbot's auth hook at /usr/local/bin/acme-dns-hook; here it is a
        # file that only has to exist, because the stub certbot never runs it.
        self.hook = os.path.join(self.root, "bin", "acme-dns-hook")
        self.markers = {}

    # ---- paths
    def site(self, primary):
        return os.path.join(self.nginx, "sites-available", primary)

    def enabled(self, primary):
        return os.path.join(self.nginx, "sites-enabled", primary)

    # ---- fixture building
    def write_site(self, primary, content, enabled=True, filename=None):
        """Write a vhost. `filename` lets a test mirror the real layouts: the shared
        file is `planckly` (no extension), managed files are `<primary>.conf`."""
        name = filename or primary
        path = os.path.join(self.nginx, "sites-available", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(content)
        if enabled:
            link = os.path.join(self.nginx, "sites-enabled", name)
            os.makedirs(os.path.dirname(link), exist_ok=True)
            if os.path.exists(link) or os.path.islink(link):
                os.unlink(link)
            try:
                os.symlink(path, link)
            except OSError:
                os.link(path, link)
        return path

    def managed_text(self, primary, names=None, host="127.0.0.1", port=8080, body="10m",
                     cert_name=None):
        """A vhost in the shape the bash tool writes: marker, one-line comment, body."""
        names = names or [primary]
        cert_name = cert_name or primary
        cert = os.path.join(self.le, "live", cert_name, "fullchain.pem")
        key = os.path.join(self.le, "live", cert_name, "privkey.pem")
        return (
            "# managed-by: nginx-add-proxy\n"
            "# %s -> %s:%d\n" % (primary, host, port)
            + "# Generated file. Re-run the tool rather than editing by hand.\n"
            + "server {\n"
            + "    listen 443 ssl;\n"
            + "    server_name %s;\n\n" % " ".join(names)
            + "    ssl_certificate     %s;\n" % cert
            + "    ssl_certificate_key %s;\n\n" % key
            + "    client_max_body_size %s;\n\n" % body
            + "    location / {\n"
            + "        proxy_pass http://%s:%d;\n" % (host, port)
            + "        proxy_set_header Connection $connection_upgrade;\n"
            + "    }\n}\n"
        )

    def add_cert(self, name, sans, not_after="Mar  2 12:00:00 2027 GMT", renew_hook=True):
        live = os.path.join(self.le, "live", name)
        os.makedirs(live, exist_ok=True)
        fullchain = os.path.join(live, "fullchain.pem")
        with open(fullchain, "w", encoding="utf-8") as handle:
            handle.write("stub certificate\n")
        with open(fullchain + ".json", "w", encoding="utf-8") as handle:
            json.dump({"sans": sans, "cn": name, "not_after": not_after}, handle)
        with open(os.path.join(live, "privkey.pem"), "w", encoding="utf-8") as handle:
            handle.write("SECRET\n")
        if renew_hook:
            renewal = os.path.join(self.le, "renewal", name + ".conf")
            os.makedirs(os.path.dirname(renewal), exist_ok=True)
            with open(renewal, "w", encoding="utf-8") as handle:
                handle.write(RENEW_HOOK)
        return fullchain

    def register(self, *names, target=None):
        path = os.path.join(self.le, "acme-dns", "registrations.json")
        os.makedirs(os.path.dirname(path), exist_ok=True)
        try:
            with open(path, "r", encoding="utf-8") as handle:
                data = json.load(handle)
        except (OSError, ValueError):
            data = {}
        for name in names:
            data[name] = {"fulldomain": "%s.auth.acme-dns.io" % name.replace(".", "-"),
                          "username": "u", "password": "p"}
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(data, handle)
        self.set_cname({name: data[name]["fulldomain"] for name in names})

    def set_cname(self, mapping):
        with open(self.cname, "w", encoding="utf-8") as handle:
            json.dump(mapping, handle)

    def marker(self, name):
        path = os.path.join(self.root, "markers", name)
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as handle:
            handle.write("1")
        self.markers[name] = path
        return path

    # ---- invocation
    def environ(self):
        quoted = lambda p: '"%s"' % p if " " in p else p  # noqa: E731
        stub = "%s %s" % (quoted(sys.executable), quoted(STUB))
        env = {
            "NAP_NGINX_DIR": self.nginx,
            "NAP_ETC_DIR": self.root,
            "NAP_LE_DIR": self.le,
            "NAP_ARCHIVE_DIR": self.archive,
            "NAP_LOCK_FILE": self.lock,
            "NAP_LEGACY": "%s legacy" % stub,
            "NAP_CERTBOT": "%s certbot" % stub,
            "NAP_ACME_HOOK": quoted(self.hook),
            "NAP_NGINX": "%s nginx" % stub,
            "NAP_SYSTEMCTL": "%s systemctl" % stub,
            "NAP_OPENSSL": "%s openssl" % stub,
            "NAP_CURL": "%s curl" % stub,
            "NAP_DIG": "%s dig" % stub,
            "NAP_STUB_LOG": self.log,
            "NAP_STUB_CNAME": self.cname,
            "PATH": os.environ.get("PATH", ""),
            "PYTHONIOENCODING": "utf-8",
        }
        for name, path in self.markers.items():
            key = {"nginx_t_fail": "NAP_STUB_NGINX_T_FAIL",
                   "reload_fail": "NAP_STUB_RELOAD_FAIL"}.get(name)
            if key:
                env[key] = path
        if "certbot_timer_inactive" in self.markers:
            env["NAP_STUB_TIMER_INACTIVE"] = "1"
        if "certbot_fail" in self.markers:
            env["NAP_STUB_CERTBOT_FAIL"] = "1"
        env.update(getattr(self, "extra_env", {}))
        return env

    def run(self, *args, timeout=120, stdin=None):
        return self.run_script(HELPER, *args, timeout=timeout, stdin=stdin)

    def run_script(self, script, *args, timeout=120, stdin=None):
        proc = subprocess.run(
            [sys.executable, script] + list(args),
            capture_output=True, text=True, env=self.environ(), timeout=timeout,
            input=stdin,
        )
        return Result(proc)

    def calls(self, tool=None):
        if not os.path.isfile(self.log):
            return []
        with open(self.log, "r", encoding="utf-8") as handle:
            rows = [json.loads(line) for line in handle if line.strip()]
        return [row for row in rows if tool is None or row["tool"] == tool]


class Result:
    def __init__(self, proc):
        self.rc = proc.returncode
        self.out = proc.stdout
        self.err = proc.stderr

    @property
    def json(self):
        return json.loads(self.out)

    def __repr__(self):
        return "Result(rc=%d, out=%r, err=%r)" % (self.rc, self.out[:400], self.err[:400])


@pytest.fixture
def env(tmp_path):
    base = Env(tmp_path)
    os.makedirs(os.path.join(base.nginx, "sites-available"), exist_ok=True)
    os.makedirs(os.path.join(base.nginx, "sites-enabled"), exist_ok=True)
    os.makedirs(os.path.join(base.nginx, "streams-enabled"), exist_ok=True)
    os.makedirs(os.path.join(base.nginx, "conf.d"), exist_ok=True)
    # A real nginx.conf includes conf.d/*.conf inside http {}, which is where lifted directives go.
    with open(os.path.join(base.nginx, "nginx.conf"), "w", encoding="utf-8", newline="\n") as conf:
        conf.write("events {}\nhttp {\n    include conf.d/*.conf;\n"
                   "    include sites-enabled/*;\n}\n")
    os.makedirs(os.path.join(base.le, "live"), exist_ok=True)
    os.makedirs(os.path.join(base.le, "renewal"), exist_ok=True)
    os.makedirs(base.archive, exist_ok=True)
    base.write_site("planckly", PLANCKLY.replace("/etc/letsencrypt", base.le), filename="planckly")
    base.add_cert("nginx.planckly.com", ["nginx.planckly.com"])
    base.add_cert("loyalty.game.planckly.com", ["loyalty.game.planckly.com"])
    base.write_site("old.planckly.com", base.managed_text("old.planckly.com"))
    base.add_cert("old.planckly.com", ["old.planckly.com"])
    os.makedirs(os.path.dirname(base.hook), exist_ok=True)
    with open(base.hook, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("#!/bin/sh\nexit 0\n")
    os.chmod(base.hook, 0o755)
    return base
