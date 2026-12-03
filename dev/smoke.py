"""Walk the whole product against the dev server and print what happened.

    .venv\\Scripts\\python.exe dev/smoke.py        (the server must already be running)

It signs in, reads the pages, previews a new site, applies it with a live TOTP code,
then adds a second name to the site it just created. Nothing is stubbed at the HTTP
layer: this is the same code path a browser takes.
"""
from __future__ import annotations

import json
import pathlib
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
FAKE = pathlib.Path(__file__).resolve().parent / "fake-root"
# The apply button's label, in one place: it is title case now, and the smoke used to grep for
# the lower-case string in four separate spots.
BEGIN_LABEL = "Begin Process"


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
    # the walk registers this name through the console; put it back to "not registered" so the
    # Register button has something to do on the next run
    reg = fake / "letsencrypt" / "acme-dns" / "registrations.json"
    if reg.is_file():
        data = json.loads(reg.read_text(encoding="utf-8") or "{}")
        if data.pop("demo.planckly.com", None) is not None:
            reg.write_text(json.dumps(data, indent=2), encoding="utf-8")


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

        # hosts: a table with real columns, and a help dialog that explains the roster
        assert '<table class="hosts">' in home, "the hosts section is not a table"
        for column in ("<th>host</th>", "<th>nginx</th>", "<th>sites</th>", "<th>certificates</th>",
                       "<th>next expiry</th>", "<th>queue</th>", "<th>last seen</th>"):
            assert column in home, "the host table lost the %s column" % column
        assert 'class="help"' in home and 'data-dialog="hosts-help"' in home, \
            "the hosts table has no help trigger"
        assert 'id="hosts-help"' in home, "the hosts help dialog is missing"
        assert "Why can&#39;t I add a host here?" in home or "Why can't I add a host here?" in home, \
            "the help dialog does not explain why hosts cannot be added here"
        assert 'id="hosts-help" open' in show("GET /?help=hosts",
                                              client.get("/", params={"help": "hosts"})), \
            "?help=hosts must open the dialog server-side, so it works without JS"
        assert "one host only" not in home, "the old flag wording is back"
        assert home.count('title="') >= 4, "labels must explain themselves on hover"
        print("    hosts: table with 7 columns, queue and expiry, help dialog opens from the URL")

        # buttons: one shared base rule, title case, an icon each
        css = show("GET /static/app.css", client.get("/static/app.css"))
        assert "button, .button {" in css, "buttons do not share one base rule"
        assert "a:hover { color: #fff; text-decoration: underline" in css, \
            "clickable text must underline on hover"
        assert "a.button:hover" in css, "buttons must be excluded from the underline"
        for label in ("Add Site", "Sign Out"):
            assert label in home, "the %r button is not title case" % label
        for stale in ("add a site", "sign out", ">clear<"):
            assert stale not in home, "lower-case button label survived: %s" % stale
        assert home.count('<svg class="ico"') >= 3, "the overview buttons have no icons"

        import re as _re
        keys = [key for key in _re.findall(r'href="/sites/([^"/]+)"', home) if key != "new"]
        assert keys, "the sites page links to no site"
        # Pick a site that really has a managed block. The fixtures are not ordered and a
        # hand-written file has no add-names dialog at all, so "the first link" proves nothing.
        editable = [key for key in keys
                    if 'data-dialog="add-names-1"' in client.get("/sites/%s" % key).text]
        assert editable, "no site on the overview offers add-names"
        keys = editable + [key for key in keys if key not in editable]
        print("    editable site: %s (of %d linked)" % (keys[0], len(keys)))

        # domains: every row is rendered (the filter and the 15-row page are the browser's job)
        total = int(_re.search(r'<span class="muted small">(\d+) total</span>', home).group(1))
        domain_rows = _re.findall(r'<tr data-search="([^"]*)">(.*?)</tr>', home, _re.S)
        assert len(domain_rows) == total, \
            "the overview must render every domain (%d rows, %d total)" % (len(domain_rows), total)
        for element_id in ("domains-body", "domain-filter", "domain-count", "domain-filter-form"):
            assert 'id="%s"' % element_id in home, "the domains table lost #%s" % element_id
        days = []
        for _, row_html in domain_rows:
            found = _re.search(r"<td[^>]*>\s*(-?\d+)d</td>", row_html)
            days.append(int(found.group(1)) if found else None)
        dated = [day for day in days if day is not None]
        assert dated == sorted(dated), "the domains table is not sorted by expiry: %s" % dated[:8]
        assert all(day is None for day in days[len(dated):]), \
            "a domain with no certificate must sort last, not in the middle"
        assert "soonest expiry first" in home, "the no-JS count line is missing"
        print("    domains: %d rows all rendered, soonest expiry first (%sd), %d with no certificate"
              % (len(domain_rows), dated[0] if dated else "—", len(days) - len(dated)))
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
        assert 'class="tag warn">hand-written' not in home, \
            "a hand-written site must show that tag once, not again as an amber flag"
        assert "nginx-rename-site --apply" in home, "the rename dialog must carry the command"
        hand = show("GET /sites/planckly", client.get("/sites/planckly"))
        assert "hand-written" in hand and 'class="blockcard"' in hand, \
            "a hand-written site needs its block cards"
        assert 'data-dialog="add-names-1"' not in hand, \
            "a hand-written file must not offer edits"
        assert "shared certificate" not in hand, \
            "a hand-written block must not claim a shared certificate it cannot know about"
        assert "add blocks with the CLI" in hand and 'id="cli-blocks-help"' in hand, \
            "a hand-written file needs the CLI note and the dialog behind its ?"
        assert 'data-dialog="add-block-dialog"' not in hand, \
            "no add-block button when the helper would refuse to edit the file"
        assert 'id="cli-blocks-help" open' in show(
            "GET /sites/planckly?cli=blocks",
            client.get("/sites/planckly", params={"cli": "blocks"})), \
            "?cli=blocks must open the dialog server-side"
        assert 'title="' in hand, "labels must explain themselves on hover"
        print("    hand-written site: file-name identity, cards, no edit actions")
        assert 'data-dialog="add-names-1"' in detail, "no add-names trigger"
        assert 'data-dialog="add-block-dialog"' in detail, "no add-block trigger"
        assert 'id="add-names-1"' in detail, "no add-names dialog"
        print("    site page: breadcrumbs, %d domains, add-names dialog" % detail.count('class="chip"'))

        # static/js: the three shell modules everywhere, the table module only on the overview
        shell = ("switcher.js", "joblog.js", "dialogs.js")
        for module in shell + ("domains.js",):
            show("GET /static/js/%s" % module, client.get("/static/js/%s" % module))
        dialogs_js = client.get("/static/js/dialogs.js").text
        assert "closeDialog" in dialogs_js and "[data-close]" in dialogs_js, \
            "the dialogs module no longer wires the close buttons"
        assert "data-close" in home and "data-close" in detail, "a dialog has no close button"
        for name, page in (("overview", home), ("site page", detail)):
            for module in shell:
                assert page.count("/static/js/%s" % module) == 1, \
                    "%s includes %s %d times" % (name, module, page.count("/static/js/%s" % module))
        assert home.count("/static/js/domains.js") == 1, "the overview must load the table module once"
        assert "/static/js/domains.js" not in detail, \
            "only the overview needs the domains table module"
        print("    js: 3 shell modules on every page, the table module only on the overview")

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
        assert "Clear" in filtered_sites, "the clear-filter button is not title case"
        assert "<td>" in filtered_sites or "no site matches" in filtered_sites.lower()
        print("    /domains is gone; both filters work on the overview")
        found = show("GET /search?q=planckly", client.get("/search", params={"q": "planckly"}))
        assert "Sites" in found or "Domains" in found
        print("    domains table and global search both render")
        jobs_page = show("GET /jobs", client.get("/jobs"))
        job_ids = _re.findall(r'href="(/jobs/[^"/]+)"', jobs_page)
        if job_ids:
            job_page = show("GET %s" % job_ids[0], client.get(job_ids[0]))
            for module in ("switcher.js", "joblog.js", "dialogs.js"):
                assert job_page.count("/static/js/%s" % module) == 1, \
                    "the job page includes %s %d times" % (module, job_page.count(module))
            assert 'id="log"' in job_page, "the job page lost its live log"
        show("GET /users", client.get("/users"))
        show("GET /audit", client.get("/audit"))
        new_site_page = show("GET /sites/new", client.get("/sites/new"))
        assert "192.168.1.5 (api01)" in new_site_page and "localhost (this host)" in new_site_page, \
            "the upstream choices must show the address and the alias, not a made-up label"

        form = {"names": "%s\n%s" % (NEW_SITE, EXTRA_NAME), "upstream_host": "localhost",
                "port": "8080", "max_body": "64m"}
        confirm = show("POST /sites/new (confirm)", client.post("/sites/new", data=form))
        assert '<pre class="file">' in confirm, "the confirm step must show the file to be written"
        assert "# managed-by: nginx-add-proxy" in confirm
        assert "server_name %s %s;" % (NEW_SITE, EXTRA_NAME) in confirm, \
            "the confirm step must show the real server_name line"
        assert "Proceed to Preview" in confirm
        print("    first click renders the vhost text and queues nothing")

        # a name with no acme-dns registration must come back as a step the user has to take
        demo = {"names": "demo.planckly.com", "upstream_host": "localhost", "port": "8080",
                "max_body": "64m"}
        client.post("/sites/new", data=demo)
        blocked = client.post("/sites/new", data={**demo, "confirmed": "1"})
        blocked_group = blocked.headers["location"].rsplit("/", 1)[-1]
        blocked_page = ""
        for _ in range(30):
            time.sleep(1)
            blocked_page = client.get("/changes/%s" % blocked_group).text
            if "cannot be started" in blocked_page or "Stopped at the step" in blocked_page:
                break
        assert 'class="step user' in blocked_page, \
            "the DNS step must be marked with the user icon, not a label"
        assert 'title="Your step: the console cannot do this one"' in blocked_page
        assert "_acme-challenge.demo.planckly.com" in blocked_page, \
            "the record to create must be spelled out"
        assert "nginx-add-proxy prepare" not in blocked_page, \
            "the page must not hand out CLI commands any more"
        print("    an unregistered name is a user step: the record, and a Register button")

        # …and the browser can do the registration itself, without the CLI
        assert 'action="/register"' in blocked_page and "Register 1 name for me" in blocked_page, \
            "an unregistered name must offer the register flow"
        register_page = show("GET /register?names=demo.planckly.com",
                             client.get("/register", params={"names": "demo.planckly.com"}))
        assert "demo.planckly.com" in register_page and 'name="totp"' in register_page
        started = client.post("/register", data={"names": "demo.planckly.com", "totp": code()})
        show("POST /register (preview)", started, expect=303)
        register_group = started.headers["location"].rsplit("/", 1)[-1]
        register_preview = ""
        for _ in range(30):
            time.sleep(1)
            register_preview = client.get("/changes/%s" % register_group).text
            if BEGIN_LABEL in register_preview or "Stopped at the step" in register_preview:
                break
        assert BEGIN_LABEL in register_preview, "the register plan is not ready to start"
        assert "Register names" in register_preview
        assert 'data-step="register"' in register_preview and 'data-step="cname"' in \
            register_preview, "the register timeline is missing its steps"
        show("POST register apply",
             client.post("/changes/%s/apply" % register_group, data={"totp": code()}), expect=303)
        for _ in range(40):
            time.sleep(1)
            if "running" not in client.get("/jobs").text:
                break
        registrations = (FAKE / "letsencrypt" / "acme-dns" / "registrations.json").read_text(
            encoding="utf-8")
        assert "demo.planckly.com" in registrations, \
            "the registration was not written by the helper"
        print("    registered demo.planckly.com from the browser; the target is in "
              "registrations.json")

        response = client.post("/sites/new", data={**form, "confirmed": "1"})
        show("POST /sites/new (proceed)", response, expect=303)
        group = response.headers["location"].rsplit("/", 1)[-1]
        print("    preview group", group)

        preview = None
        for _ in range(30):
            time.sleep(1)
            preview = client.get("/changes/%s" % group).text
            if BEGIN_LABEL in preview or "cannot be started" in preview:
                break
        ready = BEGIN_LABEL in preview
        print("    plan rendered, %s" % ("ready to begin" if ready else "NOT ready"))
        if not ready:
            print(preview[:1500].encode("ascii", "replace").decode())
            return 1
        # the page says what it is, and what each badge means
        assert "Running on host:" in preview, "the host heading is missing"
        assert "Dry run finished" in preview, "the page must say this was a dry run"
        assert "Job log" in preview, "the job log link must say what it is"
        assert 'class="timeline"' in preview, "the plan has no timeline"
        assert preview.count('class="step ') == 6, \
            "expected six steps for one host, found %d" % preview.count('class="step ')
        for key in ("prereqs", "cert", "vhost", "test", "reload", "probe"):
            assert 'data-step="%s"' % key in preview, "the timeline lost the %s step" % key
        assert 'data-step="prereqs"' in preview, "the DNS step is missing"
        assert 'title="Done"' in preview and 'class="step-mark done"' in preview, \
            "a finished step must carry the tick and its tooltip"
        assert "Add the DNS record" in preview and "Reload nginx" in preview
        assert 'id="begin-process"' in preview, "no Begin Process dialog"
        assert 'id="begin-process" open' in show(
            "GET /changes/%s?begin=1" % group, client.get("/changes/%s" % group,
                                                         params={"begin": "1"})), \
            "?begin=1 must open the dialog server-side"
        show("GET /static/js/preview.js", client.get("/static/js/preview.js"))
        print("    plan: host heading, six marked steps, Begin Process dialog, job log link")

        response = client.post("/changes/%s/apply" % group, data={"totp": code()})
        show("POST apply (with TOTP)", response, expect=303)
        run_group = response.headers["location"].rsplit("/", 1)[-1]

        for _ in range(40):
            time.sleep(1)
            jobs = client.get("/jobs").text
            if "succeeded" in jobs and "running" not in jobs and "queued" not in jobs:
                break
        print("    jobs page after apply: %s" %
              ("contains succeeded" if "succeeded" in jobs else "no success yet"))
        run_page = show("GET /changes/%s" % run_group, client.get("/changes/%s" % run_group))
        assert "Finished. These are the commands that ran" in run_page, \
            "the run page must say that this was the real run"
        assert 'class="step-mark done"' in run_page, "finished steps must show the tick"
        assert 'data-step="test"' in run_page
        print("    the run page shows what each step ran, with ticks")

        sites = ""
        for _ in range(30):
            time.sleep(1)
            sites = client.get("/").text
            if NEW_SITE in sites:
                break
        assert NEW_SITE in sites, "the new site never appeared on the overview"
        print("    new site is listed on the overview (snapshot refreshed after the apply)")

        # add a second server block to the site we just created, then extend that block
        block_form = {"names": BLOCK_SITE, "upstream_host": "localhost", "port": "9090",
                      "max_body": "32m"}
        block_confirm = client.post("/sites/%s/blocks" % NEW_SITE, data=block_form).text
        assert "# block: %s" % BLOCK_SITE in block_confirm, \
            "the confirm step must show the block that will be appended"
        response = client.post("/sites/%s/blocks" % NEW_SITE,
                               data={**block_form, "confirmed": "1"})
        show("POST add a server block (proceed)", response, expect=303)
        group_block = response.headers["location"].rsplit("/", 1)[-1]
        for _ in range(30):
            time.sleep(1)
            page = client.get("/changes/%s" % group_block).text
            if BEGIN_LABEL in page or "cannot be started" in page:
                break
        print("    add-block preview: %s" % ("ready" if BEGIN_LABEL in page else "blocked"))
        response = client.post("/changes/%s/apply" % group_block, data={"totp": code()})
        show("POST add-block apply", response, expect=303)
        for _ in range(40):
            time.sleep(1)
            if "running" not in client.get("/jobs").text:
                break
        page = client.get("/sites/%s" % NEW_SITE).text
        assert BLOCK_SITE in page, "the new block is not on the site page"
        print("    second block is on the site page")

        names_form = {"names": "api.planckly.com", "block": NEW_SITE}
        names_confirm = client.post("/sites/%s/add-names" % NEW_SITE, data=names_form).text
        assert "No new block, no new file" in names_confirm, \
            "the add-names confirm step does not say what changes"
        response = client.post("/sites/%s/add-names" % NEW_SITE,
                               data={**names_form, "confirmed": "1"})
        show("POST add-names (proceed)", response, expect=303)
        group2 = response.headers["location"].rsplit("/", 1)[-1]
        for _ in range(30):
            time.sleep(1)
            page = client.get("/changes/%s" % group2).text
            if BEGIN_LABEL in page or "cannot be started" in page:
                break
        print("    add-names preview: %s" % ("ready" if BEGIN_LABEL in page else "blocked"))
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
