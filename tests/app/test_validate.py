"""The console-side validator: shared vectors plus the policies only the console has."""
import json
import os
import sys

import pytest

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from nginx_console.config import Config, Upstream  # noqa: E402
from nginx_console.validate import (  # noqa: E402
    ChangeRequest,
    Invalid,
    build_add,
    build_add_block,
    build_add_names,
    build_issue_cert,
    build_register,
    helper_argv,
    normalise_names,
)

VECTORS = os.path.join(ROOT, "tests", "vectors", "names.json")
with open(VECTORS, encoding="utf-8") as handle:
    DATA = json.load(handle)


def config(**overrides) -> Config:
    base = dict(
        host_id="api01", hosts=["api01", "api02"], base_url="https://nginx.planckly.com",
        listen="127.0.0.1:9100", helper="/usr/local/sbin/nginx-add-proxy",
        upstream_hosts=[Upstream("This server (localhost)", "localhost"),
                        Upstream("Server 01 (api01)", "192.168.1.5")],
        allowed_suffixes=["planckly.com"], display_timezone="Europe/London",
        deny_ports=[22, 9100], snapshot_interval_s=300, apply_timeout_s=900,
        preview_timeout_s=60, secret_key="k" * 44, database_url="postgresql://x/y",
    )
    base.update(overrides)
    return Config(**base)


@pytest.mark.parametrize("name", DATA["valid_names"])
def test_valid_names(name):
    assert build_add([name], "localhost", "8080", "64m", config()).names == [name.lower()]


@pytest.mark.parametrize("name", DATA["invalid_names"])
def test_invalid_names(name):
    with pytest.raises(Invalid):
        build_add([name], "localhost", "8080", "64m", config())


@pytest.mark.parametrize("case", DATA["normalised_names"])
def test_normalisation(case):
    assert normalise_names([case["input"]]) == [case["expected"]]


def test_suffix_is_enforced_by_the_console():
    with pytest.raises(Invalid) as bad:
        build_add(["app.example.com"], "localhost", "8080", "64m", config())
    assert "planckly.com" in bad.value.message


def test_upstream_must_come_from_the_config():
    with pytest.raises(Invalid):
        build_add(["app.planckly.com"], "172.17.0.1", "8080", "64m", config())
    assert build_add(["app.planckly.com"], "192.168.1.5", "8080", "64m", config())


def test_denied_port():
    with pytest.raises(Invalid) as bad:
        build_add(["app.planckly.com"], "localhost", "9100", "64m", config())
    assert "reserved" in bad.value.message


def test_max_names():
    names = ["n%d.planckly.com" % i for i in range(26)]
    with pytest.raises(Invalid):
        build_add(names, "localhost", "8080", "64m", config())


def test_hash_is_stable_and_order_sensitive():
    one = build_add(["a.planckly.com", "b.planckly.com"], "localhost", "8080", "64m", config())
    same = build_add(["a.planckly.com", "b.planckly.com"], "localhost", "8080", "64m", config())
    other = build_add(["b.planckly.com", "a.planckly.com"], "localhost", "8080", "64m", config())
    assert one.args_hash() == same.args_hash()
    assert one.args_hash() != other.args_hash()


def test_helper_argv_shapes():
    add = build_add(["a.planckly.com", "b.planckly.com"], "192.168.1.5", "8080", "8m", config())
    argv = helper_argv(add, "/usr/local/sbin/nginx-add-proxy", dry_run=True)
    assert argv == ["/usr/local/sbin/nginx-add-proxy", "add", "a.planckly.com", "8080",
                    "--host", "192.168.1.5", "--max-body", "8m",
                    "--alias", "b.planckly.com", "--dry-run", "--json"]
    names = build_add_names("a.planckly.com", "c.planckly.com", config())
    assert helper_argv(names, "/h", dry_run=False) == [
        "/h", "add-names", "a.planckly.com", "c.planckly.com", "--json"]


def test_no_shell_metacharacters_survive():
    for name in DATA["invalid_names"]:
        with pytest.raises(Invalid):
            build_add([name], "localhost", "8080", "64m", config())


def test_the_shared_dns_flag_round_trips_before_dry_run():
    base = build_add(["a.planckly.com"], "localhost", "8080", "64m", config())
    args = dict(base.as_args())
    args["dns_checked"] = True
    checked = ChangeRequest.from_args(args)
    assert checked.dns_checked is True
    rebuilt = ChangeRequest.from_args(checked.as_args())
    assert rebuilt == checked
    argv = helper_argv(rebuilt, "/h", dry_run=True)
    assert "--dns-checked" in argv
    assert argv.index("--dns-checked") < argv.index("--dry-run") < argv.index("--json")


