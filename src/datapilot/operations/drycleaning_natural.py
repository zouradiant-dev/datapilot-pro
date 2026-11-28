"""Project bounded POS questions to fixed public language and a local metric request."""

import re
import unicodedata
from dataclasses import dataclass
from types import MappingProxyType

from datapilot.contracts import AgentFailure
from datapilot.operations.drycleaning import _window
from datapilot.operations.drycleaning_plan import METRIC_LABELS, MONTH_TOKEN

PERIOD = "<期间>"
MAX_CUES = 24
INCOME_CHOICE_LABELS = ("实收列合计", "普通订单实收", "实收列减退款列")
_AMBIGUOUS = "收入待确认"
_DIFFERENCE = "实收列减退款列"
_ALIASES = MappingProxyType(
    {
        **{label: label for label in METRIC_LABELS},
        "实收列合计": "实收列",
        "实收列金额": "实收列",
        "报表上的实收": "实收列",
        "报表里的实收": "实收列",
        "报表实收": "实收列",
        "报表实收合计": "实收列",
        "普通订单实际收款": "普通订单实收",
        "普通订单实际收了多少": "普通订单实收",
        "普通订单实际收了多少钱": "普通订单实收",
        "普通订单实际上收了多少钱": "普通订单实收",
        "普通订单实际收了多少钱呢": "普通订单实收",
        "普通订单收了多少钱": "普通订单实收",
        "普通订单收了多少": "普通订单实收",
        "普通订单收款": "普通订单实收",
        "普通订单实际上收了": "普通订单实收",
        "普通订单实际收了": "普通订单实收",
        "退款合计": "退款",
        "退款总额": "退款",
        "退款金额": "退款",
        "退了多少钱": "退款",
        "退了多少": "退款",
        "一共退了多少钱": "退款",
        "订单一共多少钱": "订单金额",
        "订单合计金额": "订单金额",
        "订单有多少笔": "订单笔数",
        "订单有几笔": "订单笔数",
        "有多少单": "订单笔数",
        "有几单": "订单笔数",
        "多少单": "订单笔数",
        "几单": "订单笔数",
        "会员充了多少钱": "会员充值",
        "会员充值金额": "会员充值",
        "会员储值": "会员充值",
        "会员消费金额": "会员消费",
        "会员余额消费": "会员消费",
        "会员余额花了多少钱": "会员消费",
        "收了多少单衣服": "收衣",
        "取了多少单衣服": "取衣",
        _DIFFERENCE: _DIFFERENCE,
        "实收列合计减去退款列合计": _DIFFERENCE,
        "实收列合计减退款列合计": _DIFFERENCE,
        "实收列减去退款列": _DIFFERENCE,
        "实收列扣除退款列": _DIFFERENCE,
        "报表实收减退款": _DIFFERENCE,
        "报表实收扣掉退款": _DIFFERENCE,
        "报表实收减去退款": _DIFFERENCE,
        "报表实收扣除退款": _DIFFERENCE,
        "报表实收减掉退款": _DIFFERENCE,
        "报表上实收减去退款": _DIFFERENCE,
        "实际收入": _AMBIGUOUS,
        "实际收款": _AMBIGUOUS,
        "总收入": _AMBIGUOUS,
        "收入": _AMBIGUOUS,
        "实收": _AMBIGUOUS,
        "实际收了多少钱": _AMBIGUOUS,
        "实际收了多少": _AMBIGUOUS,
        "一共收了多少钱": _AMBIGUOUS,
        "收了多少钱": _AMBIGUOUS,
        "收了多少": _AMBIGUOUS,
    }
)
_HEAD = frozenset(
    {
        "请",
        "请问",
        "我想知道",
        "我想看",
        "给我",
        "帮我",
        "帮我看",
        "帮我看看",
        "帮忙",
        "查",
        "查一下",
        "看",
        "看下",
        "看一下",
        "看看",
        "统计",
        "统计一下",
        "算",
        "算下",
        "算一下",
        "计算",
        "计算一下",
        "汇总",
        "汇总一下",
        "算一算",
        "店里",
        "咱们店",
        "一共",
        "总共",
        "分别",
    }
)
_GROUPED = frozenset({"按月", "每月", "逐月", "分月", "每个月"})
_TIME_LINKS = frozenset({"的", "里", "内", ","})
_ASK = frozenset({"合计", "一共", "有多少", "是多少", "多少", "吗", "呢"})
_MONEY_ASK = frozenset({"是多少钱", "多少钱"})
_COUNT_METRICS = frozenset({"pos_order_count", "pos_received_orders", "pos_picked_up_orders"})
_JOIN = frozenset(
    {
        "、",
        ",",
        "和",
        "及",
        "以及",
        "与",
        "还有",
        "和它的",
        "顺便看看",
        "另外",
        ",还有",
        ",以及",
        ",顺便看看",
        ",另外",
    }
)


