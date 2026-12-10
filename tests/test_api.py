import csv
import json
import os
import sys
import tempfile
import threading
import time
import unittest
import urllib.error
import urllib.request
from io import StringIO
from pathlib import Path
from unittest import mock

import uvicorn

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))
sys.path.insert(0, str(Path(__file__).resolve().parent))

from _ports import free_port  # noqa: E402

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
        self.collector = None
        # Point the app at the temporary directory and keep it off any real
        # endpoint: a developer with data/llm.json would otherwise turn a
        # unit test into live model calls.
        self._env = mock.patch.dict(
            os.environ,
            {
                "WEIBO_REPORT_DATA_DIR": str(self.root / "data"),
                "WEIBO_LLM_DISABLE": "1",
            },
        )
        self._env.start()

    def tearDown(self):
        if self.server is not None:
            self.server.should_exit = True
            self.thread.join(10)
            self.assertFalse(self.thread.is_alive(), "uvicorn did not stop")
        self._env.stop()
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
        port = free_port()
        self.base_url = f"http://127.0.0.1:{port}"
        self.server = uvicorn.Server(uvicorn.Config(
            create_app(self.service, collector=self.collector),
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

    def post_bytes(self, path, payload):
        request = urllib.request.Request(
            self.base_url + path,
            data=payload,
            headers={"Content-Type": "application/octet-stream"},
            method="POST",
        )
        try:
            with urllib.request.urlopen(request, timeout=10) as response:
                return response.status, decode(response.read())
        except urllib.error.HTTPError as error:
            return error.code, decode(error.read())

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

    def test_dismiss_and_reopen_dismissed_via_api(self):
        self.start_app()
        task = self.import_one()
        status, _ = self.post("/api/dismiss", {"task_id": task["id"], "note": ""})
        self.assertEqual(status, 409)
        status, result = self.post(
            "/api/dismiss",
            {"task_id": task["id"], "note": "只是转发媒体新闻，无可投诉内容"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(result["state"], "dismissed")
        self.assertEqual(result["dismiss_reason"], "只是转发媒体新闻，无可投诉内容")
        status, result = self.post(
            "/api/reopen-dismissed",
            {"task_id": task["id"], "note": "重新核对后恢复待审"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(result["state"], "pending_review")
        self.assertIsNone(result["dismiss_reason"])

    def test_dismiss_batch_uses_one_reason_and_skips_what_is_not_pending(self):
        self.start_app()
        first = self.import_one("AbC111")
        second = self.import_one("AbC222")
        # An empty reason is the operator forgetting to say why, and the
        # batch must not turn that into sixty silent call-offs.
        status, refused = self.post(
            "/api/dismiss-batch",
            {"task_ids": [first["id"], second["id"]], "note": "   "},
        )
        self.assertEqual(status, 200)
        self.assertEqual(refused["dismissed"], [])
        self.assertEqual(len(refused["skipped"]), 2)
        status, result = self.post(
            "/api/dismiss-batch",
            {"task_ids": [first["id"], second["id"], 999999], "note": "只是转发媒体新闻"},
        )
        self.assertEqual(status, 200)
        self.assertEqual([entry["id"] for entry in result["dismissed"]], [first["id"], second["id"]])
        self.assertEqual(result["dismissed"][0]["dismiss_reason"], "只是转发媒体新闻")
        self.assertEqual(
            result["skipped"], [{"task_id": 999999, "reason": "task not found: 999999"}]
        )
        status, result = self.post(
            "/api/dismiss-batch",
            {"task_ids": [first["id"]], "note": "重复标记"},
        )
        self.assertEqual(status, 200)
        self.assertEqual(result["dismissed"], [])
        self.assertEqual(len(result["skipped"]), 1)

    def test_archive_terminal_and_unarchive_via_api(self):
        self.start_app(outcomes=[SubmissionResult("submitted", receipt_id="FAKE-001")])
        task = self.import_one("ArchApi1")
        # A live task cannot be folded away before it is decided.
        status, _ = self.post("/api/archive", {"task_id": task["id"], "note": "结清"})
        self.assertEqual(status, 409)
        self.confirm(task)
        status, submitted = self.post("/api/execute", {"task_id": task["id"]})
        self.assertEqual(status, 200)
        self.assertEqual(submitted["state"], "submitted")
        status, archived = self.post("/api/archive", {"task_id": task["id"], "note": "本轮已结清"})
        self.assertEqual(status, 200)
        self.assertEqual(archived["state"], "submitted")
        self.assertTrue(archived["archived_at"])
        status, _ = self.post("/api/archive", {"task_id": task["id"], "note": "重复归档"})
        self.assertEqual(status, 409)
        status, restored = self.post("/api/unarchive", {"task_id": task["id"], "note": "需要复查回执"})
        self.assertEqual(status, 200)
        self.assertEqual(restored["state"], "submitted")
        self.assertIsNone(restored["archived_at"])
        status, state = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIsNone(state["tasks"][0]["archived_at"])

    def test_archive_batch_skips_unknown_and_live_via_api(self):
        self.start_app(outcomes=[SubmissionResult("submitted", receipt_id="FAKE-001")])
        done = self.import_one("ArchBat1")
        self.confirm(done)
        status, _ = self.post("/api/execute", {"task_id": done["id"]})
        self.assertEqual(status, 200)
        live = self.import_one("ArchBat2")
        blank = self.post("/api/archive-batch", {"task_ids": [done["id"]], "note": "   "})
        self.assertEqual(blank[0], 200)
        self.assertEqual(blank[1]["archived"], [])
        self.assertEqual(len(blank[1]["skipped"]), 1)
        status, result = self.post(
            "/api/archive-batch",
            {"task_ids": [done["id"], live["id"], 999999], "note": "本轮结清"},
        )
        self.assertEqual(status, 200)
        self.assertEqual([row["id"] for row in result["archived"]], [done["id"]])
        self.assertTrue(result["archived"][0]["archived_at"])
        self.assertEqual(
            {row["task_id"]: row["reason"] for row in result["skipped"]},
            {live["id"]: "not_terminal", 999999: "not_found"},
        )
        self.assertIsNone(self.store.get_task(live["id"]).archived_at)

    def test_login_session_register_switch_and_recollect_via_api(self):
        from weibo_report.collector import CollectedPost
        from weibo_report.weibo_adapter import WeiboAdapter

        class StubCollector:
            def __init__(self):
                self.profile_dir = None
                self.cookies_path = None
                self.seen = []

            async def collect(self, account, **kwargs):
                self.seen.append((account, str(self.profile_dir), str(self.cookies_path)))
                return [CollectedPost(
                    "https://weibo.com/5890077522/ReLog0001",
                    "ReLog0001",
                    "2026-12-01T10:00:00+08:00",
                    "刷单兼职日结，加微信领任务",
                    None,
                    "5890077522",
                )]

            async def close(self):
                return None

        adapter = WeiboAdapter(
            profile_dir=self.root / "data" / "chromium-profile",
            cookies_path=self.root / "data" / "session" / "weibo-cookies.json",
            headless=True,
            submit_enabled=False,
        )
        self.collector = StubCollector()
        # The injected stub still needs the file paths the switch rebinds.
        self.collector.profile_dir = self.root / "data" / "collector-profile"
        self.collector.cookies_path = self.root / "data" / "session" / "weibo-cookies.json"
        self.start_app(submitter=adapter)

        status, state = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertEqual(state["active_login_session"]["key"], "default")
        self.assertEqual([s["key"] for s in state["login_sessions"]], ["default"])

        status, result = self.post("/api/collect", {"account": "5890077522", "days": 90})
        self.assertEqual(status, 200, result)
        self.assertEqual(len(result["tasks"]), 1)

        status, registered = self.post("/api/login-sessions", {
            "key": "work", "label": "工作号"
        })
        self.assertEqual(status, 200, registered)
        self.assertEqual(registered["key"], "work")
        status, _ = self.post("/api/login-sessions", {"key": "Bad Key", "label": "x"})
        self.assertEqual(status, 409)
        status, _ = self.post("/api/login-session-switch", {
            "login_session_id": registered["id"], "note": "  "
        })
        self.assertEqual(status, 409)

        status, switched = self.post("/api/login-session-switch", {
            "login_session_id": registered["id"], "note": "换到工作号重抓"
        })
        self.assertEqual(status, 200, switched)
        self.assertEqual(switched["active_login_session"]["key"], "work")
        self.assertIn("work", str(adapter.profile_dir))
        self.assertIn("weibo-cookies-work.json", str(adapter.cookies_path))
        self.assertIn("collector-profile-work", str(self.collector.profile_dir))

        status, recaptured = self.post("/api/collect", {"account": "5890077522", "days": 90})
        self.assertEqual(status, 200, recaptured)
        self.assertEqual(len(recaptured["tasks"]), 1)
        self.assertEqual(recaptured["tasks"][0]["id"], result["tasks"][0]["id"])
        self.assertEqual(self.collector.seen[-1][0], "5890077522")
        self.assertIn("collector-profile-work", self.collector.seen[-1][1])
        self.assertIn("weibo-cookies-work.json", self.collector.seen[-1][2])

        self.confirm(result["tasks"][0])
        status, _ = self.post("/api/login-session-switch", {
            "login_session_id": 1, "note": "回默认号"
        })
        self.assertEqual(status, 409)
        self.assertEqual(self.store.active_login_session()["key"], "work")

    def test_state_lists_targets_and_collected_tasks_carry_target_id(self):
        self.start_app()
        status, state = self.request("GET", "/api/state")
        self.assertEqual(status, 200)
        self.assertIn("targets", state)
        manual = self.import_one()
        self.assertEqual(manual["target_id"], 1)
        collected = self.store.import_collected(
            "https://weibo.com/5890077522/TgtAbc12",
            source_uid="5890077522",
            source_text="测试正文",
        )
        self.assertEqual(collected.source_uid, "5890077522")
        self.assertNotEqual(collected.target_id, 1)
        status, state = self.request("GET", "/api/state")
        by_uid = {t["uid"]: t for t in state["targets"]}
        self.assertIn("5890077522", by_uid)
        self.assertEqual(by_uid["5890077522"]["task_count"], 1)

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
            "/api/unknown/review", "/api/unlock", "/api/dismiss", "/api/reopen-dismissed",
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

    def test_collect_requires_a_real_collector(self):
        self.start_app()
        status, body = self.post("/api/collect", {"account": "5890077522"})
        self.assertEqual(status, 409)
        self.assertIn("WEIBO_MODE=real", body["detail"])

    def test_collect_rejects_bad_account_and_day_count(self):
        class StubCollector:
            async def collect(self, account, **kwargs):
                return []

            async def close(self):
                return None

        self.collector = StubCollector()
        self.start_app()
        for body in (
            {"account": ""},
            {"account": "https://example.com/u/1"},
            {"account": "5890077522", "days": 0},
            {"account": "5890077522", "days": "90"},
            {"account": "5890077522", "days": 400},
        ):
            with self.subTest(body=body):
                status, _ = self.post("/api/collect", body)
                self.assertEqual(status, 409)

    def test_collect_queues_posts_and_run_submits_them_one_by_one(self):
        from weibo_report.collector import CollectedPost

        class StubCollector:
            async def collect(self, account, **kwargs):
                return [
                    CollectedPost(
                        "https://weibo.com/5890077522/RuJDgqAIR",
                        "RuJDgqAIR",
                        "2026-12-01T10:00:00+08:00",
                        "刷单兼职日结，加微信领任务",
                        None,
                        "5890077522",
                    ),
                    CollectedPost(
                        "https://weibo.com/5890077522/RuR8hmRNM",
                        "RuR8hmRNM",
                        "2026-12-02T10:00:00+08:00",
                        "网传某地发生大事，紧急扩散",
                        None,
                        "5890077522",
                    ),
                ]

            async def close(self):
                return None

        self.collector = StubCollector()
        self.start_app([
            SubmissionResult("submitted", receipt_id="COLLECT-1"),
            SubmissionResult("submitted", receipt_id="COLLECT-2"),
        ])
        status, result = self.post("/api/collect", {"account": "5890077522", "days": 90})
        self.assertEqual(status, 200, result)
        self.assertEqual(len(result["tasks"]), 2)
        self.assertEqual(result["tasks"][0]["report_type"], "诈骗信息/兼职诈骗")
        self.assertEqual(result["tasks"][0]["source_uid"], "5890077522")
        self.assertEqual(result["tasks"][1]["report_type"], "不实信息/造谣传谣")

        for task in result["tasks"]:
            self.confirm(task)

        status, run = self.post("/api/run", {"limit": 10})
        self.assertEqual(status, 200, run)
        self.assertEqual([task["state"] for task in run["tasks"]], ["submitted", "submitted"])
        self.assertEqual(self.submitter.calls, 2)

    def test_run_validates_limit_and_rejects_bad_values(self):
        self.start_app()
        # An omitted limit is the documented default, so only explicit bad
        # values are rejected.
        status, body = self.post("/api/run", {})
        self.assertEqual(status, 200)
        self.assertEqual(body["tasks"], [])
        for body in ({"limit": 0}, {"limit": 201}, {"limit": "10"}, {"limit": True}):
            with self.subTest(body=body):
                status, _ = self.post("/api/run", body)
                self.assertEqual(status, 409)

    def test_confirm_batch_confirms_only_complete_pending_tasks(self):
        self.start_app()
        first = self.import_one("AbC123")
        second = self.import_one("Def456")
        self.post("/api/material", {
            "task_id": first["id"],
            "report_type": "不实信息/其他不实信息",
            "explanation": "批量确认说明",
            "evidence": "https://weibo.com/123/AbC123",
        })

        status, result = self.post("/api/confirm-batch", {
            "task_ids": [first["id"], second["id"]],
        })
        self.assertEqual(status, 200, result)
        self.assertEqual([task["id"] for task in result["confirmed"]], [first["id"]])
        self.assertEqual(result["skipped"], [{"task_id": second["id"], "reason": "material_incomplete"}])
        self.assertEqual(self.store.get_task(first["id"]).state, "confirmed")
        self.assertEqual(self.store.get_task(second["id"]).state, "pending_review")

    def test_confirm_batch_rejects_bad_id_lists(self):
        self.start_app()
        for body in ({}, {"task_ids": []}, {"task_ids": "1"}, {"task_ids": [0]}, {"task_ids": [True]}):
            with self.subTest(body=body):
                status, _ = self.post("/api/confirm-batch", body)
                self.assertEqual(status, 409)

    def test_confirm_batch_skips_an_unknown_id_instead_of_failing(self):
        self.start_app()
        first = self.import_one("AbC123")
        self.post("/api/material", {
            "task_id": first["id"],
            "report_type": "不实信息/其他不实信息",
            "explanation": "批量确认说明",
            "evidence": "https://weibo.com/123/AbC123",
        })

        status, result = self.post("/api/confirm-batch", {
            "task_ids": [first["id"], 999999],
        })
        self.assertEqual(status, 200, result)
        self.assertEqual([task["id"] for task in result["confirmed"]], [first["id"]])
        self.assertEqual(result["skipped"], [{"task_id": 999999, "reason": "not_found"}])
        self.assertEqual(self.store.get_task(first["id"]).state, "confirmed")

    def test_collect_records_the_rule_and_keywords_that_matched(self):
        from weibo_report.collector import CollectedPost

        class StubCollector:
            coverage_note = ""

            async def collect(self, account, **kwargs):
                return [
                    CollectedPost(
                        "https://weibo.com/5890077522/RuJDgqAIR",
                        "RuJDgqAIR",
                        "2026-12-01T10:00:00+08:00",
                        "刷单兼职日结，加微信领任务",
                        None,
                        "5890077522",
                    )
                ]

            async def close(self):
                return None

        self.collector = StubCollector()
        self.start_app()
        status, result = self.post("/api/collect", {"account": "5890077522", "days": 90})
        self.assertEqual(status, 200, result)
        notes = result["tasks"][0]["proposal_notes"]
        self.assertIn("规则=fraud-parttime", notes)
        self.assertIn("命中=刷单", notes)

    def test_collect_reports_a_partially_covered_window(self):
        from weibo_report.collector import CollectedPost

        class StubCollector:
            coverage_note = "已达到最大滚动次数（40），抓取窗口未覆盖完整"

            async def collect(self, account, **kwargs):
                return []

            async def close(self):
                return None

        self.collector = StubCollector()
        self.start_app()
        status, result = self.post("/api/collect", {"account": "5890077522", "days": 90})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["tasks"], [])
        self.assertIn("未覆盖完整", result["coverage_note"])

    def test_a_broken_rules_file_is_reported_not_crashed(self):
        rules = self.root / "rules.json"
        rules.write_text("{not json", encoding="utf-8")
        os.environ["WEIBO_RULES_PATH"] = str(rules)
        try:
            from weibo_report.collector import CollectedPost

            class StubCollector:
                async def collect(self, account, **kwargs):
                    return []

                async def close(self):
                    return None

            self.collector = StubCollector()
            self.start_app()
            status, result = self.post("/api/collect", {"account": "5890077522"})
            self.assertEqual(status, 409, result)
            self.assertIn("规则文件无法解析", result["detail"])
        finally:
            os.environ.pop("WEIBO_RULES_PATH", None)

    def test_a_scalar_rules_file_still_lets_the_app_start(self):
        # A rules file holding a bare string, number or null used to make
        # create_app raise before the server could start; it is a
        # configuration error, so the app must come up and report it.
        rules = self.root / "rules.json"
        rules.write_text('"oops"', encoding="utf-8")
        os.environ["WEIBO_RULES_PATH"] = str(rules)
        try:
            from weibo_report.collector import CollectedPost  # noqa: F401

            class StubCollector:
                async def collect(self, account, **kwargs):
                    return []

                async def close(self):
                    return None

            self.collector = StubCollector()
            self.start_app()
            status, result = self.post("/api/collect", {"account": "5890077522"})
            self.assertEqual(status, 409, result)
            self.assertIn("规则文件无法解析", result["detail"])
            status, state = self.request("GET", "/api/state")
            self.assertEqual(status, 200, state)
            self.assertEqual(state["tasks"], [])
        finally:
            os.environ.pop("WEIBO_RULES_PATH", None)

    def test_confirm_batch_leaves_default_proposals_for_manual_review(self):
        from weibo_report.collector import CollectedPost

        class StubCollector:
            coverage_note = ""

            async def collect(self, account, **kwargs):
                return [
                    CollectedPost(
                        "https://weibo.com/5890077522/RuJDgqAIR",
                        "RuJDgqAIR",
                        "2026-12-01T10:00:00+08:00",
                        "刷单兼职日结，加微信领任务",
                        None,
                        "5890077522",
                    ),
                    CollectedPost(
                        "https://weibo.com/5890077522/RuR8hmRNM",
                        "RuR8hmRNM",
                        "2026-12-02T10:00:00+08:00",
                        "今天天气不错，出门走走",
                        None,
                        "5890077522",
                    ),
                ]

            async def close(self):
                return None

        self.collector = StubCollector()
        self.start_app()
        status, result = self.post("/api/collect", {
            "account": "5890077522",
            "default_type": "违规营销/标题党、带节奏",
        })
        self.assertEqual(status, 200, result)
        matched, fallback = result["tasks"]
        self.assertEqual(matched["proposal_confidence"], "high")
        self.assertEqual(fallback["proposal_confidence"], "default")

        status, batch = self.post("/api/confirm-batch", {
            "task_ids": [matched["id"], fallback["id"]],
        })
        self.assertEqual(status, 200, batch)
        self.assertEqual([task["id"] for task in batch["confirmed"]], [matched["id"]])
        self.assertEqual(
            batch["skipped"],
            [{"task_id": fallback["id"], "reason": "default_proposal"}],
        )
        self.assertEqual(self.store.get_task(fallback["id"]).state, "pending_review")

        # The operator can still confirm it after reading the fallback reason.
        status, saved = self.post("/api/material", {
            "task_id": fallback["id"],
            "report_type": "违规营销/标题党、带节奏",
            "explanation": "人工核对后的说明",
            "evidence": "https://weibo.com/5890077522/RuR8hmRNM",
        })
        self.assertEqual(status, 200, saved)
        status, confirmed = self.post("/api/confirm", {
            "task_id": fallback["id"],
            "expected_material_hash": saved["material_hash"],
        })
        self.assertEqual(status, 200, confirmed)
        self.assertEqual(confirmed["state"], "confirmed")

    def test_collect_reports_a_navigation_that_left_weibo(self):
        from weibo_report.core import DomainError

        class StubCollector:
            coverage_note = ""

            async def collect(self, account, **kwargs):
                raise DomainError("抓取被导航到非微博站点（passport.weibo.com），已停止")

            async def close(self):
                return None

        self.collector = StubCollector()
        self.start_app()
        status, result = self.post("/api/collect", {"account": "5890077522"})
        self.assertEqual(status, 409, result)
        self.assertIn("passport.weibo.com", result["detail"])
        self.assertEqual(self.store.list_tasks(), [])

    def test_confirm_batch_reports_a_type_that_needs_an_image(self):
        rules = self.root / "rules.json"
        rules.write_text(
            json.dumps(
                [
                    {
                        "key": "porn-vulgar",
                        "report_type": "色情低俗/低俗信息",
                        "keywords": ["低俗"],
                        "explanation": "说明",
                        "image_evidence": True,
                    }
                ],
                ensure_ascii=False,
            ),
            encoding="utf-8",
        )
        os.environ["WEIBO_RULES_PATH"] = str(rules)
        try:
            self.start_app()
            task = self.import_one("AbC123")
            self.post("/api/material", {
                "task_id": task["id"],
                "report_type": "色情低俗/低俗信息",
                "explanation": "说明",
                "evidence": "https://weibo.com/123/AbC123",
            })

            status, result = self.post("/api/confirm-batch", {"task_ids": [task["id"]]})
            self.assertEqual(status, 200, result)
            self.assertEqual(result["confirmed"], [])
            self.assertEqual(
                result["skipped"],
                [{"task_id": task["id"], "reason": "image_evidence_required"}],
            )
            self.assertEqual(self.store.get_task(task["id"]).state, "pending_review")

            # The single confirm path refuses it for the same reason.
            saved = self.store.get_task(task["id"])
            status, body = self.post("/api/confirm", {
                "task_id": task["id"],
                "expected_material_hash": saved.material_hash,
            })
            self.assertEqual(status, 409, body)
            self.assertIn("证据图片", body["detail"])

            image = self.root / "shot.png"
            image.write_bytes(b"local fixture image")
            self.post("/api/material", {
                "task_id": task["id"],
                "report_type": "色情低俗/低俗信息",
                "explanation": "说明",
                "evidence": str(image),
            })
            saved = self.store.get_task(task["id"])
            status, confirmed = self.post("/api/confirm", {
                "task_id": task["id"],
                "expected_material_hash": saved.material_hash,
            })
            self.assertEqual(status, 200, confirmed)
            self.assertEqual(confirmed["state"], "confirmed")
        finally:
            os.environ.pop("WEIBO_RULES_PATH", None)

    def test_a_picked_image_lands_in_the_artifact_store(self):
        self.start_app()
        payload = b"\x89PNG\r\n\x1a\n fixture bytes"
        status, result = self.post_bytes("/api/evidence-file?name=%E6%88%AA%E5%9B%BE.PNG", payload)
        self.assertEqual(status, 200, result)
        saved = Path(result["evidence"])
        self.assertTrue(saved.is_file())
        self.assertEqual(saved.read_bytes(), payload)
        self.assertEqual(saved.parent, self.root / "artifacts" / "evidence")

    def test_a_picked_file_that_is_not_an_image_is_refused(self):
        self.start_app()
        status, result = self.post_bytes("/api/evidence-file?name=notes.txt", b"text")
        self.assertEqual(status, 409, result)
        self.assertIn("png", result["detail"])

    def test_an_empty_upload_is_refused(self):
        self.start_app()
        status, result = self.post_bytes("/api/evidence-file?name=shot.png", b"")
        self.assertEqual(status, 409, result)
        self.assertIn("为空", result["detail"])

    def test_the_uploaded_image_satisfies_the_image_evidence_gate(self):
        self.start_app()
        self.service.image_evidence_types = frozenset({"色情低俗/低俗信息"})
        task = self.import_one()
        status, uploaded = self.post_bytes("/api/evidence-file?name=shot.png", b"\x89PNG fixture")
        self.assertEqual(status, 200, uploaded)
        status, saved = self.post("/api/material", {
            "task_id": task["id"],
            "report_type": "色情低俗/低俗信息",
            "explanation": "说明",
            "evidence": uploaded["evidence"],
        })
        self.assertEqual(status, 200, saved)
        status, confirmed = self.post("/api/confirm", {
            "task_id": task["id"],
            "expected_material_hash": saved["material_hash"],
        })
        self.assertEqual(status, 200, confirmed)
        self.assertEqual(confirmed["state"], "confirmed")

    def test_collect_reports_the_drafting_engine(self):
        from weibo_report.collector import CollectedPost

        class StubCollector:
            coverage_note = ""

            async def collect(self, account, **kwargs):
                return [
                    CollectedPost(
                        "https://weibo.com/5890077522/RuJDgqAIR",
                        "RuJDgqAIR",
                        "2026-12-01T10:00:00+08:00",
                        "刷单兼职日结，加微信领任务",
                        None,
                        "5890077522",
                    )
                ]

            async def close(self):
                return None

        self.collector = StubCollector()
        with mock.patch.dict(os.environ, {"WEIBO_LLM_DISABLE": "1"}):
            self.start_app()
            status, result = self.post("/api/collect", {"account": "5890077522", "days": 90})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["drafter"]["engine"], "keyword")
        self.assertEqual(result["tasks"][0]["report_type"], "诈骗信息/兼职诈骗")

    def collect_with_model(self, base_url):
        from weibo_report.collector import CollectedPost

        class StubCollector:
            coverage_note = ""

            async def collect(self, account, **kwargs):
                return [
                    CollectedPost(
                        "https://weibo.com/5890077522/RuJDgqAIR",
                        "RuJDgqAIR",
                        "2026-12-01T10:00:00+08:00",
                        "刷单兼职日结，加微信领任务",
                        None,
                        "5890077522",
                    )
                ]

            async def close(self):
                return None

        self.collector = StubCollector()
        env = {
            "WEIBO_LLM_BASE_URL": base_url,
            "WEIBO_LLM_API_KEY": "sk-test-key",
            "WEIBO_LLM_MODEL": "stub-model",
            "WEIBO_LLM_TIMEOUT": "5",
        }
        with mock.patch.dict(os.environ, env):
            os.environ.pop("WEIBO_LLM_DISABLE", None)
            self.start_app()
            return self.post("/api/collect", {"account": "5890077522", "days": 90})

    def test_a_configured_model_drafts_the_reason(self):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        draft = json.dumps({
            "report_type": "诈骗信息/兼职诈骗",
            "quote": "刷单兼职日结",
            "explanation": "疑似兼职诈骗，请站方核实处理。",
            "confidence": "high",
        }, ensure_ascii=False)
        body = json.dumps({"choices": [{"message": {"content": draft}}]}).encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return None

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        base_url = "http://127.0.0.1:{0}/v1".format(server.server_address[1])

        status, result = self.collect_with_model(base_url)
        self.assertEqual(status, 200, result)
        self.assertEqual(result["drafter"]["engine"], "llm")
        self.assertEqual(result["drafter"]["drafted"], 1)
        self.assertEqual(result["drafter"]["fallback"], 0)
        task = result["tasks"][0]
        self.assertEqual(task["report_type"], "诈骗信息/兼职诈骗")
        self.assertIn("规则=llm:stub-model", task["proposal_notes"])
        self.assertIn("命中=刷单兼职日结", task["proposal_notes"])

    def test_an_unreachable_model_falls_back_to_the_keywords(self):
        status, result = self.collect_with_model(
            "http://127.0.0.1:{0}/v1".format(free_port())
        )
        self.assertEqual(status, 200, result)
        self.assertEqual(result["drafter"]["engine"], "llm")
        self.assertEqual(result["drafter"]["fallback"], 1)
        task = result["tasks"][0]
        self.assertEqual(task["report_type"], "诈骗信息/兼职诈骗")
        self.assertIn("规则=fraud-parttime", task["proposal_notes"])
        self.assertIn("已回退关键词规则", task["proposal_notes"])

    def test_a_broken_model_config_is_reported_not_crashed(self):
        class StubCollector:
            coverage_note = ""

            async def collect(self, account, **kwargs):
                return []

            async def close(self):
                return None

        broken = self.root / "llm.json"
        broken.write_text("{not json", encoding="utf-8")
        self.collector = StubCollector()
        self.start_app()
        with mock.patch.dict(os.environ, {"WEIBO_LLM_CONFIG": str(broken)}):
            status, result = self.post("/api/collect", {"account": "5890077522", "days": 90})
        self.assertEqual(status, 409, result)
        self.assertIn("模型配置无法解析", result["detail"])

    def stub_model(self, report_type, quote):
        from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

        draft = json.dumps({
            "report_type": report_type,
            "quote": quote,
            "explanation": "疑似违规，请站方核实处理。",
            "confidence": "medium",
        }, ensure_ascii=False)
        body = json.dumps({"choices": [{"message": {"content": draft}}]}).encode("utf-8")

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                self.rfile.read(int(self.headers.get("Content-Length", 0) or 0))
                self.send_response(200)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.end_headers()
                self.wfile.write(body)

            def log_message(self, *args):
                return None

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        threading.Thread(target=server.serve_forever, daemon=True).start()
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        return "http://127.0.0.1:{0}/v1".format(server.server_address[1])

    def collect_plain_post(self):
        from weibo_report.collector import CollectedPost

        class StubCollector:
            coverage_note = ""

            async def collect(self, account, **kwargs):
                return [
                    CollectedPost(
                        "https://weibo.com/5890077522/RuR8hmRNM",
                        "RuR8hmRNM",
                        "2026-12-02T10:00:00+08:00",
                        "今天食堂的番茄炒蛋有点咸",
                        None,
                        "5890077522",
                    )
                ]

            async def close(self):
                return None

        self.collector = StubCollector()
        self.start_app()
        status, result = self.post("/api/collect", {"account": "5890077522"})
        self.assertEqual(status, 200, result)
        return result["tasks"][0]

    def enable_model(self, base_url):
        return mock.patch.dict(os.environ, {
            "WEIBO_LLM_BASE_URL": base_url,
            "WEIBO_LLM_API_KEY": "sk-test-key",
            "WEIBO_LLM_MODEL": "stub-model",
            "WEIBO_LLM_TIMEOUT": "5",
        })

    def test_redraft_asks_the_model_again_for_a_blank_proposal(self):
        task = self.collect_plain_post()
        self.assertEqual(task["report_type"], "")
        base_url = self.stub_model("违规营销/标题党、带节奏", "番茄炒蛋")
        with self.enable_model(base_url):
            os.environ.pop("WEIBO_LLM_DISABLE", None)
            status, result = self.post("/api/redraft", {"task_ids": [task["id"]]})
        self.assertEqual(status, 200, result)
        self.assertEqual(len(result["redrafted"]), 1)
        redone = result["redrafted"][0]
        self.assertEqual(redone["report_type"], "违规营销/标题党、带节奏")
        self.assertEqual(redone["state"], "pending_review")
        self.assertIn("规则=llm:stub-model", redone["proposal_notes"])
        self.assertIn("命中=番茄炒蛋", redone["proposal_notes"])
        self.assertEqual(redone["evidence"], task["evidence"])

    def test_redraft_leaves_a_task_a_human_already_edited(self):
        task = self.collect_plain_post()
        status, saved = self.post("/api/material", {
            "task_id": task["id"],
            "report_type": "人身攻击/侮辱谩骂",
            "explanation": "我人工写的说明",
            "evidence": task["evidence"],
        })
        self.assertEqual(status, 200, saved)
        base_url = self.stub_model("违规营销/标题党、带节奏", "番茄炒蛋")
        with self.enable_model(base_url):
            os.environ.pop("WEIBO_LLM_DISABLE", None)
            status, result = self.post("/api/redraft", {"task_ids": [task["id"]]})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["redrafted"], [])
        self.assertEqual(result["skipped"][0]["reason"], "edited_by_operator")

    def test_redraft_skips_confirmed_tasks_and_unknown_ids(self):
        task = self.collect_plain_post()
        status, saved = self.post("/api/material", {
            "task_id": task["id"],
            "report_type": "违规营销/标题党、带节奏",
            "explanation": "说明",
            "evidence": task["evidence"],
        })
        self.assertEqual(status, 200, saved)
        status, confirmed = self.post("/api/confirm", {
            "task_id": task["id"],
            "expected_material_hash": saved["material_hash"],
        })
        self.assertEqual(status, 200, confirmed)
        status, result = self.post("/api/redraft", {"task_ids": [task["id"], 999999]})
        self.assertEqual(status, 200, result)
        self.assertEqual(result["redrafted"], [])
        reasons = [row["reason"] for row in result["skipped"]]
        self.assertEqual(reasons, ["confirmed", "not_found"])

    def test_redraft_rejects_bad_id_lists(self):
        self.start_app()
        for body in ({}, {"task_ids": []}, {"task_ids": "1"}, {"task_ids": [0]}, {"task_ids": [True]}):
            status, result = self.post("/api/redraft", body)
            self.assertEqual(status, 409, body)

    def test_a_pre_click_failure_can_be_returned_to_review(self):
        self.start_app([
            SubmissionResult("failed", error_code="pre_submit_error")
        ])
        task = self.confirm(self.import_one())
        status, failed = self.post("/api/execute", {"task_id": task["id"]})
        self.assertEqual(status, 200, failed)
        self.assertEqual(failed["state"], "failed")

        status, reopened = self.post("/api/reopen", {
            "task_id": task["id"],
            "note": "换浏览器后重试",
        })
        self.assertEqual(status, 200, reopened)
        self.assertEqual(reopened["state"], "pending_review")
        self.assertIsNone(reopened["error_code"])
        # It is a review task again: it needs a fresh confirmation.
        self.assertIsNone(self.store.next_confirmed())

    def test_reopen_refuses_a_task_that_was_never_failed(self):
        self.start_app()
        task = self.import_one()
        status, result = self.post("/api/reopen", {"task_id": task["id"]})
        self.assertEqual(status, 409, result)

if __name__ == "__main__":
    unittest.main()


class ManualReviewBatchTest(unittest.TestCase):
    def setUp(self):
        self.test_case = ApiTest()
        self.test_case.setUp()

    def tearDown(self):
        self.test_case.tearDown()

    def test_confirm_batch_skips_manual_review_posts(self):
        self.test_case.start_app()
        task = self.test_case.import_one("Ocr123")
        self.test_case.post("/api/material", {
            "task_id": task["id"],
            "report_type": "诈骗信息/兼职诈骗",
            "explanation": "说明",
            "evidence": "C:/tmp/evidence/collected-Ocr123-1.jpg",
        })
        payload = self.test_case.store.get_task(task["id"])
        self.test_case.store.update_proposal(
            task["id"],
            report_type=payload.report_type,
            explanation=payload.explanation,
            proposal_confidence="low",
            proposal_notes="待看图：OCR 未通过双证门槛，请看图核对命中词",
        )
        status, result = self.test_case.post("/api/confirm-batch", {
            "task_ids": [task["id"]],
        })
        self.assertEqual(status, 200, result)
        self.assertEqual(result["confirmed"], [])
        self.assertEqual(
            result["skipped"],
            [{"task_id": task["id"], "reason": "needs_manual_review"}],
        )
        self.assertEqual(self.test_case.store.get_task(task["id"]).state, "pending_review")
    def test_collected_image_serves_the_fetched_picture_only_inside_artifacts(self):
        self.test_case.start_app()
        folder = self.test_case.root / 'artifacts' / 'evidence'
        folder.mkdir(parents=True, exist_ok=True)
        picture = folder / 'collected-OcrImg1-1.jpg'
        payload = b'\xff\xd8\xff\xe0' + b'x' * 100
        picture.write_bytes(payload)
        task = self.test_case.store.import_collected(
            'https://weibo.com/123/OcrImg1',
            report_type='诈骗信息/兼职诈骗',
            explanation='说明',
            evidence=str(picture),
            source_text='看图',
            proposal_confidence='low',
            proposal_notes='待看图：OCR 未通过双证门槛，请看图核对命中词',
        )
        raw = urllib.request.urlopen(f'{self.test_case.base_url}/api/collected-image/{task.id}')
        self.assertEqual(raw.status, 200)
        self.assertEqual(raw.headers.get_content_type(), 'image/jpeg')
        self.assertEqual(raw.read(), payload)
        link_task = self.test_case.store.import_collected(
            'https://weibo.com/123/OcrImg2',
            report_type='诈骗信息/兼职诈骗',
            explanation='说明',
            evidence='https://weibo.com/123/OcrImg2',
            source_text='看图',
            proposal_confidence='low',
            proposal_notes='待看图：OCR 未通过双证门槛，请看图核对命中词',
        )
        status, _ = self.test_case.request('GET', f'/api/collected-image/{link_task.id}')
        self.assertEqual(status, 404)


class ExportSnapshotTest(unittest.TestCase):
    def setUp(self):
        self.test_case = ApiTest()
        self.test_case.setUp()

    def tearDown(self):
        self.test_case.tearDown()

    def test_export_json_and_csv_match_the_ledger(self):
        self.test_case.start_app()
        task = self.test_case.import_one("ExpJob1")
        self.assertEqual(
            self.test_case.post(
                "/api/material",
                {
                    "task_id": task["id"],
                    "report_type": "不实信息/造谣传谣",
                    "explanation": "说明含\"引号\"与\n换行",
                    "evidence": "https://example.invalid/evidence?a=1,b=2",
                },
            )[0],
            200,
        )
        status, snapshot = self.test_case.request("GET", "/api/export.json")
        self.assertEqual(status, 200)
        self.assertEqual(snapshot["schema_version"], 6)
        self.assertEqual(len(snapshot["tasks"]), 1)
        self.assertEqual(snapshot["login_sessions"][0]["key"], "default")
        self.assertIn("archived_at", snapshot["tasks"][0])
        self.assertEqual(snapshot["tasks"][0]["explanation"], '说明含\"引号\"与\n换行')
        self.assertGreaterEqual(len(snapshot["task_events"]), 2)
        self.assertEqual(snapshot["submission_attempts"], [])
        self.assertIn("paused", snapshot["queue"])
        status, payload = self.test_case.request("GET", "/api/export.csv")
        self.assertEqual(status, 200)
        rows = list(csv.reader(StringIO(payload["csv"])))
        self.assertEqual(rows[0][0], "id")
        self.assertEqual(len(rows), 2)
        self.assertEqual(rows[1][5], '说明含"引号"与\n换行')
        self.assertEqual(rows[1][6], "https://example.invalid/evidence?a=1,b=2")

    def test_export_empty_ledger(self):
        self.test_case.start_app()
        status, snapshot = self.test_case.request("GET", "/api/export.json")
        self.assertEqual(status, 200)
        self.assertEqual(snapshot["tasks"], [])
        self.assertTrue(all(e["event_type"].startswith("queue_") for e in snapshot["task_events"]))
        self.assertEqual(snapshot["submission_attempts"], [])
        self.assertEqual(snapshot["schema_version"], 6)
        status, payload = self.test_case.request("GET", "/api/export.csv")
        self.assertEqual(status, 200)
        self.assertEqual(payload["csv"].splitlines()[0][:2], "id")
        self.assertIn("archived_at", payload["csv"].splitlines()[0])
