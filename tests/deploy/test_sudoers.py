"""deploy/sudoers grants exactly what the code can ask for — no more, no less.

The interesting failure is drift: `helper_argv()` grows a subcommand (as `add-block` and
`issue-cert` did) and the sudoers file still names three. Every apply after that fails with
"sudo: a password is required", which reads like a credentials problem, not a packaging one.
So this test builds the real argv for every action the app can submit and checks that the
sudoers pattern set would actually allow it.
"""
from __future__ import annotations

import os
import sys

import deploypaths as dp

sys.path.insert(0, os.path.join(str(dp.REPO), "src"))

from nginx_console.validate import ChangeRequest, helper_argv  # noqa: E402

SUDOERS = dp.DEPLOY / "sudoers"
HELPER = "/usr/local/sbin/nginx-add-proxy"

REQUESTS = {
    "add": ChangeRequest(action="add", names=["app.planckly.com", "www.app.planckly.com"],
                         upstream_host="localhost", port=8080, max_body="64m"),
    "add-block": ChangeRequest(action="add-block", names=["shop.app.planckly.com"],
                               site="app.planckly.com", upstream_host="192.168.1.5",
                               port=9090, max_body="32m"),
    "add-names": ChangeRequest(action="add-names", names=["api.planckly.com"],
                               site="app.planckly.com", block="app.planckly.com"),
    "remove-names": ChangeRequest(action="remove-names", names=["api.planckly.com"],
                                  site="app.planckly.com", block="app.planckly.com"),
    "issue-cert": ChangeRequest(action="issue-cert", names=[], site="app.planckly.com",
                                block="app.planckly.com"),
    "edit-block": ChangeRequest(action="edit-block", names=[], site="app.planckly.com",
                                block="app.planckly.com", upstream_host="localhost",
                                port=8081, max_body="32m"),
    "register": ChangeRequest(action="register", names=["demo.planckly.com"]),
    # the two flags the console's inline registration adds: `--share` on the host that calls
    # acme-dns, `--adopt` on the other one. Both must still match the single `register *` pattern.
    "register-share": ChangeRequest(action="register", names=["demo.planckly.com"], share=True),
    "register-adopt": ChangeRequest(action="register-adopt", names=["demo.planckly.com"]),
    "extract-block": ChangeRequest(action="extract-block", names=[], site="planckly",
                                   block="chat2.planckly.com"),
    "extract-block-keep": ChangeRequest(action="extract-block", names=[], site="planckly",
                                        block="chat2.planckly.com", keep_cert=True),
    "disable": ChangeRequest(action="disable", names=[], site="app.planckly.com"),
    "enable": ChangeRequest(action="enable", names=[], site="app.planckly.com"),
    "restore": ChangeRequest(action="restore", names=[], site="app.planckly.com",
                             archive="/root/nginx-add-proxy/pre-20260101000000-app.planckly.com"),
}


def patterns() -> list[list[str]]:
    text = dp.read(SUDOERS).replace("\\\n", " ")
    for line in text.splitlines():
        line = line.strip()
        if line.startswith("Cmnd_Alias"):
            body = line.split("=", 1)[1]
            return [entry.split() for entry in body.split(",") if entry.strip()]
    raise AssertionError("deploy/sudoers has no Cmnd_Alias")


def allows(pattern: list[str], argv: list[str]) -> bool:
    if pattern[0] != argv[0]:
        return False
    rest = pattern[1:]
    if rest and rest[-1] == "*":
        return argv[1:len(rest)] == rest[:-1]
    return argv[1:] == rest


def test_every_action_the_app_can_submit_is_permitted():
    permitted = patterns()
    for name, request in REQUESTS.items():
        argv = helper_argv(request, HELPER, dry_run=False)
        assert any(allows(pattern, argv) for pattern in permitted), (
            "%s would be refused by sudo: %s" % (name, " ".join(argv)))


def test_the_read_path_is_permitted_exactly():
    permitted = patterns()
    inventory = [HELPER, "inventory", "--json"]
    assert any(allows(pattern, inventory) for pattern in permitted)


def test_nothing_else_is_permitted():
    permitted = {tuple(pattern[1:]) for pattern in patterns()}
    assert permitted == {
        ("add", "*"),
        ("add-block", "*"),
        ("add-names", "*"),
        ("remove-names", "*"),
        ("issue-cert", "*"),
        ("edit-block", "*"),
        ("extract-block", "*"),
        ("lift-shared", "*"),
        ("register", "*"),
        ("disable", "*"),
        ("enable", "*"),
        ("restore", "*"),
        ("inventory", "--json"),
    }, "deploy/sudoers allows more or less than the thirteen subcommands the code can emit"


def test_destructive_and_human_commands_are_unreachable():
    verbs = {pattern[1] for pattern in patterns()}
    for forbidden in ("prepare", "remove", "test", "list"):
        assert forbidden not in verbs, "%s must not be reachable from the service" % forbidden


def test_the_grant_is_narrow():
    text = dp.read(SUDOERS)
    assert "nginxadmin ALL=(root) NOPASSWD: NGINX_CONSOLE" in text
    assert "NOPASSWD: ALL" not in text
    assert "ALL=(ALL" not in text
    assert "NOPASSWD: /bin/" not in text, "no shell may be granted"
