"""``static/app.js`` wiring that no HTTP test can reach.

``app_js.test.mjs`` runs that real source against a small DOM shim in Node and answers the
questions a browser answers: does clicking the × / cancel / close button actually close the
dialog, and does the domains filter narrow the table without a reload. It lives here rather than
in ``dev/`` so the suite cannot go green while those are dead.

The fixture deliberately has **no ``#log`` element**, which is the page shape where a top-level
``return`` in app.js once skipped every dialog handler.
"""
from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tests" / "app" / "app_js.test.mjs"
APP_JS = ROOT / "src" / "nginx_console" / "static" / "app.js"


def test_the_app_js_test_script_exists():
    assert SCRIPT.exists(), "the app.js test script is missing"
    assert APP_JS.exists(), "app.js is missing"


def test_app_js_behaviour():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not on PATH — the app.js behaviour test cannot run")
    done = subprocess.run([node, str(SCRIPT)], capture_output=True, text=True)
    assert done.returncode == 0, "app_js.test.mjs failed:\n" + done.stdout + done.stderr
