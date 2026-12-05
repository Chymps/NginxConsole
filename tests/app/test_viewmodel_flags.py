"""Site flags and host cards: the wording the overview shows, and when it shows it.

The flag once read "one host only" for every site whenever a single-host config was used
(`on_both_hosts` was `len(site.hosts) > 1`, which is false for a one-host cluster). It now
names the hosts the site is actually on, and only fires when a host that is *reporting* does
not have the site — a host with no snapshot at all is a host-table problem, not a site flag.
"""
from __future__ import annotations

import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from nginx_console import inventory, viewmodel  # noqa: E402
from nginx_console.config import Config, Upstream  # noqa: E402


def config(hosts=("api01", "api02"), host_id="api01") -> Config:
    return Config(
        host_id=host_id, hosts=list(hosts), base_url="https://nginx.planckly.com",
        listen="127.0.0.1:9100", helper="/usr/local/sbin/nginx-add-proxy",
        upstream_hosts=[Upstream(label="This server", value="localhost")],
        allowed_suffixes=["planckly.com"], display_timezone="Europe/London",
        deny_ports=[22], snapshot_interval_s=300, apply_timeout_s=900, preview_timeout_s=60,
    )


def site_row(file: str, names: list[str], port: int = 8080) -> dict:
    return {
        "file": file, "managed": True, "enabled": True,
        "managed_info": {
            "site": names[0], "names": list(names), "upstream_host": "localhost",
            "upstream_port": port, "max_body": "64m", "cert_name": names[0],
            "cert_owned": True, "missing_in_cert": [],
        },
        "servers": [{
            "names": list(names), "listen": ["443 ssl"], "proxy_pass": "http://localhost:%d" % port,
            "root": None, "return": None,
            "ssl_certificate": "/etc/letsencrypt/live/%s/fullchain.pem" % names[0],
            "cert_path_exists": True, "locations": 1, "location_list": [],
        }],
        "raw": "server { }", "raw_bytes": 11, "raw_truncated": False,
    }


def snapshot(cfg: Config, host: str, files: list[tuple[str, list[str]]], age: int = 10) -> dict:
    sites = [site_row(file, names) for file, names in files]
    return {"host": host, "taken_at": None, "ok": True, "error": None,
            "data": {"certs": [], "nginx": {"version": "1.24.0", "test_ok": True,
                                            "active": True, "test_output": ""},
                     "sites": sites},
            "app_version": "0.1.0", "config_hash": inventory.config_hash(cfg), "age_s": age}


def model(snapshots: dict, cfg: Config | None = None, queue: dict | None = None):
    cfg = cfg or config()
    cards = inventory.host_cards(snapshots, cfg, queue or {})
    return viewmodel.build(snapshots, cfg, cards, [])


APP = [("app.planckly.com", ["app.planckly.com", "www.app.planckly.com"])]


def test_a_site_missing_from_a_reporting_host_names_the_host_it_is_on():
    cfg = config()
    snapshots = {"api01": snapshot(cfg, "api01", APP), "api02": snapshot(cfg, "api02", [])}
    site = model(snapshots, cfg).site("app.planckly.com")
    assert site.missing_hosts == ["api02"]
    assert "only on api01" in site.flags, site.flags
    assert "one host only" not in site.flags


def test_a_site_on_every_reporting_host_is_not_flagged():
    cfg = config()
    snapshots = {"api01": snapshot(cfg, "api01", APP), "api02": snapshot(cfg, "api02", APP)}
    site = model(snapshots, cfg).site("app.planckly.com")
    assert site.missing_hosts == []
    assert not [flag for flag in site.flags if flag.startswith("only on")], site.flags


def test_a_silent_host_does_not_flag_every_site():
    """api02 is down: its row says so. Twenty sites tagged 'only on api01' would bury it."""
    cfg = config()
    snapshots = {"api01": snapshot(cfg, "api01", APP)}
    site = model(snapshots, cfg).site("app.planckly.com")
    assert site.missing_hosts == []
    assert not [flag for flag in site.flags if flag.startswith("only on")], site.flags


def test_a_single_host_cluster_has_no_such_flag():
    cfg = config(hosts=("dev",), host_id="dev")
    snapshots = {"dev": snapshot(cfg, "dev", APP)}
    site = model(snapshots, cfg).site("app.planckly.com")
    assert site.flags == [], site.flags


