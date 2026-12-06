"""HTTP & security integration tests for app/server.py."""

from __future__ import annotations

import http.client
import json
import os
import sys
import tempfile
import threading
import unittest
from http.server import ThreadingHTTPServer
from pathlib import Path

REPO_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(REPO_DIR / "app"))


class TestServerAPI(unittest.TestCase):
    @classmethod
    def setUpClass(cls) -> None:
        cls._tmpdir = tempfile.TemporaryDirectory()
        os.environ["AGY_CONTROL_STATE_DIR"] = str(Path(cls._tmpdir.name) / "state")
        import server  # noqa: E402

        cls.server_mod = server
        cls.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
        cls.port = cls.httpd.server_address[1]
        cls.thread = threading.Thread(target=cls.httpd.serve_forever, daemon=True)
        cls.thread.start()

    @classmethod
    def tearDownClass(cls) -> None:
        cls.httpd.shutdown()
        cls.httpd.server_close()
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
        self.assertIn("Review Headroom", text)

        status, body = self._req("GET", "/api/status")
        self.assertEqual(status, 200)
        payload = json.loads(body.decode("utf-8"))
        self.assertIn("ram", payload)
        self.assertIn("swap", payload)
        self.assertIn("disk", payload)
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
        status, _ = self._req("GET", "/api/status", headers={"Host": "evil.example.com"})
        self.assertEqual(status, 403)

    def test_csrf_enforced_on_post_endpoints(self) -> None:
        for path in ("/api/action", "/api/issues/dismiss", "/api/headroom"):
            status, _ = self._req("POST", path, body={})
            self.assertEqual(status, 403, f"Expected 403 without CSRF token on {path}")

    def test_action_allowlist_and_headroom_validation(self) -> None:
        auth = {"X-AGY-Token": self.server_mod.CSRF_TOKEN}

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
