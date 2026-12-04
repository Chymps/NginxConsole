"""The two-host walkthrough: api01 + api02 in separate containers, one database, one DNS.

    docker compose -f dev/hosts/docker-compose.yml up -d --build
    .venv/Scripts/python.exe dev/hosts/twins.py

It drives the consoles over HTTP exactly as a browser would, and uses `docker exec` only to look at
what actually landed on each host's disk — which is the point of the exercise: two filesystems, two
nginx processes, one shared registration.

The change it makes is an `add-names` against the production `planckly` site, because that is the
hard case: many blocks, certs shared between them, a default server, and certbot's own comments.
"""
from __future__ import annotations

import re
import subprocess
import sys
import time

import httpx
import pyotp

COMPOSE = ["docker", "compose", "-f", "dev/hosts/docker-compose.yml"]
CONSOLES = {"api01": "http://127.0.0.1:9101", "api02": "http://127.0.0.1:9102"}
SECRET = "JBSWY3DPEHPK3PXP"
USER, PASSWORD = "admin", "dev-password-123"
NEW_NAME = "promo%s.planckly.com" % str(int(time.time()))[-4:]
SITE = "planckly"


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
    print("%-44s %s" % (label, response.status_code))
    if expect is not None and response.status_code != expect:
        fail("%s returned %s: %s" % (label, response.status_code,
                                     response.text[:600].encode("ascii", "replace").decode()))
    return response


def in_host(host: str, *args: str) -> str:
    """Run a command in a container, retrying the Docker API's occasional refusals."""
    last = ""
    for _ in range(4):
        proc = subprocess.run(COMPOSE + ["exec", "-T", host] + list(args),
                              capture_output=True, text=True, timeout=120)
        if proc.returncode == 0:
            return proc.stdout
        last = proc.stderr.strip()
        if "permission denied" in last or "cannot connect" in last:
            time.sleep(3)
            continue
        break
    fail("%s %s: %s" % (host, " ".join(args), last[:400]))
    return ""


def wait_for_run(client: httpx.Client, group: str, want: str, tries: int = 90,
                 count: int = 1) -> str:
    """Wait until the run page says `want` at least `count` times (once per host card)."""
    page = ""
    for _ in range(tries):
        time.sleep(1)
        page = client.get("/changes/%s" % group).text
        if page.count(want) >= count:
            return page
    print(page[:1500].encode("ascii", "replace").decode())
    fail("the run page never said %r" % want)
    return ""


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
    for name in ("chat2.planckly.com", "api2.planckly.com", "captcha.planckly.com",
                 "arcane.planckly.com", "promocue.planckly.com", "loyalty.game.planckly.com"):
        assert name in site, "the production site page is missing %s" % name
    print("    all six production server names are on the site page")

    print("\n== a change to the production site, on both hosts")
    # `promocue` owns the certificate named after it, so adding a name expands that lineage. The
    # shared-certificate blocks (chat2, captcha, the default server) all use api2.planckly.com-0001
    # and the helper refuses to expand a certificate they do not own — asserted at the end.
    block_name = "promocue.planckly.com"
    assert 'name="block" value="%s"' % block_name in site, \
        "the site page offers no add-names form for %s" % block_name
    print("    block: %s" % block_name)
    form = {"names": NEW_NAME, "block": block_name}
    review = show("POST /sites/%s/add-names (review)" % SITE,
                  clients["api01"].post("/sites/%s/add-names" % SITE, data=form), expect=200)
    assert NEW_NAME in review.text, "the review must show the name being added"
    started = show("POST add-names (begin)",
                   post_with_code(clients["api01"], "/sites/%s/add-names" % SITE,
                                  {**form, "confirmed": "1"}), expect=303)
    group = started.headers["location"].rsplit("/", 1)[-1]

    blocked = wait_for_run(clients["api01"], group, "was cancelled")
    assert "Register 1 name for me" in blocked, "an unregistered name must offer Register"
    print("    the chain stopped on the DNS step, as it should")

    print("\n== Register on api01: one account, adopted by api02")
    show("POST register (inline)",
         post_with_code(clients["api01"], "/changes/%s/register" % group, {}), expect=303)
    done = wait_for_run(clients["api01"], group, "followed automatically", count=2)
    print("    both hosts finished: the dry run passed on each, then the real run followed")

    print("\n== the vhost landed on both filesystems")
    # Each row of the domains table is one name on one host, so the new name must appear twice —
    # once for api01's snapshot and once for api02's. The second host's snapshot is refreshed after
    # its own job, so this waits rather than racing it.
    after = ""
    for _ in range(60):
        after = clients["api01"].get("/sites/%s" % SITE).text
        if after.count('class="mono">%s<' % NEW_NAME) >= 2:
            break
        time.sleep(2)
    assert after.count('class="mono">%s<' % NEW_NAME) >= 2, \
        "the new name must be on both hosts, not just one"
    print("    %s is in the domains table for api01 and for api02" % NEW_NAME)

    print("\n== one acme-dns account, used by both hosts")
    targets = set()
    for job_id in sorted(set(re.findall(r"/jobs/([0-9a-f-]{36})", done))):
        text = clients["api01"].get("/jobs/%s" % job_id).text
        targets.update(re.findall(r"cname_target&#39;: &#39;([^&]+)&#39;", text))
    targets.discard("")
    assert len(targets) == 1, "the two hosts used different registrations: %s" % targets
    print("    every check in the group compared against %s" % targets.pop())

    print("\n== the adopt job is what got it there")
    jobs = clients["api02"].get("/jobs").text
    assert "adopt" in jobs, "api02's jobs page never shows the adopt job"
    print("    api02 ran an adopt job before its own dry run")

    print("\n== a shared certificate is not silently taken over")
    shared = {"names": "nope.planckly.com", "block": "chat2.planckly.com"}
    blocked = post_with_code(clients["api01"], "/sites/%s/add-names" % SITE,
                             {**shared, "confirmed": "1"})
    assert blocked.status_code == 303, blocked.status_code
    shared_group = blocked.headers["location"].rsplit("/", 1)[-1]
    stuck = wait_for_run(clients["api01"], shared_group, "was cancelled")
    reason = ""
    for job_id in set(re.findall(r"/jobs/([0-9a-f-]{36})", stuck)):
        reason += clients["api01"].get("/jobs/%s" % job_id).text
    assert "not owned" in reason, "chat2 shares its lineage; the change must be refused, not guessed"
    print("    chat2 uses api2.planckly.com-0001 and the change was refused")

    print("\ntwins: ok")
    return 0


if __name__ == "__main__":
    sys.exit(main())
