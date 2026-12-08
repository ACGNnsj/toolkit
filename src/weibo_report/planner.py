"""Propose a complaint reason for one collected post.

The planner is deliberately a small, auditable keyword scorer: it never
guesses silently. Every proposal carries the rule that matched, and a post
that matches nothing comes back with an empty report_type so the operator has
to choose instead of inheriting a made-up reason.
"""

import json
import re
from dataclasses import dataclass, field
from pathlib import Path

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
        ("开盒", "人肉", "户籍信息", "身份证号", "手机号曝光"),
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


def propose(text, rules=None, *, repost_of=None) -> Proposal:
    """Score the post text against the rules and return the best proposal."""
    rules = list(rules) if rules is not None else list(DEFAULT_RULES)
    body = _normalize(text)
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
