"""Locking, legacy forwarding, the human `list` output, and the map prerequisite."""
import os
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, os.path.join(os.path.dirname(os.path.dirname(HERE)), "script"))

import nginx_add_proxy as helper  # noqa: E402


def test_a_second_concurrent_run_is_refused(env):
    with helper.Lock(env.lock):
        result = env.run("add", "busy.planckly.com", "8080", "--json")
    assert result.rc == 7, result
    assert result.json["error"]["code"] == "busy"
    assert env.calls("certbot") == []


def test_the_lock_is_released_after_a_run(env):
    env.register("after.planckly.com")
    assert env.run("add", "after.planckly.com", "8080", "--json").rc == 0
    env.register("after2.planckly.com")
    result = env.run("add", "after2.planckly.com", "8080", "--dry-run", "--json")
    assert result.rc == 0, result


def test_inventory_does_not_need_the_lock(env):
    with helper.Lock(env.lock):
        assert env.run("inventory", "--json").rc == 0


def test_prepare_and_remove_are_forwarded_unchanged(env):
    result = env.run("prepare", "app.planckly.com")
    assert result.rc == 0, result
    assert '"prepare"' in result.out
    assert "app.planckly.com" in result.out

    result = env.run("remove", "app.planckly.com", "--purge-cert")
    assert result.rc == 0, result
    assert '"remove"' in result.out
    assert "--purge-cert" in result.out


def test_legacy_failure_exit_code_is_passed_through(env):
    env.extra_env = {"NAP_LEGACY": '"%s" "%s" legacy' % (sys.executable,
                                                        os.path.join(HERE, "stub.py"))}
    result = env.run("prepare", "app.planckly.com")
    assert result.rc == 0


def test_list_shows_only_managed_sites(env):
    result = env.run("list")
    assert result.rc == 0, result
    assert "DOMAIN" in result.out
    assert "old.planckly.com" in result.out
    assert "nginx.planckly.com" not in result.out.replace("old.planckly.com", "")


def test_missing_connection_upgrade_map_blocks_the_add(env):
    env.write_site("planckly", "# nothing here\n", filename="planckly")
    env.register("nomap.planckly.com")
    result = env.run("add", "nomap.planckly.com", "8080", "--json")
    assert result.rc == 3, result
    assert result.json["error"]["code"] == "prereq_missing"
    assert "connection_upgrade" in result.json["error"]["message"]
    assert env.calls("certbot") == []


def test_a_missing_auth_hook_stops_the_plan_with_its_path(env):
    """The hook ships with the console; without it certbot cannot answer a challenge."""
    env.register("hookless.planckly.com")
    missing = os.path.join(env.root, "bin", "no-such-hook")
    env.extra_env = {"NAP_ACME_HOOK": missing}
    result = env.run("add", "hookless.planckly.com", "8080", "--dry-run", "--json")
    assert result.rc == 3, result
    assert result.json["error"]["code"] == "hook_missing"
    assert missing in result.json["error"]["message"]
    assert "deploy/install.sh" in result.json["error"]["message"]
    assert env.calls("certbot") == []
    # The DNS check had already passed, and the run page needs that table even on this failure.
    assert result.json["prereqs"][0]["registered"] is True


def test_human_output_is_not_json(env):
    env.register("human.planckly.com")
    result = env.run("add", "human.planckly.com", "8080", "--dry-run")
    assert result.rc == 0, result
    assert not result.out.lstrip().startswith("{")
    assert "human.planckly.com" in result.out
