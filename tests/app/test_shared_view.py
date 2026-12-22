"""The shared-directives panel, and the run page's way out of a failed chain.

Two things an operator could not see before this file existed:

- whether the http-level directives their blocks use are *still in the site file* or had been
  lifted into `conf.d` (and, if lifted, that the file is really there and really loaded) — the
  panel used to disappear entirely once the lift happened, so "I already lifted it" was
  unfalsifiable;
- a chain that stopped offered no way to run it again: the page said "press Done" and the only
  Done in the template belonged to the operator's own DNS step.

The snapshots are built by hand because the helper is exercised in `tests/helper`; here the
question is only what the console makes of what the helper reports.
"""
from __future__ import annotations

import os
import sys

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from nginx_console import inventory, viewmodel  # noqa: E402
from nginx_console.config import Config, Upstream  # noqa: E402
from nginx_console.routes import changes  # noqa: E402
from nginx_console.validate import ChangeRequest  # noqa: E402

HELPER = os.path.join(ROOT, "script", "nginx_add_proxy.py")
TEMPLATES = os.path.join(ROOT, "src", "nginx_console", "templates")

# `site.html` and `change.html` extend the real shell, which wants a principal and a site
# switcher. The panel under test is inside `content`, so the shell is the only thing stubbed.
BASE = "<!doctype html>{% block content %}{% endblock %}{% block scripts %}{% endblock %}"


def config(host_id="api01") -> Config:
    return Config(
        host_id=host_id, hosts=["api01", "api02"], base_url="https://nginx.planckly.com",
        listen="127.0.0.1:9100", helper='"%s"' % HELPER,
        upstream_hosts=[Upstream("localhost (this host)", "localhost")],
        allowed_suffixes=["planckly.com"], display_timezone="Europe/London",
        deny_ports=[22], snapshot_interval_s=300, apply_timeout_s=900, preview_timeout_s=60,
        secret_key="k" * 44, database_url="postgresql://x/y",
    )


def render(name: str, **context) -> str:
    env = Environment(
        loader=ChoiceLoader([DictLoader({"base.html": BASE}),
                             FileSystemLoader(TEMPLATES)]),
        autoescape=True,
    )
    return env.get_template(name).render(**context)


LIFTED_TEXT = """\
# managed-by: nginx-add-proxy
# site: (shared)
# http-level directives lifted out of site files by `nginx-add-proxy lift-shared`.
# from planckly
map $http_upgrade $connection_upgrade {
    default upgrade;
}

# from planckly
log_format chatserver '$remote_addr "$request"';
"""

SHARED_FILE = {
    "file": "nginx-console-shared.conf",
    "path": "/etc/nginx/conf.d/nginx-console-shared.conf",
    "exists": False, "included": True, "managed": False,
    "raw": "", "raw_bytes": 0, "raw_truncated": False, "definitions": [],
}


def lifted_file() -> dict:
    return dict(SHARED_FILE, exists=True, managed=True, raw=LIFTED_TEXT,
                raw_bytes=len(LIFTED_TEXT.encode("utf-8")),
                definitions=[{"kind": "map", "name": "$connection_upgrade"},
                             {"kind": "log_format", "name": "chatserver"}])


def site_row(shared: list[dict], uses: list[str]) -> dict:
    """The hand-written planckly file: one block that uses its http-level definitions."""
    return {
        "file": "planckly", "managed": False, "enabled": True, "managed_info": None,
        "shared": shared,
        "block_list": [{
            "block": "chat2.planckly.com", "names": ["chat2.planckly.com"],
            "cert_name": "api2.planckly.com-0001", "has_cert": True, "custom": [],
            "shared_uses": uses, "upstream_host": "127.0.0.1", "upstream_port": 8093,
            "max_body": "64m", "routes": [],
        }],
        "servers": [{
            "names": ["chat2.planckly.com"], "listen": ["443 ssl"],
            "proxy_pass": "http://127.0.0.1:8093", "root": None, "return": None,
            "ssl_certificate": "/etc/letsencrypt/live/api2.planckly.com-0001/fullchain.pem",
            "cert_path_exists": True, "locations": 1, "location_list": [],
        }],
        "raw": "server {\n    server_name chat2.planckly.com;\n}\n",
        "raw_bytes": 48, "raw_truncated": False,
    }