def test_three_hosts_name_every_host_the_site_is_on():
    cfg = config(hosts=("api01", "api02", "api03"))
    snapshots = {"api01": snapshot(cfg, "api01", APP), "api02": snapshot(cfg, "api02", APP),
                 "api03": snapshot(cfg, "api03", [])}
    site = model(snapshots, cfg).site("app.planckly.com")
    assert "only on api01, api02" in site.flags, site.flags


def test_host_cards_carry_the_queue_even_without_a_snapshot():
    cfg = config()
    queue = {"api01": {"queued": 0, "running": 1}, "api02": {"queued": 3, "running": 0}}
    cards = inventory.host_cards({"api01": snapshot(cfg, "api01", APP)}, cfg, queue)
    by_host = {card["host"]: card for card in cards}
    assert by_host["api01"]["running"] == 1 and by_host["api01"]["queued"] == 0
    # a host with no inventory at all can still have work waiting for it: that is the
    # "console down, job stuck in queued" case the table exists to show
    assert by_host["api02"]["seen"] is False
    assert by_host["api02"]["queued"] == 3


def test_host_cards_mark_a_host_stale_after_three_intervals():
    cfg = config()
    snapshots = {"api01": snapshot(cfg, "api01", APP, age=899),
                 "api02": snapshot(cfg, "api02", APP, age=901)}
    cards = {card["host"]: card for card in inventory.host_cards(snapshots, cfg, {})}
    assert cards["api01"]["stale"] is False
    assert cards["api02"]["stale"] is True, "3 x 300s = 900s is the stale threshold"

# ------------------------------------------------ the extracted block's flag

def test_a_certificate_that_still_covers_a_block_is_flagged_not_warned():
    """Extraction leaves the old lineage alone: it keeps the SANs, which is harmless but visible."""
    from nginx_console import viewmodel

    site = viewmodel.SiteView(key="planckly", label="planckly", file="planckly", managed=True,
                              hosts=["api01"])
    site.managed_blocks = [{"block": "chat2.planckly.com", "names": ["chat2.planckly.com"],
                            "cert_name": "chat2.planckly.com"}]
    certs = {"api01": [
        {"name": "chat2.planckly.com", "names": ["chat2.planckly.com"]},
        {"name": "api2.planckly.com-0001",
         "names": ["api2.planckly.com", "chat2.planckly.com"]},
        {"name": "unrelated.planckly.com", "names": ["unrelated.planckly.com"]},
    ]}
    viewmodel._mark_shared_coverage(site, certs)
    assert site.managed_blocks[0]["also_covered_by"] == ["api2.planckly.com-0001"]

# ------------------------------------------------ the block card's three facts

def _view(blocks, hosts=("api01", "api02")):
    from nginx_console import viewmodel

    site = viewmodel.SiteView(key="planckly", label="planckly", file="planckly", managed=True,
                              hosts=list(hosts))
    site.managed_blocks = blocks
    return site


def test_seen_on_is_deduplicated():
    """chat2 has two blocks with the same name (TLS + the http redirect), one per host."""
    from nginx_console import viewmodel

    site = _view([{"block": "chat2.planckly.com", "names": ["chat2.planckly.com"],
                   "cert_name": "chat2.planckly.com", "has_cert": True,
                   "seen_on": ["api01", "api01", "api02", "api02"]}])
    viewmodel._mark_blocks(site, {"api01": [{"name": "chat2.planckly.com"}],
                                  "api02": [{"name": "chat2.planckly.com"}]})
    assert site.managed_blocks[0]["seen_on"] == ["api01", "api02"]


def test_sharing_and_completeness_are_worked_out_per_block():
    from nginx_console import viewmodel

    site = _view([
        {"block": "chat2.planckly.com", "names": ["chat2.planckly.com"],
         "cert_name": "api2.planckly.com-0001", "has_cert": True,
         "missing_in_cert": [], "seen_on": ["api01", "api02"]},
        {"block": "captcha.planckly.com", "names": ["captcha.planckly.com"],
         "cert_name": "api2.planckly.com-0001", "has_cert": True,
         "missing_in_cert": ["captcha.planckly.com"], "seen_on": ["api01", "api02"]},
        {"block": "alone.planckly.com", "names": ["alone.planckly.com"],
         "cert_name": "alone.planckly.com", "has_cert": True,
         "missing_in_cert": [], "seen_on": ["api01", "api02"]},
    ])
    certs = {host: [{"name": "api2.planckly.com-0001"}, {"name": "alone.planckly.com"}]
             for host in ("api01", "api02")}
    viewmodel._mark_blocks(site, certs)
    chat2, captcha, alone = site.managed_blocks
    assert chat2["shared_with"] == ["captcha.planckly.com"]
    assert chat2["complete"] is True, "covered, present on both hosts — green outline"
    assert captcha["shared_with"] == ["chat2.planckly.com"]
    assert captcha["missing_in_cert"] == ["captcha.planckly.com"]
    assert captcha["complete"] is False
    assert alone["shared_with"] == [] and alone["complete"] is True


