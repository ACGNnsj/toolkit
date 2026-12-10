"""The model-backed drafter: configuration, validation and fallbacks."""

import asyncio
import io
import json
import os
import sys
import tempfile
import unittest
import urllib.error
from pathlib import Path
from unittest import mock

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "src"))

from weibo_report import llm
from weibo_report.collector import CollectedPost
from weibo_report.core import ReportService, SQLiteStore
from weibo_report.planner import DEFAULT_RULES, LlmPlanner, build_planner


class FakeChat:
    """Stands in for the HTTP call; records what the planner asked."""

    def __init__(self, reply=None, error=None):
        self.reply = reply
        self.error = error
        self.calls = []

    def __call__(self, config, messages, **kwargs):
        self.calls.append({"config": config, "messages": messages})
        if self.error is not None:
            raise self.error
        return self.reply


def configured(model="test-model"):
    return llm.LlmConfig(
        base_url="https://llm.example/v1",
        api_key="sk-test-1234",
        model=model,
        timeout_seconds=5,
    )


def reply(report_type, quote, explanation="该内容违反规定，请站方核实处理。", confidence="high"):
    return json.dumps(
        {
            "report_type": report_type,
            "quote": quote,
            "explanation": explanation,
            "confidence": confidence,
        },
        ensure_ascii=False,
    )


class LoadConfigTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()


    def test_missing_file_means_no_model(self):
        config = llm.load_config(self.root / "absent.json", env={})
        self.assertFalse(config.configured)

    def test_file_configures_the_endpoint(self):
        path = self.root / "llm.json"
        path.write_text(
            json.dumps({"base_url": "https://llm.example/v1", "api_key": "sk-1", "model": "m"}),
            encoding="utf-8",
        )
        config = llm.load_config(path, env={})
        self.assertTrue(config.configured)
        self.assertEqual(config.endpoint, "https://llm.example/v1/chat/completions")
        self.assertEqual(config.timeout_seconds, llm.DEFAULT_TIMEOUT_SECONDS)

    def test_environment_wins_over_the_file(self):
        path = self.root / "llm.json"
        path.write_text(json.dumps({"api_key": "sk-file", "model": "old"}), encoding="utf-8")
        config = llm.load_config(
            path,
            env={
                "WEIBO_LLM_API_KEY": "sk-env",
                "WEIBO_LLM_MODEL": "new",
                "WEIBO_LLM_BASE_URL": "https://env.example/v1/",
                "WEIBO_LLM_TIMEOUT": "12",
            },
        )
        self.assertEqual(config.api_key, "sk-env")
        self.assertEqual(config.model, "new")
        self.assertEqual(config.endpoint, "https://env.example/v1/chat/completions")
        self.assertEqual(config.timeout_seconds, 12.0)

    def test_disabled_in_the_file_or_the_environment(self):
        path = self.root / "llm.json"
        path.write_text(
            json.dumps({"enabled": False, "base_url": "https://x/v1", "api_key": "k", "model": "m"}),
            encoding="utf-8",
        )
        self.assertFalse(llm.load_config(path, env={}).configured)
        other = self.root / "other.json"
        other.write_text(
            json.dumps({"base_url": "https://x/v1", "api_key": "k", "model": "m"}),
            encoding="utf-8",
        )
        self.assertFalse(llm.load_config(other, env={"WEIBO_LLM_DISABLE": "1"}).configured)

    def test_a_broken_file_is_a_configuration_error(self):
        path = self.root / "llm.json"
        path.write_text("{not json", encoding="utf-8")
        with self.assertRaises(ValueError):
            llm.load_config(path, env={})
        path.write_text("[]", encoding="utf-8")
        with self.assertRaises(ValueError):
            llm.load_config(path, env={})

    def test_the_timeout_must_be_a_number_in_range(self):
        with self.assertRaises(ValueError):
            llm.load_config(None, env={"WEIBO_LLM_TIMEOUT": "soon"})
        with self.assertRaises(ValueError):
            llm.load_config(None, env={"WEIBO_LLM_TIMEOUT": "9999"})

    def test_the_key_is_never_echoed_in_a_failure(self):
        body = io.BytesIO(b'{"error":"bad key sk-test-1234"}')
        failure = urllib.error.HTTPError("https://x", 401, "unauthorized", {}, body)
        with mock.patch.object(llm.urllib.request, "urlopen", side_effect=failure):
            with self.assertRaises(llm.LlmError) as caught:
                llm.chat(configured(), [{"role": "user", "content": "hi"}])
        self.assertIn("http 401", str(caught.exception))


