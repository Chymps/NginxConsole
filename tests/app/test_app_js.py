"""The ``static/js`` modules: behaviour no HTTP test can reach, plus the rules that keep them
splittable and mergeable.

``app_js.test.mjs`` runs the real sources against a small DOM shim in Node and answers the
questions a browser answers: does clicking the × / cancel / close button actually close the
dialog, and does the domains filter narrow the table without a reload.

The rules checked here are the ones that make this split worth having: every module is a
self-contained script (no `import`/`export`/`require`, so the set still concatenates back into
one file for packaging), every module wires itself, and the modules are small enough to read
whole before editing one.
"""
from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

ROOT = pathlib.Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "tests" / "app" / "app_js.test.mjs"
JS_DIR = ROOT / "src" / "nginx_console" / "static" / "js"
MODULES = ["switcher.js", "joblog.js", "dialogs.js", "domains.js", "preview.js", "otp.js", "copy.js", "shares.js"]


def test_the_test_script_and_every_module_exist():
    assert SCRIPT.exists(), "the js test script is missing"
    missing = [name for name in MODULES if not (JS_DIR / name).is_file()]
    assert not missing, "missing modules: %s" % ", ".join(missing)


@pytest.mark.parametrize("name", MODULES)
def test_a_module_is_a_self_contained_script(name):
    source = (JS_DIR / name).read_text(encoding="utf-8")
    for forbidden in ("import ", "export ", "require("):
        assert forbidden not in source, \
            "%s uses %r: the modules must stay concatenable into one file" % (name, forbidden.strip())
    assert source.rstrip().endswith("})();"), \
        "%s does not call its own init: each module wires itself" % name
    assert len(source.splitlines()) <= 120, \
        "%s is %d lines — split it before it needs a full read to edit" % (
            name, len(source.splitlines()))


def test_the_modules_still_concatenate_into_one_script():
    """The reason the split is reversible: `cat` in page order must still parse."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not on PATH — cannot check that the modules concatenate")
    joined = "\n".join((JS_DIR / name).read_text(encoding="utf-8") for name in MODULES)
    scratch = ROOT / "tests" / "app" / "_merged.js"
    try:
        scratch.write_text(joined, encoding="utf-8")
        done = subprocess.run([node, "--check", str(scratch)], capture_output=True, text=True)
        assert done.returncode == 0, "concatenating the modules does not parse:\n" + done.stderr
    finally:
        scratch.unlink(missing_ok=True)


def test_module_behaviour():
    node = shutil.which("node")
    if not node:
        pytest.skip("node is not on PATH — the js behaviour test cannot run")
    done = subprocess.run([node, str(SCRIPT)], capture_output=True, text=True)
    assert done.returncode == 0, "app_js.test.mjs failed:\n" + done.stdout + done.stderr