def _literal_tokens(values):
    return "|".join(
        re.escape(value) for value in sorted(values, key=lambda value: (-len(value), value))
    )


_COMPARISON_HEAD = re.compile(_literal_tokens(_HEAD | {"我想", "我想请你", "想请你", "请你"}))
_COMPARISON_PREFIX = r"(?:(?:对比|比较|对照)(?:一下)?|分别(?:看看?|查一下|查))"
_COMPARISON_START = re.compile(_COMPARISON_PREFIX)
_COMPARISON = re.compile(
    rf"{_COMPARISON_PREFIX}"
    rf"(?P<first>{MONTH_TOKEN.pattern})(?:和|与|及|、|,)"
    rf"(?P<second>{MONTH_TOKEN.pattern})(?:[,、:]|分别|各自|的)*"
    r"(?P<measures>.+)"
)
_TOKEN_VALUES = MappingProxyType(
    {
        cue: cue
        for cue in (
            set(_ALIASES)
            | _HEAD
            | _GROUPED
            | _TIME_LINKS
            | _ASK
            | _MONEY_ASK
            | _JOIN
            | {PERIOD, "对比"}
        )
    }
)
SAFE_CUES = frozenset(_TOKEN_VALUES)
SAFE_INTENTS = frozenset({*METRIC_LABELS.values(), "pos_receipt_less_refunds"})
_TOKEN = re.compile(_literal_tokens(SAFE_CUES))


@dataclass(frozen=True)
class NaturalQuestion:
    canonical_question: str
    cues: tuple[str, ...]
    intents: tuple[str, ...]
    period_questions: tuple[str, ...] = ()


def _unsupported():
    return AgentFailure(
        "P9_QUESTION_UNSUPPORTED",
        "暂时无法安全理解这个问法。请只写月份和要查询的报表指标。",
    )


def _month_required():
    return AgentFailure("P9_MONTH_REQUIRED", "请注明具体月份，或选择按月汇总。")


def _comparison_unsupported():
    return AgentFailure(
        "P9_COMPARISON_UNSUPPORTED",
        "请指定两个不同月份和同一组指标，例如「对比九月和十月的退款总额」。",
    )


def _normalize(question):
    if not isinstance(question, str) or len(question) > 200:
        raise _unsupported()
    text = unicodedata.normalize("NFKC", question)
    if re.search(r"\d\s+\d", text):
        raise _unsupported()
    text = re.sub(r"\s+", "", text).rstrip("?!.。")
    if not text or PERIOD in text or len(text) > 200:
        raise _unsupported()
    return text


def _lex(text):
    # Caller strings never reach the model. Only fixed lexicon values are returned.
    months = list(MONTH_TOKEN.finditer(text))
    if len(months) > 1:
        raise _month_required()
    month = None
    if months:
        if _window(text) is False:
            raise _month_required()
        match = months[0]
        month = match[0]
        text = text[: match.start()] + PERIOD + text[match.end() :]
    cues = []
    start = 0
    while start < len(text):
        match = _TOKEN.match(text, start)
        if match is None or len(cues) == MAX_CUES:
            raise _unsupported()
        cues.append(_TOKEN_VALUES[match[0]])
        start = match.end()
    return month, tuple(cues)


