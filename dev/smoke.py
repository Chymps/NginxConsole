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
BLOCK_SITE = "shop.app.planckly.com"


def code() -> str:
    return pyotp.TOTP(TOTP_SECRET).now()


def show(label: str, response: httpx.Response, expect: int = 200) -> str:
    ok = response.status_code == expect
    print("%-34s %s %s" % (label, response.status_code, "" if ok else "<-- expected %d" % expect))
    if not ok:
        print(response.text[:600].encode("ascii", "replace").decode())
        raise SystemExit(1)
    return response.text


def reset_demo_site() -> None:
    """Delete what a previous run created, so the walkthrough starts from a clean tree.

    The server rebuilds dev/fake-root on start, but two runs against one server would
    otherwise collide on `site_exists`.
    """
    import pathlib
    import shutil

    fake = pathlib.Path(__file__).resolve().parent / "fake-root"
    if not fake.exists():
        return
    for name in (NEW_SITE, EXTRA_NAME):
        for suffix in ("", ".conf"):
            for folder in ("sites-available", "sites-enabled"):
                path = fake / "nginx" / folder / (name + suffix)
                if path.exists() or path.is_symlink():
                    path.unlink()
    shutil.rmtree(fake / "letsencrypt" / "live" / NEW_SITE, ignore_errors=True)
    shutil.rmtree(fake / "letsencrypt" / "renewal" / NEW_SITE, ignore_errors=True)


def main() -> int:
    reset_demo_site()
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
        home = show("GET /", client.get("/"))
        assert "Sites" in home and "Domains" in home, "the overview must carry both sections"
        assert "filter sites" in home and "filter domains" in home, "the overview needs both filters"

        import re as _re
        keys = _re.findall(r'href="/sites/([^"/]+)"', home)
        assert keys, "the sites page links to no site"
        detail = show("GET /sites/%s" % keys[0], client.get("/sites/%s" % keys[0]))
        assert "File contents" in detail, "site page has no read-only file view"
        assert "# managed-by: nginx-add-proxy" in detail, "the file text is not in the page"
        assert "Blocks" in detail, "site page does not list the managed blocks"
        assert "Domains covered" in detail and "Routes" in detail, "block cards are incomplete"
        assert detail.index("Blocks") < detail.index("Configuration"), \
            "Configuration must come after the blocks"
        assert 'class="crumbs"' in detail and 'href="/"' in detail, "no breadcrumb trail"
        assert 'class="blockcard sitecard"' in home, "the overview lost its site grid"
        assert 'href="/sites/planckly"' in home, "a hand-written site must be reachable"
        assert 'class="warnicon"' in home, "a .conf site needs the rename warning"
        assert "nginx-rename-site --apply" in home, "the rename dialog must carry the command"
        hand = show("GET /sites/planckly", client.get("/sites/planckly"))
        assert "hand-written" in hand and 'class="blockcard"' in hand, \
            "a hand-written site needs its block cards"
        assert 'data-dialog="add-names-1"' not in hand, \
            "a hand-written file must not offer edits"
        print("    hand-written site: file-name identity, cards, no edit actions")
        assert 'data-dialog="add-names-1"' in detail, "no add-names trigger"
        assert 'data-dialog="add-block-dialog"' in detail, "no add-block trigger"
        assert 'id="add-names-1"' in detail, "no add-names dialog"
        print("    site page: breadcrumbs, %d domains, add-names dialog" % detail.count('class="chip"'))

        asset = show("GET /static/app.js", client.get("/static/app.js"))
        assert "initDialogs()" in asset and "data-close" in asset, \
            "app.js no longer wires the dialog close buttons"
        assert "data-close" in home and "data-close" in detail, "a dialog has no close button"
        for name, page in (("overview", home), ("site page", detail)):
            assert page.count("/static/app.js") == 1, "%s includes app.js twice" % name
        print("    dialogs are wired: app.js served once per page, every dialog has a close button")

        legacy = client.get("/sites/%s/add-names" % keys[0])
        assert legacy.status_code == 303 and "add=1" in legacy.headers["location"], legacy
        bad = client.post("/sites/%s/add-names" % keys[0], data={"names": "not a name!"})
        assert bad.status_code == 422, bad.status_code
        assert "add-names-1" in bad.text and "invalid domain" in bad.text, \
            "a rejected name must come back with the dialog still open"
        print("    old add-names link redirects; a bad name re-opens the dialog with the error")
        gone = client.get("/domains")
        assert gone.status_code == 404, "the standalone domains page should be gone"
        filtered = show("GET /?domain=planckly", client.get("/", params={"domain": "planckly"}))
        assert "planckly.com" in filtered
        filtered_sites = show("GET /?site=promocue", client.get("/", params={"site": "promocue"}))
        assert "promocue" in filtered_sites
        print("    /domains is gone; both filters work on the overview")
        found = show("GET /search?q=planckly", client.get("/search", params={"q": "planckly"}))
        assert "Sites" in found or "Domains" in found
        print("    domains table and global search both render")
        jobs_page = show("GET /jobs", client.get("/jobs"))
        job_ids = _re.findall(r'href="(/jobs/[^"/]+)"', jobs_page)
        if job_ids:
            job_page = show("GET %s" % job_ids[0], client.get(job_ids[0]))
            assert job_page.count("/static/app.js") == 1, \
                "the job page includes app.js twice (two copies double every handler)"
            assert 'id="log"' in job_page, "the job page lost its live log"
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
            print(preview[:1500].encode("ascii", "replace").decode())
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
            sites = client.get("/").text
            if NEW_SITE in sites:
                break
        assert NEW_SITE in sites, "the new site never appeared on the overview"
        print("    new site is listed on the overview (snapshot refreshed after the apply)")

        # add a second server block to the site we just created, then extend that block
        response = client.post("/sites/%s/blocks" % NEW_SITE, data={
            "names": BLOCK_SITE, "upstream_host": "localhost", "port": "9090",
            "max_body": "32m",
        })
        show("POST add a server block (preview)", response, expect=303)
        group_block = response.headers["location"].rsplit("/", 1)[-1]
        for _ in range(30):
            time.sleep(1)
            page = client.get("/changes/%s" % group_block).text
            if "apply on every host" in page or "Not ready" in page:
                break
        print("    add-block preview: %s" % ("ready" if "apply on every host" in page else "blocked"))
        response = client.post("/changes/%s/apply" % group_block, data={"totp": code()})
        show("POST add-block apply", response, expect=303)
        for _ in range(40):
            time.sleep(1)
            if "running" not in client.get("/jobs").text:
                break
        page = client.get("/sites/%s" % NEW_SITE).text
        assert BLOCK_SITE in page, "the new block is not on the site page"
        print("    second block is on the site page")

        response = client.post("/sites/%s/add-names" % NEW_SITE,
                               data={"names": "api.planckly.com", "block": NEW_SITE})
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
