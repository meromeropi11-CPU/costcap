import json
import os
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import costcap as cc


def start_mock_upstream():
    class Mock(BaseHTTPRequestHandler):
        def log_message(self, *args):
            pass

        def do_POST(self):
            length = int(self.headers.get("Content-Length") or 0)
            payload = json.loads(self.rfile.read(length) or b"{}")
            if payload.get("stream"):
                body = (
                    'data: {"choices":[{"delta":{"content":"hi"}}]}\n\n'
                    'data: {"choices":[],"usage":{"prompt_tokens":1000,'
                    '"completion_tokens":500}}\n\n'
                    "data: [DONE]\n\n"
                ).encode()
                self.send_response(200)
                self.send_header("Content-Type", "text/event-stream")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)
                return
            body = json.dumps({
                "id": "chatcmpl-test",
                "choices": [{"message": {"role": "assistant", "content": "ok"}}],
                "usage": {"prompt_tokens": 1_000_000, "completion_tokens": 1_000_000},
            }).encode()
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

    server = ThreadingHTTPServer(("127.0.0.1", 0), Mock)
    threading.Thread(target=server.serve_forever, daemon=True).start()
    return server


class CostCapTest(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.upstream = start_mock_upstream()
        os.environ["COSTCAP_TEST_KEY"] = "sk-test"

    @classmethod
    def tearDownClass(cls):
        cls.upstream.shutdown()

    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        config = json.loads(json.dumps(cc.DEFAULT_CONFIG))
        config["upstream"] = {
            "base_url": f"http://127.0.0.1:{self.upstream.server_address[1]}/v1",
            "api_key_env": "COSTCAP_TEST_KEY",
        }
        config["caps"] = {"daily_usd": 1.00, "monthly_usd": 10.00}
        config["prices"] = {"test-model": [0.50, 0.50], "default": [1.0, 1.0]}
        self.app = cc.CostCap(config, Path(self.tmp.name))
        self.server = ThreadingHTTPServer(("127.0.0.1", 0), cc.make_handler(self.app))
        threading.Thread(target=self.server.serve_forever, daemon=True).start()
        self.base = f"http://127.0.0.1:{self.server.server_address[1]}"

    def tearDown(self):
        self.server.shutdown()
        self.tmp.cleanup()

    def call(self, method, path, body=None, token=None):
        req = urllib.request.Request(
            self.base + path, method=method,
            data=json.dumps(body).encode() if body is not None else None,
            headers={"Content-Type": "application/json",
                     **({"Authorization": f"Bearer {token}"} if token else {})})
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                return resp.status, resp.read()
        except urllib.error.HTTPError as exc:
            return exc.code, exc.read()

    def chat(self, stream=False):
        return self.call("POST", "/v1/chat/completions",
                         {"model": "test-model", "stream": stream,
                          "messages": [{"role": "user", "content": "hello secret"}]},
                         token=self.app.token)

    def test_auth_required(self):
        status, _ = self.call("GET", "/api/status")
        self.assertEqual(status, 401)
        status, _ = self.call("POST", "/v1/chat/completions", {"model": "x"})
        self.assertEqual(status, 401)

    def test_meters_cost_from_usage(self):
        status, _ = self.chat()
        self.assertEqual(status, 200)
        # 1M in + 1M out at $0.50/$0.50 per 1M = $1.00
        spent_day, spent_month = self.app.ledger.totals()
        self.assertAlmostEqual(spent_day, 1.00)
        self.assertAlmostEqual(spent_month, 1.00)

    def test_hard_stop_at_daily_cap(self):
        self.chat()  # spends exactly the $1 daily cap
        status, body = self.chat()
        self.assertEqual(status, 402)
        self.assertIn(b"budget_cap_reached", body)
        self.assertTrue(self.app.cap_status()["blocked"])

    def test_streaming_meters_usage_chunk(self):
        status, body = self.chat(stream=True)
        self.assertEqual(status, 200)
        self.assertIn(b"[DONE]", body)
        spent_day, _ = self.app.ledger.totals()
        self.assertAlmostEqual(spent_day, 0.00075)  # 1000*.5+500*.5 per 1M

    def test_log_has_no_prompt_content(self):
        self.chat()
        log = Path(self.tmp.name, "usage.jsonl").read_text()
        self.assertNotIn("hello secret", log)

    def test_pro_export_gated(self):
        status, body = self.call("GET", "/api/pro/export.csv", token=self.app.token)
        self.assertEqual(status, 402)
        self.assertIn(b"pro_required", body)

    def test_healthz_minimal(self):
        status, body = self.call("GET", "/healthz")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {"ok": True, "version": cc.VERSION})


if __name__ == "__main__":
    unittest.main(verbosity=2)
