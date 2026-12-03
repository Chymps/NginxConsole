"""Renaming the legacy `.conf` suffix away, on a fake root, with the nginx -t gate."""
import os

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.dirname(os.path.dirname(HERE))
RENAME = os.path.join(ROOT, "script", "nginx_rename_site.py")


def legacy(env, name="legacy.planckly.com"):
    """A managed file that still carries the suffix, link and all."""
    env.write_site(name, env.managed_text(name), filename=name + ".conf")
    env.add_cert(name, [name])
    return name


def test_dry_run_changes_nothing(env):
    name = legacy(env)
    result = env.run_script(RENAME, "--dry-run")
    assert result.rc == 0, result
    assert "would rename" in result.out
    assert os.path.isfile(os.path.join(env.nginx, "sites-available", name + ".conf"))
    assert os.path.isfile(os.path.join(env.nginx, "sites-enabled", name + ".conf"))


def test_apply_renames_the_file_and_repoints_the_link(env):
    name = legacy(env)
    before = open(os.path.join(env.nginx, "sites-available", name + ".conf"),
                  encoding="utf-8").read()
    result = env.run_script(RENAME, "--apply", "--no-reload")
    assert result.rc == 0, result
    assert "renamed" in result.out

    assert os.path.isfile(os.path.join(env.nginx, "sites-available", name))
    assert not os.path.exists(os.path.join(env.nginx, "sites-available", name + ".conf"))
    assert os.path.exists(os.path.join(env.nginx, "sites-enabled", name))
    assert not os.path.exists(os.path.join(env.nginx, "sites-enabled", name + ".conf"))
    after = open(os.path.join(env.nginx, "sites-available", name), encoding="utf-8").read()
    assert after == before, "the contents must not change"


def test_files_without_the_suffix_are_left_alone(env):
    result = env.run_script(RENAME, "--apply", "--no-reload")
    assert result.rc == 0, result
    assert os.path.isfile(os.path.join(env.nginx, "sites-available", "planckly"))
    assert not os.path.exists(os.path.join(env.nginx, "sites-available", "planckly.conf"))


def test_nginx_rejection_rolls_the_rename_back(env):
    name = legacy(env)
    before = open(os.path.join(env.nginx, "sites-available", name + ".conf"),
                  encoding="utf-8").read()
    env.marker("nginx_t_fail")
    result = env.run_script(RENAME, "--apply", "--no-reload")
    assert result.rc == 5, result
    assert "rolled back" in result.err

    assert os.path.isfile(os.path.join(env.nginx, "sites-available", name + ".conf"))
    assert not os.path.exists(os.path.join(env.nginx, "sites-available", name))
    assert os.path.exists(os.path.join(env.nginx, "sites-enabled", name + ".conf"))
    assert open(os.path.join(env.nginx, "sites-available", name + ".conf"),
                encoding="utf-8").read() == before


def test_a_conflict_blocks_only_that_file(env):
    name = legacy(env)
    # something already occupies the target name in sites-available
    with open(os.path.join(env.nginx, "sites-available", name), "w", encoding="utf-8") as handle:
        handle.write("# occupied\n")
    result = env.run_script(RENAME, "--apply", "--no-reload")
    assert result.rc == 0, result
    assert "conflict" in result.out
    assert os.path.isfile(os.path.join(env.nginx, "sites-available", name + ".conf"))


def test_relooad_happens_only_when_something_changed(env):
    env.run_script(RENAME, "--apply")
    calls = env.calls("systemctl")
    assert calls == [], "no rename, no reload"

    legacy(env)
    result = env.run_script(RENAME, "--apply")
    assert result.rc == 0, result
    assert [row["argv"] for row in env.calls("systemctl")][-1] == ["reload", "nginx"]


def test_site_filter_limits_the_work(env):
    first = legacy(env, "one.planckly.com")
    second = legacy(env, "two.planckly.com")
    result = env.run_script(RENAME, "--apply", "--no-reload", "--site", first + ".conf")
    assert result.rc == 0, result
    assert os.path.isfile(os.path.join(env.nginx, "sites-available", first))
    assert os.path.isfile(os.path.join(env.nginx, "sites-available", second + ".conf"))


def test_json_output(env):
    legacy(env)
    result = env.run_script(RENAME, "--dry-run", "--json")
    assert result.rc == 0, result
    payload = result.json
    assert payload["ok"] is True and payload["dry_run"] is True
    assert payload["renamed"][0]["status"] == "would rename"
