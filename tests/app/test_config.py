"""Config: the drift hash and the version a build reports (REVIEW §4)."""
from __future__ import annotations

import dataclasses
import json
import os
import sys

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "src"))

from httpkit import config  # noqa: E402

from nginx_console import config as config_mod  # noqa: E402


def test_the_drift_hash_ignores_each_hosts_own_address():
    """base_url differs per host (the rig differs by port), so it cannot be "drift"."""
    one = config()
    other = dataclasses.replace(one, base_url="http://127.0.0.1:9102", listen="0.0.0.0:9100")
    assert one.hash_material() == other.hash_material()

    changed = dataclasses.replace(one, allowed_suffixes=["example.com"])
    assert changed.hash_material() != one.hash_material(), "real config drift still shows"


def write_config(tmp_path, monkeypatch, value: str) -> str:
    (tmp_path / "secret.key").write_text("x" * 44, encoding="utf-8")
    (tmp_path / "database_url").write_text("postgresql://localhost/x", encoding="utf-8")
    path = tmp_path / "config.json"
    path.write_text(json.dumps({
        "host_id": "api01", "hosts": ["api01"], "base_url": "https://nginx.planckly.com",
        "allowed_suffixes": ["planckly.com"], "app_version": value,
    }), encoding="utf-8")
    return str(path)


def test_the_version_comes_from_the_build_not_a_constant(tmp_path, monkeypatch):
    path = write_config(tmp_path, monkeypatch, "0.1.0")
    assert config_mod.load(path).app_version == "0.1.0"

    monkeypatch.setenv("NGINX_CONSOLE_VERSION", "abc123-20261205")
    assert config_mod.load(path).app_version == "abc123-20261205"


def test_the_secrets_can_come_from_the_systemd_credential_directory(tmp_path, monkeypatch):
    """The production path: LoadCredential, not files next to the config (the rig never tried it)."""
    path = write_config(tmp_path, monkeypatch, "0.1.0")
    (tmp_path / "secret.key").unlink()
    (tmp_path / "database_url").unlink()
    creds = tmp_path / "credentials"
    creds.mkdir()
    (creds / "secret.key").write_text("c" * 44, encoding="utf-8")
    (creds / "database_url").write_text("postgresql://credential/db", encoding="utf-8")
    monkeypatch.setenv("CREDENTIALS_DIRECTORY", str(creds))
    loaded = config_mod.load(path)
    assert loaded.secret_key == "c" * 44
    assert loaded.database_url == "postgresql://credential/db"
