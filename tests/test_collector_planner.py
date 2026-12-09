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
        for value in ("2小时前", "12-5 22:51", "", "昨天 22:51"):
            self.assertIsNone(parse_published(value))

    def test_accepts_the_other_absolute_shapes_the_card_uses(self):
        # The card title is normally "2026-12-07 17:23"; a second-precision
        # title, a slashed date and a bare date are still absolute, so they
        # are read instead of dropping the card.
        self.assertEqual(parse_published("2026-12-07 17:23:45"), "2026-12-07T17:23:45+08:00")
        self.assertEqual(parse_published("2026/12/07 17:23"), "2026-12-07T17:23:00+08:00")
        self.assertEqual(parse_published("2026-12-07"), "2026-12-07T00:00:00+08:00")
        self.assertEqual(parse_published("  2026-12-07   17:23 "), "2026-12-07T17:23:00+08:00")
        self.assertEqual(parse_published("2026/12/07 17:23:45"), "2026-12-07T17:23:45+08:00")
        self.assertEqual(parse_published("2026/12/07"), "2026-12-07T00:00:00+08:00")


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

    def test_proposal_names_the_rule_that_matched(self):
        proposal = propose("刷单兼职日结，加微信领任务")
        self.assertEqual(proposal.rule_key, "fraud-parttime")

    def test_unmatched_proposal_has_no_rule(self):
        self.assertEqual(propose("今天天气不错").rule_key, "")



class OwnTextTest(unittest.TestCase):
    def test_media_headline_keywords_do_not_match_when_reposting(self):
        # The rumor words live in the forwarded media headline and body,
        # not in the account's own words before the @.
        text = (
            "某账号 11-29 18:07 来自 微博极速版 赢麻了 @北京日报 "
            "【#伊朗用星链打美军内幕曝光#】据新华社报道，网传消息称此事后马斯克大怒。"
        )
        proposal = propose(text, repost_of="https://weibo.com/1893892941/RtDCb61jV")
        self.assertEqual(proposal.report_type, "")

    def test_own_words_still_match_when_reposting(self):
        text = (
            "某账号 11-29 18:07 来自 微博极速版 你这傻逼滚出去 @北京日报 "
            "【#话题#】据新华社报道。"
        )
        proposal = propose(text, repost_of="https://weibo.com/1893892941/RtDCb61jV")
        self.assertEqual(proposal.report_type, "人身攻击/侮辱谩骂")


class DoxxingKeywordTest(unittest.TestCase):
    def test_carrying_cards_by_hand_is_not_doxxing(self):
        # “人肉背显卡” means carrying graphics cards by hand, not doxxing.
        proposal = propose("老外来中国人肉背显卡 #游戏显卡溢价70%#")
        self.assertNotEqual(proposal.report_type, "违法信息/开盒挂人")

    def test_real_doxxing_words_still_match(self):
        proposal = propose("已经被人肉搜索，身份证号都挂网上了")
        self.assertEqual(proposal.report_type, "违法信息/开盒挂人")


class ImageEvidenceRuleTest(unittest.TestCase):
    """Rules can declare that their report type needs an uploaded image."""

    def test_builtin_rules_default_to_link_evidence(self):
        from weibo_report.planner import DEFAULT_RULES, image_evidence_types

        self.assertEqual(image_evidence_types(DEFAULT_RULES), frozenset())

    def test_a_rules_file_can_mark_a_type_as_image_only(self):
        import json
        import tempfile
        from pathlib import Path

        from weibo_report.planner import image_evidence_types, load_rules

        with tempfile.TemporaryDirectory() as root:
            path = Path(root) / "rules.json"
            path.write_text(
                json.dumps(
                    [
                        {
                            "key": "porn-vulgar",
                            "report_type": "色情低俗/低俗信息",
                            "keywords": ["低俗"],
                            "explanation": "说明",
                            "image_evidence": True,
                        },
                        {
                            "key": "misinfo-rumor",
                            "report_type": "不实信息/造谣传谣",
                            "keywords": ["网传"],
                            "explanation": "说明",
                        },
                    ],
                    ensure_ascii=False,
                ),
                encoding="utf-8",
            )
            rules = load_rules(path)
        self.assertEqual(image_evidence_types(rules), frozenset({"色情低俗/低俗信息"}))


if __name__ == "__main__":
    unittest.main()


class WindowBoundaryDayTest(unittest.TestCase):
    """The window lower bound covers the whole boundary day."""

    def post(self, published_at):
        return CollectedPost("u", "s", published_at, "t", None)

    def test_boundary_day_midnight_is_inside_the_window(self):
        now = datetime(2026, 12, 7, 12, 0, tzinfo=BEIJING)
        self.assertTrue(
            within_window(self.post("2026-09-08T00:00:00+08:00"), now, days=90)
        )
        self.assertTrue(
            within_window(self.post("2026-09-08T23:59:00+08:00"), now, days=90)
        )
        self.assertFalse(
            within_window(self.post("2026-09-07T23:59:00+08:00"), now, days=90)
        )


