"""The per-change check: ruff, then the fast suites, stopping at the first failure.

    .venv\\Scripts\\python.exe dev\\check_fast.py

The full suite, the smoke and the two-host rig are for the end of a batch (NOTES "Working loop").
"""
from __future__ import annotations

import pathlib
import subprocess
import sys

ROOT = pathlib.Path(__file__).resolve().parent.parent


def run(argv: list[str]) -> int:
    print("+ " + " ".join(argv), flush=True)
    return subprocess.call(argv, cwd=ROOT)


def main() -> int:
    python = sys.executable
    if run([python, "-m", "ruff", "check", "."]):
        return 1
    return run([python, "-m", "pytest", "-q", "-x", "-n", "auto", "tests/app", "tests/helper"])


if __name__ == "__main__":
    sys.exit(main())
