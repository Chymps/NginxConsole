"""The systemd units: what they must set, and what must never be added.

`ProtectSystem`/`ProtectHome`/`ReadOnlyPaths`/`RestrictAddressFamilies`/`NoNewPrivileges` look
like hardening and are the opposite here: the sudo'd root child inherits the unit's sandbox and
must write the nginx and certificate trees, run certbot over the network, and sudo needs
setuid. The unit says so in a comment; this test enforces it.
"""
from __future__ import annotations

import re

import deploypaths as dp

SERVICE = dp.DEPLOY / "nginx-console.service"
BACKUP = dp.DEPLOY / "nginx-console-backup.service"
TIMER = dp.DEPLOY / "nginx-console-backup.timer"

FORBIDDEN = ("ProtectSystem", "ProtectHome", "ReadOnlyPaths", "RestrictAddressFamilies",
             "NoNewPrivileges", "PrivateDevices", "CapabilityBoundingSet")


def directives(path) -> list[tuple[str, str]]:
    """(key, value) for every non-comment assignment line in a unit file."""
    pairs = []
    for line in dp.read(path).splitlines():
        line = line.strip()
        if not line or line.startswith(("#", ";", "[")):
            continue
        key, sep, value = line.partition("=")
        if sep:
            pairs.append((key.strip(), value.strip()))
    return pairs


def get(path, key) -> list[str]:
    return [value for name, value in directives(path) if name == key]


def test_the_service_runs_the_console_as_the_service_user():
    assert get(SERVICE, "User") == ["nginxadmin"]
    assert get(SERVICE, "Group") == ["nginxadmin"]
    assert get(SERVICE, "WorkingDirectory") == ["/opt/nginx-console"]
    assert get(SERVICE, "ExecStart") == ["/usr/bin/python3 -m nginx_console serve"]
    assert get(SERVICE, "WantedBy") == ["multi-user.target"]


def test_the_service_gets_its_code_and_its_credentials_from_the_installed_paths():
    assert get(SERVICE, "Environment") == [
        "PYTHONPATH=/opt/nginx-console/vendor:/opt/nginx-console/src",
        "PYTHONDONTWRITEBYTECODE=1",
        "NGINX_CONSOLE_CONFIG=/etc/nginx-console/config.json",
    ]
    assert get(SERVICE, "LoadCredential") == [
        "secret.key:/etc/nginx-console/secret.key",
        "database_url:/etc/nginx-console/database_url",
    ]


def test_no_sandbox_directive_would_break_the_helper():
    for unit in (SERVICE, BACKUP):
        present = [key for key, _ in directives(unit) if key in FORBIDDEN]
        assert not present, "%s must not set %s" % (unit.name, ", ".join(present))
    # …while the reasoning stays visible to the next reader
    comment = [line for line in dp.read(SERVICE).splitlines() if line.strip().startswith("#")]
    assert any("Do NOT add ProtectSystem" in line for line in comment)


def test_the_service_is_not_restarted_in_a_tight_loop():
    assert get(SERVICE, "Restart") == ["on-failure"]
    assert get(SERVICE, "StartLimitBurst") == ["3"]
    assert get(SERVICE, "MemoryMax") == ["512M"], "an issuance needs headroom over the app's own RSS"


def test_the_backup_units_are_a_timer_over_a_oneshot():
    assert get(BACKUP, "Type") == ["oneshot"]
    assert get(BACKUP, "ExecStart") == ["/usr/bin/python3 /root/work/nginx-console/backup.py"]
    assert get(TIMER, "OnCalendar") == ["*-*-* 03:10:00"]
    assert get(TIMER, "Persistent") == ["true"]
    assert get(TIMER, "RandomizedDelaySec") == ["10m"]
    assert get(TIMER, "WantedBy") == ["timers.target"]
    # staggered after the existing 02:30 job, not on top of it
    start = re.match(r"\*-\*-\* (\d\d):(\d\d):", get(TIMER, "OnCalendar")[0])
    assert start and int(start.group(1)) > 2, "the backup must not collide with the 02:30 job"
