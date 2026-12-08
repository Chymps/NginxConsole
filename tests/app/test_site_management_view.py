"""The site page for day-to-day management: disabled sites, previous versions, recent errors.

The helper and the routes are tested elsewhere; this file is about what the operator actually
sees: a disabled tag and an Enable button, the archive list with a Restore dialog, and the
read-only error tail inside *File contents*. The renewal panel on /certs is rendered here too,
because it is the same kind of assertion.
"""
from __future__ import annotations

import os
import sys

from jinja2 import ChoiceLoader, DictLoader, Environment, FileSystemLoader

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from nginx_console import inventory, viewmodel  # noqa: E402
from nginx_console.config import Config, Upstream  # noqa: E402

TEMPLATES = os.path.join(ROOT, "src", "nginx_console", "templates")
BASE = "<!doctype html>{% block content %}{% endblock %}{% block scripts %}{% endblock %}"


def config() -> Config:
    return Config(
        host_id="api01", hosts=["api01", "api02"], base_url="https://nginx.planckly.com",
        listen="127.0.0.1:9100", helper="/usr/local/sbin/nginx-add-proxy",
        upstream_hosts=[Upstream("This server", value="localhost")],
        allowed_suffixes=["planckly.com"], display_timezone="Europe/London",
        deny_ports=[22], snapshot_interval_s=300, apply_timeout_s=900, preview_timeout_s=60,
    )


def render(name: str, **context) -> str:
    env = Environment(
        loader=ChoiceLoader([DictLoader({"base.html": BASE}),
                             FileSystemLoader(TEMPLATES)]),
        autoescape=True,
    )
    return env.get_template(name).render(**context)


def site_row(*, enabled: bool = True, archives: list[dict] | None = None,
             error_log: str = "", error_tail: list[str] | None = None) -> dict:
    return {
        "file": "app.planckly.com", "managed": True, "enabled": enabled,
        "archives": archives or [], "error_log": error_log, "error_tail": error_tail or [],
        "managed_info": {
            "site": "app.planckly.com", "names": ["app.planckly.com"],
            "upstream_host": "localhost", "upstream_port": 8080, "max_body": "64m",
            "cert_name": "app.planckly.com", "cert_owned": True, "missing_in_cert": [],
            "blocks": [{"block": "app.planckly.com", "names": ["app.planckly.com"],
                        "custom": [], "has_cert": True, "shared_uses": [],
                        "upstream_host": "localhost", "upstream_port": 8080,
                        "max_body": "64m", "cert_name": "app.planckly.com",
                        "cert_owned": True, "missing_in_cert": [], "routes": []}],
        },
        "servers": [{
            "names": ["app.planckly.com"], "listen": ["443 ssl"],
            "proxy_pass": "http://localhost:8080", "root": None, "return": None,
            "ssl_certificate": "/etc/letsencrypt/live/app.planckly.com/fullchain.pem",
            "cert_path_exists": True, "locations": 1, "location_list": [],
        }],
        "raw": "server { }\n", "raw_bytes": 12, "raw_truncated": False,
    }


def snapshot(host: str, row: dict) -> dict:
    return {"host": host, "taken_at": None, "ok": True, "error": None, "age_s": 5,
            "app_version": "0.1.0", "config_hash": "x",
            "data": {"certs": [], "nginx": {"version": "1.24.0", "test_ok": True,
                                            "active": True, "test_output": ""},
                     "sites": [row]}}


def model(row: dict) -> viewmodel.Model:
    cfg = config()
    snapshots = {"api01": snapshot("api01", row)}
    cards = inventory.host_cards(snapshots, cfg, {})
    return viewmodel.build(snapshots, cfg, cards, [])


def site_page(site, **extra) -> str:
    context = {
        "site": site, "attention": [], "domain_total": 0,
        "open_add": None, "add_error": None, "add_form": {}, "open_block": False,
        "block_error": None, "block_form": {}, "upstreams": [], "open_issue": None,
        "open_extract": None, "extract_error": None, "open_lift": False, "lift_error": None,
        "open_rename": None, "open_cli": None,
    }
    context.update(extra)
    return render("site.html", **context)


