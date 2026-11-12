import pytest

from datapilot.contracts import AgentFailure
from datapilot.operations.drycleaning import answer

ORDINARY = (
    "2026-10-31",
    "synthetic-1",
    "普通订单",
    "微信",
    None,
    "50.20",
    "50.20",
    None,
    None,
    None,
    "2026-10-31",
    "2026-11-02",
)
WALLET = (
    "2026-11-01",
    "synthetic-2",
    "会员消费",
    "会员余额",
    None,
    "10",
    None,
    None,
    "10",
    None,
    "2026-11-01",
    None,
)
RECHARGE = (
    "2026-10-01",
    "synthetic-3",
    "充值",
    "现金",
    None,
    None,
    "100",
    "100",
    None,
    None,
    None,
    None,
)
REFUND = (
    "2026-11-02",
    "synthetic-1",
    "退款",
    "原路退回",
    None,
    None,
    None,
    None,
    None,
    "20.01",
    None,
    None,
)


def test_order_and_funds_are_counted_on_distinct_confirmed_grains():
    rows = [ORDINARY, WALLET, RECHARGE, REFUND]
    result = answer("按月统计订单金额和笔数", rows)
    assert result["status"] == "answered"
    values = {(row["期间"], row["指标"]): row["数值"] for row in result["rows"]}
    assert values == {
        ("2026-10", "订单金额"): "50.20",
        ("2026-10", "订单笔数"): 1,
        ("2026-11", "订单金额"): "10.00",
        ("2026-11", "订单笔数"): 1,
    }
    assert answer("10月普通订单实收多少", rows)["rows"][0]["数值"] == "50.20"
    recharge = answer("10月会员充值和消费", rows)
    assert recharge["rows"][0]["数值"] == "100.00"
    assert "未见可确认的会员消费" in recharge["message"]
    assert "synthetic-" not in str(result)


def test_refund_attribution_checks_unique_original_chronology_and_limit():
    question = "按日统计原交易类型跨月部分退款"
    result = answer(question, [ORDINARY, REFUND])
    assert result["rows"] == [
        {"期间": "2026-11-02", "指标": "退款", "分类": "普通订单", "数值": "20.01", "单位": "元"}
    ]
    assert answer(question, [ORDINARY, ORDINARY, REFUND])["status"] == "unavailable"
    overpaid = (*REFUND[:9], "30.20", *REFUND[10:])
    next_refund = ("2026-11-03", *overpaid[1:])
    assert answer(question, [ORDINARY, REFUND, next_refund])["status"] == "unavailable"
    earlier_refund = ("2026-09-03", *REFUND[1:])
    assert answer(question, [ORDINARY, earlier_refund])["status"] == "unavailable"
    assert answer("按支付方式统计退款", [REFUND])["status"] == "unavailable"


def test_payment_method_split_does_not_duplicate_order_amount():
    wechat = (*ORDINARY[:6], "45.00", *ORDINARY[7:])
    card = (*ORDINARY[:3], "支付宝", *ORDINARY[4:6], "5.20", *ORDINARY[7:])
    result = answer("10月按支付方式统计普通订单实收", [wechat, card])
    assert {row["分类"]: row["数值"] for row in result["rows"]} == {
        "微信": "45.00",
        "支付宝": "5.20",
    }
    assert answer("10月微信普通订单实收", [wechat, card])["rows"][0]["数值"] == "45.00"
    assert answer("10月订单金额", [wechat, card])["rows"][0]["数值"] == "50.20"
    assert answer("10月普通订单实收", [ORDINARY, ORDINARY])["status"] == "unavailable"


def test_month_ambiguity_and_unavailable_financial_or_delivery_claims():
    prior = ("2025-10-01", *RECHARGE[1:])
    assert answer("10月订单金额", [ORDINARY, prior])["status"] == "unavailable"
    assert answer("2026-10订单金额", [ORDINARY, prior])["status"] == "answered"
    for question in ("准确利润是多少", "超时率多少", "外部净实收"):
        assert answer(question, [ORDINARY])["status"] == "unavailable"
    for question in ("10月1日订单金额", "2026年10月和11月订单金额", "为什么订单金额减少"):
        assert answer(question, [ORDINARY])["status"] == "unsupported"


def test_explicit_pos_column_difference_follows_posting_month():
    october_refund = ("2026-10-02", "synthetic-september", *REFUND[2:])
    rows = [ORDINARY, WALLET, RECHARGE, REFUND, october_refund]
    result = answer("十月份实收列减退款列", rows)
    assert result["status"] == "answered"
    assert {row["期间"] for row in result["rows"]} == {"2026-10"}
    assert {row["指标"]: row["数值"] for row in result["rows"]} == {
        "实收列合计": "150.20",
        "退款列合计": "20.01",
        "实收减退款（报表口径）": "130.19",
    }
    assert "充值" in result["message"] and "会员余额" in result["message"]
    assert {
        row["指标"]: row["数值"] for row in answer("2026-11实收列合计减去退款列合计", rows)["rows"]
    }["实收减退款（报表口径）"] == "-20.01"


def test_pos_column_difference_requires_unambiguous_scope_and_valid_postings():
    ambiguous = answer("计算一下十月份的总收入，要减去退款", [ORDINARY])
    assert ambiguous["status"] == "unavailable" and not ambiguous["rows"]
    assert "十月份实收列减退款列" in ambiguous["message"]
    question = "十月份实收列减退款列"
    for rows in ([REFUND], [ORDINARY, ORDINARY], [ORDINARY, ("2025-10-01", *ORDINARY[1:])]):
        assert answer(question, rows)["status"] == "unavailable"
    for other in ("十月实收减退款", "十月微信实收列减退款列", "十月实收列减退款列按原交易日期"):
        assert answer(other, [ORDINARY])["status"] == "unsupported"
    with pytest.raises(AgentFailure):
        answer(question, [(*RECHARGE[:6], None, *RECHARGE[7:])])
    with pytest.raises(AgentFailure):
        answer("11月实收列减退款列", [(*REFUND[:9], None, *REFUND[10:])])


def test_invalid_money_and_dates_fail_closed_without_echoing_input():
    invalid = (*ORDINARY[:6], "sensitive-invalid", *ORDINARY[7:])
    with pytest.raises(AgentFailure) as exc_info:
        answer("普通订单实收", [invalid])
    assert exc_info.value.error.code == "DRYCLEANING_DATA_INVALID"
    assert "sensitive-invalid" not in exc_info.value.error.message
    with pytest.raises(AgentFailure):
        answer("订单金额", [("not-a-date", *ORDINARY[1:])])
