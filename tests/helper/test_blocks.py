"""Several server blocks in one managed file, each with its own certificate."""
import os


def add_block_calls(env):
    return [row["argv"] for row in env.calls("certbot")]


def make_site(env, site="app.planckly.com", names=("app.planckly.com",), port="8080"):
    env.register(*names)
    args = ["add", names[0], port, "--json"]
    for name in names[1:]:
        args += ["--alias", name]
    result = env.run(*args)
    assert result.rc == 0, result
    return result.json


def test_add_writes_one_block_with_its_own_header(env):
    make_site(env, names=("app.planckly.com", "www.app.planckly.com"))
    text = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert text.startswith("# managed-by: nginx-add-proxy\n# site: app.planckly.com\n")
    assert "# block: app.planckly.com" in text
    assert "# names: app.planckly.com www.app.planckly.com" in text
    assert text.count("server {") == 2, "the TLS block and its port-80 redirect"


def test_add_block_appends_without_touching_the_first_block(env):
    make_site(env)
    first = open(env.site("app.planckly.com"), encoding="utf-8").read()
    env.register("shop.planckly.com")

    result = env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["action"] == "add-block"
    assert payload["block"] == "shop.planckly.com"
    assert payload["cert"] == {"mode": "issue", "cert_name": "shop.planckly.com", "foreign": False}

    text = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert text.startswith(first.rstrip("\n")), "the existing block must be byte-identical"
    assert text.count("server {") == 4, "two blocks, each with its redirect"
    assert "# block: shop.planckly.com" in text
    assert "server_name shop.planckly.com;" in text
    assert "proxy_pass http://127.0.0.1:9090;" in text

    argv = add_block_calls(env)[-1]
    assert argv[argv.index("--cert-name") + 1] == "shop.planckly.com"
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-d"] == ["shop.planckly.com"]


def test_a_block_carries_several_names_on_one_certificate(env):
    make_site(env)
    env.register("shop.planckly.com", "www.shop.planckly.com", "cart.planckly.com")
    result = env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090",
                     "--alias", "www.shop.planckly.com", "--alias", "cart.planckly.com", "--json")
    assert result.rc == 0, result
    argv = add_block_calls(env)[-1]
    delivered = [argv[i + 1] for i, a in enumerate(argv) if a == "-d"]
    assert delivered == ["shop.planckly.com", "www.shop.planckly.com", "cart.planckly.com"]
    text = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert "server_name shop.planckly.com www.shop.planckly.com cart.planckly.com;" in text


