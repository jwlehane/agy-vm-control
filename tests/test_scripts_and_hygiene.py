"""Shell syntax, JS syntax, uninstall behavior, and repo hygiene tests."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent


class TestScriptsAndHygiene(unittest.TestCase):
    def test_bash_syntax_all_scripts(self) -> None:
        scripts = [
            REPO_DIR / "install.sh",
            REPO_DIR / "uninstall.sh",
            REPO_DIR / "scripts/agy-control",
            REPO_DIR / "scripts/agy-headless",
            REPO_DIR / "scripts/agy-vm-clean",
            REPO_DIR / "scripts/agy-vm-optimizer.sh",
        ]
        for script in scripts:
            res = subprocess.run(["bash", "-n", str(script)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"bash -n failed on {script}: {res.stderr}")

    def test_frontend_js_syntax(self) -> None:
        if not shutil.which("node"):
            self.skipTest("node not installed")
        html = (REPO_DIR / "app/index.html").read_text(encoding="utf-8")
        m = re.search(r'<script type="module">(.*?)</script>', html, re.S)
        self.assertIsNotNone(m, "Module script block not found in app/index.html")
        with tempfile.NamedTemporaryFile(suffix=".mjs", mode="w", delete=False) as f:
            f.write(m.group(1))
            tmp_path = Path(f.name)
        try:
            res = subprocess.run(["node", "--check", str(tmp_path)], capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, f"node --check failed: {res.stderr}")
        finally:
            tmp_path.unlink(missing_ok=True)

    def test_no_personal_host_leakage_in_core(self) -> None:
        forbidden = (
            "jlc-board",
            "jlc_role",
            "gb-hp14",
            "gb-hp14-optimizer",
            "gb-agy-control",
            "gb-board-listener",
            "jlc-node-sync",
            "X-GB-Token",
        )
        targets = [
            REPO_DIR / "README.md",
            REPO_DIR / "CONTRIBUTING.md",
            REPO_DIR / "SECURITY.md",
            REPO_DIR / "install.sh",
            REPO_DIR / "uninstall.sh",
            REPO_DIR / "app/server.py",
            REPO_DIR / "app/system_probe.py",
            REPO_DIR / "app/index.html",
            REPO_DIR / "scripts/agy-control",
            REPO_DIR / "scripts/agy-headless",
            REPO_DIR / "scripts/agy-vm-clean",
            REPO_DIR / "scripts/agy-vm-optimizer.sh",
            REPO_DIR / "scripts/agy-wall-hook.py",
        ]
        for path in targets:
            txt = path.read_text(encoding="utf-8")
            for token in forbidden:
                self.assertNotIn(token, txt, f"Found personal/host-specific token '{token}' in {path}")

    def test_uninstall_preserves_other_hooks_and_aliases(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            (fake_home / ".gemini/config").mkdir(parents=True)
            (fake_home / ".local/bin").mkdir(parents=True)
            (fake_home / ".config/systemd/user/antigravity-cli-daemon.service.d").mkdir(parents=True)

            hooks = fake_home / ".gemini/config/hooks.json"
            hooks.write_text(
                json.dumps({"other-hook": {"enabled": True}, "agy-vm-control-wall": {"enabled": True}}) + "\n",
                encoding="utf-8",
            )
            aliases = fake_home / ".bash_aliases"
            aliases.write_text(
                "alias keepme='echo hi'\n\n# >>> agy-vm-control >>>\nexport AGY_HEAP_CAP_MB=1024\n# <<< agy-vm-control <<<\n",
                encoding="utf-8",
            )
            dropin = fake_home / ".config/systemd/user/antigravity-cli-daemon.service.d/10-agy-memory-safe.conf"
            dropin.write_text("[Service]\nMemoryMax=2048M\n", encoding="utf-8")

            fake_bin = Path(tmp) / "bin"
            fake_bin.mkdir(parents=True)
            fake_systemctl = fake_bin / "systemctl"
            fake_systemctl.write_text("#!/usr/bin/env bash\nexit 0\n", encoding="utf-8")
            fake_systemctl.chmod(0o755)

            env = os.environ.copy()
            env["HOME"] = str(fake_home)
            env["PATH"] = f"{fake_bin}:/usr/bin:/bin"
            env.pop("XDG_RUNTIME_DIR", None)
            env.pop("DBUS_SESSION_BUS_ADDRESS", None)
            res = subprocess.run(["bash", str(REPO_DIR / "uninstall.sh")], env=env, capture_output=True, text=True, check=False)
            self.assertEqual(res.returncode, 0, res.stderr)

            hooks_after = json.loads(hooks.read_text(encoding="utf-8"))
            self.assertIn("other-hook", hooks_after)
            self.assertNotIn("agy-vm-control-wall", hooks_after)

            aliases_after = aliases.read_text(encoding="utf-8")
            self.assertIn("alias keepme='echo hi'", aliases_after)
            self.assertNotIn("agy-vm-control", aliases_after)
            self.assertFalse(dropin.exists())


if __name__ == "__main__":
    unittest.main()
