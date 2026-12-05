"""The two-host walkthrough: api01 + api02 in separate containers, one database, one DNS.

    docker compose -f dev/hosts/docker-compose.yml down -v
    docker compose -f dev/hosts/docker-compose.yml up -d --build
    .venv/Scripts/python.exe dev/hosts/twins.py

It drives the consoles over HTTP exactly as a browser would, and uses `docker exec` at the end to
look at what actually landed on each host's disk — which is the point of the exercise: two
filesystems, two nginx processes, one shared registration. That check is required; a process that
cannot reach the Docker API fails with an instruction rather than silently trusting the console
(`TWINS_SKIP_DOCKER_CHECK=1` is the explicit opt-out).

The site is the production `planckly` file, hand-written and *not* managed (no `managed-by`
header). So this walks the path the real hosts have: the page is read-only, the file's
http-level `map`/`log_format` are lifted into conf.d (chat2 needs them), chat2 is extracted into a
managed file of its own, and names are added to that. That extraction is how a hand-written block
becomes managed in production. One extra block is extracted with `--keep-cert` to prove a shared
lineage cannot be expanded from a file that does not own it.

It needs a shell that can reach the Docker API (a Python process under the DSH sandbox cannot:
the API is a named pipe and the sandbox refuses it to children).
"""
from __future__ import annotations

import os
import re
import subprocess
import sys
import time

import httpx
import pyotp

CONSOLES = {"api01": "http://127.0.0.1:9101", "api02": "http://127.0.0.1:9102"}
SECRET = "JBSWY3DPEHPK3PXP"
USER, PASSWORD = "admin", "dev-password-123"
SITE = "planckly"
CHAT = "chat2.planckly.com"
CAPTCHA = "captcha.planckly.com"
NEW_NAME = "promo%s.planckly.com" % str(int(time.time()))[-4:]


def code() -> str:
    return pyotp.TOTP(SECRET).now()


def post_with_code(client: httpx.Client, path: str, data: dict):
    """POST with a one-time code, waiting out the replay guard if this window was already used.

    A code is single-use: `totp_last_step` on the user row only moves forward, so re-running this
    script inside the same 30-second window is refused with 403. That guard is the point, so the
    driver waits for the next window instead of working around it.
    """
    response = None
    for _ in range(3):
        response = client.post(path, data={**data, "totp": code()})
        if response.status_code != 403:
            return response
        wait = 31 - int(time.time()) % 30
        print("    (code already used for this window; waiting %ds)" % wait)
        time.sleep(wait)
    return response


def fail(message: str) -> None:
    print("\nFAIL: %s" % message)
    sys.exit(1)


def show(label: str, response, expect: int | None = None):
    print("%-52s %s" % (label, response.status_code))
    if expect is not None and response.status_code != expect:
        fail("%s returned %s: %s" % (label, response.status_code,
                                     response.text[:600].encode("ascii", "replace").decode()))
    return response


def in_host(host: str, *args: str) -> str | None:
    """Run a command in a container. Before this exists, the page could only be believed.

    Returns None when this process cannot reach the Docker API (a sandboxed child cannot: the API
    is a named pipe). The caller then falls back to the console's own per-host File contents, and
    says so; run from an unsandboxed shell for the direct disk check.
    """
    container = "nc-" + host
    proc = subprocess.run(["docker", "exec", container] + list(args),
                          capture_output=True, text=True, timeout=120)
    if proc.returncode != 0:
        detail = ((proc.stderr or proc.stdout or "").strip() or "exit %s" % proc.returncode)[:400]
        if "docker API" in detail or "permission denied" in detail:
            print("    (%s: Docker API not reachable from this process; using the console's "
                  "File contents instead)" % container)
            return None
        fail("%s %s: %s" % (container, " ".join(args), detail))
    return proc.stdout


def block_card(page: str, block: str) -> str:
    """The HTML of one block card, so an assertion is about that block and not the whole page."""
    match = re.search(r'<article class="blockcard[^"]*" data-block="%s">(.*?)</article>'
                      % re.escape(block), page, re.S)
    return match.group(1) if match else ""


def wait_for_run(client: httpx.Client, group: str, want: str, tries: int = 120,
                 count: int = 1) -> str:
    """Wait until the run page says `want` at least `count` times (once per host card)."""
    page = ""
    for _ in range(tries):
        time.sleep(1)
        try:
            page = client.get("/changes/%s" % group).text
        except httpx.HTTPError:
            continue  # a dropped keep-alive must not abort the walkthrough
        if page.count(want) >= count:
            return page
    print(page[:1500].encode("ascii", "replace").decode())
    fail("the run page never said %r" % want)
    return ""


def wait_for_site(client: httpx.Client, key: str, need: str = "", seconds: int = 90) -> str:
    """Poll a site page: a new file only appears once that host's inventory has seen it."""
    page = ""
    for _ in range(seconds):
        try:
            response = client.get("/sites/%s" % key)
        except httpx.HTTPError:
            time.sleep(1)
            continue
        if response.status_code == 200:
            page = response.text
            if need in page:
                return page
        time.sleep(1)
    fail("/sites/%s never showed %r" % (key, need or "the page"))
    return page


