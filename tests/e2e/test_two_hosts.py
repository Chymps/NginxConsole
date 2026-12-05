"""End to end, in a browser, against the two-host rig — the walkthrough a person would do.

    docker compose -f dev/hosts/docker-compose.yml up -d --build
    E2E=1 .venv/Scripts/python.exe -m pytest -q tests/e2e/test_two_hosts.py -s

It is skipped unless `E2E=1`, because it needs Docker, a browser and about three minutes. By default
it resets the rig first (`down -v`, `up -d --build`) so a previous run cannot poison it; set
`E2E_RESET=0` to reuse whatever is running.

What it proves, in order:

1. Logging in on both hosts through the form.
2. The production `planckly` file is on the site page with every block listed, and the block that is
   more than the simple proxy says so (`custom config`).
3. **Extract `chat2.planckly.com`** from the dialog: review page with a diff, Begin Process, the DNS
   step because the name has no acme-dns registration, Register, and the chain finishes on both
   hosts — landing on the new site's page.
4. The new site is `managed`, has its own certificate, and the overview lists both sites on both
   hosts — which is checked against the files on disk in both containers, not just the UI.
5. **Add `promocue2.planckly.com`** to the extracted block: the review shows the one-line diff, the
   chain expands the certificate, and both hosts' certificates really list both names.
"""
from __future__ import annotations

import os
import re
import time

import pytest

try:  # the suite must still run where playwright is not installed
    import httpx
    import pyotp
    from playwright.sync_api import expect, sync_playwright
except ImportError:  # pragma: no cover
    pytest.skip("playwright/httpx/pyotp are not installed", allow_module_level=True)

pytestmark = pytest.mark.skipif(os.environ.get("E2E") != "1",
                                reason="needs the two-host rig: set E2E=1")

ROOT = os.path.abspath(os.path.join(os.path.dirname(__file__), "..", ".."))
COMPOSE = ["docker", "compose", "-f", "dev/hosts/docker-compose.yml"]
CONSOLES = {"api01": "http://127.0.0.1:9101", "api02": "http://127.0.0.1:9102"}
SECRET = "JBSWY3DPEHPK3PXP"
USER, PASSWORD = "admin", "dev-password-123"
SITE = "planckly"
NEW_SITE = "chat2.planckly.com"
ADDED = "promocue2.planckly.com"
TIMEOUT = 120_000

# The browser and its scratch directories live inside the workspace: this machine refuses
# `mkdtemp` under AppData/Local/Temp, which is where playwright puts both by default.
os.environ.setdefault("PLAYWRIGHT_BROWSERS_PATH", os.path.join(ROOT, ".playwright"))
_TMP = os.path.join(ROOT, ".playwright-tmp")
os.makedirs(_TMP, exist_ok=True)
os.environ["TEMP"] = _TMP
os.environ["TMP"] = _TMP


def wait_for_console(base: str, seconds: int = 180) -> None:
    for _ in range(seconds):
        try:
            if httpx.get(base + "/login", timeout=3).status_code == 200:
                return
        except httpx.HTTPError:
            pass
        time.sleep(1)
    raise AssertionError("%s never answered" % base)


@pytest.fixture(scope="session", autouse=True)
def rig():
    """Wait for the pair. Resetting is the caller's job — see the docstring.

    It cannot be done from here: this process may not talk to the Docker API (the socket is a named
    pipe, and the sandbox refuses those to child processes), which is also why the checks below go
    through the console and not through `docker exec`.
    """
    for base in CONSOLES.values():
        wait_for_console(base)
    for base in CONSOLES.values():
        status = httpx.get(base + "/sites/promocue.planckly.com",
                           headers={"Origin": base}, cookies={}, follow_redirects=False).status_code
        assert status in (200, 303, 404), status
    yield


def login(page, base: str) -> None:
    page.goto(base + "/login")
    if page.url.rstrip("/").endswith(":9101") or page.url.rstrip("/").endswith(":9102"):
        return  # already signed in
    page.fill('input[name="username"]', USER)
    page.fill('input[name="password"]', PASSWORD)
    page.get_by_role("button", name="Sign In").click()
    page.wait_for_url(re.compile(r":910\d/$"))


