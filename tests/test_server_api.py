"""HTTP & security integration tests for app/server.py."""

from __future__ import annotations

import http.client
import json
import os
import subprocess
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path
from unittest.mock import patch

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "app"))


class TestServerAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory()
        state_dir = Path(cls._tmpdir.name) / "state"
        os.environ["AGY_CONTROL_STATE_DIR"] = str(state_dir)
        import server  # noqa: E402

        cls.server_mod = server
        cls._orig_state_dir = server.STATE_DIR
        cls._orig_ledger_path = server.LEDGER_PATH
        server.STATE_DIR = state_dir
        server.LEDGER_PATH = state_dir / "issues_ledger.json"

        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
        cls.server_mod.STATE_DIR = cls._orig_state_dir
        cls.server_mod.LEDGER_PATH = cls._orig_ledger_path
        cls._tmpdir.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, headers: dict | None = None):
        conn = http.client.HTTPConnection("127.0.0.1", self.port, timeout=10)
        hdrs = {"Host": f"127.0.0.1:{self.port}"}
        if headers:
            hdrs.update(headers)
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
            hdrs["Content-Length"] = str(len(raw))
        conn.request(method, path, body=raw, headers=hdrs)
        resp = conn.getresponse()
        data = resp.read()
        conn.close()
        return resp.status, data

    def test_get_index_and_status(self) -> None:
        status, html = self._req("GET", "/")
        self.assertEqual(status, 200)
        text = html.decode("utf-8")
        self.assertIn(self.server_mod.CSRF_TOKEN, text)
        self.assertIn(self.server_mod.SERVER_BOOT_ID, text)
        self.assertIn("Review Headroom", text)
        self.assertNotIn("X-GB-Token", text)

        status, body = self._req("GET", "/api/status")
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload.get("server_boot_id"), self.server_mod.SERVER_BOOT_ID)
        self.assertIn("ram", payload)
        self.assertIn("swap", payload)
        self.assertIn("disk", payload)
        self.assertIn("gui_sidecars", payload)
        self.assertIsInstance(payload["gui_sidecars"]["total"], int)
        self.assertIsInstance(payload["gui_sidecars"]["stale"], int)
        self.assertIn("claude_sessions", payload)
        self.assertIsInstance(payload["claude_sessions"]["total"], int)
        self.assertIsInstance(payload["claude_sessions"]["remote_control"], int)
        self.assertIsInstance(payload["claude_sessions"]["suspended"], int)
        self.assertIn("system_profile", payload)
        self.assertIn("rationale", payload["system_profile"]["recommended"])
        self.assertIn("effective", payload["system_profile"])
        self.assertNotIn("kanban", payload)
        self.assertGreaterEqual(len(payload["guardrails"]["items"]), 8)
        for g in payload["guardrails"]["items"]:
            self.assertIn("name", g)
            self.assertIn("ok", g)
            self.assertTrue(g.get("description"), f"Missing description on guardrail {g}")
            self.assertTrue(g.get("status_detail"), f"Missing status_detail on guardrail {g}")
            if not g["ok"]:
                self.assertTrue(g.get("remediation"), f"Missing remediation on failing guardrail {g}")

    def test_dns_rebinding_host_rejected(self) -> None:
        for bad_host in ("evil.example.com", "127.0.0.1:evil", "127.0.0.1:80@evil.com"):
            status, _ = self._req("GET", "/api/status", headers={"Host": bad_host})
            self.assertEqual(status, 403, f"Expected 403 for Host={bad_host}")
        status, _ = self._req("GET", "/api/status", headers={"Host": f"localhost:{self.port}"})
        self.assertEqual(status, 200)

    def test_csrf_enforced_on_post_endpoints(self) -> None:
        for path in ("/api/action", "/api/issues/dismiss", "/api/headroom"):
            status, body = self._req("POST", path, body={})
            self.assertEqual(status, 403, f"Expected 403 without CSRF token on {path}")
            err = json.loads(body.decode("utf-8"))
            self.assertEqual(err.get("code"), "csrf_invalid")
            self.assertIn("Invalid CSRF token", err.get("output", ""))
            status_legacy, _ = self._req(
                "POST", path, body={}, headers={"X-GB-Token": self.server_mod.CSRF_TOKEN}
            )
            self.assertEqual(status_legacy, 403, f"Expected 403 for legacy X-GB-Token on {path}")

    def test_csrf_refresh_and_same_origin_enforcement(self) -> None:
        status, body = self._req("GET", "/api/csrf")
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertEqual(payload.get("csrf_token"), self.server_mod.CSRF_TOKEN)
        self.assertEqual(payload.get("server_boot_id"), self.server_mod.SERVER_BOOT_ID)

        status, _ = self._req(
            "GET",
            "/api/csrf",
            headers={
                "Sec-Fetch-Site": "same-origin",
                "Origin": f"http://127.0.0.1:{self.port}",
            },
        )
        self.assertEqual(status, 200)

        bad_origin_headers = [
            {"Sec-Fetch-Site": "cross-site"},
            {"Sec-Fetch-Site": "same-site"},
            {"Origin": "https://evil.example.com"},
            {"Origin": "http://localhost:3000"},
        ]
        for hdrs in bad_origin_headers:
            status, _ = self._req("GET", "/api/csrf", headers=hdrs)
            self.assertEqual(status, 403, f"Expected 403 on GET /api/csrf for {hdrs}")

            post_hdrs = {"X-AGY-Token": self.server_mod.CSRF_TOKEN, **hdrs}
            status_post, _ = self._req("POST", "/api/action", body={"action": "audit"}, headers=post_hdrs)
            self.assertEqual(status_post, 403, f"Expected 403 on POST /api/action for {hdrs}")

    def test_action_allowlist_and_headroom_validation(self) -> None:
        auth = {"X-AGY-Token": self.server_mod.CSRF_TOKEN}

        allowed = self.server_mod.build_allowed_actions()
        self.assertIn("reap-sidecars", allowed)
        self.assertEqual(allowed["reap-sidecars"][0], "/bin/bash")
        self.assertEqual(allowed["reap-sidecars"][2], "reap-sidecars")

        # Execute reap-sidecars via /api/action with mocked subprocess and verify output sanitization
        fake_res = subprocess.CompletedProcess(
            args=allowed["reap-sidecars"],
            returncode=0,
            stdout="Reaped stale sidecar ANTIGRAVITY_CSRF_TOKEN=leak123\n",
            stderr="",
        )
        with patch.object(self.server_mod.subprocess, "run", return_value=fake_res):
            status, body = self._req("POST", "/api/action", body={"action": "reap-sidecars"}, headers=auth)
        self.assertEqual(status, 200)
        act_payload = json.loads(body.decode("utf-8"))
        self.assertTrue(act_payload["ok"])
        self.assertNotIn("leak123", act_payload["output"])
        self.assertIn("ANTIGRAVITY_CSRF_TOKEN=[REDACTED]", act_payload["output"])

        # Unknown action rejected
        status, body = self._req("POST", "/api/action", body={"action": "rm -rf /"}, headers=auth)
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body)["ok"])

        # Invalid headroom (high >= max) rejected
        status, body = self._req(
            "POST",
            "/api/headroom",
            body={"heap_cap_mb": 1024, "memory_high_mb": 2048, "memory_max_mb": 2048},
            headers=auth,
        )
        self.assertEqual(status, 400)
        self.assertFalse(json.loads(body)["ok"])

        # Valid dismiss succeeds
        status, body = self._req("POST", "/api/issues/dismiss", body={"all_resolved": True}, headers=auth)
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(body)["ok"])


if __name__ == "__main__":
    unittest.main()