def snapshot(host: str, sites: list[dict], shared_file: dict) -> dict:
    return {"host": host, "taken_at": None, "ok": True, "error": None, "age_s": 5,
            "app_version": "0.1.0", "config_hash": "x",
            "data": {"certs": [],
                     "nginx": {"version": "1.24.0", "test_ok": True, "active": True,
                               "test_output": ""},
                     "shared_file": shared_file, "sites": sites}}


def model(snapshots: dict, cfg: Config | None = None):
    cfg = cfg or config()
    cards = inventory.host_cards(snapshots, cfg, {})
    return viewmodel.build(snapshots, cfg, cards, [])


# --------------------------------------------------------------- what the console knows

def test_a_block_that_uses_a_file_level_directive_needs_the_lift():
    """`lift_needed` is the pair the block card shows: uses it, and the file still defines it."""
    definitions = [{"kind": "map", "name": "$connection_upgrade"},
                   {"kind": "log_format", "name": "chatserver"}]
    uses = ["log_format chatserver", "map $connection_upgrade"]
    snap = snapshot("api01", [site_row(definitions, uses)], SHARED_FILE)
    site = model({"api01": snap}).sites[0]
    block = site.managed_blocks[0]
    assert block["lift_needed"] == uses
    assert block["shared_uses"] == uses
    assert site.shared_files["api01"]["exists"] is False
    assert site.shared_by_host["api01"] == definitions
    assert site.shared_used_by["log_format chatserver"] == ["chat2.planckly.com"]


def test_after_the_lift_the_block_still_uses_it_but_nothing_blocks_the_move():
    """The union across hosts is what counts: a host still defining it keeps the block blocked."""
    definitions = [{"kind": "map", "name": "$connection_upgrade"},
                   {"kind": "log_format", "name": "chatserver"}]
    uses = ["log_format chatserver", "map $connection_upgrade"]
    snapshots = {
        "api01": snapshot("api01", [site_row([], uses)], lifted_file()),
        "api02": snapshot("api02", [site_row(definitions, uses)], SHARED_FILE),
    }
    site = model(snapshots).sites[0]
    assert site.shared == definitions, "api02 still defines them in the site file"
    assert site.shared_files["api01"]["exists"] is True
    assert site.shared_files["api02"]["exists"] is False
    assert site.shared_by_host["api01"] == [] and site.shared_by_host["api02"] == definitions
    assert site.managed_blocks[0]["lift_needed"] == uses, \
        "the move would still fail on api02, so the card must keep warning"
    assert site.shared_used_by["log_format chatserver"] == ["chat2.planckly.com"], \
        "a lifted directive is still used by the block — that is what the panel reports"

    page = render("site.html", site=site, attention=[], domain_total=0,
                  open_add=None, add_error=None, add_form={}, open_block=False,
                  block_error=None, block_form={}, upstreams=[], open_issue=None,
                  open_extract=None, extract_error=None, open_lift=False, lift_error=None,
                  open_rename=None, open_cli=None)
    assert "still in this file" in page
    assert "nothing lifted" in page, "api02 must say so on its own line"
    assert "lifted" in page and "/etc/nginx/conf.d/nginx-console-shared.conf" in page
    assert "log_format chatserver &#39;$remote_addr" in page, \
        "the panel shows the file itself, not a summary of it"
    assert "needs lift" in page


def test_the_panel_shows_the_lifted_file_and_who_uses_it():
    uses = ["log_format chatserver", "map $connection_upgrade"]
    snapshots = {
        "api01": snapshot("api01", [site_row([], uses)], lifted_file()),
        "api02": snapshot("api02", [site_row([], uses)], lifted_file()),
    }
    site = model(snapshots).sites[0]
    assert site.shared == []
    assert site.managed_blocks[0]["lift_needed"] == []
    page = render("site.html", site=site, attention=[], domain_total=0,
                  open_add=None, add_error=None, add_form={}, open_block=False,
                  block_error=None, block_form={}, upstreams=[], open_issue=None,
                  open_extract=None, extract_error=None, open_lift=False, lift_error=None,
                  open_rename=None, open_cli=None)
    assert page.count("lifted") >= 2, "one per host"
    assert "used by chat2.planckly.com" in page
    assert "Nothing is lifted on" not in page, "the panel must not claim nothing happened"
    assert "needs lift" not in page, "the block can move once the directive is at http level"


