
"""`lift-shared SITE` — move a site file's http-level directives into conf.d, once.

`log_format chatserver` and `map $http_upgrade $connection_upgrade` are http-level: they are not part
of any server block, so a block that uses them cannot move into a file of its own, and copying them
would duplicate the definition. Lifting them into `/etc/nginx/conf.d/nginx-console-shared.conf` — which
nginx.conf already includes inside `http {}`, before the sites — is a pure move within one scope, so
every block that used them keeps working and the split becomes possible.
"""
from __future__ import annotations

import os

SHARED = ("conf.d", "nginx-console-shared.conf")

SITE = """\
# managed-by: nginx-add-proxy
# site: planckly
map $http_upgrade $connection_upgrade {
    default upgrade;
    ''      close;
}

log_format chatserver '$remote_addr "$request"';

server {
    listen 443 ssl;
    server_name chat.planckly.com;
    access_log /var/log/nginx/chatserver.log chatserver;
    ssl_certificate /etc/letsencrypt/live/chat.planckly.com/fullchain.pem;
    ssl_certificate_key /etc/letsencrypt/live/chat.planckly.com/privkey.pem;
    location / { proxy_pass http://127.0.0.1:8091; }
}
"""


def write(env, name, text):
    env.write_site(name, text, filename=name)
    return os.path.join(env.nginx, "sites-available", name)


def read(path):
    with open(path, encoding="utf-8") as handle:
        return handle.read()


def shared_path(env):
    return os.path.join(env.nginx, *SHARED)


def test_it_moves_the_definitions_and_leaves_the_blocks_alone(env):
    env.add_cert("chat.planckly.com", ["chat.planckly.com"])
    write(env, "planckly", SITE)
    result = env.run("lift-shared", "planckly", "--json")
    assert result.rc == 0, result

    moved = {(m["kind"], m["name"]) for m in result.json["moved"]}
    assert moved == {("log_format", "chatserver"), ("map", "$connection_upgrade")}, moved
    target = read(shared_path(env))
    assert "log_format chatserver" in target
    assert "map $http_upgrade $connection_upgrade {" in target
    assert target.startswith("# managed-by: nginx-add-proxy\n")
    assert "from planckly" in target, "the lifted text must say where it came from"

    site = read(os.path.join(env.nginx, "sites-available", "planckly"))
    assert "log_format" not in site and "map $http_upgrade" not in site
    assert "server {" in site and "access_log /var/log/nginx/chatserver.log chatserver;" in site, \
        "the block keeps using the format it no longer defines"
    assert env.calls("nginx"), "the move must be gated through nginx -t"
    assert any(call["tool"] == "systemctl" for call in env.calls()), "and reloaded once"


def test_after_lifting_a_block_can_be_extracted(env):
    """The reason the verb exists: the split that used to fail with 'unknown log format' works."""
    env.add_cert("chat.planckly.com", ["chat.planckly.com"])
    write(env, "planckly", SITE)
    assert env.run("lift-shared", "planckly", "--json").rc == 0
    result = env.run("extract-block", "planckly", "chat.planckly.com", "--json")
    assert result.rc == 0, result
    moved = read(os.path.join(env.nginx, "sites-available", "chat.planckly.com"))
    assert "access_log /var/log/nginx/chatserver.log chatserver;" in moved
    assert "log_format" not in moved, "it is defined once, in conf.d, for everyone"


def test_it_refuses_when_conf_d_is_not_included(env):
    env.add_cert("chat.planckly.com", ["chat.planckly.com"])
    write(env, "planckly", SITE)
    conf = os.path.join(env.nginx, "nginx.conf")
    text = read(conf).replace("include conf.d/*.conf;", "")
    with open(conf, "w", encoding="utf-8") as handle:
        handle.write(text)
    before = read(os.path.join(env.nginx, "sites-available", "planckly"))
    result = env.run("lift-shared", "planckly", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "include_missing"
    assert read(os.path.join(env.nginx, "sites-available", "planckly")) == before
    assert not os.path.exists(shared_path(env))


def test_a_second_run_has_nothing_to_lift(env):
    env.add_cert("chat.planckly.com", ["chat.planckly.com"])
    write(env, "planckly", SITE)
    assert env.run("lift-shared", "planckly", "--json").rc == 0
    again = env.run("lift-shared", "planckly", "--json")
    assert again.rc == 2, again
    assert again.json["error"]["code"] == "nothing_to_lift"


def test_a_definition_that_is_already_global_with_other_text_is_refused(env):
    env.add_cert("chat.planckly.com", ["chat.planckly.com"])
    write(env, "planckly", SITE)
    with open(os.path.join(env.nginx, "conf.d", "other.conf"), "w", encoding="utf-8") as handle:
        handle.write("log_format chatserver '$remote_addr - something else';\n")
    before = read(os.path.join(env.nginx, "sites-available", "planckly"))
    result = env.run("lift-shared", "planckly", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "already_global"
    assert read(os.path.join(env.nginx, "sites-available", "planckly")) == before


def test_nginx_rejection_restores_both_files(env):
    env.add_cert("chat.planckly.com", ["chat.planckly.com"])
    write(env, "planckly", SITE)
    before = read(os.path.join(env.nginx, "sites-available", "planckly"))
    env.marker("nginx_t_fail")
    result = env.run("lift-shared", "planckly", "--json")
    assert result.rc == 5, result
    assert read(os.path.join(env.nginx, "sites-available", "planckly")) == before
    assert not os.path.exists(shared_path(env)), "the new conf.d file must be gone again"


def test_the_dry_run_writes_nothing(env):
    env.add_cert("chat.planckly.com", ["chat.planckly.com"])
    write(env, "planckly", SITE)
    before = read(os.path.join(env.nginx, "sites-available", "planckly"))
    result = env.run("lift-shared", "planckly", "--dry-run", "--json")
    assert result.rc == 0, result
    assert result.json["applied"] is False
    assert "-log_format chatserver" in result.json["vhost"]["diff"]
    assert "+log_format chatserver" in result.json["target_file"]["diff"]
    assert read(os.path.join(env.nginx, "sites-available", "planckly")) == before
    assert not os.path.exists(shared_path(env))