class LinkHostTest(unittest.TestCase):
    """Only weibo hosts may become a post, and the author link decides ownership."""

    def card(self, links, times=None):
        return {"times": times or ["2026-12-07 17:23"], "links": links, "text": "内容"}

    def test_link_on_another_host_is_not_a_post(self):
        posts = parse_cards(
            [self.card(["https://evil.example/5890077522/AbCdEf12"])], "5890077522"
        )
        self.assertEqual(posts, [])

    def test_mobile_status_link_counts_for_the_card_author(self):
        post = parse_cards(
            [
                self.card(
                    [
                        "//weibo.com/u/5890077522",
                        "https://m.weibo.cn/status/RuR8hmRNM",
                    ]
                )
            ],
            "5890077522",
        )[0]
        self.assertEqual(post.url, "https://m.weibo.cn/status/RuR8hmRNM")
        self.assertEqual(post.status_id, "RuR8hmRNM")

    def test_mobile_status_link_of_another_author_is_skipped(self):
        posts = parse_cards(
            [
                self.card(
                    [
                        "//weibo.com/u/1974576991",
                        "https://m.weibo.cn/status/RuNTbEYb6",
                    ]
                )
            ],
            "5890077522",
        )
        self.assertEqual(posts, [])

    def test_post_link_on_another_host_with_the_same_path_is_ignored(self):
        posts = parse_cards(
            [
                self.card(
                    [
                        "//weibo.com/u/5890077522",
                        "https://evil.example/5890077522/AbCdEf12",
                        "https://weibo.com/5890077522/RuR8hmRNM",
                    ]
                )
            ],
            "5890077522",
        )
        self.assertEqual([post.status_id for post in posts], ["RuR8hmRNM"])


class FakeScrollPage:
    """Feeds one card frame per scroll and records the scrolls it received."""

    def __init__(self, frames, url="https://weibo.com/u/5890077522"):
        self.frames = list(frames)
        self.scrolls = 0
        self.url = url
        self.mouse = self

    async def goto(self, *_args, **_kwargs):
        return None

    async def evaluate(self, _script):
        if self.frames:
            return self.frames.pop(0)
        return []

    async def wheel(self, *_):
        self.scrolls += 1

    async def wait_for_timeout(self, _ms):
        return None


class ScrollStopTest(unittest.IsolatedAsyncioTestCase):
    """Growth is measured on rendered cards, not on parsed posts."""

    def collector_for(self, frames, max_scrolls, url=None):
        from weibo_report.collector import WeiboCollector

        page = FakeScrollPage(frames) if url is None else FakeScrollPage(frames, url)
        collector = WeiboCollector(scroll_pause_ms=0)

        async def ensure_page():
            return page

        collector._ensure_page = ensure_page
        return collector, page, max_scrolls

    async def test_navigation_off_weibo_stops_before_reading_cards(self):
        from weibo_report.core import DomainError

        frames = [[self.card("AbCdEf01")]]
        collector, page, _ = self.collector_for(
            frames, 5, url="https://passport.weibo.com/sso/signin"
        )
        with self.assertRaises(DomainError) as caught:
            await collector.collect("5890077522", max_scrolls=5)
        self.assertIn("passport.weibo.com", str(caught.exception))
        self.assertEqual(page.scrolls, 0)

    async def test_navigation_to_a_foreign_site_stops_before_reading_cards(self):
        from weibo_report.core import DomainError

        frames = [[self.card("AbCdEf01")]]
        collector, page, _ = self.collector_for(
            frames, 5, url="https://evil.example/u/5890077522"
        )
        with self.assertRaises(DomainError):
            await collector.collect("5890077522", max_scrolls=5)
        self.assertEqual(page.scrolls, 0)

    async def test_a_mobile_host_still_counts_as_weibo(self):
        frames = [[self.card("AbCdEf01")]]
        collector, _, _ = self.collector_for(
            frames, 5, url="https://m.weibo.cn/u/5890077522"
        )
        posts = await collector.collect("5890077522", max_scrolls=5)
        self.assertEqual(posts, [])

    def card(self, status_id, published="2小时前"):
        return {"times": [published], "links": ["https://weibo.com/5890077522/" + status_id], "text": "x"}

    async def test_unparseable_timestamps_still_count_as_growth(self):
        frames = [[self.card("AbCdEf0%d" % index)] for index in range(8)]
        collector, page, max_scrolls = self.collector_for(frames, 6)
        posts = await collector.collect("5890077522", max_scrolls=max_scrolls)
        self.assertEqual(posts, [])
        # Without growth tracking on the rendered cards the loop stopped
        # after three scrolls; it has to keep going until the budget ends.
        self.assertEqual(page.scrolls, max_scrolls)
        self.assertIn("未覆盖完整", collector.coverage_note)

    async def test_the_scroll_budget_follows_the_window(self):
        from weibo_report.collector import WeiboCollector

        self.assertEqual(WeiboCollector._scroll_budget(90), 40)
        self.assertGreater(WeiboCollector._scroll_budget(365), 40)
        self.assertLessEqual(WeiboCollector._scroll_budget(365), 400)
        self.assertEqual(WeiboCollector._scroll_budget(1), 40)

    async def test_a_wide_window_keeps_scrolling_past_the_ninety_day_budget(self):
        frames = [[self.card("AbCdEf%03d" % index)] for index in range(400)]
        collector, page, _ = self.collector_for(frames, 20)
        await collector.collect("5890077522", days=365)
        from weibo_report.collector import WeiboCollector

        self.assertEqual(page.scrolls, WeiboCollector._scroll_budget(365))
        self.assertIn("未覆盖完整", collector.coverage_note)

    async def test_a_stalled_timeline_stops_after_three_idle_rounds(self):
        frames = [[self.card("AbCdEf01")] for _ in range(10)]
        collector, page, _ = self.collector_for(frames, 20)
        await collector.collect("5890077522", max_scrolls=20)
        self.assertLess(page.scrolls, 20)
        self.assertEqual(collector.coverage_note, "")

    async def test_reaching_the_window_edge_stops_without_a_coverage_note(self):
        frames = [[self.card("AbCdEf01", "2026-01-01 10:00")]]
        collector, page, _ = self.collector_for(frames, 20)
        now = datetime(2026, 12, 7, 12, 0, tzinfo=BEIJING)
        posts = await collector.collect("5890077522", now=now, max_scrolls=20)
        self.assertEqual(posts, [])
        self.assertEqual(collector.coverage_note, "")