def test_a_lifted_file_that_nginx_does_not_load_says_so():
    """`included` is the difference between a file on disk and a directive nginx has read."""
    broken = dict(lifted_file(), included=False)
    uses = ["log_format chatserver"]
    site = model({"api01": snapshot("api01", [site_row([], uses)], broken)}).sites[0]
    page = render("site.html", site=site, attention=[], domain_total=0,
                  open_add=None, add_error=None, add_form={}, open_block=False,
                  block_error=None, block_form={}, upstreams=[], open_issue=None,
                  open_extract=None, extract_error=None, open_lift=False, lift_error=None,
                  open_rename=None, open_cli=None)
    assert "conf.d/*.conf" in page and "add that include first" in page


def test_a_site_with_nothing_shared_still_answers_the_question():
    row = site_row([], [])
    row["block_list"][0]["shared_uses"] = []
    site = model({"api01": snapshot("api01", [row], SHARED_FILE)}).sites[0]
    page = render("site.html", site=site, attention=[], domain_total=0,
                  open_add=None, add_error=None, add_form={}, open_block=False,
                  block_error=None, block_form={}, upstreams=[], open_issue=None,
                  open_extract=None, extract_error=None, open_lift=False, lift_error=None,
                  open_rename=None, open_cli=None)
    assert "Shared directives" in page
    assert "Nothing is lifted on api01" in page


# --------------------------------------------------------------- the failed run page

def failed_rows() -> list[dict]:
    message = ("block chat2.planckly.com uses log_format chatserver, which planckly defines "
               "outside the block — lift it to http level first")
    return [
        {"id": "11111111-1111-1111-1111-111111111111", "host": "api01", "kind": "preview",
         "status": "failed", "exit_code": 6, "output": "", "args": {},
         "result": {"ok": False, "error": {"code": "shared_definition", "message": message}}},
        {"id": "22222222-2222-2222-2222-222222222222", "host": "api01", "kind": "apply",
         "status": "cancelled", "exit_code": None, "output": "", "args": {}, "result": None},
    ]


def test_a_failed_chain_has_a_done_button_and_says_why_it_stopped():
    change = ChangeRequest(action="extract-block", names=["chat2.planckly.com"],
                           site="planckly", block="chat2.planckly.com")
    cards = changes._cards(failed_rows(), change, config())
    card = cards[0]
    assert card["retry"] is True
    assert "press Done" in card["state"], "the page promises the button it draws"
    assert "log_format chatserver" in card["error"], "the reason must be on the page"
    assert card["fix"]["href"] == "/sites/planckly?lift=1"

    page = render("change.html", group="abc", cards=cards, change=change,
                  apply_title="Apply", stepped_up=True, pending=False, done_url="")
    assert 'action="/changes/abc/recheck"' in page, "the button must be a real form"
    assert ">Done</button>" in page
    assert "lift it to http level first" in page, "the helper's sentence, not a log tail"
    assert "/sites/planckly?lift=1" in page, "and the way to fix it"


def test_an_adopt_failure_is_not_offered_as_a_rerun():
    """A re-run repeats the chain, not the copy of the acme-dns registration behind it."""
    rows = [{"id": "3" * 8, "host": "api01", "kind": "adopt", "status": "failed",
             "exit_code": 1, "output": "", "args": {},
             "result": {"ok": False, "error": {"code": "registrations_missing",
                                               "message": "no registration here"}}},
            {"id": "4" * 8, "host": "api01", "kind": "preview", "status": "cancelled",
             "exit_code": None, "output": "", "args": {}, "result": None}]
    change = ChangeRequest(action="add", names=["demo.planckly.com"])
    card = changes._cards(rows, change, config())[0]
    assert card["retry"] is False


def test_an_unregistered_name_leaves_the_register_button_in_charge():
    """Done there would only re-run the same check; the step's own Register button is the action."""
    failed = {"ok": False, "error": {"code": "prereq_missing", "message": "not registered"},
              "names": {"before": [], "after": ["demo.planckly.com"], "added": []},
              "prereqs": [{"name": "demo.planckly.com", "required": True, "registered": False,
                           "cname_ok": False, "cname_target": ""}]}
    rows = [{"id": "5" * 8, "host": "api01", "kind": "preview", "status": "failed",
             "exit_code": 3, "output": "", "args": {}, "result": failed},
            {"id": "6" * 8, "host": "api01", "kind": "apply", "status": "cancelled",
             "exit_code": None, "output": "", "args": {}, "result": None}]
    change = ChangeRequest(action="add", names=["demo.planckly.com"])
    card = changes._cards(rows, change, config())[0]
    assert card["steps"][0]["register"] == ["demo.planckly.com"]
    assert card["retry"] is False
    assert "press Done" not in card["state"], \
        "the page must not promise a Done it does not draw"


