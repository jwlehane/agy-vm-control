"""Unit tests for context-aware headless daemon and cgroup v1/v2 guardrail checks."""

from __future__ import annotations

import os
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "app"))

if "AGY_CONTROL_STATE_DIR" not in os.environ:
    os.environ["AGY_CONTROL_STATE_DIR"] = str(Path(tempfile.gettempdir()) / "agy-vm-control-test-state")

import server  # noqa: E402
import system_probe as sp  # noqa: E402


def _base_fixtures() -> tuple[dict, dict, dict, dict]:
    ms = {
        "ram": {
            "used_pct": 35.0,
            "avail_gib": 9.0,
            "used_gib": 5.0,
            "total_gib": 14.0,
            "psi_some_avg10": "0.00",
        },
        "swap": {"total_gib": 8.0},
    }
    disk = {"used_pct": 40.0, "avail_gib": 60.0, "used_gib": 40.0, "total_gib": 100.0}
    profile = {
        "ram_total_gib": 14.0,
        "cgroup_version": 2,
        "recommended": {
            "warn_ram_pct": 82.0,
            "danger_ram_pct": 92.0,
            "warn_disk_pct": 88.0,
            "danger_disk_pct": 95.0,
            "swap_low_gib": 4.0,
            "swap_target_gb": 8,
            "heap_cap_mb": 4096,
            "memory_high_mb": 6528,
            "memory_max_mb": 8960,
        },
        "effective": {"heap_cap_mb": 4096, "memory_high_mb": 6528, "memory_max_mb": 8960},
    }
    cp = {
        "suspended_agy": [],
        "orphan_mcps": [],
        "uncapped_agy": [],
        "stale_sidecars": [],
        "cgroup": {
            "headless_agy_count": 0,
            "caps_enforced": False,
            "high_gib": "unbounded",
            "max_gib": "unbounded",
            "headless_mcp_count": 0,
        },
    }
    return ms, disk, profile, cp


