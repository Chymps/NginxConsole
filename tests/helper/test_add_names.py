"""add-names: covered vs expand, ownership, and what a failure leaves behind."""
import os


def certbot_calls(env):
    return [row["argv"] for row in env.calls("certbot")]


def test_covered_name_needs_no_certbot(env):
    env.add_cert("cover.planckly.com", ["cover.planckly.com", "extra.planckly.com"])
    env.write_site("cover.planckly.com", env.managed_text("cover.planckly.com"))
    result = env.run("add-names", "cover.planckly.com", "extra.planckly.com", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["cert"]["mode"] == "covered"
    assert payload["names"] == {"before": ["cover.planckly.com"],
                                "after": ["cover.planckly.com", "extra.planckly.com"],
                                "added": ["extra.planckly.com"]}
    assert env.calls("certbot") == []
    text = open(env.site("cover.planckly.com"), encoding="utf-8").read()
    assert "server_name cover.planckly.com extra.planckly.com;" in text
    # only the server_name line moves: the legacy `# site -> upstream` header is left alone, and
    # the block body is byte-identical, because a re-render would have rewritten both
    assert "# cover.planckly.com -> 127.0.0.1:8080" in text
    assert "proxy_set_header Connection $connection_upgrade;" in text


def test_expand_keeps_every_existing_san_and_the_primary_first(env):
    env.add_cert("grow.planckly.com", ["grow.planckly.com", "www.grow.planckly.com"])
    env.write_site("grow.planckly.com",
                   env.managed_text("grow.planckly.com",
                                    names=["grow.planckly.com", "www.grow.planckly.com"]))
    env.register("shop.planckly.com")
    result = env.run("add-names", "grow.planckly.com", "shop.planckly.com", "--json")
    assert result.rc == 0, result
    assert result.json["cert"]["mode"] == "expand"

    argv = certbot_calls(env)[0]
    delivered = [argv[i + 1] for i, item in enumerate(argv) if item == "-d"]
    assert "--expand" in argv
    assert argv[argv.index("--cert-name") + 1] == "grow.planckly.com"
    assert delivered == ["grow.planckly.com", "www.grow.planckly.com", "shop.planckly.com"]

    text = open(env.site("grow.planckly.com"), encoding="utf-8").read()
    assert "server_name grow.planckly.com www.grow.planckly.com shop.planckly.com;" in text


def test_expand_backs_up_the_vhost_and_the_renewal_file(env):
    env.add_cert("keep.planckly.com", ["keep.planckly.com"])
    env.write_site("keep.planckly.com", env.managed_text("keep.planckly.com"))
    env.register("more.planckly.com")
    assert env.run("add-names", "keep.planckly.com", "more.planckly.com", "--json").rc == 0
    backups = [name for name in os.listdir(env.archive) if name.startswith("keep.planckly.com-")]
    assert backups, os.listdir(env.archive) if os.path.isdir(env.archive) else "no archive dir"
    entries = sorted(os.listdir(os.path.join(env.archive, backups[0])))
    assert entries == ["keep.planckly.com", "renewal.conf"]
    backed_up = open(os.path.join(env.archive, backups[0], "keep.planckly.com"),
                     encoding="utf-8").read()
    assert "server_name keep.planckly.com;" in backed_up


def test_a_shared_lineage_is_never_expanded(env):
    env.add_cert("shared.planckly.com", ["one.planckly.com", "two.planckly.com"])
    env.write_site("one.planckly.com",
                   env.managed_text("one.planckly.com", cert_name="shared.planckly.com"))
    env.write_site("two.planckly.com",
                   env.managed_text("two.planckly.com", cert_name="shared.planckly.com"))
    env.register("three.planckly.com")
    result = env.run("add-names", "one.planckly.com", "three.planckly.com", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "cert_not_owned"
    assert env.calls("certbot") == []


def test_a_lineage_named_differently_from_the_site_is_not_expanded(env):
    env.add_cert("other-name.planckly.com", ["site.planckly.com"])
    env.write_site("site.planckly.com",
                   env.managed_text("site.planckly.com", cert_name="other-name.planckly.com"))
    env.register("new.planckly.com")
    result = env.run("add-names", "site.planckly.com", "new.planckly.com", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "cert_not_owned"
    assert "Issue Certificate" in result.json["error"]["message"]


def test_nothing_to_add(env):
    env.add_cert("same.planckly.com", ["same.planckly.com"])
    env.write_site("same.planckly.com", env.managed_text("same.planckly.com"))
    result = env.run("add-names", "same.planckly.com", "same.planckly.com", "--json")
    assert result.rc == 2, result
    assert result.json["error"]["code"] == "nothing_to_add"
    assert env.calls("certbot") == []


def test_a_name_used_by_another_vhost_is_refused(env):
    env.add_cert("host2.planckly.com", ["host2.planckly.com"])
    env.write_site("host2.planckly.com", env.managed_text("host2.planckly.com"))
    result = env.run("add-names", "host2.planckly.com", "nginx.planckly.com", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "name_in_use"


def test_unmanaged_site_is_refused(env):
    result = env.run("add-names", "planckly", "x.planckly.com", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "not_managed"


def test_missing_prerequisite_leaves_the_vhost_alone(env):
    env.add_cert("need.planckly.com", ["need.planckly.com"])
    env.write_site("need.planckly.com", env.managed_text("need.planckly.com"))
    before = open(env.site("need.planckly.com"), encoding="utf-8").read()
    result = env.run("add-names", "need.planckly.com", "unready.planckly.com", "--json")
    assert result.rc == 3, result
    assert result.json["error"]["code"] == "prereq_missing"
    assert result.json["prereqs"][0]["registered"] is False
    assert open(env.site("need.planckly.com"), encoding="utf-8").read() == before
    assert env.calls("certbot") == []


def test_nginx_rejection_restores_the_previous_vhost(env):
    env.add_cert("roll.planckly.com", ["roll.planckly.com"])
    env.write_site("roll.planckly.com", env.managed_text("roll.planckly.com"))
    before = open(env.site("roll.planckly.com"), encoding="utf-8").read()
    env.register("roll2.planckly.com")
    env.marker("nginx_t_fail")
    result = env.run("add-names", "roll.planckly.com", "roll2.planckly.com", "--json")
    assert result.rc == 5, result
    assert result.json["error"]["code"] == "nginx_test_failed"
    assert open(env.site("roll.planckly.com"), encoding="utf-8").read() == before
    assert result.json["archived"]
    assert os.path.isfile(result.json["archived"])


def test_dry_run_shows_a_diff_and_writes_nothing(env):
    env.add_cert("diff.planckly.com", ["diff.planckly.com"])
    env.write_site("diff.planckly.com", env.managed_text("diff.planckly.com"))
    env.register("diff2.planckly.com")
    before = open(env.site("diff.planckly.com"), encoding="utf-8").read()
    result = env.run("add-names", "diff.planckly.com", "diff2.planckly.com", "--dry-run", "--json")
    assert result.rc == 0, result
    diff = result.json["vhost"]["diff"]
    assert diff.startswith("--- ") or diff.startswith("--- a/")
    assert "+    server_name diff.planckly.com diff2.planckly.com;" in diff
    assert open(env.site("diff.planckly.com"), encoding="utf-8").read() == before
    assert env.calls("certbot") == []

def test_a_redirect_block_is_not_a_second_owner_of_the_certificate(env):
    """certbot's HTTP redirect block has no certificate, so it must not block an expand.

    Found with the production `planckly` file: the block that owns a lineage also has a `listen 80`
    redirect block with the same server_name, whose cert_name falls back to the block name — which
    made `add-names` refuse with `cert_not_owned` for the block that does own it.
    """
    env.register("owned.planckly.com", "second.planckly.com")
    text = env.managed_text("owned.planckly.com") + (
        "\nserver {\n"
        "    listen 80;\n"
        "    server_name owned.planckly.com;\n"
        "    if ($host = owned.planckly.com) {\n"
        "        return 301 https://$host$request_uri;\n"
        "    }\n"
        "    return 404;\n"
        "}\n")
    env.write_site("owned.planckly.com", text)
    result = env.run("add-names", "owned.planckly.com", "second.planckly.com",
                     "--block", "owned.planckly.com", "--dry-run", "--json")
    assert result.rc == 0, result
    assert result.json["cert"]["mode"] == "expand"

def test_a_bespoke_block_keeps_everything_but_its_server_name(env):
    """The whole point of the minimal splice: a hand-written body survives `add-names`."""
    env.add_cert("rich.planckly.com", ["rich.planckly.com"])
    env.register("new.planckly.com")
    text = env.managed_text("rich.planckly.com").replace(
        "    location / {\n",
        "    location /api {\n        proxy_pass http://127.0.0.1:8090/api;\n    }\n\n"
        "    location /mp3 {\n        add_header 'Access-Control-Allow-Origin' '*' always;\n"
        "        if ($request_method = 'OPTIONS') {\n            return 204;\n        }\n"
        "        proxy_pass http://127.0.0.1:3000;\n    }\n\n"
        "    location / {\n")
    env.write_site("rich.planckly.com", text)
    before = open(env.site("rich.planckly.com"), encoding="utf-8").read()
    result = env.run("add-names", "rich.planckly.com", "new.planckly.com", "--dry-run", "--json")
    assert result.rc == 0, result
    result = env.run("add-names", "rich.planckly.com", "new.planckly.com", "--json")
    assert result.rc == 0, result
    after = open(env.site("rich.planckly.com"), encoding="utf-8").read()
    assert "server_name rich.planckly.com new.planckly.com;" in after
    old_lines = before.splitlines()
    new_lines = after.splitlines()
    changed = [(old, new) for old, new in zip(old_lines, new_lines[:len(old_lines)], strict=True)
               if old != new]
    assert len(changed) == 1, "only the server_name line may change: %r" % (changed,)
    # Nothing answered http:// for these names, so a port-80 redirect is appended after the block
    # (VERIFY A3) — appended, never spliced into the hand-written body.
    tail = "\n".join(new_lines[len(old_lines):])
    assert "listen 80;" in tail and "server_name rich.planckly.com new.planckly.com;" in tail
    assert "location /mp3 {" in after
    assert "add_header 'Access-Control-Allow-Origin' '*' always;" in after
    assert "if ($request_method = 'OPTIONS') {" in after
    assert "location /api {" in after


def test_add_names_without_a_certificate_only_edits_the_vhost(env):
    from test_blocks import make_site

    make_site(env)
    before = open(env.site("app.planckly.com"), encoding="utf-8").read()
    issued = len(certbot_calls(env))
    result = env.run("add-names", "app.planckly.com", "later.planckly.com", "--no-cert", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["cert"] == {"mode": "none", "cert_name": "app.planckly.com",
                               "foreign": False}
    assert len(certbot_calls(env)) == issued, "no certificate work for a names-only add"
    after = open(env.site("app.planckly.com"), encoding="utf-8").read()
    assert "server_name app.planckly.com later.planckly.com;" in after
    assert "# names: app.planckly.com later.planckly.com" in after
    assert "later.planckly.com" not in before
    # no redirect is added for a name certbot still has to obtain
    assert "server_name later.planckly.com;" not in after
