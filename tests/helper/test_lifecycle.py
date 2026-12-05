"""disable / enable / archives / restore: reversible day-to-day site management.

Disable only unlinks the site from sites-enabled and leaves an archive copy; it never deletes
the file. Both verbs go through the same `nginx -t` gate and one reload as every other write, so
a rejected configuration puts the link back. Restore copies an archived file over the site and
reuses the same gate, rolling the previous file back on failure.
"""
from __future__ import annotations

import os


def archive_paths(env):
    return sorted(os.listdir(env.archive))


def test_disable_archives_a_copy_and_unlinks_the_site(env):
    result = env.run("disable", "old.planckly.com", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["action"] == "disable"
    assert payload["applied"] is True
    assert payload["enabled"] is False
    assert payload["site"] == "old.planckly.com"
    assert payload["vhost"]["path"] == env.site("old.planckly.com")
    assert payload["nginx_test"]["ok"] is True
    assert payload["reload"]["ok"] is True
    assert os.path.isfile(env.site("old.planckly.com")), "sites-available must survive"
    assert not os.path.exists(env.enabled("old.planckly.com")), "sites-enabled entry must go"
    archived = payload["archived"]
    assert archived and os.path.isfile(archived)
    assert os.path.dirname(archived) == env.archive
    assert open(archived, encoding="utf-8").read() == open(
        env.site("old.planckly.com"), encoding="utf-8").read()
    assert payload["vhost"]["summary"].startswith("Remove the sites-enabled entry")


def test_disable_dry_run_changes_nothing(env):
    result = env.run("disable", "old.planckly.com", "--dry-run", "--json")
    assert result.rc == 0, result
    assert result.json["dry_run"] is True and result.json["applied"] is False
    assert result.json["nginx_test"] is None
    assert os.path.exists(env.enabled("old.planckly.com"))
    assert archive_paths(env) == []


def test_a_refused_nginx_test_puts_the_enabled_entry_back(env):
    env.marker("nginx_t_fail")
    result = env.run("disable", "old.planckly.com", "--json")
    assert result.rc == 5, result
    assert result.json["error"]["code"] == "nginx_test_failed"
    assert result.json["applied"] is False
    assert os.path.exists(env.enabled("old.planckly.com")), "the link must be restored"
    assert os.path.isfile(env.site("old.planckly.com"))
    assert archive_paths(env) == [], "the copy exists only for a successful attempt"


def test_disable_refuses_a_hand_written_file(env):
    result = env.run("disable", "planckly", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "not_managed"
    assert os.path.exists(env.enabled("planckly"))


def test_enable_links_the_site_again(env):
    assert env.run("disable", "old.planckly.com", "--json").rc == 0
    assert not os.path.exists(env.enabled("old.planckly.com"))

    result = env.run("enable", "old.planckly.com", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["action"] == "enable"
    assert payload["applied"] is True
    assert payload["enabled"] is True
    assert os.path.exists(env.enabled("old.planckly.com"))
    assert payload["nginx_test"]["ok"] is True and payload["reload"]["ok"] is True


def test_enable_refuses_an_already_enabled_site(env):
    result = env.run("enable", "old.planckly.com", "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "already_enabled"


def test_a_refused_nginx_test_removes_the_new_link(env):
    env.run("disable", "old.planckly.com", "--json")
    env.marker("nginx_t_fail")
    result = env.run("enable", "old.planckly.com", "--json")
    assert result.rc == 5, result
    assert not os.path.exists(env.enabled("old.planckly.com"))


def test_archives_lists_only_this_site_newest_first(env):
    first = os.path.join(env.archive, "disabled-20260101000000-old.planckly.com")
    second = os.path.join(env.archive, "failed-20260102000000-old.planckly.com")
    other = os.path.join(env.archive, "failed-20260103000000-other.planckly.com")
    for path, body in ((first, "one\n"), (second, "two\n"), (other, "other\n")):
        with open(path, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(body)
    os.utime(first, (1_700_000_000, 1_700_000_000))
    os.utime(second, (1_700_000_100, 1_700_000_100))
    os.utime(other, (1_700_000_200, 1_700_000_200))

    result = env.run("archives", "old.planckly.com", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["action"] == "archives"
    assert [row["path"] for row in payload["archives"]] == [second, first]
    assert payload["archives"][0]["size"] == 4
    assert payload["archives"][0]["mtime"].endswith("Z")
    assert payload["archives"][0]["time"] == payload["archives"][0]["mtime"]


def test_archives_includes_the_add_names_backup_directory(env):
    backup = os.path.join(env.archive, "old.planckly.com-20260101000000")
    os.makedirs(backup)
    with open(os.path.join(backup, "old.planckly.com"), "w", encoding="utf-8",
              newline="\n") as handle:
        handle.write("pre-change\n")
    with open(os.path.join(backup, "renewal.conf"), "w", encoding="utf-8") as handle:
        handle.write("renew_hook = systemctl reload nginx\n")

    payload = env.run("archives", "old.planckly.com", "--json").json
    assert [row["path"] for row in payload["archives"]] == \
        [os.path.join(backup, "old.planckly.com")]


def test_restore_copies_the_archive_over_the_site(env):
    old_text = open(env.site("old.planckly.com"), encoding="utf-8").read()
    restored_text = old_text.replace("client_max_body_size 10m", "client_max_body_size 99m")
    archive = os.path.join(env.archive, "pre-20260101000000-old.planckly.com")
    with open(archive, "w", encoding="utf-8") as handle:
        handle.write(restored_text)

    result = env.run("restore", "old.planckly.com", archive, "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["action"] == "restore"
    assert payload["applied"] is True
    assert payload["archive"]["path"] == archive
    assert payload["nginx_test"]["ok"] is True and payload["reload"]["ok"] is True
    assert open(env.site("old.planckly.com"), encoding="utf-8").read() == restored_text


def test_restore_dry_run_shows_the_diff_and_writes_nothing(env):
    restored_text = "server {\n    listen 443 ssl;\n}\n"
    archive = os.path.join(env.archive, "pre-20260101000000-old.planckly.com")
    with open(archive, "w", encoding="utf-8") as handle:
        handle.write(restored_text)
    before = open(env.site("old.planckly.com"), encoding="utf-8").read()

    result = env.run("restore", "old.planckly.com", archive, "--dry-run", "--json")
    assert result.rc == 0, result
    assert result.json["dry_run"] is True and result.json["applied"] is False
    assert result.json["vhost"]["diff"], "the dry run is the diff of what would be restored"
    assert open(env.site("old.planckly.com"), encoding="utf-8").read() == before


def test_a_refused_nginx_test_restores_the_previous_vhost(env):
    before = open(env.site("old.planckly.com"), encoding="utf-8").read()
    archive = os.path.join(env.archive, "pre-20260101000000-old.planckly.com")
    with open(archive, "w", encoding="utf-8") as handle:
        handle.write("server {\n    listen 443 ssl;\n}\n")
    env.marker("nginx_t_fail")

    result = env.run("restore", "old.planckly.com", archive, "--json")
    assert result.rc == 5, result
    assert result.json["error"]["code"] == "nginx_test_failed"
    assert open(env.site("old.planckly.com"), encoding="utf-8").read() == before
    assert os.path.exists(env.enabled("old.planckly.com"))


def test_restore_refuses_a_hand_written_file(env):
    archive = os.path.join(env.archive, "pre-20260101000000-planckly")
    with open(archive, "w", encoding="utf-8") as handle:
        handle.write("server { }\n")
    result = env.run("restore", "planckly", archive, "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "not_managed"


def test_restore_refuses_an_archive_outside_the_archive_dir(env, tmp_path):
    outside = tmp_path / "elsewhere"
    outside.mkdir()
    path = outside / "old.planckly.com"
    path.write_text("server { }\n", encoding="utf-8")
    result = env.run("restore", "old.planckly.com", str(path), "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "archive_outside"


def test_restore_refuses_another_site_s_archive(env):
    other = os.path.join(env.archive, "failed-20260101000000-other.planckly.com")
    with open(other, "w", encoding="utf-8") as handle:
        handle.write("server { }\n")
    result = env.run("restore", "old.planckly.com", other, "--json")
    assert result.rc == 6, result
    assert result.json["error"]["code"] == "archive_not_for_site"
