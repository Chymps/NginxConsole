"""The backup job on a fake root: three members, 0600, replace-not-duplicate, retention.

T5.4's "done when" in one file. The archive is the only copy of `secret.key` that can be
restored, so its exact shape is asserted rather than eyeballed.
"""
from __future__ import annotations

import datetime
import json
import os
import subprocess
import sys
import tarfile
import time

import deploypaths as dp

BACKUP = dp.DEPLOY / "backup.py"
MEMBERS = ["config.json", "secret.key", "database_url"]
CONTENT = {
    "config.json": '{"host_id": "api01"}\n',
    "secret.key": "ZmFrZS1mZXJuZXQta2V5\n",
    "database_url": "postgresql://nginx_console@192.168.2.3:5433/nginx_console\n",
}


def run(*args: str) -> subprocess.CompletedProcess:
    env = dict(os.environ)
    env.pop("NC_BACKUP_ETC", None)
    env.pop("NC_BACKUP_OUT", None)
    return subprocess.run([sys.executable, str(BACKUP), *args],
                          capture_output=True, text=True, env=env)


def etc_dir(tmp_path):
    path = tmp_path / "etc"
    path.mkdir()
    for name, text in CONTENT.items():
        # newline="\n" so a Windows dev box does not bake CRLF into the fixture: the backup
        # must copy bytes, not normalise them.
        (path / name).write_text(text, encoding="utf-8", newline="\n")
    return path


def today() -> str:
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d")


def test_dry_run_writes_nothing(tmp_path):
    etc, out = etc_dir(tmp_path), tmp_path / "backups"
    done = run("--etc", str(etc), "--out", str(out), "--host", "api01", "--dry-run")
    assert done.returncode == 0, done.stderr
    assert not out.exists(), "a dry run created the backup directory"
    assert "api01-%s.tar.gz" % today() in done.stderr


def test_archive_holds_exactly_the_three_config_files(tmp_path):
    etc, out = etc_dir(tmp_path), tmp_path / "backups"
    done = run("--etc", str(etc), "--out", str(out), "--host", "api01")
    assert done.returncode == 0, done.stderr
    archive = out / ("api01-%s.tar.gz" % today())
    assert archive.is_file()
    with tarfile.open(archive) as tar:
        members = sorted(tar.getnames())
        assert members == sorted(MEMBERS)
        for member in tar.getmembers():
            assert member.mode == 0o600, "%s is not 0600 inside the archive" % member.name
            assert (member.uid, member.gid) == (0, 0)
        for name in MEMBERS:
            assert tar.extractfile(name).read().decode() == CONTENT[name]


def test_same_day_rerun_replaces_instead_of_adding(tmp_path):
    etc, out = etc_dir(tmp_path), tmp_path / "backups"
    assert run("--etc", str(etc), "--out", str(out), "--host", "api01").returncode == 0
    assert run("--etc", str(etc), "--out", str(out), "--host", "api01").returncode == 0
    assert sorted(item.name for item in out.iterdir()) == ["api01-%s.tar.gz" % today()]


def test_retention_keeps_29_days_and_deletes_31(tmp_path):
    etc, out = etc_dir(tmp_path), tmp_path / "backups"
    out.mkdir()
    now = time.time()
    old, young = out / "api01-2020-01-01.tar.gz", out / "api01-2020-01-02.tar.gz"
    for path, age in ((old, 31), (young, 29)):
        path.write_bytes(b"x")
        os.utime(path, (now - age * 86400, now - age * 86400))
    done = run("--etc", str(etc), "--out", str(out), "--host", "api01")
    assert done.returncode == 0, done.stderr
    assert not old.exists(), "a 31-day-old archive should have been deleted"
    assert young.exists(), "a 29-day-old archive must be kept"
    assert (out / ("api01-%s.tar.gz" % today())).is_file()


def test_a_missing_secret_fails_loudly_and_writes_nothing(tmp_path):
    etc, out = etc_dir(tmp_path), tmp_path / "backups"
    (etc / "database_url").unlink()
    done = run("--etc", str(etc), "--out", str(out), "--host", "api01", "--json")
    assert done.returncode == 2
    assert "database_url" in done.stderr
    payload = json.loads(done.stdout)
    assert payload["ok"] is False and payload["error"]["files"] == ["database_url"]
    assert not out.exists(), "a failed run must not leave a directory behind"


def test_json_output_is_one_document(tmp_path):
    etc, out = etc_dir(tmp_path), tmp_path / "backups"
    done = run("--etc", str(etc), "--out", str(out), "--host", "api01", "--json")
    assert done.returncode == 0
    payload = json.loads(done.stdout)
    assert payload["ok"] is True
    assert payload["members"] == MEMBERS
    assert payload["archive"].endswith("api01-%s.tar.gz" % today())
    assert payload["bytes"] > 0
