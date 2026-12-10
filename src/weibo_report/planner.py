"""Propose a complaint reason for one collected post.

Two drafters share one table of report types: a keyword scorer that only
reports what it literally matched, and an optional chat model that may judge a
post the keywords miss. Both are auditable and both stay advisory: every
proposal names the rule or model behind it, a post that nothing matched comes
back with an empty report_type so the operator has to choose, and nothing is
submitted without an explicit confirmation.
"""

import asyncio
import json
import hashlib
import re
import time
import threading
from dataclasses import dataclass, field
from pathlib import Path

from . import llm

MAX_EXPLANATION_LENGTH = 140
DEFAULT_EXPLANATION = "该内容存在违规嫌疑，请站方核实处理。"


@dataclass(frozen=True)
class Rule:
    key: str
    report_type: str
    keywords: tuple
    explanation: str
    weight: int = 1
    # Some report types only accept an uploaded image on the real form, so
    # the post link alone is not evidence enough for them.
    image_evidence: bool = False


@dataclass(frozen=True)
class Proposal:
    report_type: str
    explanation: str
    confidence: str
    matched: tuple = ()
    notes: tuple = field(default_factory=tuple)
    rule_key: str = ""


# Ordered from the most specific legal category down to the vaguest one; the
# scorer sums weights, so a post matching two rules takes the higher score.
DEFAULT_RULES = (
    Rule(
        "fraud-parttime",
        "诈骗信息/兼职诈骗",
        ("刷单", "兼职日结", "垫付", "返利任务", "招打字员"),
        "该内容以兼职名义要求垫付或刷单返利，属于兼职诈骗信息，请站方核实处理。",
        3,
    ),
    Rule(
        "fraud-ticket",
        "诈骗信息/票务诈骗",
        ("代抢票", "内部票", "演唱会门票转让", "低价票源"),
        "该内容以票务代购名义收取费用，涉嫌票务诈骗，请站方核实处理。",
        3,
    ),
    Rule(
        "illegal-gambling",
        "违法信息/赌博",
        ("博彩", "时时彩", "下注平台", "赌球", "棋牌代理"),
        "该内容推广博彩下注渠道，属于违法信息，请站方核实处理。",
        3,
    ),
    Rule(
        "illegal-gun",
        "违法信息/涉枪爆刀",
        ("仿真枪", "管制刀具", "气枪", "弓弩出售"),
        "该内容涉及管制器具交易信息，属于违法信息，请站方核实处理。",
        3,
    ),
    Rule(
        "privacy-doxxing",
        "违法信息/开盒挂人",
        # Only the doxxing sense of these words counts: 开盒 is also the gaming
        # term for opening a loot box, and 人肉 also means carrying a load by
        # hand, so the bare words would report harmless posts.
        (
            "开盒挂人",
            "开盒曝光",
            "被人肉",
            "人肉搜索",
            "人肉曝光",
            "户籍信息",
            "身份证号",
            "手机号曝光",
        ),
        "该内容公开他人身份或联系方式，属于开盒挂人，请站方核实处理。",
        3,
    ),
    Rule(
        "porn-vulgar",
        "色情低俗/低俗信息",
        ("约炮", "裸聊", "福利姬", "色情资源", "成人视频"),
        "该内容含有色情低俗信息，请站方核实处理。",
        3,
    ),
    Rule(
        "minor-harm",
        "涉未成年人/伤害未成年人",
        ("未成年", "小学生", "初中生", "儿童"),
        "该内容涉及未成年人相关的不当信息，请站方核实并按未成年人保护规则处理。",
        2,
    ),
    Rule(
        "misinfo-rumor",
        "不实信息/造谣传谣",
        ("网传", "据内部消息", "惊天真相", "官方已证实", "紧急扩散", "内幕曝光"),
        "该内容使用未经证实的消息来源传播说法，涉嫌造谣传谣，请站方核实处理。",
        2,
    ),
    Rule(
        "misinfo-impersonate",
        "不实信息/冒充新闻当事方",
        ("冒充当事人", "自称当事人家属", "假借官方名义"),
        "该内容冒充新闻当事方发布信息，请站方核实处理。",
        3,
    ),
    Rule(
        "attack-insult",
        "人身攻击/侮辱谩骂",
        ("傻逼", "脑残", "去死", "畜生", "废物", "滚出去"),
        "该内容使用侮辱性词汇攻击他人，属于人身攻击，请站方核实处理。",
        2,
    ),
    Rule(
        "attack-hate",
        "人身攻击/宣扬仇恨与歧视",
        ("劣等民族", "都该死", "不配做人", "天生低贱"),
        "该内容宣扬对特定群体的仇恨与歧视，请站方核实处理。",
        3,
    ),
    Rule(
        "marketing-bait",
        "违规营销/标题党、带节奏",
        ("震惊", "不看后悔", "转发抽奖", "点我领", "限时免费领"),
        "该内容以夸张标题诱导点击，属于违规营销，请站方核实处理。",
        1,
    ),
    Rule(
        "spam-drain",
        "垃圾行为或内容/违规导流",
        ("加微信", "私信我领", "扫码进群", "关注后私发"),
        "该内容引导站外联系或导流，属于垃圾信息，请站方核实处理。",
        2,
    ),
    Rule(
        "ai-unlabeled",
        "未添加AI标识/未添加AI标识",
        ("AI生成", "ai生成", "合成视频", "深度伪造", "换脸"),
        "该内容疑似为AI生成但未添加AI标识，请站方核实处理。",
        1,
    ),
)


