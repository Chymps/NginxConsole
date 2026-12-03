"""Shared parsing for the deployment tests: the deploy tree and the path lists in install.sh.

`install.sh` is the single source of truth for what an installation contains: its `NC_PATHS`
array is what the script writes, and `NC_PATHS_CONTEXT` is what the README is allowed to name
without the script creating it. Everything else in this directory compares files against those
two lists, so a path cannot be introduced in one place only.
"""
from __future__ import annotations

import re
from pathlib import Path

REPO = Path(__file__).resolve().parents[2]
DEPLOY = REPO / "deploy"
INSTALL = DEPLOY / "install.sh"
README = DEPLOY / "README-host.md"

# (?<![:./\w-]) keeps `postgresql://…` and `127.0.0.1:9100` from looking like paths.
PATH_RE = re.compile(r"(?<![A-Za-z0-9_:./-])(/[A-Za-z0-9._/-]+)")


def read(path: Path) -> str:
    return path.read_text(encoding="utf-8")


def _array(text: str, name: str) -> list[str]:
    match = re.search(r"^%s=\(\n(.*?)^\)" % re.escape(name), text, re.S | re.M)
    assert match, "install.sh has no %s=( … ) array" % name
    return [line.strip() for line in match.group(1).splitlines() if line.strip()]


def install_paths() -> tuple[list[str], list[str]]:
    """(written by install.sh, named for context only)."""
    text = read(INSTALL)
    return _array(text, "NC_PATHS"), _array(text, "NC_PATHS_CONTEXT")


def absolute_paths(text: str) -> list[str]:
    found = []
    for match in PATH_RE.finditer(text):
        path = match.group(1).rstrip(".,;:)`")
        if len(path) > 1 and path not in found:
            found.append(path)
    return found


def covered(path: str, roots: list[str]) -> bool:
    return any(path == root or path.startswith(root.rstrip("/") + "/") for root in roots)