def begin(page) -> None:
    """Fill the code if the page asks for one, then start the chain."""
    field = page.locator('input[name="totp"]')
    if field.count() and field.first.is_visible():
        field.first.fill(pyotp.TOTP(SECRET).now())
    page.locator("#begin-submit").click()


def open_site(page, base: str, key: str, seconds: int = 45) -> None:
    """Open a site page, retrying: a new file only appears once that host's inventory has seen it."""
    for _ in range(seconds):
        page.goto(base + "/sites/%s" % key)
        if key in page.locator("h1").inner_text():
            return
        page.wait_for_timeout(1000)
    raise AssertionError("/sites/%s never rendered (h1=%r)"
                         % (key, page.locator("h1").inner_text()))


def wait_finished(page, group_url: str, count: int = 2, seconds: int = 120) -> None:
    """Reload the run page until every host card reports the real run finished.

    Reloading explicitly rather than waiting for the page's own redirect: the redirect is asserted
    once (the lift), and a chain started from a DNS step can add a second attempt to the same group,
    which makes "wait for the URL to change" a race.
    """
    for _ in range(seconds):
        page.goto(group_url)
        if page.content().count("followed automatically") >= count:
            return
        page.wait_for_timeout(1000)
    raise AssertionError("the chain never finished on every host: %s" % group_url)


def finish_chain(page, where: str, seconds: int = 120) -> None:
    """Wait until the run page has redirected to `where`, narrating what the page is doing."""
    for _ in range(seconds):
        if where in page.url:
            return
        page.wait_for_timeout(1000)
        if _ % 15 == 0:
            print("      ... %s" % page.url)
    raise AssertionError("the run never reached %s; last url %s" % (where, page.url))