def load_rules(path=None):
    """Load rule overrides from JSON, falling back to the built-in table."""
    if path is None:
        return list(DEFAULT_RULES)
    source = Path(path)
    if not source.is_file():
        return list(DEFAULT_RULES)
    raw = json.loads(source.read_text(encoding="utf-8"))
    # A file holding a bare string, number or null is a configuration error,
    # not a crash: every caller reports ValueError as a 409 and keeps running.
    if not isinstance(raw, (list, dict)):
        raise ValueError("rules must be a JSON list or an object with a rules list")
    rules = []
    for item in raw if isinstance(raw, list) else raw.get("rules", []):
        rules.append(
            Rule(
                str(item["key"]),
                str(item["report_type"]),
                tuple(str(word) for word in item.get("keywords", [])),
                str(item["explanation"]),
                int(item.get("weight", 1)),
                bool(item.get("image_evidence", False)),
            )
        )
    return rules or list(DEFAULT_RULES)


def image_evidence_types(rules):
    """Return the report types whose real form only accepts an image file."""
    return frozenset(
        rule.report_type for rule in rules if getattr(rule, "image_evidence", False)
    )


def _normalize(text):
    return re.sub(r"\s+", " ", str(text or "")).strip()




REPOST_MARKER_RE = re.compile(r"来自\s*微博极速版")


def own_text(text, repost_of=None):
    """Only the words the account wrote, without the forwarded content.

    A repost's own words sit between the client marker and the first @ or
    【 of the forwarded source. Keywords inside the media headline or body
    are not the account's speech, so they must not decide the complaint.
    """
    body = _normalize(text)
    if not repost_of:
        return body
    match = REPOST_MARKER_RE.search(body)
    if match:
        body = body[match.end():]
    for stop in ("@", "【"):
        index = body.find(stop)
        if index >= 0:
            body = body[:index]
    return body.strip()

def propose(text, rules=None, *, repost_of=None) -> Proposal:
    """Score the post text against the rules and return the best proposal."""
    rules = list(rules) if rules is not None else list(DEFAULT_RULES)
    body = own_text(text, repost_of)
    scores = []
    for rule in rules:
        hits = tuple(word for word in rule.keywords if word and word in body)
        if hits:
            scores.append((rule.weight * len(hits), rule, hits))
    if not scores:
        notes = ["未匹配到可投诉类型，请人工选择举报类型"]
        if repost_of:
            notes.append("该条为转发，可按转发内容判断")
        return Proposal("", "", "none", (), tuple(notes))
    return _best(scores, repost_of)


def propose_or_default(text, rules=None, *, repost_of=None, default_type="") -> Proposal:
    """Fall back to the operator configured default when nothing matches."""
    proposal = propose(text, rules, repost_of=repost_of)
    if proposal.report_type or not default_type:
        return proposal
    return Proposal(
        default_type,
        DEFAULT_EXPLANATION,
        "default",
        (),
        ("未匹配到关键词，使用配置的默认举报类型，请人工核对后再确认",),
    )


OCR_RULE_KEY = "ocr:rapidocr+windows"