ARCHIVE = {"path": "/root/nginx-add-proxy/pre-20260101000000-app.planckly.com",
           "file": "pre-20260101000000-app.planckly.com", "size": 1234,
           "mtime": "2026-12-05T10:00:00Z", "sha256": "abababababababababababababababababababababababababababababababab"}


def test_a_disabled_site_shows_its_tag_and_an_enable_button():
    site = model(site_row(enabled=False)).sites[0]
    assert site.disabled is True
    assert site.enabled_on("api01") is False

    page = site_page(site)
    assert ">disabled<" in page
    assert "Enable Site" in page
    assert ">Disable Site<" not in page
    assert "Review And Enable" in page
    assert 'action="/sites/app.planckly.com/enable"' in page
    assert "disabled — enable the site to change it" in page, \
        "the block actions must be out of reach while the site is disabled"


def test_a_live_site_shows_a_disable_button_and_the_confirm_dialog():
    site = model(site_row()).sites[0]
    page = site_page(site)
    assert "Disable Site" in page
    assert "?enable=1" not in page, "an enabled site has nothing to enable"
    assert 'action="/sites/app.planckly.com/disable"' in page
    assert "Nothing is deleted" in page


def test_previous_versions_lists_the_archive_and_opens_a_restore_dialog():
    site = model(site_row(archives=[ARCHIVE])).sites[0]
    assert site.archives_by_host["api01"] == [ARCHIVE]

    page = site_page(site)
    assert "Previous versions" in page
    assert ARCHIVE["file"] in page
    assert "1234 B" in page
    assert "Review And Restore" in page
    assert 'action="/sites/app.planckly.com/restore"' in page
    assert 'name="archive" value="%s"' % ARCHIVE["sha256"] in page
    assert 'name="host_api01" value="1"' in page


def test_previous_versions_says_so_when_there_is_nothing_to_restore():
    page = site_page(model(site_row()).sites[0])
    assert "No archived versions of this file yet" in page


def test_recent_errors_shows_the_tail_per_host():
    log = "/var/log/nginx/app-error.log"
    site = model(site_row(error_log=log,
                          error_tail=["boom one", "boom two"])).sites[0]
    page = site_page(site)
    assert "Recent errors" in page
    assert log in page
    assert "boom one" in page and "boom two" in page


def test_recent_errors_says_when_the_tail_is_empty():
    site = model(site_row(error_log="/var/log/nginx/empty.log")).sites[0]
    page = site_page(site)
    assert "Recent errors" in page
    assert "No recent lines" in page


def test_the_certs_page_shows_the_renewal_mechanism_and_flags_an_inactive_one():
    page = render("certs.html", rows=[], hosts=["api01", "api02"], renewals=[
        {"host": "api01", "snap": {"age_s": 5}, "stale": False,
         "renewal": {"timer_active": False, "timer_next": None, "mechanism": "certbot.timer",
                     "last_log_mtime": "2026-12-05T10:00:00Z"}},
        {"host": "api02", "snap": None, "renewal": {}},
    ])
    assert "Renewal" in page
    assert "certbot.timer" in page
    assert "renewal not active" in page, "an inactive timer must be a flag, not a fact to notice"
    assert "2026-12-05T10:00:00Z" in page
    assert "no inventory from this host yet" in page


def test_nginx_renewal_is_not_flagged_for_a_missing_renew_hook():
    """certbot --nginx renews and reloads itself; only manual (ACME DNS) needs the hook."""
    nginx = {"days_left": 50, "used_by": ["app.planckly.com"], "renew_hook": False,
             "authenticator": "nginx", "installer": "nginx"}
    assert inventory.cert_flags(nginx) == []
    manual = dict(nginx, authenticator="manual", installer="")
    assert inventory.cert_flags(manual) == ["no renew hook"]