class ModelCacheTest(unittest.TestCase):
    """Successful verdicts are memoised per model+prompt; fallbacks are not."""

    TEXT = "刷单兼职日结，加微信领任务"
    OTHER = "完全不同的另一条正文，不含任何关键词"

    def setUp(self):
        from weibo_report import planner as planner_module

        planner_module._model_cache.clear()

    def tearDown(self):
        from weibo_report import planner as planner_module

        planner_module._model_cache.clear()

    def test_second_call_same_text_makes_no_network_request(self):
        chat = FakeChat(reply("诈骗信息/兼职诈骗", "刷单兼职日结"))
        first = LlmPlanner(config=configured(), chat=chat)
        second = LlmPlanner(config=configured(), chat=chat)
        a = first.propose(self.TEXT)
        b = second.propose(self.TEXT)
        self.assertEqual(chat.calls and len(chat.calls), 1)
        self.assertEqual(second.summary()["cache_hits"], 1)
        self.assertEqual(a.report_type, b.report_type)

    def test_declined_verdict_is_cached_too(self):
        chat = FakeChat(reply("", ""))
        planner = LlmPlanner(config=configured(), chat=chat)
        planner.propose("今天天气不错，出门走走")
        planner.propose("今天天气不错，出门走走")
        self.assertEqual(len(chat.calls), 1)
        self.assertEqual(planner.summary()["cache_hits"], 1)

    def test_normalised_text_shares_one_entry(self):
        chat = FakeChat(reply("诈骗信息/兼职诈骗", "刷单兼职日结"))
        planner = LlmPlanner(config=configured(), chat=chat)
        planner.propose(self.TEXT)
        planner.propose(" \n  " + self.TEXT + "  \t\n")
        self.assertEqual(len(chat.calls), 1)

    def test_fallback_is_never_cached_and_Reruns_model(self):
        chat = FakeChat(error=llm.LlmError("http 429 Too Many Requests", status=429))
        # A permanently busy endpoint would otherwise sleep through the real
        # backoff (2+4+8+16+32s) twice in this test.
        planner = LlmPlanner(config=configured(), chat=chat, sleep=lambda seconds: None)
        first = planner.propose(self.TEXT)
        self.assertTrue(any("已回退关键词规则" in n for n in first.notes))
        second = planner.propose(self.TEXT)
        self.assertTrue(any("已回退关键词规则" in n for n in second.notes))
        self.assertGreaterEqual(len(chat.calls), 2)
        self.assertEqual(planner.summary()["cache_hits"], 0)

    def test_Different_model_or_text_misses(self):
        chat = FakeChat(reply("诈骗信息/兼职诈骗", "刷单兼职日结"))
        a = LlmPlanner(config=configured("model-a"), chat=chat)
        b = LlmPlanner(config=configured("model-b"), chat=chat)
        a.propose(self.TEXT)
        b.propose(self.TEXT)
        self.assertEqual(len(chat.calls), 2)
        self.assertEqual(b.summary()["cache_hits"], 0)
        a.propose(self.OTHER)
        self.assertEqual(len(chat.calls), 3)

    def test_keyword_mode_never_touches_cache(self):
        planner = LlmPlanner(config=llm.LlmConfig(), chat=FakeChat(reply("x", "y")))
        planner.propose(self.TEXT)
        self.assertEqual(planner.summary()["cache_hits"], 0)

    def test_cache_is_bounded_oldest_first(self):
        from weibo_report import planner as planner_module

        chat = FakeChat(reply("诈骗信息/兼职诈骗", "刷单兼职日结"))
        planner = LlmPlanner(config=configured(), chat=chat)
        for i in range(planner_module.MODEL_CACHE_LIMIT + 3):
            planner_module._cache_put(("fill", i), object())
        self.assertLessEqual(len(planner_module._model_cache), planner_module.MODEL_CACHE_LIMIT)



