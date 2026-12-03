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
    assert text.count("server {") == 1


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
    assert text.count("server {") == 2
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
    assert open(env.site("app.planckly.com"), encoding="utf-8").read().count("server {") == 1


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
    assert text.count("server {") == 1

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
    assert text.count("server {") == 2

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
