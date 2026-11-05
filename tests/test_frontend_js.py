"""Runs the frontend's pure-logic tests (tests/js, node:test) inside pytest,
so `python -m pytest tests` stays the single gate. Node's built-in runner
needs no npm dependency."""
import shutil
import subprocess
from pathlib import Path

import pytest

JS_TESTS = sorted((Path(__file__).resolve().parent / "js").glob("*.test.mjs"))


@pytest.mark.skipif(shutil.which("node") is None, reason="node not installed: frontend JS tests NOT run")
def test_frontend_js_suite():
    proc = subprocess.run(
        ["node", "--test", "--test-reporter=tap", *map(str, JS_TESTS)],
        capture_output=True, text=True, encoding="utf-8", errors="replace", timeout=60,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
