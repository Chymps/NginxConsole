"""`extract-block SITE BLOCK` — move one server block into a site file of its own.

The point of the verb is that a hand-written file can be untangled one block at a time without a
maintenance window: the block's body is moved byte for byte (its locations and headers are the
reason it was hand-written), it gains the managed header so the console can maintain it, and the
two files are written, gated through `nginx -t` and reloaded exactly once. If the gate fails, both
files are put back and the reload never happens.
"""
from __future__ import annotations

import os

TWO_BLOCKS = """\
# managed-by: nginx-add-proxy
# site: planckly
# names: kept.planckly.com
# upstream: 127.0.0.1:8080
# max-body: 10m
# cert-name: kept.planckly.com
server {
    listen 443 ssl;
    server_name kept.planckly.com;

    location / {
        proxy_pass http://127.0.0.1:8080;
        proxy_set_header X-Real-IP $remote_addr;
    }

    ssl_certificate /etc/letsencrypt/live/kept.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/kept.planckly.com/privkey.pem;
}

# block: chat.planckly.com
# names: chat.planckly.com
server {
    listen 443 ssl;
    server_name chat.planckly.com;

    location /api {
        proxy_set_header X-Forwarded-For $proxy_add_x_forwarded_for;
        proxy_pass http://127.0.0.1:8091/api;
        proxy_http_version 1.1;
    }

    location /mp3/transcode {
        proxy_pass http://127.0.0.1:3000/transcode;
        add_header 'Access-Control-Allow-Origin' '*' always;
        if ($request_method = 'OPTIONS') {
            return 204;
        }
    }

    ssl_certificate /etc/letsencrypt/live/kept.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/kept.planckly.com/privkey.pem;
}

server {
    listen 80;
    server_name chat.planckly.com;
    if ($host = chat.planckly.com) {
        return 301 https://$host$request_uri;
    }
    return 404;
}
"""


def write(env, name, text):
    env.write_site(name, text, filename=name)
    return os.path.join(env.nginx, "sites-available", name)


def read(env, name):
    with open(os.path.join(env.nginx, "sites-available", name), encoding="utf-8") as handle:
        return handle.read()


def test_it_moves_a_hand_written_block_and_keeps_its_body(env):
    env.add_cert("kept.planckly.com", ["kept.planckly.com"])
    write(env, "planckly", TWO_BLOCKS)
    env.register("chat.planckly.com")
    result = env.run("extract-block", "planckly", "chat.planckly.com", "--json")
    assert result.rc == 0, result

    payload = result.json
    assert payload["applied"] is True
    assert payload["new_site"] == "chat.planckly.com"
    assert payload["cert"]["mode"] == "issue", "a shared certificate is replaced by its own"
    assert payload["removed"]["blocks_before"] == 3
    assert payload["removed"]["blocks_after"] == 1, \
        "the TLS block and its port-80 redirect both move, so one block is left"
    assert payload["removed"]["enabled_after"] is True

    moved = read(env, "chat.planckly.com")
    assert moved.startswith("# managed-by: nginx-add-proxy\n# site: chat.planckly.com\n")
    assert "# names: chat.planckly.com" in moved
    # the hand-written body survives, comments and all
    assert "location /mp3/transcode {" in moved
    assert "add_header 'Access-Control-Allow-Origin' '*' always;" in moved
    assert "if ($request_method = 'OPTIONS') {" in moved
    assert "live" in moved and "chat.planckly.com" in moved.split("live", 1)[1][:40], \
        "the moved block must point at its own certificate"
    assert "kept.planckly.com/fullchain.pem" not in moved, "it must not keep the shared lineage"
    assert os.path.exists(env.enabled("chat.planckly.com")), "the new file must be enabled"

    old = read(env, "planckly")
    assert "kept.planckly.com" in old
    assert "location /api" not in old, "the moved block must be gone from the old file"
    assert "proxy_pass http://127.0.0.1:8090" not in old
    assert "chat.planckly.com" not in old, "nor may its port-80 redirect stay behind"
    assert "listen 80" in moved, "the redirect moves with the block"
    assert env.calls("certbot"), "the extracted site was supposed to get its own certificate"
    assert "-t" in env.calls("nginx")[-1]["argv"], "the config must pass the nginx -t gate"
    assert any(call["tool"] == "systemctl" for call in env.calls()), "nginx must be reloaded once"


