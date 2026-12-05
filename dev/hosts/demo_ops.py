"""Walk the operations on the one-site rig: planckly, hand-written, thirteen server blocks.

    docker compose -f dev/hosts/docker-compose.yml down -v
    docker compose -f dev/hosts/docker-compose.yml up -d
    .venv/Scripts/python.exe dev/hosts/demo_ops.py

It resets nothing itself; run the two compose lines first for a pristine tree. Every operation goes
through the console's real chain (review -> Begin Process -> dry run -> real run), and the printed
outcome is what the page said.
"""
from __future__ import annotations

import re
import sys
import time

import httpx
from twins import (
    CONSOLES,
    PASSWORD,
    USER,
    begin,
    block_card,
    post_with_code,
    show,
    wait_for_run,
    wait_for_site,
)

SITE = "planckly"
CAPTCHA = "captcha.planckly.com"
NEW_NAME = "demo%s.planckly.com" % str(int(time.time()))[-4:]


def login(base: str) -> httpx.Client:
    client = httpx.Client(base_url=base, headers={"Origin": base}, timeout=30.0,
                          follow_redirects=False)
    for _ in range(60):
        try:
            if client.get("/login").status_code == 200:
                break
        except httpx.HTTPError:
            pass
        time.sleep(2)
    show("login", client.post("/login", data={"username": USER, "password": PASSWORD}),
         expect=303)
    return client


def site_page(client: httpx.Client, key: str) -> str:
    return show("GET /sites/%s" % key, client.get("/sites/%s" % key), expect=200).text


def count_blocks(page: str) -> int:
    return len(re.findall(r'<article class="blockcard[^"]*" data-block="', page))


def run_ok(client: httpx.Client, group: str) -> str:
    return wait_for_run(client, group, "followed automatically", tries=120, count=2)


def run_stopped(client: httpx.Client, group: str) -> str:
    return wait_for_run(client, group, "was cancelled", tries=120)


