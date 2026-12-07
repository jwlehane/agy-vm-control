"""Unit tests for GUI sidecar detection, token sanitization, port parsing, ledger transitions, and reaper safety."""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import signal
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


class TestSanitizeCmd(unittest.TestCase):
    def test_redacts_tokens_and_flags_preserving_normal_args(self) -> None:
        raw = (
            "bash -c export 'ANTIGRAVITY_CSRF_TOKEN'='abc123def456'; "
            'export "ANTIGRAVITY_SIDECAR_UI_TOKEN"="ui secret 789"; '
            "MY_CUSTOM_TOKEN=rawtoken42 "
            "GEMINI_API_KEY=AIzaFakeKey123 "
            "node sidecar.js --csrf_token=flagval1 --auth-token 'spaced val' "
            "--bearer-Token=\"dq\\\"val\" --max-old-space-size=3072 --token-file=/tmp/tok "
            "-H 'Authorization: Bearer jwt.part.sig'"
        )
        cleaned = server.sanitize_cmd(raw)
        self.assertNotIn("abc123def456", cleaned)
        self.assertNotIn("ui secret 789", cleaned)
        self.assertNotIn("rawtoken42", cleaned)
        self.assertNotIn("AIzaFakeKey123", cleaned)
        self.assertNotIn("flagval1", cleaned)
        self.assertNotIn("spaced val", cleaned)
        self.assertNotIn('dq\\"val', cleaned)
        self.assertNotIn("jwt.part.sig", cleaned)

        self.assertIn("'ANTIGRAVITY_CSRF_TOKEN'=[REDACTED]", cleaned)
        self.assertIn('"ANTIGRAVITY_SIDECAR_UI_TOKEN"=[REDACTED]', cleaned)
        self.assertIn("MY_CUSTOM_TOKEN=[REDACTED]", cleaned)
        self.assertIn("GEMINI_API_KEY=[REDACTED]", cleaned)
        self.assertIn("--csrf_token=[REDACTED]", cleaned)
        self.assertIn("--auth-token [REDACTED]", cleaned)
        self.assertIn("--bearer-Token=[REDACTED]", cleaned)
        self.assertIn("Bearer [REDACTED]", cleaned)
        self.assertIn("--max-old-space-size=3072", cleaned)
        self.assertIn("--token-file=/tmp/tok", cleaned)

    def test_empty_cmd_and_escaped_single_quote_token(self) -> None:
        self.assertEqual(server.sanitize_cmd(""), "")
        raw = "export 'ANTIGRAVITY_CSRF_TOKEN'='part1'\\''part2'; echo ok"
        cleaned = server.sanitize_cmd(raw)
        self.assertNotIn("part1", cleaned)
        self.assertNotIn("part2", cleaned)
        self.assertIn("echo ok", cleaned)