def test_the_old_file_header_follows_the_block_that_is_now_first(env):
    """`blocks_meta` reads everything before the first server block, so a stale header lies."""
    env.add_cert("kept.planckly.com", ["kept.planckly.com"])
    write(env, "planckly", TWO_BLOCKS)
    env.register("kept.planckly.com")
    # extracting the *first* block leaves `chat` first; the header must describe chat
    result = env.run("extract-block", "planckly", "kept.planckly.com", "--json")
    assert result.rc == 0, result
    old = read(env, "planckly")
    assert "# names: chat.planckly.com" in old, old[:400]
    inventory = env.run("inventory", "--json").json
    site = [s for s in inventory["sites"] if s["file"] == "planckly"][0]
    assert site["managed_info"]["names"] == ["chat.planckly.com"], site["managed_info"]


def test_keep_cert_shares_the_lineage_and_says_so(env):
    env.add_cert("kept.planckly.com", ["kept.planckly.com"])
    write(env, "planckly", TWO_BLOCKS)
    result = env.run("extract-block", "planckly", "chat.planckly.com", "--keep-cert", "--json")
    assert result.rc == 0, result
    assert result.json["cert"]["mode"] == "keep"
    assert env.calls("certbot") == [], "keeping the certificate must not issue anything"
    moved = read(env, "chat.planckly.com")
    assert "/etc/letsencrypt/live/kept.planckly.com/fullchain.pem" in moved
    assert any("still covers" in warning for warning in result.json["warnings"]), \
        result.json["warnings"]


def test_an_unready_name_stops_before_anything_is_written(env):
    env.add_cert("kept.planckly.com", ["kept.planckly.com"])
    write(env, "planckly", TWO_BLOCKS)
    before = read(env, "planckly")
    result = env.run("extract-block", "planckly", "chat.planckly.com", "--json")
    assert result.rc == 3, result
    assert result.json["error"]["code"] == "prereq_missing"
    assert read(env, "planckly") == before
    assert not os.path.exists(os.path.join(env.nginx, "sites-available", "chat.planckly.com"))
    assert env.calls("certbot") == []


def test_nginx_rejection_puts_both_files_back(env):
    env.add_cert("kept.planckly.com", ["kept.planckly.com"])
    write(env, "planckly", TWO_BLOCKS)
    env.register("chat.planckly.com")
    before = read(env, "planckly")
    env.marker("nginx_t_fail")
    result = env.run("extract-block", "planckly", "chat.planckly.com", "--json")
    assert result.rc == 5, result
    assert result.json["error"]["code"] == "nginx_test_failed"
    assert read(env, "planckly") == before, "the old file must be byte-identical again"
    assert not os.path.exists(os.path.join(env.nginx, "sites-available", "chat.planckly.com")), \
        "the new file must be gone from sites-available"
    assert not os.path.exists(env.enabled("chat.planckly.com")), "and not left enabled"


def test_the_last_block_leaves_a_valid_file_that_stays_enabled(env):
    env.add_cert("only.planckly.com", ["only.planckly.com"])
    write(env, "planckly", env.managed_text("only.planckly.com"))
    result = env.run("extract-block", "planckly", "only.planckly.com", "--json")
    assert result.rc == 0, result
    assert result.json["removed"]["blocks_after"] == 0
    assert any("no server blocks left" in warning for warning in result.json["warnings"])
    assert os.path.exists(env.enabled("planckly")), "an empty file is valid; nothing is deleted"
    assert "server {" not in read(env, "planckly")


