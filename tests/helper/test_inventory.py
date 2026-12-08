"""inventory --json: one read-only snapshot of nginx, certificates and sites."""

import os


def sites_by_file(env):
    return {row["file"]: row for row in env.run("inventory", "--json").json["sites"]}


def test_inventory_shape(env):
    result = env.run("inventory", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["schema"] == 1
    assert payload["ok"] is True
    assert payload["error"] is None
    assert payload["action"] == "inventory"
    assert payload["nginx"]["version"] == "1.18.0"
    assert payload["nginx"]["active"] is True
    assert payload["nginx"]["test_ok"] is True
    assert payload["disk"]["letsencrypt_free_bytes"] > 0
    assert set(payload["certs"][0]) >= {"name", "names", "days_left", "renew_hook", "used_by"}


def test_inventory_never_prints_private_key_material(env):
    result = env.run("inventory", "--json")
    assert "PRIVATE KEY" not in result.out
    assert "SECRET" not in result.out  # the fixture writes a fake privkey for every lineage


def test_certificates_report_days_left_and_hook(env):
    env.add_cert("expired.planckly.com", ["expired.planckly.com"],
                 not_after="Jan  1 00:00:00 2020 GMT")
    env.add_cert("nohook.planckly.com", ["nohook.planckly.com"], renew_hook=False)
    certs = {row["name"]: row for row in env.run("inventory", "--json").json["certs"]}
    assert certs["expired.planckly.com"]["days_left"] < 0
    assert certs["nginx.planckly.com"]["days_left"] > 0
    assert certs["nginx.planckly.com"]["renew_hook"] is True
    assert certs["nohook.planckly.com"]["renew_hook"] is False


def test_certificate_usage_and_orphans(env):
    env.add_cert("orphan.planckly.com", ["orphan.planckly.com"])
    certs = {row["name"]: row for row in env.run("inventory", "--json").json["certs"]}
    assert certs["orphan.planckly.com"]["used_by"] == []
    assert certs["nginx.planckly.com"]["used_by"] == ["planckly"]
    assert certs["old.planckly.com"]["used_by"] == ["old.planckly.com"]


def test_multi_block_shared_file_is_one_site_with_several_servers(env):
    planckly = sites_by_file(env)["planckly"]
    assert planckly["managed"] is False
    assert planckly["managed_info"] is None
    assert len(planckly["servers"]) == 3
    assert planckly["servers"][0]["listen"] == ["80"]
    assert planckly["servers"][0]["return"] == "301 https://$host$request_uri"
    https = [s for s in planckly["servers"] if "443" in " ".join(s["listen"])][0]
    assert https["proxy_pass"] == "http://127.0.0.1:9000"
    assert https["cert_path_exists"] is True
    assert https["locations"] == 2


def test_managed_legacy_file_is_derived_from_its_body(env):
    info = sites_by_file(env)["old.planckly.com"]["managed_info"]
    assert info["site"] == "old.planckly.com"
    assert info["names"] == ["old.planckly.com"]
    assert info["upstream_host"] == "127.0.0.1"
    assert info["upstream_port"] == 8080
    assert info["max_body"] == "10m"
    assert info["cert_name"] == "old.planckly.com"
    assert info["cert_owned"] is True
    assert info["missing_in_cert"] == []


def test_managed_site_reports_names_missing_from_its_certificate(env):
    env.add_cert("half.planckly.com", ["half.planckly.com"])
    env.write_site("half.planckly.com", env.managed_text("half.planckly.com"))
    assert sites_by_file(env)["half.planckly.com"]["managed_info"]["missing_in_cert"] == []

    env.write_site("half.planckly.com",
                   env.managed_text("half.planckly.com",
                                    names=["half.planckly.com", "www.half.planckly.com"]))
    assert sites_by_file(env)["half.planckly.com"]["managed_info"]["missing_in_cert"] == \
        ["www.half.planckly.com"]


def test_vhost_pointing_at_a_missing_certificate(env):
    text = env.managed_text("broken.planckly.com").replace(
        "fullchain.pem", "nope.pem")
    env.write_site("broken.planckly.com", text)
    server = sites_by_file(env)["broken.planckly.com"]["servers"][0]
    assert server["cert_path_exists"] is False


def test_unmanaged_files_are_reported_not_edited(env):
    assert sites_by_file(env)["planckly"]["managed"] is False


def test_inventory_is_read_only(env):
    """Two runs agree on the inventory itself; the clock and free space may move."""
    def stable(payload):
        return payload["sites"], payload["certs"]

    first = env.run("inventory", "--json").json
    env.run("inventory", "--json")
    second = env.run("inventory", "--json").json
    assert stable(first) == stable(second)
    assert env.calls("certbot") == []

def test_inventory_ships_the_file_text_for_the_read_only_view(env):
    sites = sites_by_file(env)
    planckly = sites["planckly"]
    assert planckly["raw"].startswith("# Define connection upgrade mapping")
    assert planckly["raw_bytes"] > 100
    assert planckly["raw_truncated"] is False
    assert "PRIVATE KEY" not in planckly["raw"]


def test_the_file_text_is_capped(env):
    env.write_site("huge.planckly.com", env.managed_text("huge.planckly.com") * 2000)
    site = sites_by_file(env)["huge.planckly.com"]
    assert site["raw_truncated"] is True
    assert len(site["raw"]) == 64 * 1024

def test_every_location_is_reported_with_its_target(env):
    """Routes are what actually answers a request; the counts alone say nothing."""
    sites = sites_by_file(env)
    servers = sites["planckly"]["servers"]
    https = [s for s in servers if "443" in " ".join(s["listen"])][0]
    routes = {(r["modifier"], r["path"]): (r["kind"], r["target"]) for r in https["location_list"]}
    # quoted arguments are blanked before parsing, so a `return` shows its status code\n    assert routes[("=", "/healthz")] == ("return", "200")
    assert routes[("", "/")] == ("proxy_pass", "http://127.0.0.1:9000")


def test_a_managed_block_carries_its_routes(env):
    env.write_site("plain", env.managed_text("plain.planckly.com",
                                             names=["plain.planckly.com"]), filename="plain")
    env.add_cert("plain.planckly.com", ["plain.planckly.com"])
    sites = sites_by_file(env)
    block = sites["plain"]["managed_info"]["blocks"][0]
    assert len(block["routes"]) == 1
    route = block["routes"][0]
    assert (route["modifier"], route["path"], route["kind"], route["target"]) == \
        ("", "/", "proxy_pass", "http://127.0.0.1:8080")
    assert "proxy_pass http://127.0.0.1:8080;" in route["detail"], \
        "the mapping itself is what the block card shows on hover"

# ---------------------------------------------- a hand-written block in a managed file

def test_a_handwritten_block_is_named_after_its_own_server_name(env):
    """`# site:` at the top names the file; it must not become the first block's name.

    Found with the production `planckly` file adopted as managed: the first (hand-written) block was
    called `planckly`, so the console offered "Add names to planckly" and refused it as an invalid
    domain. The block key is what every per-block route is addressed by.
    """
    path = os.path.join(env.nginx, "sites-available", "planckly")
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "w", encoding="utf-8") as handle:
        handle.write(
            "# managed-by: nginx-add-proxy\n"
            "# site: planckly\n"
            "server {\n"
            "    listen 443 ssl;\n"
            "    server_name chat2.planckly.com;\n"
            "    ssl_certificate /etc/letsencrypt/live/chat2.planckly.com/fullchain.pem;\n"
            "    ssl_certificate_key /etc/letsencrypt/live/chat2.planckly.com/privkey.pem;\n"
            "    location / { proxy_pass http://localhost:8091; }\n"
            "}\n")
    result = env.run("inventory", "--json")
    assert result.rc == 0, result
    site = [s for s in result.json["sites"] if s["file"].endswith("planckly")][0]
    blocks = site["managed_info"]["blocks"]
    assert [b["block"] for b in blocks] == ["chat2.planckly.com"], blocks