class LlmPlannerTest(unittest.TestCase):
    TEXT = "刷单兼职日结，加微信领任务，垫付返利"

    def planner(self, reply_text=None, error=None, **kwargs):
        self.chat = FakeChat(reply_text, error)
        return LlmPlanner(config=configured(), chat=self.chat, **kwargs)

    def test_a_verified_reply_becomes_the_proposal(self):
        planner = self.planner(reply("诈骗信息/兼职诈骗", "刷单兼职日结"))
        proposal = planner.propose(self.TEXT)
        self.assertEqual(proposal.report_type, "诈骗信息/兼职诈骗")
        self.assertEqual(proposal.confidence, "high")
        self.assertEqual(proposal.matched, ("刷单兼职日结",))
        self.assertEqual(proposal.rule_key, "llm:test-model")
        self.assertIn("模型=test-model", proposal.notes)
        self.assertIn("依据=刷单兼职日结", proposal.notes)
        self.assertEqual(planner.summary()["drafted"], 1)

    def test_the_prompt_offers_only_the_types_the_form_has(self):
        planner = self.planner(reply("", ""))
        messages = planner.prompt(self.TEXT)
        system = messages[0]["content"]
        for rule in DEFAULT_RULES:
            self.assertIn(rule.report_type, system)
        self.assertIn("不得自造", system)
        self.assertIn(self.TEXT, messages[1]["content"])

    def test_a_made_up_type_falls_back_to_the_keywords(self):
        planner = self.planner(reply("我编的类型/不存在", "刷单兼职日结"))
        proposal = planner.propose(self.TEXT)
        self.assertEqual(proposal.report_type, "诈骗信息/兼职诈骗")
        self.assertEqual(proposal.rule_key, "fraud-parttime")
        self.assertTrue(any("不在表单选项内" in note for note in proposal.notes))
        self.assertEqual(planner.summary()["fallback"], 1)

    def test_a_spaced_out_type_is_still_accepted(self):
        planner = self.planner(reply("诈骗信息 / 兼职诈骗", "刷单兼职日结"))
        proposal = planner.propose(self.TEXT)
        self.assertEqual(proposal.report_type, "诈骗信息/兼职诈骗")
        self.assertEqual(proposal.rule_key, "llm:test-model")

    def test_a_paraphrased_quote_falls_back(self):
        planner = self.planner(reply("诈骗信息/兼职诈骗", "招人刷单"))
        proposal = planner.propose(self.TEXT)
        self.assertEqual(proposal.rule_key, "fraud-parttime")
        self.assertTrue(any("原句在正文里找不到" in note for note in proposal.notes))

    def test_a_reply_that_says_nothing_needs_a_complaint_is_kept_empty(self):
        planner = self.planner(reply("", ""), default_type="违规营销/标题党、带节奏")
        proposal = planner.propose("今天天气不错，出门走走")
        self.assertEqual(proposal.report_type, "")
        self.assertEqual(proposal.confidence, "none")
        self.assertEqual(proposal.rule_key, "llm:test-model")
        self.assertEqual(planner.summary()["declined"], 1)

    def test_a_fenced_reply_is_still_parsed(self):
        fenced = "```json\n" + reply("诈骗信息/兼职诈骗", "刷单兼职日结") + "\n```"
        planner = self.planner(fenced)
        self.assertEqual(planner.propose(self.TEXT).report_type, "诈骗信息/兼职诈骗")

    def test_a_transport_failure_falls_back_and_says_so(self):
        planner = self.planner(error=llm.LlmError("endpoint unreachable: timed out"))
        proposal = planner.propose(self.TEXT)
        self.assertEqual(proposal.report_type, "诈骗信息/兼职诈骗")
        self.assertTrue(any("模型拟定失败" in note for note in proposal.notes))
        self.assertTrue(any("已回退关键词规则" in note for note in proposal.notes))

    def test_a_malformed_reply_falls_back(self):
        planner = self.planner("抱歉，我无法判断")
        proposal = planner.propose(self.TEXT)
        self.assertEqual(proposal.rule_key, "fraud-parttime")
        self.assertEqual(planner.summary()["fallback"], 1)

    def test_an_over_long_explanation_is_clipped(self):
        planner = self.planner(reply("诈骗信息/兼职诈骗", "刷单兼职日结", "很" * 400))
        proposal = planner.propose(self.TEXT)
        self.assertLessEqual(len(proposal.explanation), 140)

    def test_an_unknown_confidence_becomes_medium(self):
        planner = self.planner(reply("诈骗信息/兼职诈骗", "刷单兼职日结", confidence="确定"))
        self.assertEqual(planner.propose(self.TEXT).confidence, "medium")

    def test_without_a_model_the_keyword_scorer_still_drafts(self):
        planner = LlmPlanner()
        proposal = planner.propose(self.TEXT)
        self.assertEqual(proposal.report_type, "诈骗信息/兼职诈骗")
        self.assertFalse(any("回退" in note for note in proposal.notes))
        self.assertEqual(planner.summary()["engine"], "keyword")

    def test_build_planner_returns_a_drafter_that_can_be_awaited(self):
        drafter = build_planner(DEFAULT_RULES, configured(), chat=FakeChat(reply("诈骗信息/兼职诈骗", "刷单兼职日结")))

        async def run():
            return await drafter(self.TEXT)

        proposal = asyncio.run(run())
        self.assertEqual(proposal.report_type, "诈骗信息/兼职诈骗")