def propose_ocr(assessment, rules=None) -> Proposal:
    """Draft from OCR text only, keeping the dual-evidence verdict visible.

    OCR text is a separate source from the account's own words, so it never
    goes through own_text(). A pass can become a normal proposal; a capped
    or manual verdict is left for the operator to look at the image.
    """
    rules = list(rules) if rules is not None else list(DEFAULT_RULES)
    words = tuple(str(word) for word in (getattr(assessment, "hit_words", ()) or ()) if str(word).strip())
    text = " ".join(words)
    verdict = str(getattr(assessment, "verdict", "manual") or "manual")
    passed = bool(getattr(assessment, "passed", False))
    manual = bool(getattr(assessment, "needs_manual_review", False))
    note = "来源=OCR(引擎=RapidOCR+Windows；双引擎一致={0}；框数={1}；最低 score={2})".format(
        "是" if getattr(assessment, "agree", False) else "否",
        getattr(assessment, "n_boxes", 0) or 0,
        getattr(assessment, "min_score", None),
    )
    proposal = propose(text, rules) if words else None
    if proposal is None or not proposal.report_type:
        notes = [note, "待看图：OCR 无关键词命中，请看图核对"]
        return Proposal("", "", "none", (), tuple(notes), OCR_RULE_KEY)
    notes = [note]
    notes.extend(proposal.notes or ())
    confidence = proposal.confidence
    if manual or not passed:
        notes.append("待看图：OCR 未通过双证门槛（{0}），请看图核对命中词".format(verdict))
        confidence = "low"
    explanation = proposal.explanation
    if len(explanation) > MAX_EXPLANATION_LENGTH:
        explanation = explanation[: MAX_EXPLANATION_LENGTH - 1] + "…"
    if proposal.matched:
        notes.insert(1, "命中=" + "、".join(proposal.matched))
    return Proposal(
        proposal.report_type,
        explanation,
        confidence,
        proposal.matched,
        tuple(notes),
        OCR_RULE_KEY,
    )


def _best(scores, repost_of):
    """Turn the highest scoring match into a proposal."""
    scores.sort(key=lambda item: (-item[0], item[1].key))
    score, rule, hits = scores[0]
    explanation = rule.explanation
    if len(explanation) > MAX_EXPLANATION_LENGTH:
        explanation = explanation[: MAX_EXPLANATION_LENGTH - 1] + "…"
    confidence = "high" if score >= 3 else ("medium" if score == 2 else "low")
    notes = []
    if repost_of:
        notes.append("该条为转发，理由按转发附带文字拟定")
    if len(scores) > 1:
        notes.append("同时匹配：" + "、".join(item[1].report_type for item in scores[1:4]))
    return Proposal(
        rule.report_type, explanation, confidence, hits, tuple(notes), rule.key
    )

LLM_RULE_KEY_PREFIX = "llm:"
MAX_QUOTE_LENGTH = 60
FALLBACK_NOTE = "已回退关键词规则"
# A free endpoint answers 429 after a handful of calls, so a rate limit is
# waited out behind a doubling backoff (2s, 4s, 8s, 16s, 32s) for up to
# six tries; a Retry-After header, when the endpoint sends one, wins over
# the step (capped). A 5xx is a different fault -- a hiccup, not a queue --
# and still gets a single retry after the first wait.
RETRY_STATUSES = frozenset({429, 500, 502, 503, 504})
RATE_LIMIT_ATTEMPTS = 6
RATE_LIMIT_BACKOFF_SECONDS = 2.0
RATE_LIMIT_MAX_WAIT_SECONDS = 60.0
RETRY_ATTEMPTS = 2
RETRY_BACKOFF_SECONDS = 2.0
# Successful model verdicts are memoised for the life of the process: the
# same post collected and then redrafted pays for one call, not two. The
# cache key covers the model, the normalised own text, the rule table and
# the configured default type, so a rules edit or a model switch can never
# serve a stale verdict. Keyword fallbacks are deliberately never cached,
# so a throttled post still asks the model again on the next run.
MODEL_CACHE_LIMIT = 512
_model_cache = {}
_model_cache_lock = threading.Lock()


def _rules_fingerprint(rules):
    material = "\n".join(
        "{0}|{1}|{2}|{3}|{4}".format(
            rule.key,
            rule.report_type,
            ",".join(rule.keywords),
            rule.explanation,
            rule.weight,
        )
        for rule in rules
    )
    return hashlib.sha256(material.encode("utf-8")).hexdigest()[:16]


def _model_cache_key(model, rules, fingerprint, default_type, text, repost_of):
    body = own_text(text, repost_of)
    return (model, fingerprint, default_type, hashlib.sha256(body.encode("utf-8")).hexdigest())


def _model_cache_key_for(chat, config, rules, fingerprint, default_type, text, repost_of):
    # The chat callable is part of the key: production shares llm.chat across
    # collect and redraft requests, so verdicts carry over, while a fresh
    # transport (or a test double) never inherits another transport's answer.
    endpoint = getattr(config, "endpoint", "") or getattr(config, "base_url", "")
    return _model_cache_key(
        (chat, endpoint, getattr(config, "model", "")),
        rules,
        fingerprint,
        default_type,
        text,
        repost_of,
    )