class TestListeningPorts(unittest.TestCase):
    def test_collect_listening_ports_ipv4_and_ipv6(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            net_dir = Path(tmp)
            # 0x8013 = 32787 (listening 0A), 0x223D = 8765 (established 01 - ignore), 0x0000 = 0 (ignore)
            (net_dir / "tcp").write_text(
                "  sl  local_address rem_address   st tx_queue rx_queue tr tm->when retrnsmt   uid  timeout inode\n"
                "   0: 0100007F:8013 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 100 1\n"
                "   1: 0100007F:223D 0100007F:9999 01 00000000:00000000 00:00000000 00000000  1000        0 101 1\n"
                "   2: 0100007F:1F90 00000000:0000 06 00000000:00000000 00:00000000 00000000  1000        0 102 1\n"
                "   3: 00000000:0000 00000000:0000 0A 00000000:00000000 00:00000000 00000000  1000        0 103 1\n",
                encoding="utf-8",
            )
            # 0x8B4F = 35663 (listening 0a lowercase), 0x1388 = 5000 (07 close - ignore)
            (net_dir / "tcp6").write_text(
                "  sl  local_address                         remote_address                        st\n"
                "   0: 00000000000000000000000000000000:8B4F 00000000000000000000000000000000:0000 0a\n"
                "   1: 00000000000000000000000000000000:1388 00000000000000000000000000000000:0000 07\n",
                encoding="utf-8",
            )
            ports = server.collect_listening_ports(net_dir)
            self.assertEqual(ports, {32787, 35663})

    def test_missing_proc_net_files_return_empty_set(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            self.assertEqual(server.collect_listening_ports(Path(tmp)), set())


class TestSidecarDetectionAndLedger(unittest.TestCase):
    def test_sidecar_detection_subtree_rss_and_tool_non_misclassification(self) -> None:
        active_meta = json.dumps(
            {
                "sidecar": {
                    "sidecarId": "plugin/active-preview",
                    "config": {"uiConfig": {"displayName": "Active Preview"}},
                }
            }
        )
        stale_meta = (
            '{"sidecar":{"sidecarId":"plugin/device-hub","config":{"displayName":"Device Hub","desc":"it\'s stale"}}}'
        )
        stale_meta_cmd = stale_meta.replace("'", "'\\''")
        tool_meta = json.dumps({"tool": "run_command", "conversationId": "conv-1"})

        ps_stdout = "\n".join(
            [
                "  PID  PPID TTY      STAT   RSS %MEM COMMAND",
                # Stale sidecar root (bash wrapper) + node child + non-env grandchild
                f" 2001     1 ?        Ss    2048  0.1 bash -c export 'ANTIGRAVITY_LS_ADDRESS'='localhost:36363'; export 'ANTIGRAVITY_CSRF_TOKEN'='supersecret1'; export 'ANTIGRAVITY_SOURCE_METADATA'='{stale_meta_cmd}'; node launch.mjs",
                " 2002  2001 ?        Sl   40960  1.0 node launch.mjs",
                " 2003  2002 ?        S    10240  0.3 helper-worker --headless",
                # Active sidecar root (env via /proc/<pid>/environ) + child
                " 3001     1 ?        Sl   30720  0.8 node active-sidecar.mjs",
                " 3002  3001 ?        S     4096  0.1 node active-child.mjs",
                # Regular run_command tool process with {"tool": ...} metadata (must NOT be sidecar)
                " 4001   500 pts/1    S    20480  0.5 python3 tool_runner.py",
                # GUI Language Server & Electron main
                " 5001     1 ?        Sl   92160  2.0 /usr/local/bin/language_server_linux_x64 --csrf_token=lssecret99",
                " 5002     1 ?        Sl   81920  1.8 /opt/antigravity/antigravity --new-window",
            ]
        )

        env_maps = {
            2002: {
                "ANTIGRAVITY_SOURCE_METADATA": stale_meta,
                "ANTIGRAVITY_LS_ADDRESS": "localhost:36363",
            },
            3001: {
                "ANTIGRAVITY_SOURCE_METADATA": active_meta,
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:32787",
            },
            3002: {
                "ANTIGRAVITY_SOURCE_METADATA": active_meta,
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:32787",
            },
            4001: {
                "ANTIGRAVITY_SOURCE_METADATA": tool_meta,
                "ANTIGRAVITY_LS_ADDRESS": "127.0.0.1:39999",
            },
        }

        fake_ps = subprocess.CompletedProcess(args=["ps"], returncode=0, stdout=ps_stdout, stderr="")
        with (
            patch.object(server.subprocess, "run", return_value=fake_ps),
            patch.object(server, "collect_listening_ports", return_value={32787}),
            patch.object(server, "_read_proc_environ_map", side_effect=lambda p: env_maps.get(p, {})),
            patch.object(server, "read_text", return_value=""),
        ):
            cp = server.collect_cgroup_and_processes()

        self.assertEqual(cp["gui_sidecars"], {"total": 2, "stale": 1})
        self.assertEqual(len(cp["stale_sidecars"]), 1)

        stale = cp["stale_sidecars"][0]
        self.assertEqual(stale["pid"], 2001)
        self.assertEqual(stale["display_name"], "Device Hub")
        self.assertEqual(stale["ls_port"], 36363)
        self.assertTrue(stale["is_stale"])
        self.assertEqual(set(stale["tree_pids"]), {2001, 2002, 2003})
        # (2048 + 40960 + 10240) / 1024 = 52.0 MiB
        self.assertEqual(stale["tree_rss_mib"], 52.0)

        kinds = [t["kind"] for t in cp["agy_trees"]]
        self.assertIn("GUI Sidecar: Device Hub", kinds)
        self.assertIn("GUI Sidecar: Active Preview", kinds)
        self.assertIn("Antigravity Language Server", kinds)
        self.assertIn("Antigravity GUI (Electron)", kinds)
        # Ensure {"tool": ...} process 4001 was NOT treated as a GUI sidecar
        self.assertNotIn(4001, [t["pid"] for t in cp["agy_trees"]])

        # Ensure tokens redacted in top_processes and agy_trees
        serialized = json.dumps(cp)
        self.assertNotIn("supersecret1", serialized)
        self.assertNotIn("lssecret99", serialized)

    def test_issue_ledger_transitions_for_stale_sidecars(self) -> None:
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp) / "state"
            ledger_path = state_dir / "issues_ledger.json"
            with (
                patch.object(server, "STATE_DIR", state_dir),
                patch.object(server, "LEDGER_PATH", ledger_path),
            ):
                base_ms = {
                    "ram": {"used_pct": 40.0, "avail_gib": 4.0, "used_gib": 2.0, "total_gib": 6.0, "psi_some_avg10": "0.00"}
                }
                base_disk = {"used_pct": 30.0, "avail_gib": 20.0, "used_gib": 10.0, "total_gib": 30.0}
                profile = {
                    "ram_total_gib": 6.0,
                    "recommended": {
                        "warn_ram_pct": 78.0,
                        "danger_ram_pct": 88.0,
                        "warn_disk_pct": 85.0,
                        "danger_disk_pct": 92.0,
                        "swap_low_gib": 4.0,
                        "swap_target_gb": 8,
                        "heap_cap_mb": 2048,
                        "memory_high_mb": 3072,
                        "memory_max_mb": 4096,
                    },
                    "effective": {"heap_cap_mb": 2048, "memory_high_mb": 3072, "memory_max_mb": 4096},
                }
                base_ms["swap"] = {"total_gib": 8.0}

                cp_stale = {
                    "suspended_agy": [],
                    "orphan_mcps": [],
                    "uncapped_agy": [],
                    "stale_sidecars": [
                        {
                            "pid": 2001,
                            "display_name": "Device Hub",
                            "ls_port": 36363,
                            "tree_rss_mib": 52.0,
                        }
                    ],
                    "cgroup": {
                        "headless_agy_count": 1,
                        "caps_enforced": True,
                        "high_gib": 3.0,
                        "max_gib": 4.0,
                        "headless_mcp_count": 0,
                    },
                }

                # 1. Open transition
                res1 = server.sync_issues_and_guardrails(
                    base_ms, base_disk, profile, cp_stale, True, True, True, True
                )
                self.assertEqual(res1["issues_summary"]["open_count"], 1)
                iss = res1["issues"][0]
                self.assertEqual(iss["status"], "open")
                self.assertEqual(iss["fingerprint"], "stale_sidecars:2001")
                self.assertEqual(iss["fix_action"], "reap-sidecars")

                # 2. Resolved transition when stale sidecar disappears
                cp_clean = {**cp_stale, "stale_sidecars": []}
                res2 = server.sync_issues_and_guardrails(
                    base_ms, base_disk, profile, cp_clean, True, True, True, True
                )
                self.assertEqual(res2["issues_summary"]["open_count"], 0)
                self.assertEqual(res2["issues_summary"]["resolved_count"], 1)
                self.assertEqual(res2["issues"][0]["status"], "resolved")
                self.assertIn("52.0 MiB freed", res2["issues"][0]["resolution"])

                # 3. Dismiss resolved issue
                d_res = server.dismiss_issues(issue_id=res2["issues"][0]["id"])
                self.assertTrue(d_res["ok"])
                self.assertEqual(d_res["dismissed"], 1)
                res3 = server.sync_issues_and_guardrails(
                    base_ms, base_disk, profile, cp_clean, True, True, True, True
                )
                self.assertEqual(res3["issues"], [])


class TestReapSidecarsSafety(unittest.TestCase):
    def test_optimizer_reap_sidecars_never_kills_pid1_self_ancestors_or_active(self) -> None:
        script_txt = (REPO_DIR / "scripts/agy-vm-optimizer.sh").read_text(encoding="utf-8")
        m = re.search(
            r"run_reap_sidecars\(\)\s*\{.*?python3 - << 'PYEOF'\n(.*?)\nPYEOF",
            script_txt,
            re.S,
        )
        self.assertIsNotNone(m, "run_reap_sidecars Python block not found")
        py_code = m.group(1)

        my_pid = os.getpid()
        my_ppid = os.getppid()
        stale_meta = json.dumps({"sidecar": {"sidecarId": "plugin/stale", "config": {"displayName": "Stale"}}})
        active_meta = json.dumps({"sidecar": {"sidecarId": "plugin/active", "config": {"displayName": "Active"}}})
        tool_meta = json.dumps({"tool": "run_command", "conversationId": "c1"})

        ps_stdout = "\n".join(
            [
                # PID 1 & self & parent should NEVER be killed even if cmdline looks like a stale sidecar
                f"    1     0  2048 bash -c export ANTIGRAVITY_LS_ADDRESS=127.0.0.1:39999 ANTIGRAVITY_SOURCE_METADATA='{stale_meta}'",
                f"{my_ppid:5d}     1  2048 bash -c export ANTIGRAVITY_LS_ADDRESS=127.0.0.1:39999 ANTIGRAVITY_SOURCE_METADATA='{stale_meta}'",
                f"{my_pid:5d} {my_ppid:5d}  4096 python3 -",
                # Active sidecar (LS port 32787 listening) -> must NOT be killed
                f" 6001     1 30000 node active.js ANTIGRAVITY_LS_ADDRESS=127.0.0.1:32787 ANTIGRAVITY_SOURCE_METADATA='{active_meta}'",
                # Tool process -> must NOT be killed
                f" 7001     1 10000 python3 tool.py ANTIGRAVITY_LS_ADDRESS=127.0.0.1:39999 ANTIGRAVITY_SOURCE_METADATA='{tool_meta}'",
                # Stale sidecar root 8001 + child 8002 -> MUST be killed (children first)
                f" 8001     1  2000 bash -c export ANTIGRAVITY_LS_ADDRESS=localhost:36363 ANTIGRAVITY_SOURCE_METADATA='{stale_meta}'",
                " 8002  8001 50000 node stale-child.js",
            ]
        )

        killed: list[tuple[int, int]] = []
        alive = {8001, 8002}

        def fake_kill(pid: int, sig: int) -> None:
            if sig == 0:
                if pid in alive:
                    return
                raise ProcessLookupError()
            killed.append((pid, sig))
            if sig == signal.SIGTERM and pid == 8002:
                alive.discard(8002)
            elif sig == signal.SIGKILL:
                alive.discard(pid)

        fake_ps = subprocess.CompletedProcess(args=["ps"], returncode=0, stdout=ps_stdout, stderr="")
        orig_read_text = Path.read_text

        def fake_read_text(self_path: Path, *args, **kwargs):
            s = str(self_path)
            if s == "/proc/net/tcp":
                return "  sl local_address rem_address st\n   0: 0100007F:8013 00000000:0000 0A\n"
            if s == "/proc/net/tcp6":
                return "  sl local_address rem_address st\n"
            return orig_read_text(self_path, *args, **kwargs)

        buf = io.StringIO()
        with (
            contextlib.redirect_stdout(buf),
            patch("subprocess.run", return_value=fake_ps),
            patch("os.kill", side_effect=fake_kill),
            patch("time.sleep", return_value=None),
            patch.object(Path, "read_text", fake_read_text),
            patch.object(Path, "read_bytes", side_effect=OSError("no proc environ")),
        ):
            exec(compile(py_code, "run_reap_sidecars", "exec"), {})

        out = buf.getvalue()
        self.assertIn("Reaping stale sidecar 'Stale'", out)
        self.assertIn("1 active sidecar(s) untouched", out)

        killed_pids = {p for p, _ in killed}
        self.assertEqual(killed_pids, {8001, 8002})
        self.assertNotIn(0, killed_pids)
        self.assertNotIn(1, killed_pids)
        self.assertNotIn(my_pid, killed_pids)
        self.assertNotIn(my_ppid, killed_pids)
        self.assertNotIn(6001, killed_pids)
        self.assertNotIn(7001, killed_pids)
        # Child 8002 received SIGTERM before parent 8001; stubborn 8001 escalated to SIGKILL
        self.assertIn((8002, signal.SIGTERM), killed)
        self.assertIn((8001, signal.SIGTERM), killed)
        self.assertIn((8001, signal.SIGKILL), killed)
        self.assertNotIn((8002, signal.SIGKILL), killed)


class TestClaudeSessions(unittest.TestCase):
    def test_claude_rc_and_suspended_detection(self) -> None:
        ps_lines = [
            "  PID  PPID TTY      STAT   RSS %MEM COMMAND",
            " 9001     1 pts/3    Sl+  102400  1.0 claude -rc",
            " 9002  9001 pts/3    Sl    51200  0.5 node /home/u/.npm/_npx/mcp/index.js",
            " 9003     1 pts/4    Tl    32768  0.3 claude --continue",
            " 9004     1 ?        Sl    65536  0.6 claude -p summarize",
        ]
        fake_ps = subprocess.CompletedProcess(args=["ps"], returncode=0, stdout="\n".join(ps_lines) + "\n", stderr="")

        def fake_read_text(path: Path, default: str = "") -> str:
            s = str(path)
            if s == "/proc/9001/environ":
                return "NODE_OPTIONS=--max-old-space-size=3072\x00"
            if s in ("/proc/9003/environ", "/proc/9004/environ"):
                return "PATH=/usr/bin\x00"
            return default

        def fake_readlink(path: str) -> str:
            if path == "/proc/9001/cwd":
                return "/home/u/projects/agent-board"
            if path == "/proc/9003/cwd":
                return "/home/u/projects/demo"
            raise OSError("no cwd")

        with (
            patch.object(server.subprocess, "run", return_value=fake_ps),
            patch.object(server, "read_text", side_effect=fake_read_text),
            patch.object(server, "collect_listening_ports", return_value=set()),
            patch.object(server.os, "readlink", side_effect=fake_readlink),
        ):
            cp = server.collect_cgroup_and_processes()

        self.assertEqual(cp["claude_sessions"], {"total": 3, "remote_control": 1, "suspended": 1})
        by_pid = {t["pid"]: t for t in cp["agy_trees"]}
        self.assertEqual(by_pid[9001]["kind"], "Claude Remote Control")
        self.assertEqual(by_pid[9001]["cwd"], "agent-board")
        self.assertEqual(by_pid[9001]["rss_mib"], 150.0)
        self.assertEqual(by_pid[9001]["tone"], "ok")

        self.assertEqual(by_pid[9003]["kind"], "Suspended (Ctrl+Z) Claude Session")
        self.assertEqual(by_pid[9003]["tone"], "warn")
        self.assertEqual(by_pid[9004]["kind"], "Claude Headless Worker")

        # Verify suspended_claude opens a ledger issue
        with tempfile.TemporaryDirectory() as tmp:
            state_dir = Path(tmp)
            ledger_path = state_dir / "issues_ledger.json"
            with patch.object(server, "STATE_DIR", state_dir), patch.object(server, "LEDGER_PATH", ledger_path):
                ms = {"ram": {"used_pct": 40.0, "used_gib": 3.0, "total_gib": 8.0, "avail_gib": 5.0, "psi_some_avg10": "0.00"}, "swap": {"total_gib": 8.0}}
                disk = {"used_pct": 40.0, "used_gib": 12.0, "total_gib": 30.0, "avail_gib": 18.0}
                prof = {"ram_total_gib": 8.0, "recommended": {"warn_ram_pct": 80.0, "danger_ram_pct": 90.0, "warn_disk_pct": 85.0, "danger_disk_pct": 92.0, "swap_low_gib": 4.0, "swap_target_gb": 8, "heap_cap_mb": 3072, "memory_high_mb": 4096, "memory_max_mb": 5500}, "effective": {"heap_cap_mb": 3072, "memory_high_mb": 4096, "memory_max_mb": 5500}}
                bundle = server.sync_issues_and_guardrails(ms=ms, disk=disk, profile=prof, cp=cp, active_rc=True, bashrc_clean=True, heap_alias_ok=True, wall_hook_ok=True)
                fps = [it["fingerprint"] for it in bundle["issues"] if it["status"] == "open"]
                self.assertIn("suspended_claude:9003", fps)


if __name__ == "__main__":
    unittest.main()
