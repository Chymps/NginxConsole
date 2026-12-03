"""Walk the whole product against the dev server and print what happened.

    .venv\\Scripts\\python.exe dev/smoke.py        (the server must already be running)

It signs in, reads the pages, previews a new site, applies it with a live TOTP code,
then adds a second name to the site it just created. Nothing is stubbed at the HTTP
layer: this is the same code path a browser takes.
"""
from __future__ import annotations

import sys
import time

import httpx
import pyotp

BASE = "http://127.0.0.1:9100"
PASSWORD = "dev-password-123"
TOTP_SECRET = "JBSWY3DPEHPK3PXP"

NEW_SITE = "app.planckly.com"
EXTRA_NAME = "www.app.planckly.com"


def code() -> str:
    return pyotp.TOTP(TOTP_SECRET).now()


def show(label: str, response: httpx.Response, expect: int = 200) -> str:
    ok = response.status_code == expect
    print("%-34s %s %s" % (label, response.status_code, "" if ok else "<-- expected %d" % expect))
    if not ok:
        print(response.text[:600])
        raise SystemExit(1)
    return response.text


def main() -> int:
    with httpx.Client(base_url=BASE, headers={"Origin": BASE}, follow_redirects=False) as client:
        show("GET /login", client.get("/login"))
        response = client.post("/login", data={"username": "admin", "password": PASSWORD})
        show("POST /login", response, expect=303)
        if "nc_session" not in "; ".join(response.headers.get_list("set-cookie")):
            print("no session cookie was set")
            return 1

        overview = show("GET /", client.get("/"))
        assert "Overview" in overview
        show("GET /certs", client.get("/certs"))
        sites = show("GET /sites", client.get("/sites"))
        show("GET /jobs", client.get("/jobs"))
        show("GET /users", client.get("/users"))
        show("GET /audit", client.get("/audit"))
        show("GET /sites/new", client.get("/sites/new"))

        response = client.post("/sites/new", data={
            "names": "%s\n%s" % (NEW_SITE, EXTRA_NAME),
            "upstream_host": "localhost",
            "port": "8080",
            "max_body": "64m",
        })
        show("POST /sites/new (preview)", response, expect=303)
        group = response.headers["location"].rsplit("/", 1)[-1]
        print("    preview group", group)

        preview = None
        for _ in range(30):
            time.sleep(1)
            preview = client.get("/changes/%s" % group).text
            if "Apply" in preview or "Not ready" in preview:
                break
        ready = "apply on every host" in preview
        print("    preview rendered, %s" % ("ready to apply" if ready else "NOT ready"))
        if not ready:
            print(preview[:1500])
            return 1

        response = client.post("/changes/%s/apply" % group, data={"totp": code()})
        show("POST apply (with TOTP)", response, expect=303)

        for _ in range(40):
            time.sleep(1)
            jobs = client.get("/jobs").text
            if "succeeded" in jobs and "running" not in jobs and "queued" not in jobs:
                break
        print("    jobs page after apply: %s" %
              ("contains succeeded" if "succeeded" in jobs else "no success yet"))

        sites = ""
        for _ in range(30):
            time.sleep(1)
            sites = client.get("/sites").text
            if NEW_SITE in sites:
                break
        assert NEW_SITE in sites, "the new site never appeared on /sites"
        print("    new site is listed on /sites (snapshot refreshed after the apply)")

        response = client.post("/sites/%s/add-names" % NEW_SITE, data={"names": "api.planckly.com"})
        show("POST add-names (preview)", response, expect=303)
        group2 = response.headers["location"].rsplit("/", 1)[-1]
        for _ in range(30):
            time.sleep(1)
            page = client.get("/changes/%s" % group2).text
            if "apply on every host" in page or "Not ready" in page:
                break
        print("    add-names preview: %s" % ("ready" if "apply on every host" in page else "blocked"))
        response = client.post("/changes/%s/apply" % group2, data={"totp": code()})
        show("POST add-names apply", response, expect=303)
        for _ in range(40):
            time.sleep(1)
            jobs = client.get("/jobs").text
            if "running" not in jobs and "queued" not in jobs:
                break
        print("    second apply done")

        response = client.post("/logout")
        show("POST /logout", response, expect=303)
        show("GET / after logout", client.get("/"), expect=303)
    print("\nsmoke: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
