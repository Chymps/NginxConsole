"""`register NAME...` — the acme-dns registration the console used to hand to the CLI.

It exists so adding a domain needs no shell: the operator clicks Register, the console shows
the CNAME, and the only manual act left is creating that record at the DNS provider. It is
additive and reversible — no nginx write, no certificate, no reload — and the one thing it
touches is `registrations.json`, atomically and with a backup.
"""
from __future__ import annotations

import json
import os

REG = ("acme-dns", "registrations.json")


def reg_path(env):
    return os.path.join(env.le, *REG)


def write_reg(env, data):
    path = reg_path(env)
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(data, handle)
    return path


def read_reg(env):
    with open(reg_path(env), "r", encoding="utf-8") as handle:
        return json.load(handle)


def response_file(env, fulldomain="demo.auth.acme-dns.io", **overrides):
    payload = {"username": "u", "password": "p", "subdomain": "s",
               "fulldomain": fulldomain}
    payload.update(overrides)
    path = os.path.join(env.root, "acme-register.json")
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return path


def test_registering_a_name_reports_the_cname_to_create(env):
    write_reg(env, {"existing.planckly.com": {"fulldomain": "existing.auth.acme-dns.io"}})
    env.extra_env = {"NAP_ACME_REGISTER_FILE": response_file(env)}
    result = env.run("register", "demo.planckly.com", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["action"] == "register" and payload["applied"] is True
    row = payload["names"][0]
    assert row["name"] == "demo.planckly.com"
    assert row["cname"] == "_acme-challenge.demo.planckly.com"
    assert row["target"] == "demo.auth.acme-dns.io"
    assert row["already_registered"] is True
    assert payload["counts"] == {"before": 1, "after": 2}
    stored = read_reg(env)
    assert stored["demo.planckly.com"]["fulldomain"] == "demo.auth.acme-dns.io"
    assert stored["existing.planckly.com"], "the existing registration is kept"


def test_an_already_registered_name_calls_nothing(env):
    write_reg(env, {"demo.planckly.com": {"fulldomain": "demo.auth.acme-dns.io"}})
    # a seam path that does not exist: if the code called out, this would fail
    env.extra_env = {"NAP_ACME_REGISTER_FILE": os.path.join(env.root, "nope.json")}
    result = env.run("register", "demo.planckly.com", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["applied"] is True and payload["names"][0]["target"] == "demo.auth.acme-dns.io"
    assert payload["counts"] == {"before": 1, "after": 1}


def test_dry_run_calls_nothing_and_writes_nothing(env):
    path = write_reg(env, {})
    before = open(path, "rb").read()
    env.extra_env = {"NAP_ACME_REGISTER_FILE": os.path.join(env.root, "nope.json")}
    result = env.run("register", "demo.planckly.com", "--dry-run", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["dry_run"] is True and payload["applied"] is False
    assert payload["names"][0]["target"] == "" and payload["names"][0]["already_registered"] is False
    assert open(path, "rb").read() == before, "a dry run must not touch registrations.json"


def test_a_backup_is_kept_and_the_file_is_private(env):
    write_reg(env, {})
    env.extra_env = {"NAP_ACME_REGISTER_FILE": response_file(env)}
    assert env.run("register", "demo.planckly.com").rc == 0
    directory = os.path.dirname(reg_path(env))
    backups = [n for n in os.listdir(directory) if ".bak-" in n]
    assert backups, "no backup was written"
    if os.name == "posix":
        assert (os.stat(reg_path(env)).st_mode & 0o777) == 0o600


def test_a_missing_registrations_file_is_explained(env):
    result = env.run("register", "demo.planckly.com", "--json")
    assert result.rc == 3, result
    assert result.json["error"]["code"] == "registrations_missing"
    assert "deploy/install.sh" in result.json["error"]["message"]


def test_an_invalid_name_is_refused(env):
    write_reg(env, {})
    result = env.run("register", "not a name", "--json")
    assert result.rc == 2, result
    assert result.json["error"]["code"] == "invalid_name"


def test_a_bad_response_does_not_half_write(env):
    path = write_reg(env, {"existing.planckly.com": {"fulldomain": "x.auth.acme-dns.io"}})
    before = open(path, "rb").read()
    env.extra_env = {"NAP_ACME_REGISTER_FILE": response_file(env, fulldomain="")}
    result = env.run("register", "demo.planckly.com", "--json")
    assert result.rc == 4, result
    assert result.json["error"]["code"] == "acme_dns_failed"
    assert open(path, "rb").read() == before, "a failed registration must not change the file"


def test_registering_never_touches_nginx(env):
    write_reg(env, {})
    env.extra_env = {"NAP_ACME_REGISTER_FILE": response_file(env)}
    sites_before = sorted(os.listdir(os.path.join(env.nginx, "sites-available")))
    assert env.run("register", "demo.planckly.com").rc == 0
    assert sorted(os.listdir(os.path.join(env.nginx, "sites-available"))) == sites_before
    assert env.calls("nginx") == [] and env.calls("systemctl") == [] and env.calls("certbot") == []


def test_human_output_names_the_record(env):
    write_reg(env, {})
    env.extra_env = {"NAP_ACME_REGISTER_FILE": response_file(env)}
    result = env.run("register", "demo.planckly.com")
    assert result.rc == 0, result
    assert "_acme-challenge.demo.planckly.com" in result.out
    assert "CNAME" in result.out and "demo.auth.acme-dns.io" in result.out

# ---------------------------------------------------------------- sharing across hosts

def test_share_puts_the_credentials_in_the_json_and_nowhere_else(env):
    """The console copies a registration to the second host; that needs the credentials once."""
    write_reg(env, {})
    env.extra_env = {"NAP_ACME_REGISTER_FILE": response_file(env)}
    result = env.run("register", "share.planckly.com", "--share", "--json")
    assert result.rc == 0, result
    row = result.json["names"][0]
    assert result.json["shared"] is True
    assert row["registration"]["fulldomain"]
    assert row["registration"]["username"] and row["registration"]["password"]
    assert "share.planckly.com" in read_reg(env)
    # without --share the credential fields are absent, so a queued job cannot leak them
    write_reg(env, {})
    env.extra_env = {"NAP_ACME_REGISTER_FILE": response_file(env)}
    plain = env.run("register", "plain.planckly.com", "--json")
    assert "registration" not in plain.json["names"][0]
    assert "shared" not in plain.json


def test_adopt_writes_the_registration_it_is_given_and_calls_nothing(env):
    write_reg(env, {})
    payload = {"adopt.planckly.com": {
        "username": "u", "password": "p", "subdomain": "sub",
        "fulldomain": "adopt.planckly.com.auth.acme-dns.io"}}
    result = env.run("register", "adopt.planckly.com", "--adopt", "--json",
                     stdin=json.dumps(payload))
    assert result.rc == 0, result
    assert result.json["adopted"] is True
    row = result.json["names"][0]
    assert row["target"] == "adopt.planckly.com.auth.acme-dns.io"
    assert row["already_registered"] is True
    assert read_reg(env)["adopt.planckly.com"]["username"] == "u"
    assert env.calls("acme-register") == [], "adopting must not call the acme-dns API"


def test_adopt_without_a_payload_for_the_name_fails_before_writing(env):
    write_reg(env, {"keep.planckly.com": {"fulldomain": "keep.auth.acme-dns.io"}})
    before = read_reg(env)
    result = env.run("register", "missing.planckly.com", "--adopt", "--json", stdin="{}")
    assert result.rc == 3, result
    assert result.json["error"]["code"] == "prereq_missing"
    assert read_reg(env) == before


def test_adopt_with_broken_json_is_a_usage_error(env):
    write_reg(env, {})
    result = env.run("register", "x.planckly.com", "--adopt", "--json", stdin="{not json")
    assert result.rc == 2, result
    assert result.json["error"]["code"] == "usage"