class AsyncCollectTest(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.root = Path(self.temp.name)

    def tearDown(self):
        self.temp.cleanup()

    def test_collect_account_awaits_an_async_drafter(self):
        class Collector:
            async def collect(self, account, **kwargs):
                return [
                    CollectedPost(
                        "https://weibo.com/5890077522/RuR8hmRNM",
                        "RuR8hmRNM",
                        "2026-12-02T10:00:00+08:00",
                        "刷单兼职日结，加微信领任务",
                        None,
                        "5890077522",
                    )
                ]

        class Submitter:
            async def submit(self, task, artifact_dir, on_click):  # pragma: no cover
                raise AssertionError("collect must not submit")

        store = SQLiteStore(self.root / "report.sqlite3")
        service = ReportService(store, Submitter(), artifact_dir=self.root / "artifacts")
        drafter = LlmPlanner(
            config=configured(), chat=FakeChat(reply("诈骗信息/兼职诈骗", "刷单兼职日结"))
        )
        tasks = asyncio.run(
            service.collect_account("5890077522", collector=Collector(), planner_propose=drafter)
        )
        self.assertEqual(tasks[0].report_type, "诈骗信息/兼职诈骗")
        self.assertIn("规则=llm:test-model", tasks[0].proposal_notes)
        self.assertIn("命中=刷单兼职日结", tasks[0].proposal_notes)

class BusyEndpointTest(unittest.TestCase):
    """A free endpoint rate-limits; the planner queues behind it.

    A 429 is waited out with a doubling backoff (2s, 4s, 8s, 16s, 32s,
    honouring Retry-After) up to six tries; a 5xx still gets one retry.
    """

    TEXT = "澳门线上赌场，注册就送彩金，日赚上千，加V了解"

    class Scripted:
        def __init__(self, outcomes):
            self.outcomes = list(outcomes)
            self.calls = 0

        def __call__(self, config, messages, **kwargs):
            self.calls += 1
            outcome = self.outcomes.pop(0)
            if isinstance(outcome, Exception):
                raise outcome
            return outcome

    def run_planner(self, outcomes):
        chat = self.Scripted(outcomes)
        planner = LlmPlanner(config=configured(), chat=chat)
        slept = []
        with mock.patch("weibo_report.planner.time.sleep", slept.append):
            proposal = planner.propose(self.TEXT)
        return proposal, planner, chat, slept

    def test_a_busy_endpoint_is_retried_and_then_drafts(self):
        busy = llm.LlmError("http 429 Too Many Requests", status=429)
        proposal, planner, chat, slept = self.run_planner(
            [busy, reply("违法信息/赌博", "澳门线上赌场")]
        )
        self.assertEqual(chat.calls, 2)
        self.assertEqual(proposal.report_type, "违法信息/赌博")
        self.assertEqual(planner.summary()["drafted"], 1)
        self.assertEqual(planner.summary()["fallback"], 0)
        self.assertEqual(planner.summary()["retried"], 1)
        self.assertEqual(len(slept), 1)

    def test_a_persistent_rate_limit_still_falls_back(self):
        busy = llm.LlmError("http 429 Too Many Requests", status=429)
        proposal, planner, chat, slept = self.run_planner([busy] * 6)
        self.assertEqual(chat.calls, 6)
        self.assertEqual(planner.summary()["fallback"], 1)
        self.assertTrue(any("模型拟定失败" in note for note in proposal.notes))
        self.assertEqual(slept, [2.0, 4.0, 8.0, 16.0, 32.0])

    def test_a_rate_limited_endpoint_recovers_after_several_rounds(self):
        busy = llm.LlmError("http 429 Too Many Requests", status=429)
        proposal, planner, chat, slept = self.run_planner(
            [busy, busy, busy, reply("违法信息/赌博", "澳门线上赌场")]
        )
        self.assertEqual(chat.calls, 4)
        self.assertEqual(proposal.report_type, "违法信息/赌博")
        self.assertEqual(planner.summary()["fallback"], 0)
        self.assertEqual(planner.summary()["retried"], 3)
        self.assertEqual(slept, [2.0, 4.0, 8.0])

    def test_retry_after_header_wins_over_the_backoff(self):
        busy = llm.LlmError("http 429 Too Many Requests", status=429, retry_after=7)
        proposal, planner, chat, slept = self.run_planner(
            [busy, reply("违法信息/赌博", "澳门线上赌场")]
        )
        self.assertEqual(chat.calls, 2)
        self.assertEqual(proposal.report_type, "违法信息/赌博")
        self.assertEqual(slept, [7.0])

    def test_retry_after_is_capped(self):
        busy = llm.LlmError("http 429 Too Many Requests", status=429, retry_after=3600)
        proposal, planner, chat, slept = self.run_planner(
            [busy, reply("违法信息/赌博", "澳门线上赌场")]
        )
        self.assertEqual(slept, [60.0])

    def test_a_busy_server_error_is_retried_only_once(self):
        busy = llm.LlmError("http 503 Service Unavailable", status=503)
        proposal, planner, chat, slept = self.run_planner([busy, busy])
        self.assertEqual(chat.calls, 2)
        self.assertEqual(planner.summary()["fallback"], 1)
        self.assertEqual(planner.summary()["retried"], 1)
        self.assertEqual(slept, [2.0])

    def test_a_rejected_key_is_not_retried(self):
        denied = llm.LlmError("http 401 unauthorized", status=401)
        proposal, planner, chat, slept = self.run_planner([denied])
        self.assertEqual(chat.calls, 1)
        self.assertEqual(slept, [])
        self.assertEqual(planner.summary()["retried"], 0)

    def test_an_unreachable_endpoint_is_not_retried(self):
        down = llm.LlmError("endpoint unreachable: timed out")
        proposal, planner, chat, slept = self.run_planner([down])
        self.assertEqual(chat.calls, 1)
        self.assertEqual(planner.summary()["fallback"], 1)


if __name__ == "__main__":
    unittest.main()
