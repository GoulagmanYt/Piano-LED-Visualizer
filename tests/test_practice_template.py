#!/usr/bin/env python3

import shutil
import subprocess
from pathlib import Path

import pytest


def test_practice_template_registers_cleanup_for_reloaded_ajax_page():
    template = Path("webinterface/templates/practice.html").read_text(encoding="utf-8")

    assert "window.__pianoLedPracticeCleanup" in template
    assert "function addPracticeListener" in template
    assert "target.removeEventListener(eventName, handler, options)" in template
    assert "addPracticeListener(window, 'message'" in template
    assert "addPracticeListener(window, 'resize'" in template
    assert "addPracticeListener(window, 'orientationchange'" in template
    assert "addPracticeListener(window, 'beforeunload'" in template


def test_practice_socket_lifecycle():
    node = shutil.which("node")
    if node is None:
        pytest.skip("Node.js is required to exercise the practice page JavaScript")

    script = Path(__file__).with_name("test_practice_ui.cjs")
    result = subprocess.run(
        [node, "--test", str(script)], capture_output=True, text=True, timeout=15
    )
    assert result.returncode == 0, result.stdout + result.stderr