# ---------------------------------------------------------- disabled sites, renewal, error tail

def test_a_disabled_site_is_still_reported(env):
    """`disable` unlinks the site; the inventory must keep showing it with enabled: false."""
    assert env.run("disable", "old.planckly.com", "--json").rc == 0
    site = sites_by_file(env)["old.planckly.com"]
    assert site["enabled"] is False
    assert site["managed"] is True
    assert site["managed_info"]["site"] == "old.planckly.com"

    assert env.run("enable", "old.planckly.com", "--json").rc == 0
    assert sites_by_file(env)["old.planckly.com"]["enabled"] is True


def test_renewal_timer_and_last_log_time(env):
    renewal = env.run("inventory", "--json").json["renewal"]
    assert renewal["timer_active"] is True
    assert renewal["timer_next"] == "Sun 2026-12-06 03:10:00 UTC"
    assert renewal["last_log_mtime"] is None, "no log file on this fake host"

    log = os.path.join(env.root, "letsencrypt.log")
    with open(log, "w", encoding="utf-8") as handle:
        handle.write("this content is never read\n")
    os.utime(log, (1_700_000_000, 1_700_000_000))
    env.extra_env = {"NAP_LE_LOG": log}
    renewal = env.run("inventory", "--json").json["renewal"]
    assert renewal["last_log_mtime"] == "2023-11-14T22:13:20Z"


def test_renewal_returns_nulls_when_the_timer_is_not_active(env):
    env.marker("certbot_timer_inactive")
    renewal = env.run("inventory", "--json").json["renewal"]
    assert renewal["timer_active"] is False
    assert renewal["timer_next"] is None
    assert renewal["last_log_mtime"] is None