def _cache_get(key):
    with _model_cache_lock:
        return _model_cache.get(key)


def _cache_put(key, proposal):
    with _model_cache_lock:
        if key not in _model_cache and len(_model_cache) >= MODEL_CACHE_LIMIT:
            _model_cache.pop(next(iter(_model_cache)))
        _model_cache[key] = proposal

LLM_SYSTEM_PROMPT = """你是微博投诉理由的拟定助手。只做判断和填表，不评价作者，不推测动机。

可选投诉类型（必须逐字选自下表，不得自造）：
{types}

判断规则：
1. 只有正文里存在可以指认的违规内容时才选类型。只是情绪表达、立场分歧、单纯的转发转评、看不出违规，一律让 report_type 为空字符串。
2. quote 必须逐字照抄正文中连续出现的一小段（最多 60 字），用它证明你的判断；正文里找不到就留空。
3. explanation 不超过 140 字，只说明这条内容违反了什么，不要编造正文里没有的事实，不要写作者是谁。
4. 只输出一个 JSON 对象，前后不要有任何别的文字：
{{"report_type": "一级类型/具体原因 或 空字符串", "quote": "正文原句或空字符串", "explanation": "投诉理由", "confidence": "high|medium|low"}}"""


def _parse_reply(reply):
    """Accept a bare JSON object, a fenced one, or one wrapped in chatter."""
    text = str(reply or "").strip()
    if text.startswith("```"):
        text = re.sub(r"^```[A-Za-z]*\s*", "", text)
        text = re.sub(r"\s*```$", "", text)
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        raise ValueError("模型回复里没有 JSON 对象")
    try:
        data = json.loads(text[start : end + 1])
    except ValueError as error:
        raise ValueError("模型回复的 JSON 无法解析") from error
    if not isinstance(data, dict):
        raise ValueError("模型回复的 JSON 不是对象")
    return data


def _short(error):
    text = re.sub(r"\s+", " ", str(error)).strip()
    return text[:100] or error.__class__.__name__


