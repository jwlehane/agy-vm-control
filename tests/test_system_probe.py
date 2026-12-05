"""Unit tests for app/system_probe.py."""

from __future__ import annotations

import json
import sys
import tempfile
import unittest
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "app"))

import system_probe as sp  # noqa: E402


class TestSystemProbe(unittest.TestCase):
    def test_tier_recommendations_and_rationale(self) -> None:
        # Constrained tier (e.g., 2.71 GiB Crostini VM)
        rec_c = sp.compute_recommendations(2780, 2047, 10.9)
        self.assertEqual(rec_c["tier"], "constrained")
        self.assertEqual(rec_c["heap_cap_mb"], 1024)
        self.assertEqual(rec_c["memory_high_mb"], 1536)
        self.assertEqual(rec_c["memory_max_mb"], 2048)
        self.assertEqual(rec_c["rationale"]["os_reserve_mb"], 732)
        self.assertGreater(rec_c["rationale"]["max_safe_ceiling_mb"], rec_c["memory_max_mb"])
        self.assertTrue(rec_c["rationale"]["can_raise_ceiling"])

        # Compact tier (5 GiB)
        rec_m = sp.compute_recommendations(5120, 4096, 30.0)
        self.assertEqual(rec_m["tier"], "compact")
        self.assertLess(rec_m["memory_high_mb"], rec_m["memory_max_mb"])

        # Standard tier (8 GiB)
        rec_s = sp.compute_recommendations(8192, 8192, 40.0)
        self.assertEqual(rec_s["tier"], "standard")
        self.assertEqual(rec_s["heap_cap_mb"], 3072)
        self.assertEqual(rec_s["memory_high_mb"], 4096)
        self.assertEqual(rec_s["memory_max_mb"], 5500)

        # Workstation tier (16 GiB)
        rec_g = sp.compute_recommendations(16384, 8192, 100.0)
        self.assertEqual(rec_g["tier"], "generous")
        self.assertEqual(rec_g["heap_cap_mb"], 4096)

    def test_validate_headroom_overrides(self) -> None:
        prof = {"recommended": sp.compute_recommendations(2780, 2047, 10.9)}
        ok, _ = sp.validate_headroom_overrides(prof, 1536, 1792, 2304)
        self.assertTrue(ok)

        ok_low_heap, _ = sp.validate_headroom_overrides(prof, 128, 1536, 2048)
        self.assertFalse(ok_low_heap)

        ok_high_ge_max, _ = sp.validate_headroom_overrides(prof, 1024, 2048, 2048)
        self.assertFalse(ok_high_ge_max)

        ok_over_ceiling, _ = sp.validate_headroom_overrides(prof, 1024, 1536, 2688)
        self.assertFalse(ok_over_ceiling)

    def test_apply_override_and_reset_in_isolated_home(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp) / "home"
            state_dir = fake_home / ".local/state/agy-vm-control"
            (fake_home / ".gemini/config").mkdir(parents=True)

            # Seed existing hook and alias to confirm merge-safety
            hooks_path = fake_home / ".gemini/config/hooks.json"
            hooks_path.write_text(json.dumps({"existing-hook": {"enabled": True}}) + "\n", encoding="utf-8")
            aliases_path = fake_home / ".bash_aliases"
            aliases_path.write_text("alias ll='ls -la'\n", encoding="utf-8")

            p0 = sp.probe_system(state_dir)
            self.assertEqual(p0["effective"]["mode"], "auto")

            rec = p0["recommended"]
            custom = {
                "heap_cap_mb": rec["heap_cap_mb"],
                "memory_high_mb": max(256, rec["memory_high_mb"] - 128),
                "memory_max_mb": rec["memory_max_mb"],
            }
            res = sp.apply_recommended_guardrails(
                fake_home, REPO_DIR, state_dir, restart_daemon=False, overrides=custom
            )
            self.assertTrue(res["ok"], res.get("output"))
            self.assertEqual(res["profile"]["effective"]["mode"], "custom")
            self.assertEqual(res["profile"]["effective"]["memory_high_mb"], custom["memory_high_mb"])

            # Existing hook preserved alongside agy-vm-control-wall
            hooks_data = json.loads(hooks_path.read_text(encoding="utf-8"))
            self.assertIn("existing-hook", hooks_data)
            self.assertIn("agy-vm-control-wall", hooks_data)

            # Existing alias preserved alongside managed block
            aliases_txt = aliases_path.read_text(encoding="utf-8")
            self.assertIn("alias ll='ls -la'", aliases_txt)
            self.assertIn("# >>> agy-vm-control >>>", aliases_txt)

            # Reset back to auto-recommended
            res_reset = sp.apply_recommended_guardrails(
                fake_home, REPO_DIR, state_dir, restart_daemon=False, reset_overrides=True
            )
            self.assertTrue(res_reset["ok"])
            self.assertEqual(res_reset["profile"]["effective"]["mode"], "auto")
            self.assertFalse((state_dir / "headroom_overrides.json").exists())


if __name__ == "__main__":
    unittest.main()
