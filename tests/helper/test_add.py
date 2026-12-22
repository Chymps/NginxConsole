"""add: certificate decision, vhost render, nginx -t gate, reload, probes."""
import os


def certbot_calls(env):
    return [row["argv"] for row in env.calls("certbot")]


def test_dry_run_never_calls_certbot(env):
    env.register("app.planckly.com")
    result = env.run("add", "app.planckly.com", "8080", "--dry-run", "--json")
    assert result.rc == 0, result
    assert env.calls("certbot") == []
    assert not os.path.exists(env.site("app.planckly.com").replace("app.planckly.com", "app.planckly.com"))
    payload = result.json
    assert payload["dry_run"] is True
    assert payload["applied"] is False
    assert payload["cert"]["mode"] == "issue"
    assert payload["vhost"]["action"] == "create"
    assert "# names: app.planckly.com" in payload["vhost"]["diff"]


def test_issue_then_write_then_reload(env):
    env.register("app.planckly.com")
    result = env.run("add", "app.planckly.com", "8080", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["applied"] is True
    assert payload["cert"] == {"mode": "issue", "cert_name": "app.planckly.com", "foreign": False}
    assert payload["nginx_test"]["ok"] is True
    assert payload["reload"]["ok"] is True
    assert payload["probes"] == [{"name": "app.planckly.com", "status": "200"}]

    argv = certbot_calls(env)[0]
    assert argv[:3] == ["certonly", "--manual", "--preferred-challenges"]
    assert "dns" in argv
    assert "--manual-auth-hook" in argv
    assert "systemctl reload nginx" in argv
    assert "--non-interactive" in argv
    assert "--cert-name" in argv and argv[argv.index("--cert-name") + 1] == "app.planckly.com"
    assert argv[argv.index("-d") + 1] == "app.planckly.com"
    assert "--expand" not in argv

    text = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert text.startswith("# managed-by: nginx-add-proxy\n")
    assert "# site: app.planckly.com" in text
    assert "# upstream: 127.0.0.1:8080" in text
    assert "# max-body: 64m" in text
    assert "server_name app.planckly.com;" in text
    assert "listen 443 ssl;" in text

    order = [row["tool"] for row in env.calls()]
    assert order.index("certbot") < order.index("nginx") < order.index("systemctl")


def test_three_names_one_certificate_one_vhost(env):
    names = ["app.planckly.com", "www.app.planckly.com", "shop.app.planckly.com"]
    env.register(*names)
    result = env.run("add", names[0], "8080",
                     "--alias", names[1], "--alias", names[2], "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["names"]["after"] == names
    assert payload["cert"]["mode"] == "issue"

    argv = certbot_calls(env)[0]
    delivered = [argv[i + 1] for i, item in enumerate(argv) if item == "-d"]
    assert delivered == names, "the primary must come first and every name must be a SAN"

    text = open(env.site(names[0]), encoding="utf-8").read()
    assert "server_name app.planckly.com www.app.planckly.com shop.app.planckly.com;" in text
    assert env.calls("certbot") == [{"tool": "certbot", "argv": argv}] or len(certbot_calls(env)) == 1
    assert len([row for row in env.calls("certbot")]) == 1


def test_reuses_a_certificate_that_already_covers_every_name(env):
    env.add_cert("wild.planckly.com", ["app.planckly.com", "www.app.planckly.com"])
    result = env.run("add", "app.planckly.com", "8080", "--alias", "www.app.planckly.com", "--json")
    assert result.rc == 0, result
    assert result.json["cert"] == {"mode": "reuse", "cert_name": "wild.planckly.com",
                                   "foreign": True}
    assert env.calls("certbot") == []
    text = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert os.path.join(env.le, "live", "wild.planckly.com", "fullchain.pem") in text
    assert "# cert-name: wild.planckly.com" in text


def test_reusing_a_certificate_does_not_need_the_auth_hook(env):
    """No certbot call means no hook: the check belongs to issuance, not to every add."""
    env.add_cert("wild.planckly.com", ["app.planckly.com"])
    env.extra_env = {"NAP_ACME_HOOK": os.path.join(env.root, "bin", "no-such-hook")}
    result = env.run("add", "app.planckly.com", "8080", "--json")
    assert result.rc == 0, result
    assert result.json["cert"]["mode"] == "reuse"
    assert env.calls("certbot") == []


def test_name_already_used_by_another_vhost(env):
    result = env.run("add", "loyalty.game.planckly.com", "8080", "--json")
    assert result.rc == 6, result
    payload = result.json
    assert payload["error"]["code"] == "name_in_use"
    assert "planckly" in payload["error"]["message"]
    assert env.calls("certbot") == []


def test_an_alias_cannot_be_smuggled_past_the_conflict_check(env):
    env.register("new.planckly.com")
    result = env.run("add", "new.planckly.com", "8080", "--alias", "nginx.planckly.com", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "name_in_use"


def test_existing_site_file_is_a_site_exists_conflict(env):
    env.write_site("taken.planckly.com", env.managed_text("taken.planckly.com"), enabled=False)
    result = env.run("add", "taken.planckly.com", "8080", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "site_exists"
    assert "add-names" in result.json["error"]["message"]


def test_lineage_exists_but_does_not_cover_the_names(env):
    env.add_cert("clash.planckly.com", ["other.planckly.com"])
    result = env.run("add", "clash.planckly.com", "8080", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "lineage_conflict"
    assert env.calls("certbot") == []


def test_missing_prerequisite_keeps_the_table_and_changes_nothing(env):
    result = env.run("add", "nope.planckly.com", "8080", "--json")
    assert result.rc == 3, result
    payload = result.json
    assert payload["error"]["code"] == "prereq_missing"
    assert payload["prereqs"][0]["name"] == "nope.planckly.com"
    assert payload["prereqs"][0]["registered"] is False
    assert env.calls("certbot") == []
    assert not os.path.exists(env.site("nope.planckly.com"))


def test_cname_pointing_elsewhere_is_a_prerequisite_failure(env):
    env.register("wrong.planckly.com")
    env.set_cname({"wrong.planckly.com": "somewhere-else.auth.acme-dns.io"})
    result = env.run("add", "wrong.planckly.com", "8080", "--json")
    assert result.rc == 3, result
    row = result.json["prereqs"][0]
    assert row["registered"] is True
    assert row["cname_ok"] is False
    assert "CNAME points at" in row["detail"]
    assert env.calls("certbot") == []


def test_nginx_rejects_the_vhost_and_everything_is_rolled_back(env):
    env.register("bad.planckly.com")
    env.marker("nginx_t_fail")
    result = env.run("add", "bad.planckly.com", "8080", "--json")
    assert result.rc == 5, result
    payload = result.json
    assert payload["error"]["code"] == "nginx_test_failed"
    assert payload["nginx_test"]["ok"] is False
    assert payload["applied"] is False
    assert payload["archived"] and os.path.isfile(payload["archived"])
    assert not os.path.exists(env.site("bad.planckly.com"))
    assert not os.path.exists(env.enabled("bad.planckly.com"))
    assert env.calls("systemctl") == []


def test_certbot_failure_changes_nothing(env):
    env.register("fail.planckly.com")
    env.marker("certbot_fail")
    result = env.run("add", "fail.planckly.com", "8080", "--json")
    assert result.rc == 4, result
    assert result.json["error"]["code"] == "certbot_failed"
    assert not os.path.exists(env.site("fail.planckly.com"))
    assert env.calls("systemctl") == []


def test_probe_failure_is_a_warning_not_an_error(env):
    env.register("quiet.planckly.com")
    env.extra_env = {"NAP_STUB_PROBE": "000"}
    result = env.run("add", "quiet.planckly.com", "8080", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["probes"] == [{"name": "quiet.planckly.com", "status": "000"}]
    assert payload["warnings"], "an unreachable loopback must be reported"
    assert os.path.exists(env.site("quiet.planckly.com"))


def test_unreachable_upstream_is_reported_in_the_plan(env):
    env.register("up.planckly.com")
    result = env.run("add", "up.planckly.com", "65000", "--host", "192.168.1.4", "--dry-run", "--json")
    assert result.rc == 0, result
    assert result.json["upstream"] == {"host": "192.168.1.4", "port": 65000, "reachable": False}


def test_max_body_and_host_are_rendered(env):
    env.register("size.planckly.com")
    result = env.run("add", "size.planckly.com", "9000", "--host", "192.168.1.5",
                     "--max-body", "10m", "--json")
    assert result.rc == 0, result
    text = open(env.site("size.planckly.com"), encoding="utf-8").read()
    assert "client_max_body_size 10m;" in text
    assert "proxy_pass http://192.168.1.5:9000;" in text
    assert "# upstream: 192.168.1.5:9000" in text
    assert "# max-body: 10m" in text

# ------------------------------------------------- the ACME server seam (test hosts only)

def test_no_server_flag_by_default(env):
    env.register("seam.planckly.com")
    result = env.run("add", "seam.planckly.com", "8080", "--json")
    assert result.rc == 0, result
    calls = env.calls("certbot")
    assert calls, "certbot was not called"
    assert "--staging" not in calls[0]["argv"]
    assert "--server" not in calls[0]["argv"]


def test_staging_points_certbot_at_the_staging_server(env):
    env.register("stagingtest.planckly.com")
    env.extra_env = {"NAP_CERTBOT_SERVER": "staging"}
    result = env.run("add", "stagingtest.planckly.com", "8080", "--json")
    assert result.rc == 0, result
    assert "--staging" in env.calls("certbot")[0]["argv"]


def test_a_url_goes_through_as_a_server(env):
    env.register("pebbletest.planckly.com")
    env.extra_env = {"NAP_CERTBOT_SERVER": "https://localhost:14000/dir"}
    result = env.run("add", "pebbletest.planckly.com", "8080", "--json")
    assert result.rc == 0, result
    argv = env.calls("certbot")[0]["argv"]
    assert "--server" in argv
    assert argv[argv.index("--server") + 1] == "https://localhost:14000/dir"

def test_a_cached_miss_falls_back_to_a_public_resolver(env):
    """A record created a minute ago can be negatively cached; Done must not lie about it."""
    import json

    env.register("fast.planckly.com")
    env.set_cname({})  # the local resolver has not caught up yet
    fallback = os.path.join(env.root, "public-cname.json")
    with open(fallback, "w", encoding="utf-8") as handle:
        json.dump({"fast.planckly.com": "fast-planckly-com.auth.acme-dns.io"}, handle)
    env.extra_env = {"NAP_STUB_CNAME_FALLBACK": fallback}

    result = env.run("add", "fast.planckly.com", "8080", "--dry-run", "--json")
    assert result.rc == 0, result
    row = result.json["prereqs"][0]
    assert row["cname_ok"] is True
    assert "1.1.1.1" in row["detail"], "the operator should see which server answered"
    asked = [call["argv"] for call in env.calls("dig")]
    assert any("@1.1.1.1" in argv for argv in asked), "the fallback query must have happened"


def test_each_dig_call_has_its_own_deadline(env):
    """Default dig retries (5s x 3) outlived the helper's old 10s subprocess timeout."""
    env.register("bounded.planckly.com")
    result = env.run("add", "bounded.planckly.com", "8080", "--dry-run", "--json")
    assert result.rc == 0, result
    asked = [call["argv"] for call in env.calls("dig")]
    assert asked
    assert all("+time=2" in argv and "+tries=1" in argv for argv in asked), asked


def test_a_later_host_reuses_the_shared_cname_check(env):
    """The console checked the one public CNAME on api01; api02 must not fail on its own cache."""
    env.register("shared.planckly.com")
    env.set_cname({})  # this host's resolver says no record; without the flag this would fail
    result = env.run("add", "shared.planckly.com", "8080", "--dns-checked", "--dry-run", "--json")
    assert result.rc == 0, result
    row = result.json["prereqs"][0]
    assert row["registered"] is True and row["cname_ok"] is True
    assert row["cname_check"] == "shared"
    assert env.calls("dig") == [], "later hosts must not repeat the shared CNAME lookup"


def test_no_cert_writes_an_http_only_proxy(env):
    """VERIFY: proxy-only add, no DNS and no certbot; the operator runs the HTTP challenge later."""
    result = env.run("add", "plain.planckly.com", "8080", "--no-cert", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["applied"] is True
    assert payload["cert"] == {"mode": "none", "cert_name": "plain.planckly.com",
                               "foreign": False}
    assert certbot_calls(env) == [], "a proxy-only add must not call certbot"
    assert payload["probes"] == [], "there is no HTTPS to probe yet"
    text = open(env.site("plain.planckly.com"), encoding="utf-8").read()
    assert "listen 80;" in text and "listen 443" not in text
    assert "ssl_certificate" not in text
    assert 'proxy_set_header Connection "Upgrade";' in text
    assert "# cert-name: plain.planckly.com" in text, "the name certbot should use later"
    assert os.path.exists(env.enabled("plain.planckly.com"))


def test_a_proxy_only_site_is_still_a_block_card_in_inventory(env):
    """It has no TLS, but it has an upstream, so it is a block — unlike a port-80 redirect."""
    result = env.run("add", "plain.planckly.com", "8080", "--no-cert", "--json")
    assert result.rc == 0, result
    inv = env.run("inventory", "--json")
    site = [row for row in inv.json["sites"] if row["file"] == "plain.planckly.com"][0]
    assert site["managed_info"]["blocks"][0]["has_cert"] is False
    assert site["managed_info"]["blocks"][0]["upstream_port"] == 8080
    assert site["block_list"][0]["block"] == "plain.planckly.com"