class LlmPlanner:
    """Draft with the configured model, keeping the keyword scorer as fallback.

    A reply only becomes a proposal when its report type is one the form
    actually offers and its quote really occurs in the post. A made-up type, a
    paraphrase passed off as a quote, a timeout or a malformed reply all fall
    back to the keyword scorer and say why in the notes, so the operator never
    sees an unverified reason dressed up as a model judgement.
    """

    def __init__(
        self,
        rules=None,
        config=None,
        *,
        chat=None,
        default_type="",
        max_quote_length=MAX_QUOTE_LENGTH,
        sleep=None,
    ):
        self.rules = list(rules) if rules is not None else list(DEFAULT_RULES)
        self.config = config or llm.LlmConfig()
        self.default_type = default_type
        self.max_quote_length = max_quote_length
        self.report_types = tuple(sorted({rule.report_type for rule in self.rules}))
        self.stats = {"drafted": 0, "declined": 0, "fallback": 0, "retried": 0}
        self._chat = chat or llm.chat
        self._sleep = sleep

    @property
    def enabled(self):
        return self.config.configured

    def summary(self):
        """What a collect run actually used, for the status line and the audit."""
        return {
            "engine": "llm" if self.enabled else "keyword",
            "model": self.config.model if self.enabled else "",
            "drafted": self.stats["drafted"],
            "declined": self.stats["declined"],
            "fallback": self.stats["fallback"],
            "retried": self.stats["retried"],
            "cache_hits": self.stats.get("cache_hits", 0),
        }

    def prompt(self, text, repost_of=None):
        """The two chat messages for one post; the type list comes from the form."""
        types = "\n".join("- " + name for name in self.report_types)
        body = _normalize(text)[:1000] or "（正文为空）"
        user = "正文：\n{0}".format(body)
        if repost_of:
            user += "\n\n这是一条转发，投诉对象是这条转发本身，判断依据是转发时附带的文字。"
        return [
            {"role": "system", "content": LLM_SYSTEM_PROMPT.format(types=types)},
            {"role": "user", "content": user},
        ]

    def propose(self, text, repost_of=None) -> Proposal:
        """One blocking draft: model first when configured, keywords otherwise."""
        if not self.enabled:
            return propose_or_default(
                text, self.rules, repost_of=repost_of, default_type=self.default_type
            )
        key = _model_cache_key_for(
            self._chat,
            self.config,
            self.rules,
            _rules_fingerprint(self.rules),
            self.default_type,
            text,
            repost_of,
        )
        cached = _cache_get(key)
        if cached is not None:
            self.stats["cache_hits"] = self.stats.get("cache_hits", 0) + 1
            return cached
        try:
            proposal = self._read(self._reply(text, repost_of), text, repost_of)
        except (llm.LlmError, ValueError) as error:
            self.stats["fallback"] += 1
            return self._fallback(
                text, repost_of, "模型拟定失败（{0}）".format(_short(error))
            )
        _cache_put(key, proposal)
        self.stats["drafted" if proposal.report_type else "declined"] += 1
        return proposal

    def _reply(self, text, repost_of):
        """Ask the model, queueing behind a rate limit before giving up.

        A free endpoint answers 429 after a handful of calls, so one retry
        after two seconds almost never gets through -- a throttled run would
        quietly turn most of an account into keyword fallbacks. A 429 is
        therefore waited out behind a doubling backoff (2s, 4s, 8s, 16s,
        32s) for up to six tries, honouring Retry-After when sent. A 5xx is
        a hiccup rather than a queue and keeps its single retry; anything
        else (a bad key, a timeout) still fails on the first try.
        """
        attempt = 0
        while True:
            try:
                return self._chat(self.config, self.prompt(text, repost_of))
            except llm.LlmError as error:
                if error.status == 429 and attempt + 1 < RATE_LIMIT_ATTEMPTS:
                    wait = error.retry_after
                    if wait is None:
                        wait = RATE_LIMIT_BACKOFF_SECONDS * (2 ** attempt)
                elif error.status in RETRY_STATUSES and attempt + 1 < RETRY_ATTEMPTS:
                    wait = RETRY_BACKOFF_SECONDS
                else:
                    raise
                self.stats["retried"] += 1
                wait = min(max(float(wait), 0.0), RATE_LIMIT_MAX_WAIT_SECONDS)
                (self._sleep or time.sleep)(wait)
                attempt += 1

    def __call__(self, text, repost_of=None):
        """The collector runs inside the event loop, so the HTTP call gets a thread."""
        return asyncio.to_thread(self.propose, text, repost_of)

    def _read(self, reply, text, repost_of):
        data = _parse_reply(reply)
        # Models like to space out or full-width the separator; the form does not.
        report_type = re.sub(r"\s*[/／]\s*", "/", str(data.get("report_type") or "")).strip()
        explanation = str(data.get("explanation") or "").strip()
        quote = _normalize(data.get("quote"))
        confidence = str(data.get("confidence") or "").strip().lower()
        if report_type and report_type not in self.report_types:
            raise ValueError("模型给出的类型不在表单选项内")
        if not report_type:
            notes = ["模型判断该条不属于可投诉类型，请人工核对"]
            if explanation:
                notes.append("模型说明=" + explanation[:MAX_EXPLANATION_LENGTH])
            if repost_of:
                notes.append("该条为转发，可按转发附带文字判断")
            return Proposal(
                "", "", "none", (), tuple(notes), LLM_RULE_KEY_PREFIX + self.config.model
            )
        if confidence not in {"high", "medium", "low"}:
            confidence = "medium"
        if len(quote) > self.max_quote_length:
            quote = quote[: self.max_quote_length]
        if not quote or quote not in _normalize(text):
            raise ValueError("模型给出的原句在正文里找不到")
        if not explanation:
            explanation = DEFAULT_EXPLANATION
        if len(explanation) > MAX_EXPLANATION_LENGTH:
            explanation = explanation[: MAX_EXPLANATION_LENGTH - 1] + "…"
        notes = ["模型=" + self.config.model, "依据=" + quote]
        if repost_of:
            notes.append("该条为转发，理由按转发附带文字拟定")
        return Proposal(
            report_type,
            explanation,
            confidence,
            (quote,),
            tuple(notes),
            LLM_RULE_KEY_PREFIX + self.config.model,
        )

    def _fallback(self, text, repost_of, why):
        proposal = propose_or_default(
            text, self.rules, repost_of=repost_of, default_type=self.default_type
        )
        notes = tuple(proposal.notes) + (why + "，" + FALLBACK_NOTE,)
        return Proposal(
            proposal.report_type,
            proposal.explanation,
            proposal.confidence,
            proposal.matched,
            notes,
            proposal.rule_key,
        )


def build_planner(rules, config=None, *, default_type="", chat=None) -> LlmPlanner:
    """One drafter per run: the model when configured, the keyword scorer otherwise."""
    return LlmPlanner(rules, config, chat=chat, default_type=default_type)