def begin(client: httpx.Client, path: str, data: dict, label: str) -> tuple[str, str]:
    """Review, then start the chain; returns (review HTML, group id)."""
    review = show("POST %s (review)" % label, client.post(path, data=data), expect=200)
    started = show("POST %s (begin)" % label,
                   post_with_code(client, path, {**data, "confirmed": "1"}), expect=303)
    return review.text, started.headers["location"].rsplit("/", 1)[-1]


def cname_targets(client: httpx.Client, page: str) -> set[str]:
    """The acme-dns CNAME targets recorded by the jobs linked from this run page."""
    targets: set[str] = set()
    for job_id in sorted(set(re.findall(r"/jobs/([0-9a-f-]{36})", page))):
        text = client.get("/jobs/%s" % job_id).text
        targets.update(re.findall(r"cname_target&#39;: &#39;([^&]+)&#39;", text))
    targets.discard("")
    return targets


def main() -> int:
    print("== waiting for both consoles")
    clients: dict[str, httpx.Client] = {}
    for host, base in CONSOLES.items():
        client = httpx.Client(base_url=base, headers={"Origin": base}, timeout=30.0,
                              follow_redirects=False)
        for _ in range(60):
            try:
                if client.get("/login").status_code == 200:
                    break
            except httpx.HTTPError:
                pass
            time.sleep(2)
        else:
            fail("%s never answered" % host)
        show("login %s" % host, client.post("/login", data={"username": USER,
                                                            "password": PASSWORD}), expect=303)
        clients[host] = client

    print("\n== both hosts see the same site, from one database")
    for host, client in clients.items():
        page = show("GET / (overview, %s)" % host, client.get("/"), expect=200).text
        assert "api01" in page and "api02" in page, "the overview must show both hosts"
    site = show("GET /sites/%s (api01)" % SITE, clients["api01"].get("/sites/%s" % SITE),
                expect=200).text
    for name in (CHAT, "api2.planckly.com", CAPTCHA, "arcane.planckly.com",
                 "promocue.planckly.com", "loyalty.game.planckly.com"):
        assert name in site, "the production site page is missing %s" % name
    print("    all six production server names are on the site page")

    print("\n== the production file is hand-written, so the page is read-only")
    assert "hand-written" in site, "the file must be tagged hand-written, not managed"
    assert "Add Names" not in site, "a hand-written file must offer no add-names button"
    assert 'action="/sites/%s/add-names"' % SITE not in site, \
        "a hand-written file must render no add-names form"
    assert "hand-written file — add names with the CLI" in site, \
        "the block cards must say names are added with the CLI"
    assert 'action="/sites/%s/extract-block"' % SITE in site, \
        "a hand-written block must still be offerable for extraction"
    assert "still in this file" in site and "Lift Them To conf.d" in site, \
        "the page must show the map/log_format as needing a lift"
    print("    read-only cards; extraction and the shared-directive lift are the ways in")

    print("\n== lift the file's http-level directives, so a block can move")
    review, group = begin(clients["api01"], "/sites/%s/lift-shared" % SITE, {},
                          "lift-shared")
    assert "Lift the http-level directives" in review
    wait_for_run(clients["api01"], group, "followed automatically", count=2)
    lifted = ""
    for _ in range(60):
        lifted = clients["api01"].get("/sites/%s" % SITE).text
        if "nothing lifted" not in lifted and lifted.count("nginx-console-shared.conf") >= 2:
            break
        time.sleep(1)
    assert "nothing lifted" not in lifted, "both hosts must show the lifted file"
    assert "log_format chatserver" in lifted, "the lifted file must contain the log_format"
    assert "still in this file" not in lifted, "nothing may be left at the top of the file"
    print("    the map/log_format move to conf.d on both hosts; the blocks are untouched")

    print("\n== extract %s into a managed file of its own" % CHAT)
    review, group = begin(clients["api01"], "/sites/%s/extract-block" % SITE,
                          {"block": CHAT}, "extract %s" % CHAT)
    assert "Move block %s" % CHAT in review and "byte for byte" in review
    blocked = wait_for_run(clients["api01"], group, "was cancelled")
    assert "Register 1 name for me" in blocked, "an unregistered name must offer Register"
    print("    the chain stopped on the DNS step, as it should")
    show("POST register (inline)",
         post_with_code(clients["api01"], "/changes/%s/register" % group, {}), expect=303)
    extract_done = wait_for_run(clients["api01"], group, "followed automatically", count=2)
    chat_page = wait_for_site(clients["api01"], CHAT, need="on api01, api02")
    chat_card = block_card(chat_page, CHAT)
    assert chat_card, "the new site page must show the extracted block"
    assert "managed" in chat_page, "extraction is how a hand-written block becomes managed"
    assert "custom config" in chat_card, "the hand-written body must survive the move"
    assert "covers every name" in chat_card, "the new file gets its own certificate"
    assert "listen 80" in chat_page, "the port-80 redirect moves with the block"
    old_page = ""
    for _ in range(90):
        old_page = clients["api01"].get("/sites/%s" % SITE).text
        if 'data-block="%s"' % CHAT not in old_page:
            break
        time.sleep(1)
    assert 'data-block="%s"' % CHAT not in old_page, \
        "the old site must not keep a block card for the moved block"
    assert "server_name %s;" % CHAT not in old_page, \
        "and the old file must not mention it at all"
    print("    a managed site with its own certificate, on both hosts")
    print("    the old file lost the block and its redirect; no card is left behind")

    print("\n== add a name to the managed file, and expand its certificate")
    review, group = begin(clients["api01"], "/sites/%s/add-names" % CHAT,
                          {"names": NEW_NAME, "block": CHAT}, "add-names %s" % NEW_NAME)
    assert NEW_NAME in review, "the review must show the name being added"
    blocked = wait_for_run(clients["api01"], group, "was cancelled")
    assert "Register 1 name for me" in blocked, "the new name needs its own registration"
    show("POST register (inline)",
         post_with_code(clients["api01"], "/changes/%s/register" % group, {}), expect=303)
    add_done = wait_for_run(clients["api01"], group, "followed automatically", count=2)
    print("    both hosts finished: the dry run passed on each, then the real run followed")

    print("\n== one acme-dns registration, used by both hosts")
    for label, page in (("extract", extract_done), ("add-names", add_done)):
        targets = cname_targets(clients["api01"], page)
        assert len(targets) == 1, "%s used %s different registrations: %s" % (
            label, len(targets), targets)
        print("    %s: every check on both hosts compared against %s" % (label, targets.pop()))
    jobs = clients["api02"].get("/jobs").text
    assert re.search(r"<td>api02</td>\s*<td>adopt</td>", jobs), \
        "api02's jobs page never shows the adopt job"
    print("    api02 ran an adopt job before its own dry run")

    print("\n== a shared certificate is not silently taken over")
    # Extracting with --keep-cert leaves the new file pointing at api2.planckly.com-0001, which
    # other blocks still use. add-names then has to refuse to expand it — that is REVIEW 1.2.
    review, group = begin(clients["api01"], "/sites/%s/extract-block" % SITE,
                          {"block": CAPTCHA, "keep_cert": "1"}, "extract %s (keep cert)" % CAPTCHA)
    assert "keeping the certificate it shares" in review, "the review must keep the keep-cert choice"
    wait_for_run(clients["api01"], group, "followed automatically", count=2)
    shared_page = wait_for_site(clients["api01"], CAPTCHA, need="api2.planckly.com-0001")
    assert "doesn't cover this block" in block_card(shared_page, CAPTCHA), \
        "the page must show that the kept lineage misses the block"
    print("    the new file keeps the shared lineage, which does not cover it")
    _, group = begin(clients["api01"], "/sites/%s/add-names" % CAPTCHA,
                     {"names": "notowned.planckly.com", "block": CAPTCHA},
                     "add-names on the shared block")
    stuck = wait_for_run(clients["api01"], group, "was cancelled")
    assert "not owned" in stuck, \
        "the run page must show why the shared lineage was not expanded"
    assert re.search(r'class="step auto failed" data-step="cert"', stuck), \
        "the certificate step must be the one marked failed"
    print("    the certificate step refused it: a lineage another block uses is not expanded")

    print("\n== the vhost landed on both filesystems")
    # Direct question to each host's disk: exactly what the change is supposed to produce. It is
    # required: a silent fallback to the console's own view would hide a broken check (VERIFY C).
    # `TWINS_SKIP_DOCKER_CHECK=1` is an explicit, loud opt-out for a sandboxed process.
    skip_docker = os.environ.get("TWINS_SKIP_DOCKER_CHECK") == "1"
    direct = 0
    for host in CONSOLES:
        text = in_host(host, "cat", "/etc/nginx/sites-available/%s" % CHAT)
        if text is None:
            if not skip_docker:
                fail("%s: the disk check needs the Docker API, which this process cannot reach.\n"
                     "    run twins.py from a shell that can, or set TWINS_SKIP_DOCKER_CHECK=1 "
                     "to accept the console's File contents instead" % host)
            continue
        direct += 1
        assert "server_name %s %s;" % (CHAT, NEW_NAME) in text, \
            "%s is not in %s's %s" % (NEW_NAME, host, CHAT)
    page = wait_for_site(clients["api01"], CHAT, need=NEW_NAME)
    card = block_card(page, CHAT)
    assert "on api01, api02" in card, "the block card must say the block is on both hosts"
    if direct:
        print("    %s is in the extracted file on api01 and api02" % NEW_NAME)
    else:
        print("    the console's File contents shows %s from both hosts' inventories" % NEW_NAME)
    print("    the site page shows the block on api01, api02")

    print("\ntwins: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