def main() -> int:
    clients = {host: login(base) for host, base in CONSOLES.items()}
    api01 = clients["api01"]

    print("\n== 1. the site as it is: one hand-written file, thirteen blocks")
    page = site_page(api01, SITE)
    print("    logical blocks on the page: %d (the file has thirteen server blocks; the port-80"
          " redirects belong to their TLS block)" % count_blocks(page))
    print("    hand-written tag: %s" % ("yes" if ">hand-written<" in page else "NO"))
    print("    add-names offered: %s" % ("yes" if 'data-dialog="add-names-1"' in page else "no"))
    print("    blocks needing a lift: %d" % page.count(">needs lift</span>"))
    print("    blocks: %s" % ", ".join(
        name if name != "_" else "_ (catch-all)"
        for name in re.findall(r'data-block="([^"]+)"', page)))

    print("\n== 2. lift the file's http-level map/log_format (the blocks use them)")
    review, group = begin(api01, "/sites/%s/lift-shared" % SITE, {}, "lift")
    assert "Lift the shared directives" in review, "the review must name the step"
    run_ok(api01, group)
    page = site_page(api01, SITE)
    assert "lifted" in page and "nginx-console-shared.conf" in page
    for _ in range(300):
        if page.count(">needs lift</span>") == 0:
            break
        time.sleep(0.2)
        page = api01.get("/sites/%s" % SITE).text
    print("    lifted on both hosts; blocks needing a lift now: %d"
          % page.count(">needs lift</span>"))

    print("\n== 3. extract captcha into a managed file, keeping its shared certificate")
    review, group = begin(api01, "/sites/%s/extract-block" % SITE,
                          {"block": CAPTCHA, "keep_cert": "1"}, "extract captcha")
    assert "Move block" in review
    run_ok(api01, group)
    captcha = wait_for_site(api01, CAPTCHA, need="managed")
    card = block_card(captcha, CAPTCHA)
    assert "managed" in captcha and "doesn't cover this block" in card
    assert "Give It Its Own Certificate" in card
    print("    new managed file; it keeps api2.planckly.com-0001, which does not cover it")
    print("    the card offers Give It Its Own Certificate (VERIFY A7)")

    print("\n== 4. edit that block's upstream (managed file only)")
    # 4a: the values it already has — refused, because nothing would change.
    _, group = begin(api01, "/sites/%s/blocks/%s/edit" % (CAPTCHA, CAPTCHA),
                     {"upstream_host": "localhost", "port": "3002", "max_body": "15M"},
                     "edit-block (no-op)")
    stopped = run_stopped(api01, group)
    assert "nothing" in stopped.lower(), "the page must say there was nothing to change"
    print("    no-op refused: the block already proxies to localhost:3002 with a 15M body")

    # 4b: a real change.
    review, group = begin(api01, "/sites/%s/blocks/%s/edit" % (CAPTCHA, CAPTCHA),
                          {"upstream_host": "localhost", "port": "3003",
                           "max_body": "15M"}, "edit-block")
    assert "Update" in review, "the review must say Update, not Create"
    run_ok(api01, group)
    page = wait_for_site(api01, CAPTCHA, need="localhost:3003")
    assert "localhost:3003" in page
    versions = 0
    for _ in range(450):  # the archive rows appear once both hosts have published the version
        page = api01.get("/sites/%s" % CAPTCHA).text
        versions = len(set(re.findall(r'name="archive" value="([0-9a-f]{64})"', page)))
        if versions:
            break
        time.sleep(0.2)
    print("    now proxies to localhost:3003; restorable versions listed: %d" % versions)

    print("\n== 5. removing the block's primary name is refused")
    review, group = begin(api01, "/sites/%s/remove-names" % CAPTCHA,
                          {"names": CAPTCHA, "block": CAPTCHA}, "remove the primary name")
    stopped = run_stopped(api01, group)
    reason = "identity" in stopped or "primary" in stopped or "extract the block" in stopped
    assert reason, "the page must say why the primary name cannot go"
    print("    refused: the first name is the block's identity and its certificate's name")

    print("\n== 6. give the block its own certificate (needs the DNS step)")
    review, group = begin(api01, "/sites/%s/blocks/%s/issue" % (CAPTCHA, CAPTCHA), {},
                          "issue own certificate")
    run_stopped(api01, group)
    print("    first attempt stopped on the DNS step, as designed")
    show("register inline", post_with_code(api01, "/changes/%s/register" % group, {}),
         expect=303)
    run_ok(api01, group)
    page = site_page(api01, CAPTCHA)
    assert "captcha.planckly.com" in page and "covers every name" in page
    print("    own lineage captcha.planckly.com; the card now says covers every name")

    print("\n== 7. add a name to the block (own certificate expands)")
    review, group = begin(api01, "/sites/%s/add-names" % CAPTCHA,
                          {"names": NEW_NAME, "block": CAPTCHA}, "add %s" % NEW_NAME)
    run_stopped(api01, group)
    show("register inline", post_with_code(api01, "/changes/%s/register" % group, {}),
         expect=303)
    run_ok(api01, group)
    page = wait_for_site(api01, CAPTCHA, need=NEW_NAME)
    assert NEW_NAME in page
    print("    %s is on the block card" % NEW_NAME)

    print("\n== 8. remove that name again (server_name line + port-80 redirect)")
    review, group = begin(api01, "/sites/%s/remove-names" % CAPTCHA,
                          {"names": NEW_NAME, "block": CAPTCHA}, "remove %s" % NEW_NAME)
    run_ok(api01, group)
    for _ in range(300):
        page = api01.get("/sites/%s" % CAPTCHA).text
        if NEW_NAME not in page:
            break
        time.sleep(0.2)
    assert NEW_NAME not in page, "the name must be gone from the page"
    print("    gone; the certificate keeps it in its SANs, which is harmless")

    print("\n== 9. disable and enable the site")
    _, group = begin(api01, "/sites/%s/disable" % CAPTCHA, {}, "disable")
    run_ok(api01, group)
    page = wait_for_site(api01, CAPTCHA, need="disabled")
    assert "disabled" in page
    print("    disabled: out of sites-enabled, file kept, copy archived")
    _, group = begin(api01, "/sites/%s/enable" % CAPTCHA, {}, "enable")
    run_ok(api01, group)
    for _ in range(300):
        page = api01.get("/sites/%s" % CAPTCHA).text
        heading = re.search(r"<h1>(.*?)</h1>", page, re.S)
        if heading and "disabled" not in heading.group(1):
            break
        time.sleep(0.2)
    assert heading and "disabled" not in heading.group(1), "the site must be enabled again"
    print("    enabled again")

    print("\n== 10. restore a previous version (one row per version, both hosts)")
    page = site_page(api01, CAPTCHA)
    hashes = sorted(set(re.findall(r'name="archive" value="([0-9a-f]{64})"', page)))
    assert hashes, "no restorable versions on the page"
    _, group = begin(api01, "/sites/%s/restore" % CAPTCHA,
                     {"archive": hashes[0], "hosts_requested": "1",
                      "host_api01": "1", "host_api02": "1"},
                     "restore %s..." % hashes[0][:12])
    run_ok(api01, group)
    print("    restored through the same chain; the file is back to that version")

    print("\ndemo: done — the rig is left as this walk left it")
    return 0


if __name__ == "__main__":
    sys.exit(main())