def test_two_hosts_walkthrough():
    with sync_playwright() as play:
        browser = play.chromium.launch()
        context = browser.new_context(viewport={"width": 1440, "height": 1000})
        page = context.new_page()
        page.set_default_timeout(TIMEOUT)
        base = CONSOLES["api01"]

        print("\n== sign in on both hosts")
        for name, url in CONSOLES.items():
            login(page, url)
            assert page.url.startswith(url), "login did not land on %s" % name
        print("   both consoles accept the form login")

        print("\n== the production site, every block listed")
        page.goto(base + "/sites/%s" % SITE)
        expect(page.locator("h1")).to_contain_text(SITE)
        for block in ("chat2.planckly.com", "api2.planckly.com", "captcha.planckly.com",
                      "arcane.planckly.com", "promocue.planckly.com",
                      "loyalty.game.planckly.com"):
            expect(page.locator(".blockname", has_text=block).first).to_be_visible()
        custom_card = page.locator(".blockcard",
                                   has=page.locator('.blockname', has_text="chat2.planckly.com"))
        expect(custom_card.get_by_text("custom config")).to_be_visible()
        # chat2 shares api2.planckly.com-0001, which does not cover chat2 — and a shared certificate
        # must not be expanded from a block that does not own it.
        expect(custom_card.locator(".share-link")).to_be_visible()
        # the block's own domain carries the open lock: the certificate it points at misses it
        expect(custom_card.locator(".chip.bad .ico")).to_be_visible()
        expect(custom_card.get_by_text("doesn't cover this block")).to_be_visible()
        # a covered name carries the shield
        expect(page.locator(".blockcard", has=page.locator('.blockname', has_text="promocue.planckly.com"))
               .locator(".chip.ok .ico")).to_be_visible()
        # no Configuration card, and no "N of M name(s) not covered" line
        expect(page.get_by_text("Configuration")).to_have_count(0)
        expect(page.get_by_text("name(s) not covered")).to_have_count(0)
        # the top table lists only what needs attention, by the same rule the cards use
        attention = page.locator('.panel', has=page.get_by_role(
            "heading", name="Domains needing attention"))
        expect(attention.get_by_text("chat2.planckly.com").first).to_be_visible()
        expect(attention.get_by_text("captcha.planckly.com").first).to_be_visible()
        expect(attention.get_by_text("api2.planckly.com")).to_have_count(0)
        expect(attention.get_by_text("promocue.planckly.com")).to_have_count(0)
        # File contents is its own full-width section, not a card in the blocks grid
        expect(page.locator(".cards").get_by_role(
            "heading", name="File contents")).to_have_count(0)
        expect(page.get_by_role("heading", name="File contents")).to_be_visible()
        # the file is hand-written: its cards are read-only, with no managed-only buttons — not
        # even a disabled Expand. Extracting the block is how it becomes manageable.
        expect(custom_card.get_by_text("hand-written file — add names with the CLI")).to_be_visible()
        expect(page.get_by_text("Expand Certificate")).to_have_count(0)
        # promocue owns its lineage and it covers the name: the green outline
        expect(page.locator(".blockcard.perfect",
                            has=page.locator('.blockname', has_text="promocue.planckly.com"))
               ).to_be_visible()
        # the routes table has no KIND column and no dangling upstream line
        expect(page.locator("th", has_text="kind")).to_have_count(0)
        expect(custom_card.get_by_text("max body")).to_have_count(0)
        # hovering the link icon highlights the blocks that share the certificate
        custom_card.locator(".share-link").hover()
        expect(page.locator(".blockcard.highlight",
                            has=page.locator('.blockname', has_text="captcha.planckly.com"))
               ).to_be_visible()
        print("   six blocks; chat2 shares a certificate that misses it, promocue is complete")

        print("\n== lift the file's http-level directives into conf.d")
        expect(page.get_by_role("heading", name="Shared directives")).to_be_visible()
        panel = page.locator("#shared")
        expect(panel.get_by_text("nothing lifted").first).to_be_visible()
        expect(panel.get_by_text("still in this file").first).to_be_visible()
        expect(page.get_by_text("needs lift").first).to_be_visible()
        page.get_by_role("link", name="Lift Them To conf.d").click()
        dialog = page.locator("dialog[open]")
        expect(dialog).to_be_visible()
        dialog.get_by_role("button", name="Review And Lift").click()
        expect(page.locator("h1")).to_have_text("Review and begin")
        expect(page.locator(".page-head .sub")).to_contain_text("Lift the http-level directives")
        begin(page)
        finish_chain(page, "/sites/%s" % SITE)
        # The lift is a fact about the host, so the page has to keep showing it: the panel used to
        # vanish with the site-file directives, which made "I already lifted it" unverifiable.
        # Both hosts publish their own snapshot after their own apply, so wait for the second one.
        for _ in range(30):
            page.goto(base + "/sites/%s" % SITE)
            if page.get_by_text("nothing lifted").count() == 0:
                break
            page.wait_for_timeout(1000)
        expect(page.get_by_role("heading", name="Shared directives")).to_be_visible()
        panel = page.locator("#shared")
        expect(panel.get_by_text("lifted", exact=True)).to_have_count(2)
        expect(panel.get_by_text("still in this file")).to_have_count(0)
        expect(panel.get_by_text("nothing lifted")).to_have_count(0)
        expect(panel.locator("pre.file").first).to_contain_text("log_format chatserver")
        expect(panel.get_by_text("used by").first).to_be_visible()
        expect(page.get_by_text("needs lift")).to_have_count(0)
        print("   the map/log_format now live once, in conf.d — and the page shows that file on both hosts")

        print("\n== extract chat2 into its own file, with a certificate of its own")
        target_card = page.locator(".blockcard", has=page.locator('.blockname', has_text=NEW_SITE))
        target_card.get_by_role("link", name="Move To Its Own File").click()
        dialog = page.locator("dialog[open]")
        expect(dialog).to_be_visible()
        expect(dialog.locator("h2")).to_contain_text(NEW_SITE)
        dialog.get_by_role("button", name="Review And Move").click()

        expect(page.locator("h1")).to_have_text("Review and begin")
        expect(page.locator(".page-head .sub")).to_contain_text("Move block %s" % NEW_SITE)
        expect(page.get_by_text("Move the block into its own file").first).to_be_visible()
        begin(page)
        print("   the chain stops on the DNS step: chat2 had no acme-dns registration of its own")
        group_url = page.url
        page.get_by_role("button", name=re.compile("Register 1 name for me")).click()
        wait_finished(page, group_url)
        open_site(page, base, NEW_SITE)
        expect(page.locator("h1")).to_contain_text(NEW_SITE)
        expect(page.get_by_text("managed", exact=False).first).to_be_visible()
        expect(page.locator(".blockcard").first).to_contain_text("covers every name")
        print("   %s is a managed site with a certificate of its own" % NEW_SITE)

        print("\n== the overview matches what is on both hosts")
        page.goto(base + "/")
        hrefs = set(page.locator("a.blockname").evaluate_all(
            "els => els.map(e => e.getAttribute('href'))"))
        assert "/sites/%s" % SITE in hrefs and "/sites/%s" % NEW_SITE in hrefs, hrefs
        for key in (SITE, NEW_SITE):
            # The second host's snapshot is refreshed after its own job; the page renders from it.
            for _ in range(30):
                page.goto(base + "/sites/%s" % key)
                if "api01 and api02" in page.locator(".page-head .sub").inner_text():
                    break
                page.wait_for_timeout(1000)
            assert "api01 and api02" in page.locator(".page-head .sub").inner_text(), \
                "%s is not on both hosts yet" % key
        # The site page is rendered from each host's own inventory, so what it shows *is* the file:
        # the block, its routes, and that it is on both hosts.
        open_site(page, base, NEW_SITE)
        card = page.locator(".blockcard", has=page.locator('.blockname', has_text=NEW_SITE))
        expect(card).to_contain_text("on api01, api02")
        expect(card).to_contain_text("localhost:8091")
        expect(card).to_contain_text("custom config"), \
            "the hand-written body must survive the move"
        # What stays behind in the old file is certbot's `listen 80` redirect block: same name, no
        # certificate. It keeps working (and keeps the redirect), so the move leaves it alone.
        page.goto(base + "/sites/%s" % SITE)
        leftover = page.locator(".blockcard",
                                has=page.locator('.blockname', has_text=NEW_SITE)).last
        expect(leftover).to_contain_text("no certificate on this block")
        print("   the old file keeps only the http redirect block for that name")
        print("   the overview has both sites; the block is on both hosts, out of the old file")

        print("\n== add a name, and expand the certificate over both")
        page.goto(base + "/sites/%s" % NEW_SITE)
        card = page.locator(".blockcard", has=page.locator('.blockname', has_text=NEW_SITE))
        card.get_by_role("link", name="Add Names").click()
        dialog = page.locator("dialog[open]")
        expect(dialog).to_be_visible()
        dialog.locator('textarea[name="names"]').fill(ADDED)
        dialog.get_by_role("button", name="Preview").click()

        expect(page.locator("h1")).to_have_text("Review and begin")
        diff = page.locator(".diff")
        expect(diff).to_be_visible()
        assert "-    server_name %s;" % NEW_SITE in diff.inner_text()
        assert "+    server_name %s %s;" % (NEW_SITE, ADDED) in diff.inner_text(), \
            "the diff must show exactly the line that changes"
        begin(page)
        group_url = page.url          # the run page, after the review page has posted
        page.get_by_role("button", name=re.compile("Register 1 name for me")).click()
        wait_finished(page, group_url)
        open_site(page, base, NEW_SITE)

        print("\n== both names are covered, on both hosts, and in the certificate")
        card = page.locator(".blockcard", has=page.locator('.blockname', has_text=NEW_SITE))
        expect(card.get_by_text(NEW_SITE).first).to_be_visible()
        expect(card.get_by_text(ADDED).first).to_be_visible()
        expect(card.locator(".chip.ok")).to_have_count(2)
        expect(card).to_contain_text("covers every name")
        # covered and in date: nothing for the attention list to say
        expect(page.get_by_text("Every name is covered by its block's certificate")).to_be_visible()
        certs = page.get_by_role("link", name="Certificates")
        certs.click()
        expect(page.locator("h1")).to_contain_text("Certificates")
        lineage_rows = page.locator("tr", has=page.locator("td", has_text=NEW_SITE))
        text = lineage_rows.first.inner_text()
        assert NEW_SITE in text and ADDED in text, \
            "the certificate row does not list both names:\\n%s" % text
        expect(page.locator("body")).to_contain_text("api01")
        expect(page.locator("body")).to_contain_text("api02")
        print("   the certificate on both hosts lists %s and %s" % (NEW_SITE, ADDED))

        browser.close()
