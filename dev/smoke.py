"""Walk the whole product against the dev server and print what happened.

    .venv\\Scripts\\python.exe dev/smoke.py        (the server must already be running)

It signs in, reads the pages, previews a new site, applies it with a live TOTP code,
then adds a second name to the site it just created. Nothing is stubbed at the HTTP
layer: this is the same code path a browser takes.
"""
from __future__ import annotations

import json
import os
import pathlib
import sys
import time

import httpx
import pyotp

BASE = os.environ.get("NC_SMOKE_BASE", "http://127.0.0.1:9100")
PASSWORD = "dev-password-123"
TOTP_SECRET = "JBSWY3DPEHPK3PXP"

NEW_SITE = "app.planckly.com"
EXTRA_NAME = "www.app.planckly.com"
BLOCK_SITE = "shop.app.planckly.com"
FAKE = pathlib.Path(__file__).resolve().parent / "fake-root"
# The one button that starts everything; asserted by name in the review-page checks.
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
    for name in (NEW_SITE, EXTRA_NAME, "demo.planckly.com", "fixme.planckly.com",
                 "loyalty.game.planckly.com"):
        for suffix in ("", ".conf"):
            for folder in ("sites-available", "sites-enabled"):
                path = fake / "nginx" / folder / (name + suffix)
                if path.exists() or path.is_symlink():
                    path.unlink()
    for gone in (NEW_SITE, "demo.planckly.com", "fixme.planckly.com"):
        shutil.rmtree(fake / "letsencrypt" / "renewal" / gone, ignore_errors=True)
        shutil.rmtree(fake / "letsencrypt" / "live" / gone, ignore_errors=True)
    # the walk registers these names through the console; put them back to "not registered" so the
    # Register button has something to do on the next run
    reg = fake / "letsencrypt" / "acme-dns" / "registrations.json"
    if reg.is_file():
        data = json.loads(reg.read_text(encoding="utf-8") or "{}")
        changed = False
        for name in ("demo.planckly.com", "fixme.planckly.com"):
            if data.pop(name, None) is not None:
                changed = True
        if changed:
            reg.write_text(json.dumps(data, indent=2), encoding="utf-8")
    # the walk lifts planckly's http-level map into conf.d; put both back, or the next run starts
    # with nothing to lift (and its block cards no longer say `needs lift`)
    shared = fake / "nginx" / "conf.d" / "nginx-console-shared.conf"
    if shared.is_file():
        shared.unlink()
    site = fake / "nginx" / "sites-available" / "planckly"
    if site.is_file():
        import devserver

        site.write_text(devserver.PLANCKLY.replace("/etc/letsencrypt",
                                                   str(fake / "letsencrypt")), encoding="utf-8")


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
        # The first inventory snapshot is what fills the host table and the site cards; a fresh
        # database has none yet, so wait for it rather than racing the job loop.
        home = ""
        for _ in range(300):
            home = client.get("/").text
            if "bulk.planckly.com" in home and '<table class="hosts">' in home:
                break
            time.sleep(0.2)
        else:
            print(home[:1500].encode("ascii", "replace").decode())
            raise AssertionError("the overview never loaded the first inventory")
        assert "Sites" in home and "Domains" in home, "the overview must carry both sections"
        assert "filter sites" in home and "filter domains" in home, "the overview needs both filters"

        # hosts: a table with real columns, and a help dialog that explains the roster
        assert '<table class="hosts">' in home, "the hosts section is not a table"
        for column in ("<th>host</th>", "<th>nginx</th>", "<th>sites</th>", "<th>certificates</th>",
                       "<th>next expiry</th>", "<th>shared conf.d</th>", "<th>queue</th>",
                       "<th>last seen</th>"):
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
        print("    hosts: table with 8 columns, the lifted conf.d file, queue and expiry")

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
        assert "Configuration" not in detail, "the configuration card was removed"
        assert detail.index("Blocks") < detail.index("File contents"), \
            "the file view must come after the blocks"
        assert 'class="crumbs"' in detail and 'href="/"' in detail, "no breadcrumb trail"
        assert 'class="blockcard sitecard"' in home, "the overview lost its site grid"
        assert 'href="/sites/planckly"' in home, "a hand-written site must be reachable"
        assert 'class="warnicon"' in home, "a .conf site needs the rename warning"
        assert 'class="tag warn">hand-written' not in home, \
            "a hand-written site must show that tag once, not again as an amber flag"
        assert "nginx-rename-site --apply" in home, "the rename dialog must carry the command"
        hand = show("GET /sites/planckly", client.get("/sites/planckly"))
        assert "hand-written" in hand and 'class="blockcard' in hand, \
            "a hand-written site needs its block cards"
        assert 'data-dialog="add-names-1"' not in hand, \
            "a hand-written file must not offer edits"
        assert 'class="tag">shared certificate' not in hand, \
            "a hand-written block must not carry the managed 'shared certificate' tag"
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

        def begin(path, data):
            """The review page, then Begin Process — which starts the dry run *and* the run."""
            review = show("POST %s (review)" % path, client.post(path, data=data))
            assert "Begin Process" in review, "the review page must offer Begin Process"
            form_data = {**data, "confirmed": "1"}
            if 'name="totp"' in review:
                # Only ask for a code when the page asks for one: inside the 20-minute window
                # Begin Process needs none, and sending one used to burn the code for nothing.
                form_data["totp"] = code()
            started = client.post(path, data=form_data)
            if started.status_code == 403:
                # A code is single-use per 30-second window; wait for the next one and retry.
                time.sleep(30 - time.time() % 30 + 0.5)
                started = client.post(path, data={**form_data, "totp": code()})
            show("POST %s (begin)" % path, started, expect=303)
            return review, started.headers["location"].rsplit("/", 1)[-1]

        def wait_for_run(group_id, want="followed automatically", timeout=120):
            """Condition polling, not a fixed sleep: the page is re-read every 0.2 s.

            A run that has already stopped cannot reach `want`, so fail at once with the reason
            instead of waiting out the deadline (VERIFY C).
            """
            deadline = time.time() + timeout
            page = ""
            while time.time() < deadline:
                time.sleep(0.2)
                page = client.get("/changes/%s" % group_id).text
                if want in page:
                    return page
                stopped = ("was cancelled", "stopped at the step", "did not start")
                if want == "followed automatically" and any(marker in page for marker in stopped):
                    print(page[:1500].encode("ascii", "replace").decode())
                    raise AssertionError("the run stopped instead of continuing (%s)" % want)
            print(page[:1500].encode("ascii", "replace").decode())
            raise AssertionError("the run page never said %r" % want)

        form = {"names": "%s\n%s" % (NEW_SITE, EXTRA_NAME), "upstream_host": "localhost",
                "port": "8080", "max_body": "64m"}
        review, group = begin("/sites/new", form)
        assert 'class="diff"' in review, "the review must show the file as a diff"
        assert 'class="add"' in review, "a new file is all additions, shown in green"
        assert "# managed-by: nginx-add-proxy" in review
        assert "server_name %s %s;" % (NEW_SITE, EXTRA_NAME) in review, \
            "the review must show the real server_name line"
        assert "Running on host:" in review, "the review must say where it runs"
        assert review.count('class="step ') == 6, \
            "the review must list six steps, found %d" % review.count('class="step ')
        assert 'class="step-mark number"' in review, "a step that has not run shows its number"
        assert 'name="totp"' in review or "Inside the 20-minute window" in review, \
            "Begin Process must ask for a code, or say the window is open"
        assert 'id="begin-submit"' in review and "/static/js/otp.js" in review, \
            "the Begin button must be gated on the code"
        assert 'class="hint otp-note"' in review, \
            "the code field needs its explanation for a value that is not a code"
        print("    review: the diff, six pending steps, Begin Process with a code")

        # a host with a job in flight says so: the heading carries a spinner
        first_look = client.get("/changes/%s" % group).text
        assert 'class="spinner"' in first_look or "followed automatically" in first_look, \
            "a host whose job is running must show that something is happening"

        run_page = wait_for_run(group)
        assert "followed automatically" in run_page, "the real run did not follow the dry run"
        assert 'class="step-mark done"' in run_page, "finished steps must show the tick"

        assert "Job log" in run_page, "the job log link must say what it is"
        assert run_page.count('class="step ') == 6, "the run page lost a step"
        for key in ("prereqs", "cert", "vhost", "test", "reload", "probe"):
            assert 'data-step="%s"' % key in run_page, "the timeline lost the %s step" % key
        show("GET /static/js/preview.js", client.get("/static/js/preview.js"))
        print("    one click ran both: the dry run passed and the real run followed")

        # a name with no acme-dns registration must stop the chain at the step the user owns
        demo = {"names": "demo.planckly.com", "upstream_host": "localhost", "port": "8080",
                "max_body": "64m"}
        _, blocked_group = begin("/sites/new", demo)
        blocked_page = wait_for_run(blocked_group, want="was cancelled", timeout=90)
        assert "The real run was cancelled" in blocked_page, \
            "a failed dry run must cancel the real run"
        assert 'class="step user' in blocked_page, \
            "the DNS step must be marked with the user icon, not a label"
        assert 'title="Your step: the console cannot do this one"' in blocked_page
        assert "demo.planckly.com" in blocked_page, "the step must name the domain"
        assert 'class="grid step-table"' in blocked_page, "the DNS step must be a table"
        assert "acme-dns registration" in blocked_page, \
            "the column must say which registration it means"
        assert "not registered" in blocked_page and "no DNS entry found" in blocked_page
        assert "not found (no registration)" not in blocked_page, "the old wording is confusing"
        assert "_acme-challenge.demo.planckly.com" not in blocked_page, \
            "there is no record to create until the name is registered — Register comes first"
        assert "nginx-add-proxy prepare" not in blocked_page, \
            "the page must not hand out CLI commands any more"
        assert 'action="/changes/%s/register"' % blocked_group in blocked_page, \
            "the DNS step must offer Register inline"
        assert 'action="/changes/%s/recheck"' % blocked_group not in blocked_page, \
            "Done must not be offered before the name is registered"
        assert "Register 1 name for me" in blocked_page
        print("    a failed dry run cancels the run and hands the DNS step to the operator")

        # Register inline. The dev harness answers the CNAME from the registration the helper just
        # wrote, so the chain now carries on by itself — all the way to the vhost on disk.
        started = client.post("/changes/%s/register" % blocked_group, data={"totp": code()})
        show("POST register (inline)", started, expect=303)
        after_group = started.headers["location"].rsplit("/", 1)[-1]
        assert after_group == blocked_group, \
            "a re-check must stay on the same page, not start a second one"
        after = wait_for_run(after_group, want="followed automatically", timeout=120)
        assert "followed automatically" in after, "Register must be enough to get the change through"
        registrations = (FAKE / "letsencrypt" / "acme-dns" / "registrations.json").read_text(
            encoding="utf-8")
        assert "demo.planckly.com" in registrations, \
            "the registration was not written by the helper"
        # named without .conf: the Debian convention this helper follows
        site_file = FAKE / "nginx" / "sites-available" / "demo.planckly.com"
        for _ in range(150):
            if site_file.exists():
                break
            time.sleep(0.2)
        assert site_file.exists(), "the vhost the run should have written is not there"
        assert "server_name demo.planckly.com;" in site_file.read_text(encoding="utf-8")
        assert 'class="step-mark done"' in after
        assert 'http-equiv="refresh" content="2; url=/sites/demo.planckly.com"' in after, \
            "a finished change must take the operator to the site page"
        print("    registered demo.planckly.com: same page, chain ran, then the site page")

        # A record pointing somewhere else still stops it, and Done is the way through: this is the
        # operator loop, exercised end to end in the harness.
        fixme = "fixme.planckly.com"
        target = "fixme-planckly-com.auth.acme-dns.io"
        registered_path = FAKE / "letsencrypt" / "acme-dns" / "registrations.json"
        data = json.loads(registered_path.read_text(encoding="utf-8"))
        data[fixme] = {"fulldomain": target, "username": "dev", "password": "dev",
                       "subdomain": "fixme"}
        registered_path.write_text(json.dumps(data, indent=2), encoding="utf-8")
        cname_path = FAKE / "cname.json"
        cnames = json.loads(cname_path.read_text(encoding="utf-8"))
        cnames[fixme] = "wrong.auth.acme-dns.io"
        cname_path.write_text(json.dumps(cnames), encoding="utf-8")

        _, stuck_group = begin("/sites/new", {"names": fixme, "upstream_host": "localhost",
                                             "port": "8080", "max_body": "64m"})
        stuck = wait_for_run(stuck_group, want="was cancelled", timeout=90)
        assert "no DNS entry found" in stuck, "a wrong record must show as a missing entry"
        assert "data-copy" in stuck, "the record to create must be offered, with its Copy button"
        assert 'action="/changes/%s/recheck"' % stuck_group in stuck, \
            "Done must be offered once the registration exists"
        assert 'action="/changes/%s/register"' % stuck_group not in stuck, \
            "Register must not be offered for an already registered name"

        cnames[fixme] = target      # "create the record"
        cname_path.write_text(json.dumps(cnames), encoding="utf-8")
        done = client.post("/changes/%s/recheck" % stuck_group, data={"totp": code()})
        show("POST done (recheck)", done, expect=303)
        fixed_group = done.headers["location"].rsplit("/", 1)[-1]
        fixed = wait_for_run(fixed_group, want="followed automatically", timeout=120)
        assert "followed automatically" in fixed, "Done did not get the change through"
        fixme_file = FAKE / "nginx" / "sites-available" / fixme
        for _ in range(150):
            if fixme_file.exists():
                break
            time.sleep(0.2)
        assert fixme_file.exists(), "Done did not write the vhost"
        print("    a wrong record blocks, Done after fixing it carries the change through")

        sites = ""
        for _ in range(300):
            time.sleep(0.2)
            sites = client.get("/").text
            if NEW_SITE in sites:
                break
        assert NEW_SITE in sites, "the new site never appeared on the overview"
        print("    new site is listed on the overview (snapshot refreshed after the apply)")

        # add a second server block to the site we just created, then extend that block
        block_form = {"names": BLOCK_SITE, "upstream_host": "localhost", "port": "9090",
                      "max_body": "32m"}
        block_review, group_block = begin("/sites/%s/blocks" % NEW_SITE, block_form)
        assert "# block: %s" % BLOCK_SITE in block_review, \
            "the review must show the block that will be appended"
        block_run = wait_for_run(group_block, timeout=90)
        assert "followed automatically" in block_run, "the block was never written"
        page = client.get("/sites/%s" % NEW_SITE).text
        assert BLOCK_SITE in page, "the new block is not on the site page"
        print("    second block is on the site page")

        names_form = {"names": "api.planckly.com", "block": NEW_SITE}
        names_review, group2 = begin("/sites/%s/add-names" % NEW_SITE, names_form)
        assert "No new block" in names_review or "the file after this change" in names_review, \
            "the review must describe the change to the file"
        assert 'class="diff"' in names_review, "the review must show a diff, not a wall of config"
        assert 'class="add"' in names_review and "api.planckly.com" in names_review, \
            "the diff must show the added name in green"
        names_run = wait_for_run(group2, timeout=90)
        assert "followed automatically" in names_run, "the added name was never applied"
        orders = []
        page = ""
        for _ in range(300):
            page = client.get("/sites/%s" % NEW_SITE).text
            table = page[page.find("<h2>Domains"):]
            orders = _re.findall(r'<td class="mono">([^<]+)</td>', table)
            if "api.planckly.com" in page and "api.planckly.com" not in orders:
                break
            time.sleep(0.2)
        # The top table is the attention list now: a name that is covered and in date is not on it,
        # and it appears on the block card instead.
        assert "api.planckly.com" not in orders, \
            "a covered name must not be in the attention list"
        assert "api.planckly.com" in page, "it must be on the block card that owns it"
        print("    add-names ran through the one-click chain; the covered name left the attention list")

        # lift the file's http-level directives first: the blocks use them, so they cannot move
        # with a block, and nginx will not accept a copy in the new file
        site_page = show("GET /sites/planckly (block cards)", client.get("/sites/planckly"))
        assert "on dev" in site_page and "dev, dev" not in site_page, \
            "the hosts a block is on must be listed once each"
        assert 'class="tag">shared certificate' not in site_page, \
            "sharing is shown on the certificate, not in the block header"
        assert "name(s) not covered" not in site_page, "the site header must not carry that flag"
        assert 'class="blockcard perfect' in site_page, \
            "a block whose certificate covers every name gets the green outline"
        assert "<th>kind</th>" not in site_page, "the routes table lost its KIND column"
        assert "Configuration" not in site_page, "the configuration card is gone"
        assert 'class="chip ok"' in site_page, "a covered name needs its shield"
        assert 'class="chip bad"' not in site_page, \
            "the dev file has one name per block, all covered"
        assert "upstream localhost:" not in site_page, "the dangling upstream line is back"
        assert "maplink" in site_page, "a proxied target needs its mapping tooltip"
        assert "Shared directives" in site_page, "the site page must offer to lift them"
        assert "map $connection_upgrade" in site_page, "the panel must name what it would lift"
        assert "nothing lifted" in site_page, "before the lift, the page must say the file is absent"
        assert "still in this file" in site_page, "and that the site file still defines them"
        assert "needs lift" in site_page, \
            "a block that uses a file-level directive must warn before the move is attempted"
        assert "button primary disabled" in site_page, \
            "and its Move dialog must not offer a move that would fail"
        lifted = client.post("/sites/planckly/lift-shared", data={"confirmed": "1", "totp": code()})
        show("POST lift-shared", lifted, expect=303)
        lift_group = lifted.headers["location"].rsplit("/", 1)[-1]
        lift_page = wait_for_run(lift_group, want="followed automatically", timeout=90)
        assert "Lift the shared directives" in lift_page, "the plan must name the step"
        shared_conf = FAKE / "nginx" / "conf.d" / "nginx-console-shared.conf"
        assert shared_conf.exists(), "the directives were not lifted"
        shared_text = shared_conf.read_text(encoding="utf-8")
        assert "map $http_upgrade $connection_upgrade {" in shared_text
        planckly_text = (FAKE / "nginx" / "sites-available" / "planckly").read_text(encoding="utf-8")
        assert "map $http_upgrade" not in planckly_text, "it must leave the site file"
        assert "proxy_set_header Connection $connection_upgrade;" in planckly_text, \
            "the block keeps using it — that is the point of lifting"
        assert "server {" in planckly_text, "the blocks must be left alone"
        # the lift has to be visible afterwards: the panel used to disappear, which made "I
        # already lifted it" impossible to check from the console. The apply triggers its own
        # inventory, so wait for that snapshot instead of racing it.
        for _ in range(300):
            site_page = client.get("/sites/planckly").text
            if "nothing lifted" not in site_page:
                break
            time.sleep(0.2)
        site_page = show("GET /sites/planckly (after the lift)", client.get("/sites/planckly"))
        assert "lifted" in site_page, "the page must show that the lift happened"
        assert "nginx-console-shared.conf" in site_page, "with the file it wrote"
        assert "map $http_upgrade $connection_upgrade {" in site_page, \
            "and the file's own text, so it can be checked against the host"
        assert "nothing lifted" not in site_page, "one line per host, and the file is there on dev"
        assert "needs lift" not in site_page, \
            "with the directive at http level the move is no longer refused"
        print("    lifted the map into conf.d once; the blocks were untouched")

        # extract a block out of the hand-written `planckly` file: it must move byte for byte,
        # become managed, and leave the old file valid
        site_page = show("GET /sites/planckly", client.get("/sites/planckly"))
        assert 'action="/sites/planckly/extract-block"' in site_page, \
            "every block must offer to move into its own file"
        assert "Move To Its Own File" in site_page, "the button must be title case"
        extract = client.post("/sites/planckly/extract-block",
                              data={"block": "loyalty.game.planckly.com"})
        show("POST extract-block (review)", extract, expect=200)
        assert "Move block loyalty.game.planckly.com" in extract.text, \
            "the review page must say which block moves"
        started = client.post("/sites/planckly/extract-block",
                              data={"block": "loyalty.game.planckly.com", "confirmed": "1",
                                    "totp": code()})
        show("POST extract-block (begin)", started, expect=303)
        extract_group = started.headers["location"].rsplit("/", 1)[-1]
        moved = wait_for_run(extract_group, want="followed automatically", timeout=120)
        assert "Move the block into its own file" in moved, "the plan must name the step"
        new_file = FAKE / "nginx" / "sites-available" / "loyalty.game.planckly.com"
        old_file = FAKE / "nginx" / "sites-available" / "planckly"
        assert new_file.exists(), "the block was not moved into its own file"
        new_text = new_file.read_text(encoding="utf-8")
        assert new_text.startswith("# managed-by: nginx-add-proxy\n"), \
            "the extracted file must be managed"
        assert "server_name loyalty.game.planckly.com;" in new_text
        assert "proxy_pass http://127.0.0.1:4173;" in new_text, "the body must survive byte for byte"
        old_text = old_file.read_text(encoding="utf-8")
        assert "loyalty.game.planckly.com" not in old_text, "the block must leave the old file"
        assert "nginx.planckly.com" in old_text, "the other block must stay"
        assert "location /" in old_text, "and so must everything that belongs to the other block"
        print("    extracted loyalty.game.planckly.com into a managed file of its own")

        response = client.post("/logout")
        show("POST /logout", response, expect=303)
        show("GET / after logout", client.get("/"), expect=303)
    print("\nsmoke: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