def test_a_finished_run_waits_on_a_back_button_instead_of_redirecting():
    """The page must not take the operator away from the evidence they just watched."""
    ok = {"ok": True, "error": None, "prereqs": [],
          "cert": {"mode": "issue", "cert_name": "app.planckly.com"},
          "vhost": {"path": "/etc/nginx/sites-available/app.planckly.com", "action": "create"},
          "nginx_test": {"ok": True}, "reload": {"ok": True}, "probes": []}
    rows = [{"id": "7" * 8, "host": "api01", "kind": "preview", "status": "succeeded",
             "exit_code": 0, "output": "", "args": {}, "result": ok},
            {"id": "8" * 8, "host": "api01", "kind": "apply", "status": "succeeded",
             "exit_code": 0, "output": "", "args": {}, "result": ok}]
    change = ChangeRequest(action="add", names=["app.planckly.com"])
    cards = changes._cards(rows, change, config())
    page = render("change.html", group="abc", cards=cards, change=change,
                  apply_title="Apply", stepped_up=True, pending=False,
                  done_url="/sites/app.planckly.com")
    assert 'http-equiv="refresh"' not in page, "a finished run must not refresh itself away"
    assert "taking you there" not in page
    assert "Back to site details" in page
    assert 'href="/sites/app.planckly.com"' in page


def test_the_prereq_table_is_a_real_table_not_a_grid():
    """`class="grid"` made the table display:grid, so its cells ran along one line."""
    failed = {"ok": False, "error": {"code": "prereq_missing", "message": "not registered"},
              "prereqs": [{"name": "demo.planckly.com", "required": True, "registered": False,
                           "cname_ok": False, "cname_target": ""}]}
    rows = [{"id": "9" * 8, "host": "api01", "kind": "preview", "status": "failed",
             "exit_code": 3, "output": "", "args": {}, "result": failed},
            {"id": "0" * 8, "host": "api01", "kind": "apply", "status": "cancelled",
             "exit_code": None, "output": "", "args": {}, "result": None}]
    change = ChangeRequest(action="add", names=["demo.planckly.com"])
    page = render("change.html", group="abc", cards=changes._cards(rows, change, config()),
                  change=change, apply_title="Apply", stepped_up=True, pending=False, done_url="")
    assert '<table class="step-table">' in page
    assert '<table class="grid step-table">' not in page
    head = page.index("<thead>")
    cell = page.index('<td class="">demo.planckly.com</td>')
    assert head < cell, "the header row must come before the value row"


def test_a_successful_recheck_hides_the_previous_attempts_failure():
    """Register + Done appends a second attempt; the first failed preview must stop shouting.

    Its row stays in the group, so the card used to keep the red reason and the Done button even
    though the newest apply had succeeded and every step was green.
    """
    stale = {"ok": False, "error": {"code": "prereq_missing",
                                    "message": "1 of 1 names are not ready for issuance: "
                                               "captcha.planckly.com"}}
    ok = {"ok": True, "error": None, "prereqs": [],
          "cert": {"mode": "issue", "cert_name": "captcha.planckly.com"},
          "vhost": {"path": "/etc/nginx/sites-available/captcha.planckly.com",
                    "action": "update"},
          "nginx_test": {"ok": True}, "reload": {"ok": True}, "probes": []}
    rows = [
        {"id": "1" * 8, "host": "api01", "kind": "preview", "status": "failed",
         "exit_code": 3, "output": "", "args": {}, "result": stale},
        {"id": "2" * 8, "host": "api01", "kind": "apply", "status": "cancelled",
         "exit_code": None, "output": "", "args": {}, "result": None},
        {"id": "3" * 8, "host": "api01", "kind": "preview", "status": "succeeded",
         "exit_code": 0, "output": "", "args": {}, "result": ok},
        {"id": "4" * 8, "host": "api01", "kind": "apply", "status": "succeeded",
         "exit_code": 0, "output": "", "args": {}, "result": ok},
    ]
    change = ChangeRequest(action="add", names=["captcha.planckly.com"])
    card = changes._cards(rows, change, config())[0]
    assert card["succeeded"] is True
    assert card["error"] == "", "the old attempt's reason must not outlive it"
    assert card["retry"] is False, "a successful page offers no Done"
    assert "press Done" not in card["state"]

    page = render("change.html", group="abc", cards=[card], change=change,
                  apply_title="Apply", stepped_up=True, pending=False,
                  done_url="/sites/captcha.planckly.com")
    assert "not ready for issuance" not in page
    assert 'action="/changes/abc/recheck"' not in page, "no Done form on a finished page"
    assert "Back to site details" in page