def test_a_certificate_missing_on_a_host_is_not_complete():
    from nginx_console import viewmodel

    site = _view([{"block": "chat2.planckly.com", "names": ["chat2.planckly.com"],
                   "cert_name": "chat2.planckly.com", "has_cert": True,
                   "missing_in_cert": [], "seen_on": ["api01", "api02"]}])
    viewmodel._mark_blocks(site, {"api01": [{"name": "chat2.planckly.com"}], "api02": []})
    assert site.managed_blocks[0]["cert_present"] is False
    assert site.managed_blocks[0]["complete"] is False

def test_not_covered_is_per_name_and_includes_blocks_with_no_certificate():
    from nginx_console import viewmodel

    site = _view([
        {"block": "chat2.planckly.com", "names": ["chat2.planckly.com"],
         "cert_name": "api2.planckly.com-0001", "has_cert": True,
         "missing_in_cert": ["chat2.planckly.com"], "seen_on": ["api01"]},
        {"block": "plain.planckly.com", "names": ["plain.planckly.com", "www.plain.planckly.com"],
         "cert_name": "", "has_cert": False, "missing_in_cert": [], "seen_on": ["api01"]},
    ])
    viewmodel._mark_blocks(site, {"api01": [{"name": "api2.planckly.com-0001"}]})
    chat2, plain = site.managed_blocks
    assert chat2["not_covered"] == ["chat2.planckly.com"]
    assert plain["not_covered"] == ["plain.planckly.com", "www.plain.planckly.com"], \
        "no certificate means no name is covered"
    assert plain["complete"] is False and chat2["complete"] is False
    assert plain["can_issue"] is False, "no ssl_certificate lines to edit"
    assert chat2["can_issue"] is True, "its own lineage, only this block uses it"


def test_a_block_that_keeps_somebody_elses_lineage_can_be_given_its_own():
    """VERIFY A7: it cannot be expanded, but a new lineage named after the block is possible."""
    from nginx_console import viewmodel

    site = _view([
        {"block": "chat2.planckly.com", "names": ["chat2.planckly.com"],
         "cert_name": "api2.planckly.com-0001", "has_cert": True,
         "missing_in_cert": ["chat2.planckly.com"], "seen_on": ["api01"]},
        {"block": "captcha.planckly.com", "names": ["captcha.planckly.com"],
         "cert_name": "api2.planckly.com-0001", "has_cert": True,
         "missing_in_cert": [], "seen_on": ["api01"]},
    ])
    viewmodel._mark_blocks(site, {"api01": [{"name": "api2.planckly.com-0001"}]})
    chat2, captcha = site.managed_blocks
    assert chat2["shared_with"] == ["captcha.planckly.com"]
    assert chat2["can_issue"] is True, "a lineage of its own can be issued"
    assert chat2["own_certificate"] is True


def test_issue_is_not_offered_when_the_blocks_own_lineage_is_shared():
    """The lineage is named after this block, so no second lineage can carry that name."""
    from nginx_console import viewmodel

    site = _view([
        {"block": "a.planckly.com", "names": ["a.planckly.com"],
         "cert_name": "a.planckly.com", "has_cert": True,
         "missing_in_cert": ["a.planckly.com"], "seen_on": ["api01"]},
        {"block": "b.planckly.com", "names": ["b.planckly.com"],
         "cert_name": "a.planckly.com", "has_cert": True,
         "missing_in_cert": [], "seen_on": ["api01"]},
    ])
    viewmodel._mark_blocks(site, {"api01": [{"name": "a.planckly.com"}]})
    a, _b = site.managed_blocks
    assert a["shared_with"] == ["b.planckly.com"]
    assert a["can_issue"] is False and a["own_certificate"] is False