class TestCgroupVersionDetection(unittest.TestCase):
    def test_detect_cgroup_v2_vs_v1(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            self.assertEqual(sp.detect_cgroup_version(root), 1)
            (root / "cgroup.controllers").write_text("cpu memory pids\n", encoding="utf-8")
            self.assertEqual(sp.detect_cgroup_version(root), 2)


class TestContextAwareHeadlessAndCgroupGuardrails(unittest.TestCase):
    def test_uninstalled_headless_daemon_is_informational_not_danger(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            ledger_path = state_dir / "issues_ledger.json"
            ms, disk, profile, cp = _base_fixtures()
            with (
                patch.object(server, "STATE_DIR", state_dir),
                patch.object(server, "LEDGER_PATH", ledger_path),
            ):
                res = server.sync_issues_and_guardrails(
                    ms,
                    disk,
                    profile,
                    cp,
                    active_rc=False,
                    bashrc_clean=True,
                    heap_alias_ok=True,
                    wall_hook_ok=True,
                    daemon_installed=False,
                    worker_timer_active=True,
                    worker_timer_installed=True,
                    cgroup_version=2,
                )

            fps = [it["fingerprint"] for it in res["issues"] if it["status"] == "open"]
            self.assertNotIn("live:headless_rc", fps)
            self.assertEqual(res["issues_summary"]["danger_count"], 0)

            headless_g = next(g for g in res["guardrails"]["items"] if g["name"] == "Single Headless Service")
            self.assertTrue(headless_g["ok"])
            self.assertTrue(headless_g.get("advisory"))
            self.assertIn("Remote Control daemon not enabled", headless_g["status_detail"])
            self.assertIn("agy remote-control start", headless_g["status_detail"])
            self.assertIn("agent-board-worker.timer is active", headless_g["status_detail"])
            self.assertIsNone(headless_g["fix_action"])

    def test_installed_stopped_or_duplicated_daemon_preserves_danger_alert(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            ledger_path = state_dir / "issues_ledger.json"
            ms, disk, profile, cp = _base_fixtures()
            with (
                patch.object(server, "STATE_DIR", state_dir),
                patch.object(server, "LEDGER_PATH", ledger_path),
            ):
                # Installed but inactive
                res_stopped = server.sync_issues_and_guardrails(
                    ms,
                    disk,
                    profile,
                    cp,
                    active_rc=False,
                    bashrc_clean=True,
                    heap_alias_ok=True,
                    wall_hook_ok=True,
                    daemon_installed=True,
                    cgroup_version=2,
                )
                open_rc = [it for it in res_stopped["issues"] if it["fingerprint"] == "live:headless_rc"]
                self.assertEqual(len(open_rc), 1)
                self.assertEqual(open_rc[0]["severity"], "danger")
                self.assertEqual(open_rc[0]["fix_action"], "restart-rc")
                self.assertEqual(open_rc[0]["fix_label"], "Restart Headless Service")

                headless_g = next(
                    g for g in res_stopped["guardrails"]["items"] if g["name"] == "Single Headless Service"
                )
                self.assertFalse(headless_g["ok"])
                self.assertEqual(headless_g["fix_action"], "restart-rc")

                # Installed and active, but duplicated (2 instances)
                cp_dup = {**cp, "cgroup": {**cp["cgroup"], "headless_agy_count": 2, "caps_enforced": True}}
                res_dup = server.sync_issues_and_guardrails(
                    ms,
                    disk,
                    profile,
                    cp_dup,
                    active_rc=True,
                    bashrc_clean=True,
                    heap_alias_ok=True,
                    wall_hook_ok=True,
                    daemon_installed=True,
                    cgroup_version=2,
                )
                open_dup = [
                    it
                    for it in res_dup["issues"]
                    if it["fingerprint"] == "live:headless_rc" and it["status"] == "open"
                ]
                self.assertEqual(len(open_dup), 1)
                self.assertEqual(open_dup[0]["severity"], "danger")

    def test_cgroup_v1_vs_v2_behavior_for_cgroup_caps(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            ledger_path = state_dir / "issues_ledger.json"
            ms, disk, profile, cp = _base_fixtures()
            cp_active_uncapped = {
                **cp,
                "cgroup": {
                    **cp["cgroup"],
                    "headless_agy_count": 1,
                    "caps_enforced": False,
                },
            }

            with (
                patch.object(server, "STATE_DIR", state_dir),
                patch.object(server, "LEDGER_PATH", ledger_path),
            ):
                # Cgroup v1: no live:cgroup_caps danger issue, advisory ok guardrail
                res_v1 = server.sync_issues_and_guardrails(
                    ms,
                    disk,
                    {**profile, "cgroup_version": 1},
                    cp_active_uncapped,
                    active_rc=True,
                    bashrc_clean=True,
                    heap_alias_ok=True,
                    wall_hook_ok=True,
                    daemon_installed=True,
                    cgroup_version=1,
                )
                open_fps_v1 = [it["fingerprint"] for it in res_v1["issues"] if it["status"] == "open"]
                self.assertNotIn("live:cgroup_caps", open_fps_v1)
                cg_g_v1 = next(g for g in res_v1["guardrails"]["items"] if g["name"] == "Cgroup Memory Caps")
                self.assertTrue(cg_g_v1["ok"])
                self.assertTrue(cg_g_v1.get("advisory"))
                self.assertIn("legacy cgroups v1", cg_g_v1["status_detail"])
                self.assertIn("Baguette Linux", cg_g_v1["status_detail"])

                # Cgroup v2 with uncapped active daemon: danger issue raised & guardrail fails
                res_v2 = server.sync_issues_and_guardrails(
                    ms,
                    disk,
                    {**profile, "cgroup_version": 2},
                    cp_active_uncapped,
                    active_rc=True,
                    bashrc_clean=True,
                    heap_alias_ok=True,
                    wall_hook_ok=True,
                    daemon_installed=True,
                    cgroup_version=2,
                )
                open_caps_v2 = [
                    it
                    for it in res_v2["issues"]
                    if it["fingerprint"] == "live:cgroup_caps" and it["status"] == "open"
                ]
                self.assertEqual(len(open_caps_v2), 1)
                self.assertEqual(open_caps_v2[0]["severity"], "danger")
                self.assertEqual(open_caps_v2[0]["fix_action"], "apply-recommended")
                cg_g_v2 = next(g for g in res_v2["guardrails"]["items"] if g["name"] == "Cgroup Memory Caps")
                self.assertFalse(cg_g_v2["ok"])

    def test_is_user_unit_installed_systemctl_and_fallback(self) -> None:
        present = subprocess.CompletedProcess(
            args=["systemctl"],
            returncode=0,
            stdout="UNIT FILE STATE PRESET\nantigravity-cli-daemon.service enabled enabled\n",
            stderr="",
        )
        absent = subprocess.CompletedProcess(
            args=["systemctl"],
            returncode=0,
            stdout="UNIT FILE STATE PRESET\n\n0 unit files listed.\n",
            stderr="",
        )
        with (
            patch.object(server.shutil, "which", return_value="/usr/bin/systemctl"),
            patch.object(server.subprocess, "run", return_value=present),
        ):
            self.assertTrue(server.is_user_unit_installed("antigravity-cli-daemon.service"))
        with (
            patch.object(server.shutil, "which", return_value="/usr/bin/systemctl"),
            patch.object(server.subprocess, "run", return_value=absent),
        ):
            self.assertFalse(server.is_user_unit_installed("antigravity-cli-daemon.service"))

        # Filesystem fallback when systemctl is not present
        with tempfile.TemporaryDirectory() as tmp:
            fake_home = Path(tmp)
            unit_dir = fake_home / ".config/systemd/user"
            unit_dir.mkdir(parents=True)
            with (
                patch.object(server.shutil, "which", return_value=None),
                patch.object(server, "REAL_HOME", fake_home),
            ):
                self.assertFalse(server.is_user_unit_installed("custom-demo.service"))
                (unit_dir / "custom-demo.service").write_text("[Unit]\n", encoding="utf-8")
                self.assertTrue(server.is_user_unit_installed("custom-demo.service"))


if __name__ == "__main__":
    unittest.main()