def test_recent_error_tail_reads_the_block_s_error_log(env):
    log = os.path.join(env.root, "nginx-error.log")
    lines = ["error line %02d" % number for number in range(1, 31)]
    with open(log, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n")
    text = env.managed_text("tail.planckly.com").replace(
        "    location / {", '    error_log "%s";\n\n    location / {' % log)
    env.write_site("tail.planckly.com", text)

    site = sites_by_file(env)["tail.planckly.com"]
    assert site["error_log"] == log
    assert site["error_tail"] == lines[-20:]


def test_the_error_tail_is_capped_by_bytes(env):
    log = os.path.join(env.root, "nginx-error.log")
    lines = [("line-%02d " % number) + "x" * 990 for number in range(1, 31)]
    with open(log, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("\n".join(lines) + "\n")
    text = env.managed_text("tail.planckly.com").replace(
        "    location / {", '    error_log "%s";\n\n    location / {' % log)
    env.write_site("tail.planckly.com", text)

    tail = sites_by_file(env)["tail.planckly.com"]["error_tail"]
    assert tail and len(tail) <= 20
    assert len("\n".join(tail).encode("utf-8")) <= 8 * 1024
    assert tail[-1] == lines[-1]


def test_a_missing_error_log_is_an_empty_tail(env):
    text = env.managed_text("nol.planckly.com").replace(
        "    location / {", "    error_log /nonexistent/nginx-error.log;\n\n    location / {")
    env.write_site("nol.planckly.com", text)
    site = sites_by_file(env)["nol.planckly.com"]
    assert site["error_log"] == "/nonexistent/nginx-error.log"
    assert site["error_tail"] == []


def test_the_error_log_falls_back_to_http_level(env):
    log = os.path.join(env.root, "http-error.log")
    env.write_site("http.planckly.com", '''\
error_log "%s";
server {
    listen 443 ssl;
    server_name http.planckly.com;
    location / { proxy_pass http://127.0.0.1:8080; }
}
''' % log)
    assert sites_by_file(env)["http.planckly.com"]["error_log"] == log


def test_the_block_list_flags_what_the_simple_proxy_cannot_express(env):
    """The console shows this on the block card: re-rendering such a block would lose its body."""
    env.add_cert("rich.planckly.com", ["rich.planckly.com"])
    env.write_site("rich.planckly.com", """\
# managed-by: nginx-add-proxy
# site: rich.planckly.com
server {
    listen 443 ssl;
    server_name rich.planckly.com;
    ssl_certificate /etc/letsencrypt/live/rich.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/rich.planckly.com/privkey.pem;
    location /api { proxy_pass http://127.0.0.1:8090; }
    location / {
        add_header 'Access-Control-Allow-Origin' '*' always;
        if ($request_method = 'OPTIONS') {
            return 204;
        }
        proxy_pass http://127.0.0.1:8080;
    }
}
""")
    result = env.run("inventory", "--json")
    assert result.rc == 0, result
    site = [s for s in result.json["sites"] if s["file"] == "rich.planckly.com"][0]
    block = site["block_list"][0]
    assert "1 extra location" in block["custom"], block["custom"]
    assert "add_header" in block["custom"]
    assert "if block" in block["custom"]
    assert "return" in block["custom"]


def test_the_block_list_does_not_include_redirect_blocks(env):
    """A `listen 80` redirect is half of a block, not a block card of its own."""
    env.add_cert("pair.planckly.com", ["pair.planckly.com"])
    env.write_site("pair.planckly.com", """\
# managed-by: nginx-add-proxy
# site: pair.planckly.com
server {
    listen 443 ssl;
    server_name pair.planckly.com;
    ssl_certificate /etc/letsencrypt/live/pair.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/pair.planckly.com/privkey.pem;
    location / { proxy_pass http://127.0.0.1:8080; }
}

server {
    listen 80;
    server_name pair.planckly.com;
    return 301 https://$host$request_uri;
}
""")
    result = env.run("inventory", "--json")
    assert result.rc == 0, result
    site = [s for s in result.json["sites"] if s["file"] == "pair.planckly.com"][0]
    assert [block["block"] for block in site["block_list"]] == ["pair.planckly.com"]
    assert [block["block"] for block in site["managed_info"]["blocks"]] == ["pair.planckly.com"]


def test_renewal_uses_cron_when_the_systemd_timer_is_inactive(env):
    """Debian's certbot package renews from /etc/cron.d and leaves certbot.timer inactive."""
    env.marker("certbot_timer_inactive")
    cron = os.path.join(env.root, "cron.d", "certbot")
    os.makedirs(os.path.dirname(cron), exist_ok=True)
    with open(cron, "w", encoding="utf-8") as handle:
        handle.write("0 */12 * * * root certbot -q renew\n")
    renewal = env.run("inventory", "--json").json["renewal"]
    assert renewal["mechanism"] == "cron"
    assert renewal["timer_active"] is True


def test_inventory_reports_the_certificates_authenticator(env):
    env.add_cert("nginx-plugin.planckly.com", ["nginx-plugin.planckly.com"], renew_hook=False)
    renewal = os.path.join(env.le, "renewal", "nginx-plugin.planckly.com.conf")
    with open(renewal, "w", encoding="utf-8") as handle:
        handle.write("authenticator = nginx\ninstaller = nginx\n")
    cert = [item for item in env.run("inventory", "--json").json["certs"]
            if item["name"] == "nginx-plugin.planckly.com"][0]
    assert cert["authenticator"] == "nginx"
    assert cert["installer"] == "nginx"
    assert cert["renew_hook"] is False
