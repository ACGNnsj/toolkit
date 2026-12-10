import asyncio
import sys
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report.collector import CollectedPost
from weibo_report.core import (
    DailyLimitReached,
    QueuePaused,
    ReportService,
    SQLiteStore,
    SubmissionResult,
)
from weibo_report.ocr import OcrBox
from weibo_report.planner import propose


class FakeClock:
    def __init__(self):
        self.value = datetime(2026, 12, 7, 4, 0, tzinfo=timezone.utc)

    def __call__(self):
        return self.value

    def advance(self, seconds):
        self.value += timedelta(seconds=seconds)


class FakeSubmitter:
    def __init__(self, outcomes):
        self.outcomes = list(outcomes)
        self.calls = 0

    async def submit(self, task, artifact_dir, on_click):
        self.calls += 1
        outcome = self.outcomes.pop(0) if self.outcomes else SubmissionResult("submitted")
        if outcome.outcome in {"submitted", "unknown"}:
            on_click()
        return outcome


class FakeCollector:
    def __init__(self, posts):
        self.posts = list(posts)
        self.requests = []

    async def collect(self, account, *, days=90, now=None, max_scrolls=40):
        self.requests.append({"account": account, "days": days})
        return list(self.posts)


class CollectAccountTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)
        self.clock = FakeClock()
        self.sleeps = []

        async def fake_sleep(seconds):
            self.sleeps.append(seconds)
            self.clock.advance(seconds)

        self.fake_sleep = fake_sleep

    def tearDown(self):
        self.temp.cleanup()

    def make_service(self, outcomes=()):
        submitter = FakeSubmitter(outcomes)
        store = SQLiteStore(
            self.root / "report.sqlite3", clock=lambda: self.clock().isoformat()
        )
        service = ReportService(
            store,
            submitter,
            artifact_dir=self.root / "artifacts",
            clock=self.clock,
            sleep=self.fake_sleep,
        )
        store.set_paused(False)
        return service, store, submitter

    def post(self, status_id, text, published_at="2026-12-01T10:00:00+08:00", repost_of=None, pics=()):
        return CollectedPost(
            url="https://weibo.com/5890077522/{0}".format(status_id),
            status_id=status_id,
            published_at=published_at,
            text=text,
            repost_of=repost_of,
            author_uid="5890077522",
            pics=pics,
        )

    def test_pic_post_downloads_fetched_image_and_uses_it_as_evidence(self):
        service, store, _ = self.make_service()

        def fetch(url):
            return b"\xff\xd8\xff\xe0" + b"x" * 100

        def runner(image_path, *, python, version, timeout):
            return {
                "boxes": [{"text": "刷单兼职日结", "score": 0.86}],
                "windows_lines": ["刷单兼职日结"],
                "min_score": 0.86,
                "n_boxes": 1,
            }

        post = self.post(
            "PicAbc123",
            "看图",
            pics=("https://wx1.sinaimg.cn/large/abc.jpg",),
        )
        tasks = asyncio.run(
            service.collect_account(
                "5890077522",
                collector=FakeCollector([post]),
                planner_propose=lambda text, repost_of=None: propose(text, repost_of=repost_of),
                ocr_runner=runner,
                evidence_fetch=fetch,
            )
        )
        self.assertEqual(len(tasks), 1)
        task = tasks[0]
        self.assertEqual(task.state, "pending_review")
        self.assertEqual(task.report_type, "诈骗信息/兼职诈骗")
        self.assertIn("来源=OCR", task.proposal_notes or "")
        self.assertIn("collected-PicAbc123-", task.evidence)
        self.assertTrue(Path(task.evidence).is_file())
        self.assertNotIn("待看图", task.proposal_notes or "")

    def test_pic_post_without_ocr_hit_keeps_link_evidence_and_marks_review(self):
        service, store, _ = self.make_service()

        def fetch(url):
            return b"\xff\xd8\xff\xe0" + b"x" * 100

        def runner(image_path, *, python, version, timeout):
            return {
                "boxes": [{"text": "今天天气不错", "score": 0.9}],
                "windows_lines": ["今天天气不错"],
                "min_score": 0.9,
                "n_boxes": 1,
            }

        post = self.post(
            "PicDef456",
            "刷单兼职日结，加微信领任务",
            pics=("https://wx1.sinaimg.cn/large/abc.jpg",),
        )
        tasks = asyncio.run(
            service.collect_account(
                "5890077522",
                collector=FakeCollector([post]),
                planner_propose=lambda text, repost_of=None: propose(text, repost_of=repost_of),
                ocr_runner=runner,
                evidence_fetch=fetch,
            )
        )
        task = tasks[0]
        self.assertEqual(task.report_type, "诈骗信息/兼职诈骗")
        self.assertEqual(task.evidence, post.url)
        self.assertIn("待看图", task.proposal_notes or "")
        self.assertEqual(task.proposal_confidence, "low")

    def test_pic_download_failure_falls_back_without_aborting(self):
        service, store, _ = self.make_service()

        def fetch(url):
            raise RuntimeError("图片源不可达")

        post = self.post(
            "PicGhi789",
            "今天天气不错",
            pics=("https://wx1.sinaimg.cn/large/abc.jpg",),
        )
        text_only = self.post("RuR8hmRNM", "刷单兼职日结，加微信领任务")
        tasks = asyncio.run(
            service.collect_account(
                "5890077522",
                collector=FakeCollector([post, text_only]),
                planner_propose=lambda text, repost_of=None: propose(text, repost_of=repost_of),
                evidence_fetch=fetch,
            )
        )
        self.assertEqual(len(tasks), 2)
        self.assertIn("待看图", tasks[0].proposal_notes or "")
        self.assertEqual(tasks[0].evidence, post.url)
        self.assertEqual(tasks[1].report_type, "诈骗信息/兼职诈骗")

    def test_collect_queues_each_post_with_its_proposal(self):
        service, store, _ = self.make_service()
        collector = FakeCollector([
            self.post("RuJDgqAIR", "刷单兼职日结，加微信领任务"),
            self.post("RuR8hmRNM", "今天天气不错"),
        ])
        tasks = asyncio.run(
            service.collect_account(
                "5890077522",
                collector=collector,
                planner_propose=lambda text, repost_of=None: propose(text, repost_of=repost_of),
            )
        )
        self.assertEqual(len(tasks), 2)
        self.assertEqual(tasks[0].state, "pending_review")
        self.assertEqual(tasks[0].report_type, "诈骗信息/兼职诈骗")
        self.assertEqual(tasks[0].source_uid, "5890077522")
        self.assertEqual(tasks[0].published_at, "2026-12-01T10:00:00+08:00")
        self.assertEqual(tasks[1].report_type, "")
        self.assertEqual(tasks[1].proposal_confidence, "none")
        self.assertEqual(collector.requests, [{"account": "5890077522", "days": 90}])

    def test_collect_is_idempotent_for_the_same_status_id(self):
        service, store, _ = self.make_service()
        collector = FakeCollector([self.post("RuJDgqAIR", "赌博 下注平台")])
        first = asyncio.run(service.collect_account("5890077522", collector=collector))
        second = asyncio.run(service.collect_account("5890077522", collector=collector))
        self.assertEqual(first[0].id, second[0].id)
        self.assertEqual(len(store.list_tasks()), 1)

    def test_collect_rejects_a_post_url_that_is_not_canonical(self):
        service, store, _ = self.make_service()
        bad = CollectedPost("https://example.com/x", "x", "2026-12-01T10:00:00+08:00", "t", None)
        with self.assertRaises(Exception):
            asyncio.run(service.collect_account("5890077522", collector=FakeCollector([bad])))
        self.assertEqual(store.list_tasks(), [])

    def test_confirmed_collected_tasks_submit_one_by_one(self):
        service, store, submitter = self.make_service(
            [SubmissionResult("submitted", receipt_id="r1"), SubmissionResult("submitted", receipt_id="r2")]
        )
        collector = FakeCollector(
            [
                self.post("RuJDgqAIR", "刷单兼职日结"),
                self.post("RuR8hmRNM", "网传某地发生大事，紧急扩散"),
            ]
        )
        tasks = asyncio.run(
            service.collect_account(
                "5890077522",
                collector=collector,
                planner_propose=lambda text, repost_of=None: propose(text, repost_of=repost_of),
            )
        )
        for task in tasks:
            service.confirm(task.id, expected_material_hash=task.material_hash)
        results = asyncio.run(service.run_confirmed())
        self.assertEqual([task.state for task in results], ["submitted", "submitted"])
        self.assertEqual(submitter.calls, 2)
        self.assertEqual(self.sleeps, [60])

    def test_run_stops_on_a_paused_queue(self):
        service, store, submitter = self.make_service()
        collector = FakeCollector([self.post("RuJDgqAIR", "刷单兼职日结")])
        tasks = asyncio.run(
            service.collect_account(
                "5890077522",
                collector=collector,
                planner_propose=lambda text, repost_of=None: propose(text, repost_of=repost_of),
            )
        )
        service.confirm(tasks[0].id, expected_material_hash=tasks[0].material_hash)
        store.set_paused(True, "manual")
        self.assertEqual(asyncio.run(service.run_confirmed()), [])
        self.assertEqual(submitter.calls, 0)

    def test_run_stops_after_a_failure_instead_of_skipping_ahead(self):
        service, store, submitter = self.make_service(
            [SubmissionResult("failed", error_code="captcha", pause=True)]
        )
        collector = FakeCollector(
            [self.post("RuJDgqAIR", "刷单兼职日结"), self.post("RuR8hmRNM", "赌博 下注平台")]
        )
        tasks = asyncio.run(
            service.collect_account(
                "5890077522",
                collector=collector,
                planner_propose=lambda text, repost_of=None: propose(text, repost_of=repost_of),
            )
        )
        for task in tasks:
            service.confirm(task.id, expected_material_hash=task.material_hash)
        results = asyncio.run(service.run_confirmed())
        self.assertEqual(len(results), 1)
        self.assertEqual(results[0].state, "failed")
        self.assertEqual(submitter.calls, 1)
        self.assertTrue(store.queue_paused())

    def test_same_post_for_two_targets_creates_two_tasks(self):
        service, store, _ = self.make_service()
        post = self.post("RuJDgqAIR", "赌博 下注平台")
        first = asyncio.run(service.collect_account("5890077522", collector=FakeCollector([post])))
        again = asyncio.run(service.collect_account("5890077522", collector=FakeCollector([post])))
        self.assertEqual(first[0].id, again[0].id)
        second_post = CollectedPost(
            url="https://weibo.com/1234567890/RuJDgqAIR",
            status_id="RuJDgqAIR",
            published_at="2026-12-01T10:00:00+08:00",
            text="赌博 下注平台",
            repost_of=None,
            author_uid="1234567890",
            pics=(),
        )
        second = asyncio.run(service.collect_account("1234567890", collector=FakeCollector([second_post])))
        self.assertEqual(len(store.list_tasks()), 2)
        self.assertNotEqual(first[0].target_id, second[0].target_id)
        targets = {t["uid"]: t for t in store.list_targets()}
        self.assertIn("5890077522", targets)
        self.assertIn("1234567890", targets)
        self.assertEqual(targets["5890077522"]["task_count"], 1)
        self.assertEqual(targets["1234567890"]["task_count"], 1)


if __name__ == "__main__":
    unittest.main()