class MisHitRegressionTest(unittest.TestCase):
    """Posts that were wrongly drafted once must stay undrafted.

    Every case here is a real post from the queue, so a rule change that
    re-breaks one of them fails here instead of in the operator's face.
    """

    REPOST = "https://weibo.com/1893892941/RtDCb61jV"

    def card(self, own, forwarded):
        return (
            "某账号 11-29 18:07 来自 微博极速版 " + own + " " + forwarded
        )

    def test_a_graphics_card_carried_by_hand_is_not_doxxing(self):
        # Task 74: 人肉背显卡 means carrying hardware by hand.
        text = self.card(
            "赢麻了",
            "@央视新闻 #游戏显卡溢价70%#【#老外来中国人肉背显卡#】据央视报道。",
        )
        self.assertEqual(propose(text, repost_of=self.REPOST).report_type, "")

    def test_a_headline_tag_is_not_the_account_own_words(self):
        # Task 19: 内幕曝光 lived in the forwarded media topic tag.
        text = self.card(
            "赢麻了",
            "@北京日报 【#伊朗用星链打美军内幕曝光#】据新华社报道。",
        )
        self.assertEqual(propose(text, repost_of=self.REPOST).report_type, "")

    def test_a_forwarded_statement_is_not_the_account_own_words(self):
        # Task 29: 网传 came from the forwarded statement body.
        text = self.card(
            "唉，资本",
            "@三只松鼠 网传公司要裁员，特此声明。",
        )
        self.assertEqual(propose(text, repost_of=self.REPOST).report_type, "")

    def test_the_account_own_words_still_match(self):
        # A keyword the rules do know, placed in the account's own words:
        # narrowing to own_text must not silence a real hit.
        text = self.card(
            "你这傻逼滚出去",
            "@央视新闻 【#话题#】据新华社报道。",
        )
        self.assertEqual(propose(text, repost_of=self.REPOST).report_type, "人身攻击/侮辱谩骂")


class TempDirHealingTest(unittest.TestCase):
    """Playwright needs a writable temp dir before it can start."""

    def test_the_temp_dir_is_created_and_exported(self):
        import os
        import tempfile
        from pathlib import Path

        from weibo_report.browser import ensure_temp_dir

        saved = {name: os.environ.get(name) for name in ("TMPDIR", "TMP", "TEMP")}
        with tempfile.TemporaryDirectory() as root:
            try:
                folder = ensure_temp_dir(Path(root))
                self.assertTrue(folder.is_dir())
                for name in ("TMPDIR", "TMP", "TEMP"):
                    self.assertEqual(os.environ[name], str(folder))
            finally:
                for name, value in saved.items():
                    if value is None:
                        os.environ.pop(name, None)
                    else:
                        os.environ[name] = value


class CardImagesTest(unittest.TestCase):
    def card(self, pics):
        return {
            "times": ["2026-12-07 17:23"],
            "links": ["//weibo.com/u/5890077522", "https://weibo.com/5890077522/RuR8hmRNM"],
            "text": "赢麻了  @环球时报",
            "pics": pics,
        }

    def test_carries_the_first_original_image_url_per_post(self):
        post = parse_cards(
            [self.card(["https://wx1.sinaimg.cn/large/abc.jpg", "https://wx1.sinaimg.cn/large/abc.jpg"])],
            "5890077522",
        )[0]
        self.assertEqual(post.pics, ("https://wx1.sinaimg.cn/large/abc.jpg",))

    def test_a_card_without_pics_still_parses(self):
        post = parse_cards([self.card([])], "5890077522")[0]
        self.assertEqual(post.pics, ())