def test_a_name_served_by_another_file_is_refused(env):
    """Two files serving the same name is a real conflict; inside one file it is not, because
    certbot has already put the same server_name in a `listen 80` redirect block."""
    env.add_cert("clash.planckly.com", ["clash.planckly.com"])
    write(env, "siteA", env.managed_text("clash.planckly.com"))
    write(env, "siteB", env.managed_text("clash.planckly.com"))
    result = env.run("extract-block", "siteA", "clash.planckly.com", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "name_in_use"


def test_it_refuses_to_overwrite_an_existing_file(env):
    env.add_cert("kept.planckly.com", ["kept.planckly.com"])
    write(env, "planckly", TWO_BLOCKS)
    env.write_site("chat.planckly.com", env.managed_text("chat.planckly.com"))
    result = env.run("extract-block", "planckly", "chat.planckly.com", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "site_exists"


def test_a_dry_run_writes_nothing_and_shows_both_sides(env):
    env.add_cert("kept.planckly.com", ["kept.planckly.com"])
    write(env, "planckly", TWO_BLOCKS)
    env.register("chat.planckly.com")
    before = read(env, "planckly")
    result = env.run("extract-block", "planckly", "chat.planckly.com", "--dry-run", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["applied"] is False
    assert "# managed-by: nginx-add-proxy" in payload["vhost"]["diff"]
    assert "-    location /api {" in payload["removed"]["diff"]
    assert read(env, "planckly") == before
    assert not os.path.exists(os.path.join(env.nginx, "sites-available", "chat.planckly.com"))
    assert env.calls("certbot") == []

def test_a_block_using_the_files_log_format_is_not_moved(env):
    """Moving it would leave `access_log … chatserver` referring to a format that is not there.

    nginx refuses the split file with "unknown log format", which the gate catches — but a refusal
    should come with the reason, and before anything is written.
    """
    env.add_cert("chat.planckly.com", ["chat.planckly.com"])
    env.write_site("planckly", """\
# managed-by: nginx-add-proxy
# site: planckly
log_format chatserver '$remote_addr "$request"';

server {
    listen 443 ssl;
    server_name chat.planckly.com;
    access_log /var/log/nginx/chatserver.log chatserver;
    ssl_certificate /etc/letsencrypt/live/chat.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/chat.planckly.com/privkey.pem;
    location / { proxy_pass http://127.0.0.1:8091; }
}
""", filename="planckly")
    before = read(env, "planckly")
    result = env.run("extract-block", "planckly", "chat.planckly.com", "--dry-run", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "shared_definition"
    assert "log_format chatserver" in result.json["error"]["message"]
    assert read(env, "planckly") == before
    assert not os.path.exists(os.path.join(env.nginx, "sites-available", "chat.planckly.com"))


def test_a_global_log_format_does_not_block_the_move(env):
    """If nginx.conf already defines it, the moved block still loads, so the move is allowed."""
    env.add_cert("chat.planckly.com", ["chat.planckly.com"])
    with open(os.path.join(env.nginx, "nginx.conf"), "a", encoding="utf-8") as handle:
        handle.write("\nhttp {\n    log_format chatserver '$remote_addr';\n}\n")
    env.write_site("planckly", """\
# managed-by: nginx-add-proxy
# site: planckly
log_format chatserver '$remote_addr "$request"';

server {
    listen 443 ssl;
    server_name chat.planckly.com;
    access_log /var/log/nginx/chatserver.log chatserver;
    ssl_certificate /etc/letsencrypt/live/chat.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/chat.planckly.com/privkey.pem;
    location / { proxy_pass http://127.0.0.1:8091; }
}
""", filename="planckly")
    result = env.run("extract-block", "planckly", "chat.planckly.com", "--json")
    assert result.rc == 0, result
    assert result.json["applied"] is True
