"""Unit tests for scripts/agy-wall-hook.py."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_DIR / "scripts/agy-wall-hook.py"

spec = importlib.util.spec_from_file_location("agy_wall_hook", HOOK_PATH)
assert spec and spec.loader
wall_hook = importlib.util.module_from_spec(spec)
spec.loader.exec_module(wall_hook)


class TestWallHook(unittest.TestCase):
    def test_cooldown_and_escalation(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            self.assertFalse(wall_hook.should_emit(state_dir, "conv-1", "PreInvocation", "ok"))
            self.assertTrue(wall_hook.should_emit(state_dir, "conv-1", "PreInvocation", "warn"))
            # Immediate repeat at same severity suppressed by cooldown
            self.assertFalse(wall_hook.should_emit(state_dir, "conv-1", "PreInvocation", "warn"))
            # Escalation warn -> danger bypasses cooldown
            self.assertTrue(wall_hook.should_emit(state_dir, "conv-1", "PreInvocation", "danger"))
            # SessionStart always emits when non-ok
            self.assertTrue(wall_hook.should_emit(state_dir, "conv-1", "SessionStart", "danger"))

    def test_payload_structure_and_cli_test_mode(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(HOOK_PATH), "--test"],
            capture_output=True,
            text=True,
            timeout=10,
            check=True,
        )
        data = json.loads(proc.stdout)
        self.assertIn("injectSteps", data)
        step = data["injectSteps"][0]["systemMessage"]
        self.assertIn("SYSTEM WALL TEST", step["metadata"]["user_markdown"])
        self.assertIn("agy-vm-clean", step["systemMessage"])

    def test_fail_open_on_malformed_stdin(self) -> None:
        proc = subprocess.run(
            [sys.executable, str(HOOK_PATH)],
            input="{not valid json",
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        self.assertEqual(proc.returncode, 0)
        self.assertEqual(proc.stdout.strip(), "{}")


if __name__ == "__main__":
    unittest.main()
