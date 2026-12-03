"""deploy/nginx-console-admin: the root CLI wrapper, exercised for its argument handling.

The database paths of this tool (`migrate`, `invite`, …) are proved on the host in phase 6 —
there is no database here and inventing one would prove nothing about the wrapper. What is
checked here is what the wrapper itself owns: which interpreter it names, that it finds the
code tree without PYTHONPATH, and that it refuses an unknown command instead of guessing.
"""
from __future__ import annotations

import os
import subprocess
import sys

import deploypaths as dp

ADMIN = dp.DEPLOY / "nginx-console-admin"


def run(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env["NC_ALLOW_NONROOT"] = "1"
    env["NGINX_CONSOLE_TREE"] = str(dp.REPO)
    env.pop("NGINX_CONSOLE_CONFIG", None)
    return subprocess.run([sys.executable, str(ADMIN), *args],
                          capture_output=True, text=True, env=env)


def test_it_runs_on_the_interpreter_the_service_uses():
    assert dp.read(ADMIN).startswith("#!/usr/bin/python3\n"), \
        "the unit runs /usr/bin/python3; the admin CLI must not need a different one"


def test_help_lists_the_commands():
    done = run("--help")
    assert done.returncode == 0, done.stderr
    for command in ("migrate", "invite", "list", "disable", "enable", "set-db-url"):
        assert command in done.stdout, "%s is not documented" % command


def test_no_arguments_is_a_usage_error():
    done = run()
    assert done.returncode == 2
    assert "migrate" in done.stdout


def test_an_unknown_command_is_refused():
    done = run("rm-rf-everything")
    assert done.returncode == 2, "an unknown command must not be forwarded as a success"
    assert "invalid choice" in done.stderr.lower() or "usage" in done.stderr.lower()


def test_it_adds_the_tree_to_sys_path_itself():
    """No PYTHONPATH: the wrapper must work from a systemd unit and a bare root shell."""
    env = dict(os.environ)
    env.pop("PYTHONPATH", None)
    env["NGINX_CONSOLE_TREE"] = str(dp.REPO)
    env["NC_ALLOW_NONROOT"] = "1"
    done = subprocess.run([sys.executable, str(ADMIN), "--help"],
                          capture_output=True, text=True, env=env)
    assert done.returncode == 0, done.stderr