def test_the_attention_list_is_the_block_rule_sorted_uncovered_then_expiry():
    """The site page's top table must agree with the block cards, or it is a second opinion."""
    from types import SimpleNamespace

    from nginx_console.routes.browse import _domains_needing_attention
    from nginx_console.viewmodel import SiteView

    site = SiteView(key="planckly", label="planckly", file="planckly", managed=True,
                    hosts=["api01"])
    site.managed_blocks = [
        {"block": "chat2.planckly.com", "names": ["chat2.planckly.com"],
         "cert_name": "api2.planckly.com-0001", "has_cert": True, "cert_present": True,
         "not_covered": ["chat2.planckly.com"]},
        {"block": "fine.planckly.com", "names": ["fine.planckly.com"],
         "cert_name": "fine.planckly.com", "has_cert": True, "cert_present": True,
         "not_covered": []},
        {"block": "soon.planckly.com", "names": ["soon.planckly.com"],
         "cert_name": "soon.planckly.com", "has_cert": True, "cert_present": True,
         "not_covered": []},
    ]
    rows = [
        SimpleNamespace(domain="fine.planckly.com", host="api01", days_left=300,
                        covered_by="fine.planckly.com", block="fine.planckly.com"),
        SimpleNamespace(domain="chat2.planckly.com", host="api01", days_left=300,
                        covered_by="chat2.planckly.com", block="chat2.planckly.com"),
        SimpleNamespace(domain="soon.planckly.com", host="api01", days_left=12,
                        covered_by="soon.planckly.com", block="soon.planckly.com"),
    ]
    attention = _domains_needing_attention(site, rows)
    assert [item["row"].domain for item in attention] == ["chat2.planckly.com", "soon.planckly.com"], \
        "uncovered first, then nearest expiry — and never the healthy one"


def test_catch_all_and_localhost_are_not_domains():
    """`_`, `localhost` and bare IPs are server_names, not manageable domains.

    A wildcard *is* a domain: it is a real server_name, and a certificate can cover it
    (VERIFY B: it used to disappear from every table).
    """
    assert viewmodel.is_domain_name("app.planckly.com") is True
    assert viewmodel.is_domain_name("*.planckly.com") is True
    for name in ("_", "*", "localhost", "127.0.0.1", "::1", ""):
        assert viewmodel.is_domain_name(name) is False, name


def test_wildcard_coverage_matches_the_helper():
    assert viewmodel.covered_by_sans(["*.a.com"], "x.a.com") is True
    assert viewmodel.covered_by_sans(["*.a.com"], "x.y.a.com") is False
    assert viewmodel.covered_by_sans(["*.a.com"], "a.com") is False
    assert viewmodel.covered_by_sans(["a.com"], "a.com") is True


def test_the_overview_knows_when_a_site_has_several_certificates():
    from nginx_console.viewmodel import SiteView

    site = SiteView(key="planckly", label="planckly", file="planckly", managed=True,
                    hosts=["api01"])
    site.managed_blocks = [
        {"block": "a.planckly.com", "cert_name": "a.planckly.com"},
        {"block": "b.planckly.com", "cert_name": "b.planckly.com"},
        {"block": "a2.planckly.com", "cert_name": "a.planckly.com"},
    ]
    assert viewmodel._cert_labels(site) == ["a.planckly.com", "b.planckly.com"]


def test_a_shared_lineage_is_detected_across_files():
    """VERIFY A7 demo: an extracted block keeping `api2…` shares it with the file it left."""
    from nginx_console.viewmodel import SiteView

    old = SiteView(key="planckly", label="planckly", file="planckly", managed=False,
                   hosts=["api01"])
    old.managed_blocks = [{"block": "chat2.planckly.com", "names": ["chat2.planckly.com"],
                           "cert_name": "api2.planckly.com-0001", "has_cert": True}]
    new = SiteView(key="captcha.planckly.com", label="captcha", file="captcha.planckly.com",
                   managed=True, hosts=["api01", "api02"])
    new.managed_blocks = [{"block": "captcha.planckly.com",
                           "names": ["captcha.planckly.com"],
                           "cert_name": "api2.planckly.com-0001", "has_cert": True}]
    viewmodel._mark_blocks(new, {}, [old, new])
    block = new.managed_blocks[0]
    assert block["shared_with"] == ["chat2.planckly.com in planckly"]
    assert block["own_certificate"] is True
    assert block["can_issue"] is True
