"""The helper half of the fixes from VERIFY-2026-12-05: a port-80 listener for every name, and
restore by content so two hosts restore the same version."""
from __future__ import annotations

import hashlib
import os


def managed_without_redirect(env, primary, names=None):
    """A managed file with only its TLS block, as extract-block leaves it."""
    names = names or [primary]
    env.write_site(primary, env.managed_text(primary, names=names))
    env.add_cert(primary, names)


def test_add_names_adds_a_redirect_when_nothing_answers_http_for_the_new_name(env):
    managed_without_redirect(env, "chat.planckly.com")
    # The old hand-written file still redirects the block's first name, as after an extract.
    env.write_site("planckly", "server {\n    listen 80;\n    server_name chat.planckly.com;\n"
                               "    return 301 https://$host$request_uri;\n}\n")
    env.register("promo.planckly.com")
    result = env.run("add-names", "chat.planckly.com", "promo.planckly.com", "--json")
    assert result.rc == 0, result
    text = open(env.site("chat.planckly.com"), encoding="utf-8").read()
    assert "listen 80;" in text
    assert "server_name promo.planckly.com;" in text, \
        "only the name nothing redirects gets a new port-80 block"
    assert "server_name chat.planckly.com;" not in text.split("listen 80;", 1)[1], \
        "chat already has a redirect in the other file; a second would only make nginx warn"
    assert any("port-80 redirect" in item for item in result.json["warnings"])


def test_add_names_adds_no_redirect_when_the_file_already_has_one(env):
    managed_without_redirect(env, "solo.planckly.com")
    with open(env.site("solo.planckly.com"), "a", encoding="utf-8") as handle:
        handle.write("\nserver {\n    listen 80;\n    server_name solo.planckly.com;\n"
                     "    return 301 https://$host$request_uri;\n}\n")
    env.register("api.solo.planckly.com")
    result = env.run("add-names", "solo.planckly.com", "api.solo.planckly.com", "--json")
    assert result.rc == 0, result
    text = open(env.site("solo.planckly.com"), encoding="utf-8").read()
    assert text.count("listen 80;") == 1, "the existing redirect is extended, not duplicated"
    assert text.count("server_name solo.planckly.com api.solo.planckly.com;") == 2


def test_archives_carry_a_content_hash(env):
    managed_without_redirect(env, "old.planckly.com")
    os.makedirs(env.archive, exist_ok=True)
    archive = os.path.join(env.archive, "disabled-20260101000000-old.planckly.com")
    with open(archive, "w", encoding="utf-8", newline="\n") as handle:
        handle.write("server { }\n")
    result = env.run("archives", "old.planckly.com", "--json")
    assert result.rc == 0, result
    [row] = result.json["archives"]
    assert row["sha256"] == hashlib.sha256(b"server { }\n").hexdigest()


def test_restore_by_hash_finds_this_host_s_own_copy(env):
    """Two hosts name the same version differently (per-host timestamps); the hash is shared."""
    managed_without_redirect(env, "old.planckly.com")
    text = open(env.site("old.planckly.com"), encoding="utf-8").read().replace("10m", "99m")
    os.makedirs(env.archive, exist_ok=True)
    with open(os.path.join(env.archive, "disabled-20260101000001-old.planckly.com"), "w",
              encoding="utf-8", newline="\n") as handle:
        handle.write(text)
    digest = hashlib.sha256(text.encode("utf-8")).hexdigest()
    result = env.run("restore", "old.planckly.com", digest, "--json")
    assert result.rc == 0, result
    assert open(env.site("old.planckly.com"), encoding="utf-8").read() == text


def test_restore_by_an_unknown_hash_changes_nothing(env):
    managed_without_redirect(env, "old.planckly.com")
    before = open(env.site("old.planckly.com"), encoding="utf-8").read()
    result = env.run("restore", "old.planckly.com", "0" * 64, "--json")
    assert result.rc != 0, result
    assert result.json["error"]["code"] == "archive_missing"
    assert open(env.site("old.planckly.com"), encoding="utf-8").read() == before
