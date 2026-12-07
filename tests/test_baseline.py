import json
import socket
import sys
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))


def free_port():
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class LiveAppTest(unittest.TestCase):
    def setUp(self):
        try:
            from weibo_report.app import create_app
        except ModuleNotFoundError as exc:
            self.fail(f"P0 application is missing: {exc}")

        self.server = uvicorn.Server(uvicorn.Config(
            create_app(),
            host="127.0.0.1",
            port=free_port(),
            log_level="warning",
        ))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 5
        while not self.server.started:
            if not self.thread.is_alive() or time.monotonic() >= deadline:
                self.fail("uvicorn did not start on loopback")
            time.sleep(0.01)
        self.base_url = f"http://127.0.0.1:{self.server.servers[0].sockets[0].getsockname()[1]}"

    def tearDown(self):
        self.server.should_exit = True
        self.thread.join(5)
        self.assertFalse(self.thread.is_alive(), "uvicorn did not stop")

    def get(self, path):
        with urllib.request.urlopen(self.base_url + path, timeout=5) as response:
            return response.status, response.read().decode("utf-8")

    def test_health_reports_fixture_only_and_real_submission_disabled(self):
        status, body = self.get("/api/health")
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body), {
            "status": "ok",
            "mode": "fixture",
            "real_submission_enabled": False,
        })

    def test_index_states_that_real_weibo_submission_is_off_by_default(self):
        status, body = self.get("/")
        self.assertEqual(status, 200)
        # Real submission is still opt-in, so the page must say it is off by
        # default rather than claiming the app never submits.
        self.assertIn("真实提交默认关闭", body)

    def test_api_documentation_endpoints_are_disabled(self):
        for path in ("/docs", "/redoc", "/openapi.json"):
            with self.subTest(path=path):
                with self.assertRaises(urllib.error.HTTPError) as caught:
                    self.get(path)
                self.assertEqual(caught.exception.code, 404)


class EntryPointTest(unittest.TestCase):
    def test_default_bind_is_loopback(self):
        try:
            from weibo_report.__main__ import DEFAULT_HOST
        except ModuleNotFoundError as exc:
            self.fail(f"P0 entry point is missing: {exc}")
        self.assertEqual(DEFAULT_HOST, "127.0.0.1")


if __name__ == "__main__":
    unittest.main()
