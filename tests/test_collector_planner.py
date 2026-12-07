import unittest
from datetime import datetime, timedelta, timezone

from weibo_report.collector import (
    BEIJING,
    CollectedPost,
    parse_cards,
    parse_published,
    resolve_uid,
    within_window,
)
from weibo_report.planner import MAX_EXPLANATION_LENGTH, Rule, propose


class ResolveUidTest(unittest.TestCase):
    def test_accepts_bare_uid_and_profile_urls(self):
        self.assertEqual(resolve_uid("5890077522"), "5890077522")
        self.assertEqual(resolve_uid("https://weibo.com/u/5890077522"), "5890077522")
        self.assertEqual(resolve_uid("weibo.com/u/5890077522/"), "5890077522")

    def test_rejects_other_hosts_and_post_links(self):
        for value in ("", "https://weibo.com/5890077522/RuJDgqAIR", "https://example.com/u/1", "abc"):
            with self.assertRaises(ValueError):
                resolve_uid(value)


class ParseCardsTest(unittest.TestCase):
    def card(self, **overrides):
        base = {
            "times": ["2026-12-07 17:23"],
            "links": ["//weibo.com/u/5890077522", "https://weibo.com/5890077522/RuR8hmRNM"],
            "text": "赢麻了  @环球时报",
        }
        base.update(overrides)
        return base

    def test_keeps_only_posts_owned_by_the_account(self):
        posts = parse_cards(
            [
                self.card(),
                # A card whose only post link belongs to another author is a repost card.
                self.card(
                    links=["https://weibo.com/1974576991/RuNTbEYb6"],
                ),
            ],
            "5890077522",
        )
        self.assertEqual([post.status_id for post in posts], ["RuR8hmRNM"])

    def test_records_repost_source_and_absolute_url(self):
        post = parse_cards(
            [
                self.card(
                    links=[
                        "https://weibo.com/5890077522/RuJDgqAIR",
                        "//weibo.com/2803301701/RuHzP3Jx0",
                    ]
                )
            ],
            "5890077522",
        )[0]
        self.assertEqual(post.url, "https://weibo.com/5890077522/RuJDgqAIR")
        self.assertEqual(post.repost_of, "https://weibo.com/2803301701/RuHzP3Jx0")

    def test_card_without_usable_timestamp_is_skipped(self):
        posts = parse_cards([self.card(times=["2小时前"])], "5890077522")
        self.assertEqual(posts, [])

    def test_duplicate_status_ids_collapse(self):
        posts = parse_cards([self.card(), self.card()], "5890077522")
        self.assertEqual(len(posts), 1)


class PublishedAtTest(unittest.TestCase):
    def test_reads_card_title_as_beijing_time(self):
        self.assertEqual(parse_published("2026-12-07 17:23"), "2026-12-07T17:23:00+08:00")

    def test_rejects_relative_labels(self):
        for value in ("2小时前", "12-5 22:51", ""):
            self.assertIsNone(parse_published(value))


class WindowTest(unittest.TestCase):
    def post(self, published_at):
        return CollectedPost("u", "s", published_at, "t", None)

    def test_ninety_day_window_includes_the_boundary(self):
        now = datetime(2026, 12, 7, 12, 0, tzinfo=BEIJING)
        inside = (now - timedelta(days=89)).isoformat()
        edge = (now - timedelta(days=90)).isoformat()
        outside = (now - timedelta(days=91)).isoformat()
        self.assertTrue(within_window(self.post(inside), now))
        self.assertTrue(within_window(self.post(edge), now))
        self.assertFalse(within_window(self.post(outside), now))

    def test_window_follows_the_configured_day_count(self):
        now = datetime(2026, 12, 7, 12, 0, tzinfo=BEIJING)
        post = self.post((now - timedelta(days=10)).isoformat())
        self.assertTrue(within_window(post, now, days=30))
        self.assertFalse(within_window(post, now, days=7))


class ProposeTest(unittest.TestCase):
    def test_matches_the_specific_rule_over_the_vague_one(self):
        proposal = propose("刷单兼职日结，加微信领任务")
        self.assertEqual(proposal.report_type, "诈骗信息/兼职诈骗")
        self.assertEqual(proposal.confidence, "high")
        self.assertIn("刷单", proposal.matched)

    def test_returns_empty_reason_when_nothing_matches(self):
        proposal = propose("今天天气不错")
        self.assertEqual(proposal.report_type, "")
        self.assertEqual(proposal.confidence, "none")
        self.assertTrue(proposal.notes)

    def test_repost_note_is_added_without_changing_the_reason(self):
        proposal = propose("网传某地发生大事，紧急扩散", repost_of="https://weibo.com/1/AbCdEf1")
        self.assertEqual(proposal.report_type, "不实信息/造谣传谣")
        self.assertTrue(any("转发" in note for note in proposal.notes))

    def test_explanation_never_exceeds_the_form_limit(self):
        rule = Rule("k", "违法信息/赌博", ("下注",), "长" * 400, 1)
        proposal = propose("下注", [rule])
        self.assertLessEqual(len(proposal.explanation), MAX_EXPLANATION_LENGTH)

    def test_ties_are_broken_deterministically(self):
        first = propose("赌博 色情资源")
        second = propose("色情资源 赌博")
        self.assertEqual(first.report_type, second.report_type)


if __name__ == "__main__":
    unittest.main()