def test_add_block_refuses_the_name_of_an_existing_block(env):
    make_site(env)
    result = env.run("add-block", "app.planckly.com", "app.planckly.com", "9090", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "block_exists"


def test_add_block_refuses_a_name_used_by_another_file(env):
    make_site(env)
    result = env.run("add-block", "app.planckly.com", "loyalty.game.planckly.com", "9090", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "name_in_use"


def test_add_block_refuses_a_duplicate_block_name(env):
    make_site(env)
    env.register("shop.planckly.com")
    env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    env.run("add-names", "app.planckly.com", "extra.planckly.com", "--block",
            "shop.planckly.com", "--json")
    result = env.run("add-block", "app.planckly.com", "shop.planckly.com", "9091", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] in ("block_exists", "name_in_use")


def test_add_names_without_a_block_on_a_multi_block_file_is_refused(env):
    make_site(env)
    env.register("shop.planckly.com")
    env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    result = env.run("add-names", "app.planckly.com", "extra.planckly.com", "--json")
    assert result.rc == 2, result
    assert result.json["error"]["code"] == "block_required"


def test_add_names_targets_one_block_and_leaves_the_other_alone(env):
    make_site(env)
    env.register("shop.planckly.com")
    env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    before = open(env.site("app.planckly.com"), encoding="utf-8").read()
    first_block = before[:before.index("# block: shop.planckly.com")]

    env.register("www.shop.planckly.com")
    result = env.run("add-names", "app.planckly.com", "www.shop.planckly.com",
                     "--block", "shop.planckly.com", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["block"] == "shop.planckly.com"
    assert payload["cert"]["mode"] == "expand"
    assert payload["names"] == {"before": ["shop.planckly.com"],
                                "after": ["shop.planckly.com", "www.shop.planckly.com"],
                                "added": ["www.shop.planckly.com"]}

    argv = add_block_calls(env)[-1]
    delivered = [argv[i + 1] for i, a in enumerate(argv) if a == "-d"]
    assert delivered == ["shop.planckly.com", "www.shop.planckly.com"]
    assert "--cert-name" in argv and argv[argv.index("--cert-name") + 1] == "shop.planckly.com"

    after = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert after.startswith(first_block.rstrip("\n")), "the other block must not change"
    assert "server_name shop.planckly.com www.shop.planckly.com;" in after


def test_add_names_can_target_the_first_block_by_name(env):
    make_site(env, names=("app.planckly.com", "www.app.planckly.com"))
    env.register("shop.planckly.com")
    env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    env.register("api.app.planckly.com")
    result = env.run("add-names", "app.planckly.com", "api.app.planckly.com",
                     "--block", "app.planckly.com", "--json")
    assert result.rc == 0, result
    argv = add_block_calls(env)[-1]
    delivered = [argv[i + 1] for i, a in enumerate(argv) if a == "-d"]
    assert delivered[:3] == ["app.planckly.com", "www.app.planckly.com", "api.app.planckly.com"]


def test_inventory_reports_every_block(env):
    make_site(env)
    env.register("shop.planckly.com")
    env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    sites = {row["file"]: row for row in env.run("inventory", "--json").json["sites"]}
    blocks = sites["app.planckly.com"]["managed_info"]["blocks"]
    assert [b["block"] for b in blocks] == ["app.planckly.com", "shop.planckly.com"]
    assert blocks[0]["names"] == ["app.planckly.com"]
    assert blocks[1]["upstream_port"] == 9090
    assert blocks[1]["cert_name"] == "shop.planckly.com"
    assert blocks[1]["cert_owned"] is True


def test_add_block_needs_its_prerequisites(env):
    make_site(env)
    result = env.run("add-block", "app.planckly.com", "unready.planckly.com", "9090", "--json")
    assert result.rc == 3, result
    assert result.json["error"]["code"] == "prereq_missing"
    assert result.json["prereqs"][0]["registered"] is False
    assert open(env.site("app.planckly.com"), encoding="utf-8").read().count("server {") == 2


def test_add_block_rolls_back_when_nginx_rejects_it(env):
    make_site(env)
    before = open(env.site("app.planckly.com"), encoding="utf-8").read()
    env.register("bad.planckly.com")
    env.marker("nginx_t_fail")
    result = env.run("add-block", "app.planckly.com", "bad.planckly.com", "9090", "--json")
    assert result.rc == 5, result
    assert open(env.site("app.planckly.com"), encoding="utf-8").read() == before
    assert result.json["archived"] and os.path.isfile(result.json["archived"])

def test_add_names_on_the_first_block_keeps_the_file_header(env):
    """Regression: splicing block 0 from offset 0 used to delete `# site:` too."""
    make_site(env, names=("app.planckly.com",))
    env.register("api.app.planckly.com")
    result = env.run("add-names", "app.planckly.com", "api.app.planckly.com",
                     "--block", "app.planckly.com", "--json")
    assert result.rc == 0, result
    text = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert text.startswith("# managed-by: nginx-add-proxy\n# site: app.planckly.com\n"), text[:120]
    assert text.count("server {") == 2

    payload = env.run("inventory", "--json").json
    site = [row for row in payload["sites"] if row["file"] == "app.planckly.com"][0]
    assert site["managed"] is True, "the file stopped looking managed after an edit"
    assert site["managed_info"]["blocks"][0]["names"] == ["app.planckly.com",
                                                          "api.app.planckly.com"]


def test_add_block_after_a_splice_still_sees_a_managed_file(env):
    make_site(env)
    env.register("api.app.planckly.com")
    env.run("add-names", "app.planckly.com", "api.app.planckly.com", "--block",
            "app.planckly.com", "--json")
    env.register("shop.planckly.com")
    result = env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    assert result.rc == 0, result
    text = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert text.startswith("# managed-by: nginx-add-proxy\n# site: app.planckly.com\n")
    assert text.count("server {") == 4

def test_a_managed_file_without_a_conf_suffix_is_edited_in_place(env):
    """`include sites-enabled/*` loads any name — the suffix is only our convention."""
    env.write_site("plain", env.managed_text("plain.planckly.com",
                                             names=["plain.planckly.com"]),
                   filename="plain")
    env.add_cert("plain.planckly.com", ["plain.planckly.com"])
    env.register("www.plain.planckly.com")

    result = env.run("add-names", "plain.planckly.com", "www.plain.planckly.com",
                     "--block", "plain.planckly.com", "--json")
    assert result.rc == 0, result

    assert os.path.isfile(os.path.join(env.nginx, "sites-available", "plain")), \
        "the file must be edited where it lives"
    assert not os.path.exists(os.path.join(env.nginx, "sites-available", "plain.conf")), \
        "no second file may be created"
    assert os.path.exists(os.path.join(env.nginx, "sites-enabled", "plain"))
    text = open(os.path.join(env.nginx, "sites-available", "plain"), encoding="utf-8").read()
    assert "server_name plain.planckly.com www.plain.planckly.com;" in text

    payload = env.run("inventory", "--json").json
    assert any(row["file"] == "plain" for row in payload["sites"])


def test_a_file_can_be_looked_up_by_its_name_with_or_without_the_suffix(env):
    env.write_site("plain", env.managed_text("plain.planckly.com",
                                             names=["plain.planckly.com"]), filename="plain")
    env.add_cert("plain.planckly.com", ["plain.planckly.com"])
    env.register("a.plain.planckly.com", "b.plain.planckly.com")
    assert env.run("add-names", "plain", "a.plain.planckly.com", "--json").rc in (0, 2)
    assert env.run("add-names", "plain.planckly.com", "b.plain.planckly.com",
                   "--block", "plain.planckly.com", "--json").rc == 0

def test_issue_cert_for_a_block_whose_lineage_is_missing(env):
    """The case add-names cannot express: names present, no certificate covering them."""
    make_site(env)
    env.register("shop.planckly.com")
    env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    import shutil as _shutil
    _shutil.rmtree(os.path.join(env.le, "live", "shop.planckly.com"))
    _shutil.rmtree(os.path.join(env.le, "renewal", "shop.planckly.com"), ignore_errors=True)

    result = env.run("issue-cert", "app.planckly.com", "--block", "shop.planckly.com", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["action"] == "issue-cert"
    assert payload["cert"] == {"mode": "issue", "cert_name": "shop.planckly.com", "foreign": False}
    argv = [row["argv"] for row in env.calls("certbot")][-1]
    assert argv[argv.index("--cert-name") + 1] == "shop.planckly.com"
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-d"] == ["shop.planckly.com"]
    assert os.path.isfile(os.path.join(env.le, "live", "shop.planckly.com", "fullchain.pem"))


def test_issue_cert_reuses_a_lineage_that_already_covers_the_block(env):
    make_site(env)
    env.register("shop.planckly.com")
    env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    before = len(env.calls("certbot"))
    result = env.run("issue-cert", "app.planckly.com", "--block", "shop.planckly.com", "--json")
    assert result.rc == 0, result
    assert result.json["cert"]["mode"] == "reuse"
    assert len(env.calls("certbot")) == before, "a covered block must not reissue"


def test_issue_cert_needs_the_block_when_there_are_several(env):
    make_site(env)
    env.register("shop.planckly.com")
    env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    result = env.run("issue-cert", "app.planckly.com", "--json")
    assert result.rc != 0, result

BESPOKE = """\
# managed-by: nginx-add-proxy
# site: custom.planckly.com

# block: custom.planckly.com
# names: custom.planckly.com
# upstream: 127.0.0.1:9000
# max-body: 25m
# cert-name: custom.planckly.com

server {
    listen 443 ssl;
    server_name custom.planckly.com;

    ssl_certificate     __LE__/live/gone.planckly.com/fullchain.pem;
    ssl_certificate_key __LE__/live/gone.planckly.com/privkey.pem;

    client_max_body_size 25m;
    proxy_buffer_size 16k;
    add_header X-Custom "yes";
    if ($request_method = OPTIONS) { return 204; }

    location /api {
        proxy_pass http://127.0.0.1:7000;
    }

    location / {
        proxy_pass http://127.0.0.1:9000;
    }
}
"""


def _write_bespoke(env, content=None):
    env.write_site("custom.planckly.com", (content or BESPOKE).replace("__LE__", env.le))
    env.register("custom.planckly.com")
    return env.site("custom.planckly.com")


def kept_cert(env, name):
    """The path as the helper writes it, which carries the platform's separators."""
    return os.path.join(env.le, "live", name, "fullchain.pem")


def test_issue_cert_edits_the_certificate_lines_and_not_the_block(env):
    """A bespoke block keeps its locations, headers and `if` blocks: issue-cert is a splice."""
    import difflib

    path = _write_bespoke(env)
    before = open(path, encoding="utf-8").read()

    dry = env.run("issue-cert", "custom.planckly.com", "--block", "custom.planckly.com",
                  "--dry-run", "--json")
    assert dry.rc == 0, dry
    assert dry.json["cert"]["mode"] == "issue"
    assert open(path, encoding="utf-8").read() == before, "a dry run writes nothing"

    result = env.run("issue-cert", "custom.planckly.com", "--block", "custom.planckly.com", "--json")
    assert result.rc == 0, result
    after = open(path, encoding="utf-8").read()

    for kept in ("location /api", "add_header X-Custom", "proxy_buffer_size 16k",
                 "if ($request_method = OPTIONS)", "client_max_body_size 25m"):
        assert kept in after, "issue-cert must not re-render the block: %r is gone" % kept
    assert kept_cert(env, "custom.planckly.com") in after
    assert "gone.planckly.com" not in after

    changed = [line for line in difflib.unified_diff(before.splitlines(), after.splitlines(),
                                                     lineterm="")
               if line[:1] in "+-" and not line.startswith(("+++", "---"))]
    removed = [line for line in changed if line.startswith("-")]
    added = [line for line in changed if line.startswith("+")]
    assert len(removed) == len(added) == 2, \
        "only the two ssl_certificate lines may differ: %r" % changed
    assert all("ssl_certificate" in line for line in changed), "nothing but the certificate moved"


def test_issue_cert_gives_a_block_its_own_lineage_when_it_keeps_somebody_elses(env):
    """VERIFY A7: a block extracted with --keep-cert is stuck otherwise — it can get its own."""
    shared = """\
# managed-by: nginx-add-proxy
# site: shared.planckly.com

# block: a.planckly.com
# names: a.planckly.com
# upstream: 127.0.0.1:8001
# max-body: 10m
# cert-name: shared.planckly.com

server {
    listen 443 ssl;
    server_name a.planckly.com;
    ssl_certificate     __LE__/live/shared.planckly.com/fullchain.pem;
    ssl_certificate_key __LE__/live/shared.planckly.com/privkey.pem;
    location / { proxy_pass http://127.0.0.1:8001; }
}

# block: b.planckly.com
# names: b.planckly.com
# upstream: 127.0.0.1:8002
# max-body: 10m
# cert-name: shared.planckly.com

server {
    listen 443 ssl;
    server_name b.planckly.com;
    ssl_certificate     __LE__/live/shared.planckly.com/fullchain.pem;
    ssl_certificate_key __LE__/live/shared.planckly.com/privkey.pem;
    location / { proxy_pass http://127.0.0.1:8002; }
}
"""
    env.write_site("shared.planckly.com", shared.replace("__LE__", env.le))
    env.add_cert("shared.planckly.com", ["a.planckly.com"])
    env.register("b.planckly.com")
    before = len(env.calls("certbot"))

    result = env.run("issue-cert", "shared.planckly.com", "--block", "b.planckly.com", "--json")
    assert result.rc == 0, result
    assert result.json["cert"] == {"mode": "issue", "cert_name": "b.planckly.com",
                                   "foreign": False}
    text = open(env.site("shared.planckly.com"), encoding="utf-8").read()
    b_block = text[text.index("# block: b.planckly.com"):]
    assert kept_cert(env, "b.planckly.com") in b_block, "the block now uses its own lineage"
    assert "shared.planckly.com/fullchain.pem" not in b_block
    assert len(env.calls("certbot")) == before + 1
    argv = [row["argv"] for row in env.calls("certbot")][-1]
    assert [argv[i + 1] for i, a in enumerate(argv) if a == "-d"] == ["b.planckly.com"]


def test_issue_cert_refuses_when_the_shared_lineage_is_named_after_the_block(env):
    """No second lineage can carry that name, so this one is a real conflict."""
    shared = """\
# managed-by: nginx-add-proxy
# site: b.planckly.com

# block: b.planckly.com
# names: b.planckly.com
# upstream: 127.0.0.1:8002
# max-body: 10m
# cert-name: b.planckly.com

server {
    listen 443 ssl;
    server_name b.planckly.com;
    ssl_certificate     __LE__/live/b.planckly.com/fullchain.pem;
    ssl_certificate_key __LE__/live/b.planckly.com/privkey.pem;
    location / { proxy_pass http://127.0.0.1:8002; }
}

# block: c.planckly.com
# names: c.planckly.com
# upstream: 127.0.0.1:8003
# max-body: 10m
# cert-name: b.planckly.com

server {
    listen 443 ssl;
    server_name c.planckly.com;
    ssl_certificate     __LE__/live/b.planckly.com/fullchain.pem;
    ssl_certificate_key __LE__/live/b.planckly.com/privkey.pem;
    location / { proxy_pass http://127.0.0.1:8003; }
}
"""
    env.write_site("b.planckly.com", shared.replace("__LE__", env.le))
    env.add_cert("b.planckly.com", ["somewhere-else.planckly.com"])
    before = len(env.calls("certbot"))
    result = env.run("issue-cert", "b.planckly.com", "--block", "b.planckly.com", "--json")
    assert result.rc != 0, result
    assert result.json["error"]["code"] == "cert_not_owned"
    assert len(env.calls("certbot")) == before


def test_issue_cert_repoints_a_block_to_a_lineage_that_covers_it(env):
    """`reuse` also updates `# cert-name:` — that comment is what the console reads."""
    path = _write_bespoke(env)
    env.add_cert("custom.planckly.com", ["somewhere-else.planckly.com"])
    env.add_cert("cover.planckly.com", ["custom.planckly.com"])

    result = env.run("issue-cert", "custom.planckly.com", "--block", "custom.planckly.com", "--json")
    assert result.rc == 0, result
    assert result.json["cert"] == {"mode": "reuse", "cert_name": "cover.planckly.com",
                                   "foreign": True}
    text = open(path, encoding="utf-8").read()
    assert "# cert-name: cover.planckly.com" in text
    assert kept_cert(env, "cover.planckly.com") in text
    assert "location /api" in text, "reuse changes certificate lines only"


def test_issue_cert_refuses_a_block_that_serves_no_tls(env):
    env.write_site("plain.planckly.com", """\
# managed-by: nginx-add-proxy
# site: plain.planckly.com

server {
    listen 80;
    server_name plain.planckly.com;
    return 301 https://$host$request_uri;
}
""")
    result = env.run("issue-cert", "plain.planckly.com", "--block", "plain.planckly.com", "--json")
    assert result.rc != 0, result
    assert result.json["error"]["code"] == "no_certificate"

def test_a_failed_reload_puts_the_old_vhost_back(env):
    """DESIGN §5.6: exit 8 and restore the file, or the next reload would apply it anyway."""
    make_site(env)
    before = open(env.site("app.planckly.com"), encoding="utf-8").read()
    env.register("api.app.planckly.com")
    env.marker("reload_fail")
    result = env.run("add-names", "app.planckly.com", "api.app.planckly.com",
                     "--block", "app.planckly.com", "--json")
    assert result.rc == 8, result
    assert result.json["error"]["code"] == "reload_failed"
    assert open(env.site("app.planckly.com"), encoding="utf-8").read() == before


def test_a_new_site_answers_http_with_a_redirect(env):
    """Without a port-80 block, http://newname fell through to the default server (REVIEW 1.5)."""
    make_site(env)
    text = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert "listen 80;" in text
    assert text.count("return 301 https://$host$request_uri;") == 1


def test_add_names_puts_the_new_name_on_the_port_80_block_too(env):
    make_site(env, names=("app.planckly.com",))
    env.register("api.app.planckly.com")
    result = env.run("add-names", "app.planckly.com", "api.app.planckly.com", "--json")
    assert result.rc == 0, result
    text = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert text.count("server_name app.planckly.com api.app.planckly.com;") == 2, \
        "the TLS block and the port-80 block must both list it"


def test_add_names_makes_a_certbot_redirect_serve_the_new_name(env):
    """certbot spells the redirect as one `if ($host = …)` per name; that cannot be extended."""
    env.write_site("cert.planckly.com", env.managed_text("cert.planckly.com") + """\
server {
    if ($host = cert.planckly.com) {
        return 301 https://$host$request_uri;
    }
    listen 80;
    server_name cert.planckly.com;
    return 404;
}
""")
    env.add_cert("cert.planckly.com", ["cert.planckly.com"])
    env.register("api.cert.planckly.com")
    result = env.run("add-names", "cert.planckly.com", "api.cert.planckly.com", "--json")
    assert result.rc == 0, result
    text = open(env.site("cert.planckly.com"), encoding="utf-8").read()
    assert "return 404" not in text, "the old if-chain only redirected the old host"
    assert text.count("server_name cert.planckly.com api.cert.planckly.com;") == 2
    assert "listen 80;" in text

def test_edit_block_rewrites_the_upstream_body_and_headers_only(env):
    """The most common day-to-day change: point a block at another port and a bigger body."""
    make_site(env, names=("app.planckly.com",))
    before = open(env.site("app.planckly.com"), encoding="utf-8").read()

    dry = env.run("edit-block", "app.planckly.com", "--block", "app.planckly.com",
                  "--host", "127.0.0.1", "--port", "9091", "--max-body", "128m",
                  "--dry-run", "--json")
    assert dry.rc == 0, dry
    assert open(env.site("app.planckly.com"), encoding="utf-8").read() == before
    assert dry.json["upstream"]["before"] == {"host": "127.0.0.1", "port": 8080}

    result = env.run("edit-block", "app.planckly.com", "--block", "app.planckly.com",
                     "--host", "127.0.0.1", "--port", "9091", "--max-body", "128m", "--json")
    assert result.rc == 0, result
    after = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert "proxy_pass http://127.0.0.1:9091;" in after
    assert "client_max_body_size 128m;" in after
    assert "# upstream: 127.0.0.1:9091" in after
    assert "# max-body: 128m" in after
    assert "server_name app.planckly.com;" in after, "the names must not move"
    assert after.count("listen 443" ) == 1


def test_edit_block_leaves_another_blocks_text_alone(env):
    make_site(env)
    env.register("shop.planckly.com")
    env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    before = open(env.site("app.planckly.com"), encoding="utf-8").read()
    first = before[:before.index("# block: shop.planckly.com")]
    result = env.run("edit-block", "app.planckly.com", "--block", "shop.planckly.com",
                     "--host", "127.0.0.1", "--port", "9095", "--max-body", "64m", "--json")
    assert result.rc == 0, result
    after = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert after.startswith(first.rstrip("\n")), "the first block must not change"
    assert "proxy_pass http://127.0.0.1:9095;" in after


def test_edit_block_refuses_a_hand_written_file(env):
    result = env.run("edit-block", "planckly", "--block", "nginx.planckly.com",
                     "--host", "127.0.0.1", "--port", "9091", "--max-body", "64m", "--json")
    assert result.rc != 0, result
    assert result.json["error"]["code"] == "not_managed"


def test_edit_block_refuses_a_no_op(env):
    make_site(env)
    result = env.run("edit-block", "app.planckly.com", "--block", "app.planckly.com",
                     "--host", "127.0.0.1", "--port", "8080", "--max-body", "64m", "--json")
    assert result.rc != 0, result
    assert result.json["error"]["code"] == "nothing_to_change"

def test_remove_names_rewrites_the_name_lines_and_leaves_the_certificate(env):
    make_site(env, names=("app.planckly.com", "www.app.planckly.com"))
    certbot_before = len(env.calls("certbot"))
    result = env.run("remove-names", "app.planckly.com", "www.app.planckly.com",
                     "--block", "app.planckly.com", "--json")
    assert result.rc == 0, result
    after = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert "server_name app.planckly.com;" in after
    assert "www.app.planckly.com" not in after
    assert after.count("server_name app.planckly.com;") == 2, \
        "the TLS block and its port-80 redirect both lose the name"
    assert "# names: app.planckly.com" in after
    assert len(env.calls("certbot")) == certbot_before, \
        "removing a name must not re-issue anything"
    assert result.json["names"] == {"before": ["app.planckly.com", "www.app.planckly.com"],
                                    "after": ["app.planckly.com"],
                                    "removed": ["www.app.planckly.com"]}


def test_remove_names_refuses_the_primary_name(env):
    make_site(env, names=("app.planckly.com", "www.app.planckly.com"))
    certbot_before = len(env.calls("certbot"))
    result = env.run("remove-names", "app.planckly.com", "app.planckly.com",
                     "--block", "app.planckly.com", "--json")
    assert result.rc != 0, result
    assert result.json["error"]["code"] == "primary_name"
    assert len(env.calls("certbot")) == certbot_before


def test_remove_names_refuses_a_name_the_block_does_not_have(env):
    make_site(env)
    result = env.run("remove-names", "app.planckly.com", "other.planckly.com",
                     "--block", "app.planckly.com", "--json")
    assert result.rc != 0, result
    assert result.json["error"]["code"] == "not_on_block"


def test_archives_does_not_claim_another_sites_files(env):
    """VERIFY A5: `app` must not list `disabled-...-my-app`."""
    env.write_site("app.planckly.com", env.managed_text("app.planckly.com"))
    os.makedirs(env.archive, exist_ok=True)
    stem = "20261205120000"
    open(os.path.join(env.archive, "disabled-%s-my-app.planckly.com" % stem), "w").close()
    open(os.path.join(env.archive, "pre-%s-app.planckly.com" % stem), "w").close()
    rows = env.run("archives", "app.planckly.com", "--json").json["archives"]
    files = [row["file"] for row in rows]
    assert "pre-%s-app.planckly.com" % stem in files
    assert "disabled-%s-my-app.planckly.com" % stem not in files


def test_every_change_leaves_a_pre_archive(env):
    """VERIFY A6: edit-block/remove-names/issue-cert/restore all leave an undo point."""
    import hashlib

    make_site(env, names=("app.planckly.com", "www.app.planckly.com"))
    before = open(env.site("app.planckly.com"), "rb").read()
    digest = hashlib.sha256(before).hexdigest()
    result = env.run("edit-block", "app.planckly.com", "--block", "app.planckly.com",
                     "--host", "127.0.0.1", "--port", "9091", "--max-body", "128m", "--json")
    assert result.rc == 0, result
    rows = env.run("archives", "app.planckly.com", "--json").json["archives"]
    pre = [row for row in rows if row["file"].startswith("pre-")]
    assert pre, "no pre-change archive after edit-block"
    assert pre[0]["sha256"] == digest, "the undo point must be the file as it was"


def test_archives_are_pruned_to_the_newest_twenty(env):
    """VERIFY B: no retention used to mean the archive grew forever."""
    make_site(env)
    for port in range(9100, 9126):
        env.run("edit-block", "app.planckly.com", "--block", "app.planckly.com",
                "--host", "127.0.0.1", "--port", str(port), "--max-body", "64m", "--json")
    rows = env.run("archives", "app.planckly.com", "--json").json["archives"]
    pre = [row for row in rows if row["file"].startswith("pre-")]
    assert len(pre) == 20, "expected the newest twenty pre-change copies, got %d" % len(pre)


def test_extract_moves_the_port_80_redirect_with_the_block(env):
    """A moved block keeps answering http://, and the old file stops mentioning the name.

    Before this, extraction left chat2's certbot redirect in `planckly`; nginx then warned about a
    conflicting server name on :80 and the console still showed a chat2 card on the old site.
    """
    make_site(env)
    env.register("shop.planckly.com")
    added = env.run("add-block", "app.planckly.com", "shop.planckly.com", "9090", "--json")
    assert added.rc == 0, added
    result = env.run("extract-block", "app.planckly.com", "shop.planckly.com", "--json")
    assert result.rc == 0, result
    old = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert "shop.planckly.com" not in old, "the moved name must leave the old file"
    assert "app.planckly.com" in old, "the other block stays"
    new = open(env.site("shop.planckly.com"), encoding="utf-8").read()
    assert "server_name shop.planckly.com;" in new
    assert new.count("listen 80") == 1, "the redirect moved, and only one was added"
    assert "return 301 https://$host$request_uri;" in new
