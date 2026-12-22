"""The pure pieces behind the confirm page and the run timeline.

`vhostrender` renders the text a change will write by calling the *helper's own* renderer, so the
confirm page cannot drift from the tool. `steps` turns a job row into the timeline: which step, in
what order, what command it runs, whether it needs the operator (`kind`) and whether it is done
(`state`/`mark`).
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from nginx_console import steps, vhostrender  # noqa: E402
from nginx_console.config import Config, Upstream  # noqa: E402
from nginx_console.routes.changes import _http_cert_command, _run_state  # noqa: E402
from nginx_console.validate import (  # noqa: E402
    ChangeRequest,
    build_add,
    build_add_block,
    build_add_names,
    build_issue_cert,
    build_register,
)

HELPER = os.path.join(ROOT, "script", "nginx_add_proxy.py")


def config(**overrides) -> Config:
    base = dict(
        host_id="api01", hosts=["api01", "api02"], base_url="https://nginx.planckly.com",
        listen="127.0.0.1:9100",
        # quoted: this checkout lives under a path with a space, and `helper` is a command line
        helper='"%s"' % HELPER,
        upstream_hosts=[Upstream("localhost (this host)", "localhost")],
        allowed_suffixes=["planckly.com"], display_timezone="Europe/London",
        deny_ports=[22], snapshot_interval_s=300, apply_timeout_s=900, preview_timeout_s=60,
        secret_key="k" * 44, database_url="postgresql://x/y",
    )
    base.update(overrides)
    return Config(**base)


def result(**overrides) -> dict:
    base = {
        "schema": 1, "ok": True, "error": None,
        "action": "add", "dry_run": True, "applied": False,
        "site": "app.planckly.com",
        "names": {"before": [], "after": ["app.planckly.com", "www.app.planckly.com"],
                  "added": ["app.planckly.com", "www.app.planckly.com"]},
        "upstream": {"host": "localhost", "port": 8080, "reachable": True},
        "cert": {"mode": "issue", "cert_name": "app.planckly.com", "foreign": False},
        "prereqs": [
            {"name": "app.planckly.com", "required": True, "registered": True,
             "cname_ok": True, "cname_target": "app.auth.acme-dns.io"},
            {"name": "www.app.planckly.com", "required": True, "registered": True,
             "cname_ok": True, "cname_target": "www-app.auth.acme-dns.io"},
        ],
        "vhost": {"path": "/etc/nginx/sites-available/app.planckly.com", "action": "create",
                  "diff": "server {\n    server_name app.planckly.com;\n}\n"},
        "warnings": [],
        "nginx_test": {"ok": True, "output": "syntax is ok"},
        "reload": {"ok": True, "output": ""},
        "probes": [{"name": "app.planckly.com", "status": "200"},
                   {"name": "www.app.planckly.com", "status": "200"}],
        "archived": None,
    }
    base.update(overrides)
    return base


def row(res: dict | None, status: str = "succeeded", kind: str = "preview") -> dict:
    return {"host": "api01", "kind": kind, "status": status, "result": res,
            "output": "", "id": "x"}


ADD = build_add(["app.planckly.com", "www.app.planckly.com"], "localhost", "8080", "64m", config())


# --------------------------------------------------------------------- vhostrender

def test_the_confirm_page_renders_the_helper_s_own_file():
    text = vhostrender.preview_text(config(), ADD)
    assert text["kind"] == "file"
    assert text["path"] == "/etc/nginx/sites-available/app.planckly.com"
    assert text["text"].startswith("# managed-by: nginx-add-proxy")
    assert "# site: app.planckly.com" in text["text"]
    assert "server_name app.planckly.com www.app.planckly.com;" in text["text"]
    assert "proxy_pass http://localhost:8080;" in text["text"]
    assert "client_max_body_size 64m;" in text["text"]


def test_the_text_is_byte_identical_to_what_the_helper_renders():
    """The whole point: one renderer. If this ever differs, the preview is lying."""
    module = vhostrender.helper_module(config())
    live = os.path.join(os.environ.get("NAP_LE_DIR", "/etc/letsencrypt"), "live",
                        "app.planckly.com")
    blocks = [{"names": ["app.planckly.com", "www.app.planckly.com"],
               "upstream_host": "localhost", "upstream_port": 8080, "max_body": "64m",
               "cert": os.path.join(live, "fullchain.pem"),
               "key": os.path.join(live, "privkey.pem"),
               "cert_name": "app.planckly.com"}]
    expected = module.render_file(site="app.planckly.com", blocks=blocks)
    assert vhostrender.preview_text(config(), ADD)["text"] == expected


def test_a_block_change_renders_just_the_block():
    change = build_add_block("app.planckly.com", "shop.planckly.com", "localhost", "9090",
                             "32m", config())
    text = vhostrender.preview_text(config(), change)
    assert text["kind"] == "block"
    assert text["text"].startswith("# block: shop.planckly.com")
    assert "# managed-by" not in text["text"], "an appended block does not repeat the file header"


def test_issue_cert_and_add_names_touch_no_file():
    issue = build_issue_cert("app.planckly.com", "shop.planckly.com", config())
    assert vhostrender.preview_text(config(), issue)["kind"] == "none"
    names = build_add_names("app.planckly.com", "api.planckly.com", config(),
                            block="app.planckly.com")
    assert vhostrender.preview_text(config(), names)["kind"] == "none"


def test_the_helper_is_loaded_from_the_configured_command():
    assert vhostrender.helper_path(config()) == HELPER
    two_part = config(helper='"/usr/bin/python3" "%s"' % HELPER)
    assert vhostrender.helper_path(two_part) == HELPER


# --------------------------------------------------------------------------- steps

def keys(steps_list: list[dict]) -> list[str]:
    return [step["key"] for step in steps_list]


def test_the_timeline_is_the_helper_s_sequence_in_order():
    steps_list = steps.steps_for(row(result()), ADD, config())
    assert keys(steps_list) == ["prereqs", "cert", "vhost", "test", "reload", "probe"]
    assert [step["state"] for step in steps_list] == ["done"] * 6
    assert all(step["kind"] == "auto" for step in steps_list)
    assert [step["mark"] for step in steps_list] == ["done"] * 6


def test_a_missing_dns_record_is_a_step_the_user_must_take():
    missing = result(prereqs=[
        {"name": "app.planckly.com", "required": True, "registered": True, "cname_ok": True,
         "cname_target": "app.auth.acme-dns.io"},
        {"name": "demo.planckly.com", "required": True, "registered": False, "cname_ok": False,
         "cname_target": ""},
    ])
    step = steps.steps_for(row(missing), ADD, config())[0]
    assert step["key"] == "prereqs"
    assert step["kind"] == "user" and step["state"] == "waiting" and step["mark"] == "user"
    assert step["mark_title"] == "Your step: the console cannot do this one"
    assert step["register"] == ["demo.planckly.com"], step["register"]
    assert step["records"] == [], \
        "a record only makes sense once the name is registered and has a target"
    assert step["lines"] == [], "the page must not hand out CLI commands any more"
    assert "Register the name here" in step["note"]


def test_the_prereq_table_says_what_is_missing_for_each_name():
    """A table, because "registered" and "resolved" are different questions per name."""
    missing = result(prereqs=[
        {"name": "app.planckly.com", "required": True, "registered": True, "cname_ok": True,
         "cname_target": "app.auth.acme-dns.io"},
        {"name": "demo.planckly.com", "required": True, "registered": False, "cname_ok": False,
         "cname_target": ""},
    ])
    step = steps.steps_for(row(missing), ADD, config())[0]
    table = step["table"]
    assert table["columns"] == ["Name", "acme-dns registration", "CNAME"]
    by_name = {line[0]["text"]: line for line in table["rows"]}
    assert by_name["app.planckly.com"][1] == {"text": "registered", "tone": "ok"}
    assert by_name["app.planckly.com"][2] == {"text": "ok", "tone": "ok"}
    assert by_name["demo.planckly.com"][1]["text"] == "not registered"
    assert by_name["demo.planckly.com"][2]["text"] == "no DNS entry found", \
        "the wording says what is missing, not 'not found (no registration)'"


def test_a_registered_name_without_its_record_shows_the_record_not_the_register_button():
    """The two buttons are exclusive: register first, then create the record, then Done."""
    registered_only = result(prereqs=[
        {"name": "demo.planckly.com", "required": True, "registered": True, "cname_ok": False,
         "cname_target": "demo.auth.acme-dns.io"},
    ])
    step = steps.steps_for(row(registered_only), ADD, config())[0]
    assert step["register"] == [], "nothing left to register"
    assert step["records"] == [{"name": "_acme-challenge.demo.planckly.com",
                                "target": "demo.auth.acme-dns.io"}]
    assert "press Done" in step["note"]
    assert "zone" in step["note"], \
        "the host field of a DNS panel may be relative to the zone; pasting the full name doubles it"


def test_a_failed_check_without_prereq_rows_is_not_reported_as_done():
    """The timeout returned only an error. No rows is not evidence that the CNAME resolves."""
    failed = {"schema": 1, "ok": False,
              "error": {"code": "unexpected",
                        "message": "TimeoutExpired: Command '['dig', ...]' timed out"}}
    step = steps.steps_for(row(failed, "failed"), ADD, config())[0]
    assert step["state"] == "failed", step
    assert step["mark"] == "robot"
    assert "unverified" in step["summary"]
    assert "already has a registration" not in step["summary"]


def test_an_existing_site_conflict_is_a_vhost_failure_not_a_dns_failure():
    failed = {"schema": 1, "ok": False,
              "error": {"code": "site_exists",
                        "message": "sites-available/x already exists — use add-names"}}
    steps_list = steps.steps_for(row(failed, "failed"), ADD, config())
    by_key = {step["key"]: step for step in steps_list}
    assert by_key["vhost"]["state"] == "failed"
    assert by_key["prereqs"]["state"] == "pending", \
        "the dry run stopped before it checked DNS; this is not an unverified DNS failure"
    assert "DNS" not in by_key["prereqs"]["summary"]


def test_a_dns_lookup_that_could_not_run_still_shows_the_record_and_done():
    unavailable = result(prereqs=[
        {"name": "demo.planckly.com", "required": True, "registered": True,
         "cname_ok": False, "cname_check": "unavailable", "cname_target": "demo.auth.acme-dns.io",
         "detail": "DNS check unavailable — the local resolver did not answer within 5s."},
    ])
    step = steps.steps_for(row(unavailable), ADD, config())[0]
    assert step["kind"] == "user" and step["state"] == "waiting"
    assert step["register"] == []
    assert step["records"] == [{"name": "_acme-challenge.demo.planckly.com",
                                "target": "demo.auth.acme-dns.io"}]
    assert "press Done" in step["note"]
    cell = step["table"]["rows"][0][2]
    assert cell == {"text": "DNS check unavailable", "tone": "bad"}


def test_a_failed_run_after_a_reused_certificate_does_not_mark_dns_failed():
    """A reuse needs no DNS row; a later failure (here a bad upstream) is not a DNS failure."""
    failed = result(ok=False, error={"code": "certbot_failed", "message": "boom"},
                    cert={"mode": "reuse", "cert_name": "app.planckly.com", "foreign": True},
                    prereqs=[])
    step = steps.steps_for(row(failed, "failed"), ADD, config())[0]
    assert step["state"] == "done", step
    assert "already has a registration" in step["summary"]


def test_the_shared_dns_step_has_one_record_for_every_host():
    registered_only = result(prereqs=[
        {"name": "demo.planckly.com", "required": True, "registered": True, "cname_ok": False,
         "cname_check": "missing", "cname_target": "demo.auth.acme-dns.io"},
    ])
    step = steps.steps_for(row(registered_only), ADD, config())[0]
    shared = steps.group_prereqs([step, step])
    assert shared["register"] == []
    assert shared["records"] == [{"name": "_acme-challenge.demo.planckly.com",
                                  "target": "demo.auth.acme-dns.io"}], \
        "one record for the whole change, not one per host"
    assert shared["kind"] == "user" and shared["state"] == "waiting"
    assert "same record" in shared["summary"]


def test_the_shared_dns_step_registers_a_name_once():
    missing = result(prereqs=[
        {"name": "demo.planckly.com", "required": True, "registered": False, "cname_ok": False,
         "cname_target": ""},
    ])
    step = steps.steps_for(row(missing), ADD, config())[0]
    shared = steps.group_prereqs([step, step])
    assert shared["register"] == ["demo.planckly.com"]
    assert shared["kind"] == "user" and shared["state"] == "waiting"
    assert "every selected host" in shared["note"]


def test_the_shared_dns_step_disappears_when_a_name_is_ready():
    ready = result(prereqs=[
        {"name": "demo.planckly.com", "required": True, "registered": True, "cname_ok": True,
         "cname_check": "ok", "cname_target": "demo.auth.acme-dns.io"},
    ])
    step = steps.steps_for(row(ready), ADD, config())[0]
    assert steps.group_prereqs([step, step]) is None, \
        "the shared DNS card is only shown while it still needs attention"


def test_a_step_that_cannot_be_done_yet_is_pending_with_its_number():
    steps_list = steps.steps_for(row(None, "queued"), ADD, config())
    assert keys(steps_list) == ["prereqs", "cert", "vhost", "test", "reload", "probe"]
    assert {step["state"] for step in steps_list} == {"pending"}
    assert {step["mark"] for step in steps_list} == {"number"}


def test_the_marks_are_done_tick_user_or_robot():
    """The badge is a fact, not decoration: done beats skipped beats kind, else a number."""
    cases = [({"kind": "auto", "state": "pending"}, "number"),
             ({"kind": "auto", "state": "done"}, "done"),
             ({"kind": "auto", "state": "skipped"}, "skipped"),
             ({"kind": "auto", "state": "failed"}, "robot"),
             ({"kind": "user", "state": "pending"}, "user"),
             ({"kind": "user", "state": "waiting"}, "user")]
    for step, expected in cases:
        decorated = steps.decorate([dict(step)])
        assert decorated[0]["mark"] == expected, decorated[0]
        assert decorated[0]["mark_title"] == steps.MARK_TITLES[expected]
        assert decorated[0]["mark_title"], "every mark needs a tooltip"


def test_an_expand_shows_the_expand_flag_and_every_name():
    expanding = result(cert={"mode": "expand", "cert_name": "app.planckly.com"})
    cert = steps.steps_for(row(expanding), ADD, config())[1]
    assert cert["key"] == "cert"
    joined = " ".join(cert["lines"])
    assert "--expand" in joined and "--cert-name app.planckly.com" in joined
    assert joined.count("-d ") == 2


def test_a_reused_certificate_runs_no_certbot():
    reused = result(cert={"mode": "reuse", "cert_name": "shared.planckly.com"})
    cert = steps.steps_for(row(reused), ADD, config())[1]
    assert cert["lines"] == []
    assert "No certificate call" in cert["summary"]


def test_the_vhost_step_carries_the_text_the_helper_would_write():
    vhost = steps.steps_for(row(result()), ADD, config())[2]
    assert vhost["body"] == result()["vhost"]["diff"]
    assert "/etc/nginx/sites-available/app.planckly.com" in vhost["summary"]


def test_a_failure_marks_its_step_and_skips_the_rest():
    failed = result(
        ok=False, error={"code": "certbot_failed", "message": "certbot failed"},
        nginx_test=None, reload=None, probes=[])
    steps_list = steps.steps_for(row(failed), ADD, config())
    states = {step["key"]: step["state"] for step in steps_list}
    assert states["prereqs"] == "done"
    assert states["cert"] == "failed"
    assert states["vhost"] == "skipped"
    assert states["probe"] == "skipped"
    marks = {step["key"]: step["mark"] for step in steps_list}
    assert marks["cert"] == "robot", "an automated step keeps its robot even when it failed"
    assert marks["vhost"] == "skipped"


def test_a_missing_auth_hook_fails_the_certificate_step_not_the_dns_one():
    """The DNS check passed; what is missing is the hook certbot would run."""
    failed = result(
        ok=False, error={"code": "hook_missing", "message": "hook missing"},
        nginx_test=None, reload=None, probes=[])
    steps_list = steps.steps_for(row(failed), ADD, config())
    states = {step["key"]: step["state"] for step in steps_list}
    assert states["prereqs"] == "done"
    assert states["cert"] == "failed"
    assert states["vhost"] == "skipped"


def test_issue_cert_has_no_vhost_step():
    issue = build_issue_cert("app.planckly.com", "shop.planckly.com", config())
    steps_list = steps.steps_for(row(result(vhost=None)), issue, config())
    assert "vhost" not in keys(steps_list)
    assert keys(steps_list) == ["prereqs", "cert", "test", "reload", "probe"]


def test_a_probe_failure_is_reported_per_name():
    probed = result(probes=[{"name": "app.planckly.com", "status": "200"},
                            {"name": "www.app.planckly.com", "status": "502"}])
    probe = steps.steps_for(row(probed), ADD, config())[-1]
    assert ("www.app.planckly.com", "HTTP 502") in probe["rows"]
    assert any("--resolve www.app.planckly.com:443:127.0.0.1" in line for line in probe["lines"])


# ------------------------------------------------------------------- register

def register_result(target: str = "", already: bool = False) -> dict:
    return {"schema": 1, "ok": True, "error": None, "action": "register",
            "dry_run": not already, "applied": already,
            "registrations_file": "/etc/letsencrypt/acme-dns/registrations.json",
            "names": [{"name": "demo.planckly.com", "cname": "_acme-challenge.demo.planckly.com",
                       "target": target, "already_registered": already}],
            "counts": {"before": 0, "after": 1 if already else 0}}


REGISTER = build_register(["demo.planckly.com"], config())


def test_a_registration_has_two_steps_the_second_one_yours():
    steps_list = steps.steps_for(row(register_result()), REGISTER, config())
    assert keys(steps_list) == ["register", "cname"]
    assert steps_list[0]["kind"] == "auto" and steps_list[0]["state"] == "pending"
    assert steps_list[0]["mark"] == "number", "not started yet, so it shows its number"
    assert steps_list[1]["kind"] == "user" and steps_list[1]["mark"] == "user"
    assert steps_list[1]["records"] == [{"name": "_acme-challenge.demo.planckly.com",
                                         "target": ""}]


def test_an_already_registered_name_needs_no_call():
    steps_list = steps.steps_for(row(register_result(target="demo.auth.acme-dns.io", already=True)),
                                 REGISTER, config())
    assert steps_list[0]["state"] == "done"
    assert "already registered" in steps_list[0]["summary"]
    assert steps_list[1]["state"] == "waiting", "the record is still yours to create"


def test_a_failed_registration_marks_the_call_and_skips_the_record():
    failed = register_result()
    failed.update({"ok": False, "error": {"code": "acme_dns_failed", "message": "boom"}})
    steps_list = steps.steps_for(row(failed), REGISTER, config())
    assert [step["state"] for step in steps_list] == ["failed", "skipped"]


def test_a_register_preview_is_pending_until_it_runs():
    steps_list = steps.steps_for(row(None, "queued"), REGISTER, config())
    assert keys(steps_list) == ["register", "cname"]
    assert {step["state"] for step in steps_list} == {"pending"}


def test_an_unregistered_name_offers_the_register_button_data():
    missing = result(prereqs=[
        {"name": "app.planckly.com", "required": True, "registered": True, "cname_ok": True,
         "cname_target": "app.auth.acme-dns.io"},
        {"name": "demo.planckly.com", "required": True, "registered": False, "cname_ok": False,
         "cname_target": ""},
    ])
    step = steps.steps_for(row(missing), ADD, config())[0]
    assert step["register"] == ["demo.planckly.com"], step["register"]
    assert step["kind"] == "user"


# ------------------------------------------------------------------ run state

def test_the_run_state_says_which_part_of_the_chain_you_are_looking_at():
    preview_queued = row(None, "queued")
    preview_running = row(None, "running")
    preview_ok = row(result())
    preview_failed = row(result(ok=False, error={"code": "prereq_missing"}), "failed")
    apply_queued = row(None, "queued", kind="apply")
    apply_running = row(None, "running", kind="apply")
    apply_ok = row(result(dry_run=False), kind="apply")
    apply_failed = row(result(ok=False, error={"code": "certbot_failed"}), "failed", "apply")
    apply_cancelled = row(None, "cancelled", kind="apply")

    assert "Dry run queued" in _run_state(preview_queued, None)
    assert "Dry run in progress" in _run_state(preview_running, None)
    assert "Dry run passed" in _run_state(preview_ok, None)
    assert "Dry run passed" in _run_state(preview_ok, apply_queued)
    assert "Real run in progress" in _run_state(preview_ok, apply_running)
    assert "followed automatically" in _run_state(preview_ok, apply_ok)
    assert "The real run stopped" in _run_state(preview_ok, apply_failed)
    assert "The real run was cancelled" in _run_state(preview_failed, apply_cancelled)
    assert "Cancelled: another host" in _run_state(None, apply_cancelled)
    assert "Queued" in _run_state(None, None)

# ------------------------------------------------ the helper is not a .py file on a host

def test_the_helper_loads_from_a_path_without_a_py_suffix(tmp_path):
    """`/usr/local/sbin/nginx-add-proxy` has no suffix; spec_from_file_location refuses that path."""
    import shutil

    from nginx_console.validate import build_add

    helper = tmp_path / "nginx-add-proxy"          # deliberately no .py
    shutil.copy(os.path.join(ROOT, "script", "nginx_add_proxy.py"), str(helper))
    cfg = config(helper='"%s"' % helper)  # a path with spaces must be quoted, as on a host
    change = build_add(["load.planckly.com"], "localhost", "8080", "64m", cfg)
    text = vhostrender.preview_text(cfg, change)
    assert "server_name load.planckly.com;" in text["text"]


def test_disable_enable_and_restore_run_only_the_vhost_gate():
    """No certificate and no DNS: the link moves (or the file is copied) then test and reload."""
    from nginx_console.validate import build_disable, build_enable, build_restore

    for change in (build_disable("app.planckly.com", config()),
                   build_enable("app.planckly.com", config()),
                   build_restore("app.planckly.com", "ab" * 32, config())):
        action = change.action
        payload = result(action=action, site="app.planckly.com", enabled=action != "disable",
                         vhost={"path": "/etc/nginx/sites-available/app.planckly.com",
                                "action": action, "summary": "Remove the sites-enabled entry.",
                                "diff": ""},
                         archive={"path": "/root/nginx-add-proxy/pre-x-app", "file": "pre-x-app",
                                  "size": 10, "mtime": "2026-12-05T00:00:00Z"},
                         archived=None)
        rows = steps.steps_for(
            {"result": payload, "status": "succeeded", "kind": "apply", "id": "x"},
            change, config())
        keys = [step["key"] for step in rows]
        assert keys == ["vhost", "test", "reload"], (action, keys)
        assert rows[0]["summary"] == "Remove the sites-enabled entry."


def test_edit_block_runs_only_the_vhost_gate():
    """Changing an upstream has no certificate and no DNS step — preview, test, reload."""
    from nginx_console.validate import build_edit_block

    change = build_edit_block("app.planckly.com", "app.planckly.com", "localhost", "8081",
                             "32m", config())
    payload = result(action="edit-block", site="app.planckly.com", block="app.planckly.com",
                     names={"before": ["app.planckly.com"], "after": ["app.planckly.com"],
                            "added": []},
                     cert={"mode": "unchanged", "cert_name": "app.planckly.com",
                           "foreign": False},
                     upstream={"host": "localhost", "port": 8081, "reachable": True},
                     max_body={"before": "64m", "after": "32m"},
                     vhost={"path": "/etc/nginx/sites-available/app.planckly.com",
                            "action": "update", "diff": ""})
    keys = [step["key"] for step in steps.steps_for(
        {"result": payload, "status": "succeeded", "kind": "apply", "id": "x"}, change, config())]
    assert "vhost" in keys and "test" in keys and "reload" in keys
    assert "cert" not in keys and "prereqs" not in keys


def test_remove_names_runs_only_the_vhost_gate():
    """Removing a name leaves the certificate alone: preview, test, reload."""
    from nginx_console.validate import build_remove_names

    change = build_remove_names("app.planckly.com", "www.app.planckly.com", config(),
                                block="app.planckly.com")
    payload = result(action="remove-names", site="app.planckly.com", block="app.planckly.com",
                     names={"before": ["app.planckly.com", "www.app.planckly.com"],
                            "after": ["app.planckly.com"], "removed": ["www.app.planckly.com"]},
                     cert={"mode": "unchanged", "cert_name": "app.planckly.com",
                           "foreign": False},
                     vhost={"path": "/etc/nginx/sites-available/app.planckly.com",
                            "action": "update", "diff": ""})
    keys = [step["key"] for step in steps.steps_for(
        {"result": payload, "status": "succeeded", "kind": "apply", "id": "x"}, change, config())]
    assert "vhost" in keys and "cert" not in keys and "prereqs" not in keys


def test_the_review_plan_uses_the_blocks_own_lineage():
    """VERIFY A7 follow-up: adding a name showed `request.names[0]` as the lineage to expand."""
    request = build_add_names("chat2.planckly.com", ["loyalty.planckly.com"],
                              config(), block="chat2.planckly.com")
    plan = {"cert": {"mode": "expand", "cert_name": "chat2.planckly.com"},
            "names": {"after": ["chat2.planckly.com", "promo.planckly.com",
                                "loyalty.planckly.com"]}}
    steps_list = steps.steps_for(
        {"host": "api01", "kind": "preview", "status": "queued", "result": None,
         "output": "", "id": "plan"}, request, config(), plan=plan)
    by_key = {step["key"]: step for step in steps_list}
    rows = dict(by_key["cert"]["rows"])
    assert rows["lineage"] == "chat2.planckly.com"
    assert rows["covers"] == "chat2.planckly.com, promo.planckly.com, loyalty.planckly.com"
    line = by_key["cert"]["lines"][0]
    assert "--cert-name chat2.planckly.com" in line
    assert "-d loyalty.planckly.com" in line
    assert by_key["prereqs"]["state"] == "pending"
    assert "dry run checks" in by_key["prereqs"]["summary"], \
        "the review must not claim a check it has not run"


def test_a_proxy_only_add_has_no_dns_or_certificate_step():
    request = build_add(["plain.planckly.com"], "localhost", "8080", "64m", config(),
                        no_cert=True)
    steps_list = steps.steps_for(
        {"host": "api01", "kind": "preview", "status": "queued", "result": None,
         "output": "", "id": "plan"}, request, config())
    keys = [step["key"] for step in steps_list]
    assert keys == ["vhost", "test", "reload"], keys
    assert "prereqs" not in keys and "cert" not in keys


def test_extract_with_its_own_certificate_crosses_out_dns_and_cert():
    """A reuse extraction has no DNS step and no issuance; both rows are skipped."""
    request = ChangeRequest(action="extract-block", names=["fixtainer.api-dev.planckly.com"],
                            site="homepc.ddns.net", block="fixtainer.api-dev.planckly.com")
    plan = {"cert": {"mode": "reuse", "cert_name": "fixtainer.api-dev.planckly.com"},
            "names": {"after": ["fixtainer.api-dev.planckly.com"]}}
    steps_list = steps.steps_for(
        {"host": "api-server", "kind": "preview", "status": "queued", "result": None,
         "output": "", "id": "plan"}, request, config(), plan=plan)
    by_key = {step["key"]: step for step in steps_list}
    assert by_key["prereqs"]["state"] == "skipped"
    assert by_key["cert"]["state"] == "skipped"
    assert by_key["prereqs"]["mark"] == "skipped" and by_key["cert"]["mark"] == "skipped"
    assert "No DNS" in by_key["prereqs"]["summary"]
    assert "no certificate is issued" in by_key["cert"]["summary"]
    assert by_key["extract"]["state"] == "pending"


def test_a_names_only_add_has_no_dns_or_certificate_step():
    request = build_add_names("app.planckly.com", ["later.planckly.com"], config(),
                              block="app.planckly.com", no_cert=True)
    steps_list = steps.steps_for(
        {"host": "api01", "kind": "preview", "status": "queued", "result": None,
         "output": "", "id": "plan"}, request, config())
    keys = [step["key"] for step in steps_list]
    assert keys == ["vhost", "test", "reload", "probe"], keys
    assert "prereqs" not in keys and "cert" not in keys


def test_the_http_command_for_an_existing_vhost_is_certonly():
    change = ChangeRequest(action="add-names", names=["later.planckly.com"],
                           site="app.planckly.com", block="app.planckly.com", no_cert=True)
    command = _http_cert_command(change, cert_name="app.planckly.com",
                                 names=["app.planckly.com", "later.planckly.com"])
    assert command.startswith("sudo certbot certonly --nginx --expand")
    assert "--cert-name app.planckly.com" in command
    assert "-d app.planckly.com" in command and "-d later.planckly.com" in command
    assert "systemctl reload nginx" in command