def _request(question):
    month, cues = _lex(question)
    idx = 0
    period_seen = False
    while idx < len(cues) and (cue := cues[idx]) in _HEAD | _GROUPED | _TIME_LINKS | {PERIOD}:
        if cue == PERIOD or cue in _GROUPED:
            if period_seen:
                raise _month_required()
            period_seen = True
        idx += 1
    if not period_seen:
        raise _month_required()

    labels = []
    while idx < len(cues):
        label = _ALIASES.get(cues[idx])
        if not label:
            raise _unsupported()
        labels.append(label)
        idx += 1
        while idx < len(cues) and (cue := cues[idx]) in _ASK | _MONEY_ASK:
            if cue in _MONEY_ASK and METRIC_LABELS.get(label) in _COUNT_METRICS:
                raise _unsupported()
            idx += 1
        if idx == len(cues):
            break
        if cues[idx] not in _JOIN or idx + 1 == len(cues):
            raise _unsupported()
        idx += 1
    if (
        not labels
        or len(set(labels)) != len(labels)
        or (len(labels) != 1 and {_DIFFERENCE, _AMBIGUOUS}.intersection(labels))
    ):
        raise _unsupported()
    return month or "按月", cues, tuple(labels)


def _find_comparison(text):
    start = 0
    while start < len(text):
        if _COMPARISON_START.match(text, start):
            comparison = _COMPARISON.fullmatch(text, start)
            if comparison is None:
                raise _comparison_unsupported()
            return comparison
        if not (head := _COMPARISON_HEAD.match(text, start)):
            return None
        start = head.end()
    return None


def _period_request(question):
    text = _normalize(question)
    comparison = _find_comparison(text)
    if comparison is None:
        period, cues, labels = _request(text)
        return (period,), cues, labels

    first, second = comparison["first"], comparison["second"]
    left, right = _window(first), _window(second)
    if (
        not left
        or not right
        or (left[1] == right[1] and (left[0] == right[0] or None in (left[0], right[0])))
    ):
        raise _comparison_unsupported()
    try:
        _, local_cues, labels = _request(first + comparison["measures"])
    except AgentFailure:
        raise _comparison_unsupported() from None
    cues = ("对比", PERIOD, "和", PERIOD, *local_cues[1:])
    if len(cues) > MAX_CUES:
        raise _comparison_unsupported()
    if len(labels) > 3:
        raise AgentFailure("P9_GOAL_LIMIT", "两个月对比每次最多核验三项指标，请缩小范围。")
    return (first, second), cues, labels


def income_choices(question: str) -> tuple[str, ...]:
    """Keep the entire requested period when presenting an ambiguous income choice."""
    try:
        periods, _, labels = _period_request(question)
    except AgentFailure:
        return ()
    if labels != (_AMBIGUOUS,):
        return ()
    prefix = periods[0] if len(periods) == 1 else "对比" + "和".join(periods) + "，"
    return tuple(prefix + label for label in INCOME_CHOICE_LABELS)


def project(question: str) -> NaturalQuestion:
    periods, cues, labels = _period_request(question)
    if labels == (_AMBIGUOUS,):
        raise AgentFailure(
            "P9_METRIC_AMBIGUOUS",
            "实际收入可能指实收列合计、普通订单实收或实收减退款。请选择口径。",
        )
    intents = tuple(
        "pos_receipt_less_refunds" if label == _DIFFERENCE else METRIC_LABELS[label]
        for label in labels
    )
    if len(set(intents)) != len(intents):
        raise _unsupported()
    questions = tuple(period + "、".join(labels) for period in periods)
    return NaturalQuestion(questions[0], cues, intents, questions if len(questions) == 2 else ())