def test_helper_argv_accepts_an_interpreter_prefix():
    add = build_add(["a.planckly.com"], "localhost", "8080", "64m", config())
    argv = helper_argv(add, '"C:\\python.exe" "C:\\app\\helper.py"', dry_run=True)
    assert argv[0] == "C:\\python.exe"
    assert argv[1] == "C:\\app\\helper.py"
    assert argv[2] == "add"

def test_a_stored_request_survives_a_round_trip():
    """Regression: the job runner used to drop `block` when rebuilding the request."""
    original = build_add_names("app.planckly.com", "api.planckly.com", config(),
                               block="app.planckly.com")
    rebuilt = ChangeRequest.from_args(original.as_args())
    assert rebuilt == original
    assert rebuilt.block == "app.planckly.com"
    assert helper_argv(rebuilt, "/h", dry_run=False) == [
        "/h", "add-names", "app.planckly.com", "api.planckly.com",
        "--block", "app.planckly.com", "--json"]


def test_add_block_request_round_trip():
    original = build_add_block("app.planckly.com", ["shop.planckly.com", "www.shop.planckly.com"],
                               "localhost", "9090", "32m", config())
    rebuilt = ChangeRequest.from_args(original.as_args())
    assert rebuilt == original
    argv = helper_argv(rebuilt, "/h", dry_run=True)
    assert argv[1:5] == ["add-block", "app.planckly.com", "shop.planckly.com", "9090"]
    assert "--alias" in argv and "www.shop.planckly.com" in argv

def test_issue_cert_round_trip():
    original = build_issue_cert("app.planckly.com", "shop.app.planckly.com", config())
    assert helper_argv(original, "/h", dry_run=False) == [
        "/h", "issue-cert", "app.planckly.com", "--block", "shop.app.planckly.com", "--json"]
    assert ChangeRequest.from_args(original.as_args()) == original


def test_register_request_round_trip():
    """Registering is a dry run in a preview and a real call in an apply — same argv shape."""
    original = build_register(["demo.planckly.com"], config())
    assert helper_argv(original, "/h", dry_run=False) == [
        "/h", "register", "demo.planckly.com", "--json"]
    assert helper_argv(original, "/h", dry_run=True) == [
        "/h", "register", "demo.planckly.com", "--dry-run", "--json"]
    assert ChangeRequest.from_args(original.as_args()) == original


def test_a_legacy_dot_conf_site_is_a_valid_site_argument():
    """The console's site is the file name; a `.conf` suffix must not be read as a domain.

    It used to be: `check_name("promocue.planckly.com.conf")` fails the suffix rule, so every
    add-names on a legacy file came back 422 with "%s is not under planckly.com" — on exactly
    the files the rename hint exists for.
    """
    cfg = config()
    change = build_add_names("promocue.planckly.com.conf", "shop.planckly.com", cfg)
    assert change.site == "promocue.planckly.com.conf"
    argv = helper_argv(change, "/usr/local/sbin/nginx-add-proxy", dry_run=True)
    assert argv[1] == "add-names"
    assert argv[2] == "promocue.planckly.com.conf", argv


def test_the_other_existing_site_actions_accept_a_dot_conf_site():
    cfg = config()
    block = build_add_block("app.planckly.com.conf", "shop.app.planckly.com", "localhost",
                            "9090", "32m", cfg)
    assert block.site == "app.planckly.com.conf"
    issue = build_issue_cert("app.planckly.com.conf", "app.planckly.com", cfg)
    assert issue.site == "app.planckly.com.conf"
    assert issue.block == "app.planckly.com", "the block is still a domain"


@pytest.mark.parametrize("site", ["", "   ", "../etc/passwd", "a/b", "-x", "..", ".hidden",
                                  "a" * 300])
def test_a_site_that_is_not_a_file_name_is_refused(site):
    with pytest.raises(Invalid):
        build_add_names(site, "shop.planckly.com", config())


def test_a_block_is_still_validated_as_a_domain():
    with pytest.raises(Invalid):
        build_add_names("app.planckly.com", "shop.planckly.com", config(), block="not a domain")

# ------------------------------------------------ extracting a block (the request type)

def test_extract_block_is_a_site_and_an_opaque_block():
    from nginx_console.validate import build_extract_block, helper_argv

    change = build_extract_block("planckly", "chat2.planckly.com", False, config())
    assert change.action == "extract-block"
    assert change.site == "planckly" and change.block == "chat2.planckly.com"
    argv = helper_argv(change, "/usr/local/sbin/nginx-add-proxy", dry_run=False)
    tail = [part for part in argv if part != "--json"]
    assert tail[-3:] == ["extract-block", "planckly", "chat2.planckly.com"], argv