def test_an_applied_host_stays_finished_when_a_later_retry_fails():
    """The production loop: api01 applied, then a retry re-ran `add` and said "site already exists".

    That error is about work already done; the host must stay finished and offer no further Done.
    """
    t1 = "2026-12-22 10:00:00+00"
    t2 = "2026-12-22 10:05:00+00"
    ok = {"ok": True, "error": None, "prereqs": [],
          "cert": {"mode": "issue", "cert_name": "influencer-voucher.planckly.com"},
          "vhost": {"path": "/etc/nginx/sites-available/influencer-voucher.planckly.com",
                    "action": "create"},
          "nginx_test": {"ok": True}, "reload": {"ok": True}, "probes": []}
    failed = {"ok": False, "error": {"code": "site_exists",
                                     "message": "/etc/nginx/sites-available/x already exists"}}
    rows = [
        {"id": "1" * 8, "host": "api01", "kind": "preview", "status": "succeeded",
         "exit_code": 0, "created_at": t1, "output": "", "args": {}, "result": ok},
        {"id": "2" * 8, "host": "api01", "kind": "apply", "status": "succeeded",
         "exit_code": 0, "created_at": t1, "output": "", "args": {}, "result": ok},
        {"id": "3" * 8, "host": "api01", "kind": "preview", "status": "failed",
         "exit_code": 6, "created_at": t2, "output": "", "args": {}, "result": failed},
        {"id": "4" * 8, "host": "api01", "kind": "apply", "status": "cancelled",
         "exit_code": None, "created_at": t2, "output": "", "args": {}, "result": None},
    ]
    change = ChangeRequest(action="add", names=["influencer-voucher.planckly.com"])
    card = changes._cards(rows, change, config())[0]
    assert card["succeeded"] is True
    assert card["error"] == "", "the retry's site_exists error must not outlive the applied host"
    assert card["retry"] is False
    assert "Finished" in card["state"]
    assert card["steps_row"]["kind"] == "apply" and card["steps_row"]["status"] == "succeeded"

    page = render("change.html", group="abc", cards=[card], change=change,
                  apply_title="Apply", stepped_up=True, pending=False,
                  done_url="/sites/influencer-voucher.planckly.com")
    assert "already exists" not in page
    assert 'action="/changes/abc/recheck"' not in page
    assert "Back to site details" in page


def test_steps_come_from_the_apply_even_when_it_sorts_before_its_preview():
    """The two rows share a timestamp, so their order is not meaningful; the apply has the facts.

    Using the preview's result marked test/reload/probe as pending numbers on a finished page.
    """
    ts = "2026-12-07 09:00:00+00"
    ok = {"ok": True, "prereqs": [], "cert": {"mode": "reuse", "cert_name": "chat2.planckly.com"},
          "vhost": {"path": "/etc/nginx/sites-available/chat2.planckly.com", "action": "create"},
          "removed": {"path": "/etc/nginx/sites-available/planckly", "blocks_after": 4},
          "applied": True, "nginx_test": {"ok": True, "output": ""},
          "reload": {"ok": True, "output": ""},
          "probes": [{"name": "chat2.planckly.com", "status": "200"}]}
    preview = {"id": "a" * 8, "host": "api01", "kind": "preview", "status": "succeeded",
               "exit_code": 0, "created_at": ts, "output": "", "args": {},
               "result": dict(ok, applied=False, dry_run=True, nginx_test=None, reload=None,
                              probes=[])}
    apply_row = {"id": "b" * 8, "host": "api01", "kind": "apply", "status": "succeeded",
                 "exit_code": 0, "created_at": ts, "output": "", "args": {}, "result": ok}
    change = ChangeRequest(action="extract-block", names=["chat2.planckly.com"],
                           site="planckly", block="chat2.planckly.com")
    for rows in ([apply_row, preview], [preview, apply_row]):
        card = changes._cards(rows, change, config())[0]
        steps = {step["key"]: step for step in card["steps"]}
        for key in ("test", "reload", "probe"):
            assert steps[key]["state"] == "done", key
            assert steps[key]["mark"] == "done", key
        assert card["succeeded"] is True
