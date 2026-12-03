"""The dialogs are wired by ``static/app.js``, which no HTTP test can exercise.

``dialogs.test.mjs`` runs that real source against a small DOM shim in Node and answers the
question the browser answers: does clicking the × / cancel / close button actually close the
dialog. It is here rather than in ``dev/`` so the suite cannot go green while the close buttons
are dead: the fixture has no ``#log`` element, which is the page shape where a top-level
``return`` in app.js used to skip every dialog handler.
"""
from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tests" / "app" / "dialogs.test.mjs"
APP_JS = ROOT / "src" / "nginx_console" / "static" / "app.js"


def test_the_dialog_test_script_exists():
    assert SCRIPT.exists(), "the dialog test script is missing"
    assert APP_JS.exists(), "app.js is missing"


def test_dialogs_close_on_a_page_without_a_job_log():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not on PATH — the dialog wiring test cannot run")
    done = subprocess.run([node, str(SCRIPT)], capture_output=True, text=True)
    assert done.returncode == 0, "dialogs.test.mjs failed:\n" + done.stdout + done.stderr