def test_extract_block_keep_cert_is_a_flag_in_the_argv():
    from nginx_console.validate import build_extract_block, helper_argv

    change = build_extract_block("planckly", "chat2.planckly.com", True, config())
    argv = helper_argv(change, "/usr/local/sbin/nginx-add-proxy", dry_run=False)
    assert "--keep-cert" in argv, argv
    assert change.args_hash() != build_extract_block("planckly", "chat2.planckly.com", False,
                                                     config()).args_hash()


def test_extract_block_accepts_the_default_server_block_and_refuses_junk():
    from nginx_console.validate import Invalid, build_extract_block

    assert build_extract_block("planckly", "_", False, config()).block == "_"
    for bad in ("", "  ", "a b", "a\nb", "-x", "x" * 300):
        with pytest.raises(Invalid):
            build_extract_block("planckly", bad, False, config())


def test_disable_and_enable_are_site_only_requests():
    from nginx_console.validate import build_disable, build_enable

    for action, change in (("disable", build_disable("app.planckly.com", config())),
                           ("enable", build_enable("app.planckly.com", config()))):
        assert change.action == action and change.site == "app.planckly.com"
        argv = helper_argv(change, "/usr/local/sbin/nginx-add-proxy", dry_run=False)
        assert argv[:3] == ["/usr/local/sbin/nginx-add-proxy", action, "app.planckly.com"], argv
        assert "--json" in argv
        assert ChangeRequest.from_args(change.as_args()) == change


def test_restore_carries_the_archive_in_argv_and_the_job_row():
    from nginx_console.validate import build_restore

    archive = "abababababababababababababababababababababababababababababababab"
    change = build_restore("app.planckly.com", archive, config())
    assert change.action == "restore" and change.archive == archive
    argv = helper_argv(change, "/usr/local/sbin/nginx-add-proxy", dry_run=False)
    assert argv[:3] == ["/usr/local/sbin/nginx-add-proxy", "restore", "app.planckly.com"]
    assert argv[3] == archive and "--json" in argv
    assert ChangeRequest.from_args(change.as_args()) == change, "a queued job must keep the version"


def test_restore_refuses_an_unsafe_archive_value():
    from nginx_console.validate import build_restore

    # A path names one host's copy, so the console refuses it too: restore is by content (VERIFY A2).
    for bad in ("", "   ", "-rx", "a\nb", "a\tb", "x" * 1025, "ab" * 31,
                "/root/nginx-add-proxy/pre-20260101000000-app.planckly.com"):
        with pytest.raises(Invalid):
            build_restore("app.planckly.com", bad, config())


def test_edit_block_round_trips_through_the_argv():
    from nginx_console.validate import build_edit_block

    change = build_edit_block("app.planckly.com", "app.planckly.com", "localhost", "8081",
                              "32m", config())
    argv = helper_argv(change, "/usr/local/sbin/nginx-add-proxy", dry_run=False)
    assert argv[:5] == ["/usr/local/sbin/nginx-add-proxy", "edit-block", "app.planckly.com",
                        "--block", "app.planckly.com"]
    assert argv[argv.index("--port") + 1] == "8081"
    assert argv[argv.index("--max-body") + 1] == "32m"
    assert "--json" in argv
    assert ChangeRequest.from_args(change.as_args()) == change, "a queued job must keep every field"


def test_remove_names_round_trips_through_the_argv():
    from nginx_console.validate import build_remove_names

    change = build_remove_names("app.planckly.com", "www.app.planckly.com", config(),
                                block="app.planckly.com")
    argv = helper_argv(change, "/usr/local/sbin/nginx-add-proxy", dry_run=False)
    assert argv[1:4] == ["remove-names", "app.planckly.com", "www.app.planckly.com"]
    assert argv[argv.index("--block") + 1] == "app.planckly.com"
    assert ChangeRequest.from_args(change.as_args()) == change


def test_no_cert_request_round_trip_and_argv():
    original = build_add(["plain.planckly.com"], "localhost", "8080", "64m", config(),
                         no_cert=True)
    rebuilt = ChangeRequest.from_args(original.as_args())
    assert rebuilt == original and rebuilt.no_cert is True
    argv = helper_argv(rebuilt, "/h", dry_run=False)
    assert "--no-cert" in argv


def test_a_names_only_add_round_trips_and_passes_no_cert(monkeypatch):
    original = build_add_names("app.planckly.com", ["later.planckly.com"], config(),
                               block="app.planckly.com", no_cert=True)
    rebuilt = ChangeRequest.from_args(original.as_args())
    assert rebuilt == original and rebuilt.no_cert is True
    argv = helper_argv(rebuilt, "/h", dry_run=False)
    assert "--no-cert" in argv
