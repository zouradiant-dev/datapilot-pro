import json
from datetime import date
from pathlib import Path

import pytest

from datapilot.semantics.contracts import MetricWindow
from datapilot.web.billing_cues import (
    AMBIGUOUS_ISSUE,
    MONTH_ISSUE,
    PRIVACY_ISSUE,
    SAFE_CUES,
    UNSUPPORTED_ISSUE,
    features,
)

GOLD = json.loads(
    Path(__file__).with_name("fixtures").joinpath("billing_intent_cases.json").read_text("utf-8")
)


@pytest.mark.parametrize("case", GOLD["cases"], ids=lambda case: case["id"])
def test_frozen_local_projection(case):
    result, issue = features(case["question"])
    if case["outcome"] == "proposal":
        assert issue is None
        assert result.window.start.isoformat()[:7] == case["month"]
        assert result.metrics == tuple(case["metrics"])
        assert result.cues and set(result.cues) <= SAFE_CUES
        assert not any(char.isdecimal() for cue in result.cues for char in cue)
    elif case["outcome"] == "local_trace":
        assert result is None and issue == PRIVACY_ISSUE
    elif case["outcome"] == "clarify":
        assert result is None and issue in {AMBIGUOUS_ISSUE, MONTH_ISSUE}
    else:
        assert result is None and issue in {UNSUPPORTED_ISSUE, PRIVACY_ISSUE}


@pytest.mark.parametrize(
    "question",
    [
        "2025年3月那个月开的票里实际收款是多少？",
        "请查2025年8月有效开票金额和实际收款，都按开票日期算。",
        "2025年9月重试发票数，按第二次支付尝试落在六月来数。",
        "给我两个数就行：2025年2月实际收款。",
        "2025年5月不查实际收款，只算有效开票金额。",
        "2025年5月成功收款，按产品类别分开统计。",
        "2025年5月只查新客的实际收款。",
        "2025年5月实际收款，1000以上的才算。",
        "2025年5月实际收款，只算星期一。",
        "2025年5月成功收款，截至5月7日。",
        "2025年5月我们有几张作废发票？",
        "请问2025年5月实际到账总额是多少？",
        "2025年5月银行到账的金额和成功收款金额各是多少？",
    ],
)
def test_qualifier_checks_preserve_request_scope(question):
    assert features(question)[0] is None


@pytest.mark.parametrize(
    "question",
    [
        "2025年4月实收，客户姓名是合成用户。",
        "2025年4月实收。联系邮箱 billing@example.invalid。",
        "2025年4月查 INV-SYN-A118 的实际收款。",
    ],
)
def test_private_markers_stay_out_of_any_result_and_issue(question):
    assert features(question) == (None, PRIVACY_ISSUE)


def test_novel_compositions_produce_stable_cues_without_echoing_input_or_month():
    first, _ = features("请问2025年9月的作废开票金额与实际收款总额是多少？")
    second, _ = features("统计２０２４－１２成功收款，以及已作废的发票金额。")
    assert first.metrics == second.metrics == ("billing_void_invoiced", "billing_collected")
    assert first.cues != second.cues
    assert set(first.cues) | set(second.cues) <= SAFE_CUES
    assert {"支付金额合计", "已作废发票"} <= set(first.cues) & set(second.cues)
    assert first.window != second.window
    assert not (set(first.metrics) & set(first.cues))
    assert second.window.end_exclusive == date(2025, 1, 1)


def test_selected_window_does_not_override_ambiguous_or_conflicting_question():
    window = MetricWindow(start=date(2024, 2, 1), end_exclusive=date(2024, 3, 1))
    assert features("五月实收多少钱？", window) == (None, MONTH_ISSUE)
    assert features("2024年5月实际收款？", window) == (None, MONTH_ISSUE)
    assert features("2024年13月实际收款？", window) == (None, MONTH_ISSUE)
    result, issue = features("2024年2月实际收款？", window)
    assert issue is None and result.window == window
