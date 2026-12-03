"""The dev/test stubs themselves: the `dig` fallback the dev harness relies on."""
from __future__ import annotations

import json
import os
import subprocess
import sys

HERE = os.path.dirname(os.path.abspath(__file__))
STUB = os.path.join(HERE, "stub.py")


def dig(env_extra, *args):
    env = dict(os.environ)
    env.update(env_extra)
    proc = subprocess.run([sys.executable, STUB, "dig"] + list(args),
                          capture_output=True, text=True, env=env, timeout=30)
    return proc.stdout.strip()


def write(tmp_path, name, data):
    path = tmp_path / name
    path.write_text(json.dumps(data), encoding="utf-8")
    return str(path)


def test_dig_reads_the_explicit_record_map(tmp_path):
    cname = write(tmp_path, "cname.json", {"a.planckly.com": "a.auth.acme-dns.io"})
    assert dig({"NAP_STUB_CNAME": cname}, "+short", "CNAME", "_acme-challenge.a.planckly.com") == \
        "a.auth.acme-dns.io"


def test_dig_falls_back_to_the_registrations_the_helper_wrote(tmp_path):
    """Without this the dev harness cannot ever get past 'no DNS entry found'."""
    cname = write(tmp_path, "cname.json", {})
    regs = write(tmp_path, "registrations.json",
                 {"b.planckly.com": {"fulldomain": "b.auth.acme-dns.io"}})
    env = {"NAP_STUB_CNAME": cname, "NAP_STUB_REGISTRATIONS": regs}
    assert dig(env, "+short", "CNAME", "_acme-challenge.b.planckly.com") == "b.auth.acme-dns.io"
    assert dig(env, "+short", "CNAME", "_acme-challenge.unknown.planckly.com") == ""


def test_an_explicit_record_wins_over_the_registration(tmp_path):
    """A deliberately wrong record must still fail, so the 'create it' step stays testable."""
    cname = write(tmp_path, "cname.json", {"c.planckly.com": "somewhere-else.auth.acme-dns.io"})
    regs = write(tmp_path, "registrations.json",
                 {"c.planckly.com": {"fulldomain": "c.auth.acme-dns.io"}})
    env = {"NAP_STUB_CNAME": cname, "NAP_STUB_REGISTRATIONS": regs}
    assert dig(env, "+short", "CNAME", "_acme-challenge.c.planckly.com") == \
        "somewhere-else.auth.acme-dns.io"
