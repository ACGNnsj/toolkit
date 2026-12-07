import json
import socket
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from pathlib import Path

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report.app import create_app
from weibo_report.core import ReportService, SQLiteStore, SubmissionResult


def decode(raw):
    if not raw:
        return None
    try:
        return json.loads(raw)
    except json.JSONDecodeError:
        return raw


class FakeSubmitter:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0
        self.clicks = 0

    async def submit(self, task, artifact_dir, on_click):
        self.calls += 1
        result = self.outcomes.pop(0)
        if result.outcome in {"submitted", "unknown"}:
            self.clicks += 1
            on_click()
        if result.evidence_image:
            path = Path(artifact_dir) / result.evidence_image
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(b"local fixture evidence")
        return result


class ApiTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.server = None
        self.thread = None

    def tearDown(self):
        if self.server is not None:
            self.server.should_exit = True
            self.thread.join(10)
            self.assertFalse(self.thread.is_alive(), "uvicorn did not stop")
        self.temp.cleanup()

    def start_app(self, outcomes=(), submitter=None):
        self.submitter = submitter if submitter is not None else FakeSubmitter(outcomes)
        self.store = SQLiteStore(self.root / "report.sqlite3")
        self.service = ReportService(
            self.store,
            self.submitter,
            artifact_dir=self.root / "artifacts",
            interval_seconds=0,
        )
        self.store.set_paused(False)
        with socket.socket() as sock:
            sock.bind(("127.0.0.1", 0))
            port = sock.getsockname()[1]
        self.base_url = f"http://127.0.0.1:{port}"
        self.server = uvicorn.Server(uvicorn.Config(
            create_app(self.service),
            host="127.0.0.1",
            port=port,
            log_level="warning",
        ))
        self.thread = threading.Thread(target=self.server.run, daemon=True)
        self.thread.start()
        deadline = time.monotonic() + 10
        while not self.server.started and time.monotonic() < deadline:
            time.sleep(0.02)
        self.assertTrue(self.server.started, "uvicorn did not start")

    def request(self, method, path, body=None):
        data = None if body is None else json.dumps(body).encode("utf-8")
        request = urllib.request.Request(
            self.base_url + path,
            data=data,
            headers={"Content-Type": "application/json"},
            method=method,
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                raw = response.read()
                return response.status, decode(raw)
        except urllib.error.HTTPError as error:
            raw = error.read()
            return error.code, decode(raw)

    def post(self, path, body):
        return self.request("POST", path, body)

    def import_one(self, mid="AbC123"):
        status, result = self.post("/api/import", {
            "urls": f"https://weibo.com/123/{mid}?fixture=success"
        })
        self.assertEqual(status, 200)
        return result["tasks"][0]

    def confirm(self, task):
        status, saved = self.post("/api/material", {
            "task_id": task["id"],
            "report_type": "不实信息",
            "explanation": "API 固定说明",
            "evidence": "API 固定证据",
        })
        self.assertEqual(status, 200)
        status, confirmed = self.post("/api/confirm", {
            "task_id": task["id"],
            "expected_material_hash": saved["material_hash"],
        })
        self.assertEqual(status, 200)
        return confirmed

    def test_csv_import_honors_url_header_and_deduplicates(self):
        self.start_app()
        status, result = self.post("/api/import", {
            "urls": (
                "note,url\n"
                "first,https://weibo.com/123/AbC123?fixture=success\n"
                "duplicate,https://m.weibo.cn/status/AbC123\n"
            )
        })
        self.assertEqual(status, 200)
        self.assertEqual(len(result["tasks"]), 1)
        self.assertEqual(
            result["tasks"][0]["original_url"],
            "https://weibo.com/123/AbC123?fixture=success",
        )
        self.assertEqual(len(self.request("GET", "/api/state")[1]["tasks"]), 1)

    def test_csv_import_accepts_utf8_bom(self):
        self.start_app()
        status, result = self.post("/api/import", {
            "urls": "\ufeffurl\nhttps://weibo.com/123/AbC123?fixture=success\n"
        })
        self.assertEqual(status, 200)
        self.assertEqual(len(result["tasks"]), 1)

    def test_task_id_inputs_reject_coercion_truncation_and_missing_values(self):
        self.start_app()
        endpoints = [
            "/api/material", "/api/confirm", "/api/execute",
            "/api/unknown/review", "/api/unlock",
        ]
        invalid_ids = [None, True, False, 1.9, "1", 0, -1]
        for endpoint in endpoints:
            for invalid_id in invalid_ids:
                with self.subTest(endpoint=endpoint, task_id=invalid_id):
                    status, _ = self.post(endpoint, {"task_id": invalid_id})
                    self.assertEqual(status, 400)
            with self.subTest(endpoint=endpoint, task_id="missing"):
                status, _ = self.post(endpoint, {})
                self.assertEqual(status, 400)
        self.assertEqual(self.submitter.calls, 0)

    def test_pause_resume_success_evidence_and_store_reopen(self):
        self.start_app([
            SubmissionResult(
                "submitted", receipt_id="FAKE-API-001", evidence_image="receipt.png"
            )
        ])
        task = self.confirm(self.import_one())
        self.assertEqual(self.post("/api/pause", {"paused": True})[0], 200)
        status, _ = self.post("/api/execute", {"task_id": task["id"]})
        self.assertEqual(status, 409)
        self.assertEqual(self.submitter.calls, 0)

        self.assertEqual(self.post("/api/pause", {"paused": False})[0], 200)
        status, completed = self.post("/api/execute", {"task_id": task["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(completed["state"], "submitted")
        self.assertEqual(completed["receipt_id"], "FAKE-API-001")
        self.assertEqual(self.submitter.clicks, 1)

        self.assertFalse(Path(completed["evidence_image"]).is_absolute())
        evidence_path = self.root / "artifacts" / completed["evidence_image"]
        self.assertEqual(evidence_path.read_bytes(), b"local fixture evidence")
        status, evidence = self.request("GET", f"/api/evidence/{task['id']}")
        self.assertEqual(status, 200)

        reopened = SQLiteStore(self.root / "report.sqlite3")
        persisted = reopened.get_task(task["id"])
        self.assertEqual(persisted.state, "submitted")
        self.assertEqual(persisted.receipt_id, "FAKE-API-001")
        self.assertFalse(Path(persisted.evidence_image).is_absolute())
        self.assertEqual(
            (self.root / "artifacts" / persisted.evidence_image).read_bytes(),
            b"local fixture evidence",
        )

    def test_real_mode_blocks_execute_until_submit_enabled(self):
        from weibo_report.weibo_adapter import WeiboAdapter

        adapter = WeiboAdapter(
            profile_dir=self.root / "profile",
            headless=True,
            submit_enabled=False,
        )
        self.start_app(submitter=adapter)
        task = self.confirm(self.import_one())
        status, body = self.post("/api/execute", {"task_id": task["id"]})
        self.assertEqual(status, 409)
        self.assertIn("真实提交未启用", body["detail"])
        self.assertEqual(adapter.call_count, 0)
        self.assertEqual(adapter.click_count, 0)
        self.assertEqual(self.store.get_task(task["id"]).state, "confirmed")
        self.assertEqual(self.request("GET", "/api/health")[1]["mode"], "real")

    def test_non_object_json_bodies_return_400(self):
        self.start_app()
        for endpoint in ("/api/import", "/api/pause"):
            for body in ([], "text", 1):
                with self.subTest(endpoint=endpoint, body=body):
                    status, result = self.post(endpoint, body)
                    self.assertEqual(status, 400, result)
            status, _ = self.post(endpoint, None)
            self.assertEqual(status, 422)

    def test_unknown_requires_review_then_unlock_and_reconfirmation(self):
        self.start_app([
            SubmissionResult("unknown", error_code="no_receipt"),
            SubmissionResult("submitted", receipt_id="MUST-NOT-HAPPEN"),
        ])
        task = self.confirm(self.import_one())
        status, completed = self.post("/api/execute", {"task_id": task["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(completed["state"], "unknown")
        self.assertEqual(self.post("/api/execute", {"task_id": task["id"]})[0], 409)

        unlock = {
            "task_id": task["id"],
            "report_type": task["report_type"],
            "explanation": task["explanation"],
            "evidence": "人工复核后的新证据",
            "reason": "已在本地记录中人工核对",
            "approved": True,
        }
        self.assertEqual(self.post("/api/unlock", unlock)[0], 409)
        status, reviewed = self.post("/api/unknown/review", {
            "task_id": task["id"], "note": "本地回执记录未见结果"
        })
        self.assertEqual(status, 200)
        self.assertIsNotNone(reviewed["unknown_reviewed_at"])

        status, new_task = self.post("/api/unlock", unlock)
        self.assertEqual(status, 200)
        self.assertEqual(new_task["previous_task_id"], task["id"])
        self.assertEqual(new_task["state"], "pending_review")
        self.assertEqual(self.post("/api/execute", {"task_id": new_task["id"]})[0], 409)
        self.assertEqual(self.submitter.calls, 1)


if __name__ == "__main__":
    unittest.main()
