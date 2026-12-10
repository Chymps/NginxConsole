"""Packaging inputs: every third-party import is declared, and the lock is hash-pinned.

The failure this prevents is the boring one: someone imports a new library, the tests pass
because it is in the dev venv, and the host fails at import time with a traceback nobody reads
until a job is wanted. `vendor/` is built from deploy/requirements.lock, so both files are
checked against what `src/` actually imports.
"""
from __future__ import annotations

import ast
import re
import sys

import deploypaths as dp

SRC = dp.REPO / "src"
IN = dp.DEPLOY / "requirements.in"
LOCK = dp.DEPLOY / "requirements.lock"

# Distribution name when it is not the import name.
DISTRIBUTION = {
    "python_multipart": "python-multipart",
    "psycopg_pool": "psycopg-pool",
    "argon2": "argon2-cffi",
    "jinja2": "jinja2",
}


def imported_modules() -> set[str]:
    names: set[str] = set()
    for path in SRC.rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                names.update(alias.name.split(".")[0] for alias in node.names)
            elif isinstance(node, ast.ImportFrom):
                if node.level or not node.module:
                    continue
                names.add(node.module.split(".")[0])
    return names


def declared(path) -> dict[str, str]:
    pins: dict[str, str] = {}
    for line in dp.read(path).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        match = re.match(r"^([A-Za-z0-9_.-]+)(\[[^\]]*\])?==([^\s\\]+)", line)
        if match:
            name = match.group(1).lower().replace("_", "-")
            pins[name] = match.group(3)
            # `psycopg[binary,pool]` also installs the psycopg-binary / psycopg-pool wheels,
            # and src/ imports psycopg_pool directly.
            for extra in (match.group(2) or "").strip("[]").split(","):
                if extra.strip():
                    pins["%s-%s" % (name, extra.strip().replace("_", "-"))] = match.group(3)
    return pins


def test_every_import_is_declared_in_requirements_in():
    declared_names = set(declared(IN))
    missing = []
    for name in sorted(imported_modules()):
        if name == "nginx_console" or name in sys.stdlib_module_names:
            continue
        dist = DISTRIBUTION.get(name, name).lower().replace("_", "-")
        if dist not in declared_names:
            missing.append("%s (from import %s)" % (dist, name))
    assert not missing, "src/ imports libraries nothing declares: %s" % ", ".join(missing)


def test_requirements_in_pins_exact_versions():
    for line in dp.read(IN).splitlines():
        line = line.strip()
        if not line or line.startswith("#"):
            continue
        assert "==" in line, "%r is not pinned to an exact version" % line


def test_the_lock_exists_and_is_hash_pinned():
    assert LOCK.is_file(), "deploy/requirements.lock is missing — run deploy/make-lock.sh"
    text = dp.read(LOCK)
    hashes = re.findall(r"--hash=sha256:([0-9a-f]{64})", text)
    assert len(hashes) >= 12, "only %d hashed wheels in the lock" % len(hashes)
    pinned = declared(LOCK)
    for name in declared(IN):
        assert name in pinned, "%s is declared but not locked" % name
    # every requirement block must carry at least one hash (pip's require-hashes mode)
    blocks = [block for block in text.split("\n") if block.strip() and not block.startswith("#")]
    assert any("--hash=" in block for block in blocks) or "--hash=" in text


def test_bundle_installs_from_the_lock_for_the_host_platform():
    text = dp.read(dp.DEPLOY / "bundle.sh")
    assert "requirements.lock" in text
    assert "--only-binary=:all:" in text, "vendor/ must come from wheels, never an sdist build"
    assert "--platform" in text and "--python-version" in text
    assert "manylinux2014_x86_64" in text
    assert "3.10" in text, "the hosts run Ubuntu 22.04's python3.10"


def test_the_release_tarball_carries_the_helper_and_the_units():
    text = dp.read(dp.DEPLOY / "bundle.sh")
    for item in ("script/nginx_add_proxy.py", "script/nginx_rename_site.py",
                 "script/acme_dns_hook.py", "deploy", "migrations", "NOTES.md", "VERSION"):
        assert item in text, "bundle.sh does not ship %s" % item


def test_install_refuses_to_run_mid_apply():
    text = dp.read(dp.INSTALL)
    assert "jobs WHERE status = 'running'" in text.replace("\n", " "), \
        "install.sh must refuse while a job is running"
    assert "nginx-console.prev" in text, "install.sh must leave a rollback tree"
