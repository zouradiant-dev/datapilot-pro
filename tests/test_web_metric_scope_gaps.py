"""Host-owned completion gaps for the finite invoice metric."""

import pytest

from datapilot.web.contracts import CreateTask
from datapilot.web.service import metric_scope_requirements

BASE = "海港账单按开票日期取 2026 年 4 月，已结清的金额合计多少人民币元？"


def task(question, *, goal_id="metric_1", metric_id="paid_invoice_revenue", causal=False):
    return CreateTask(
        question=question,
        causal_requested=causal,
        metrics=[
            {
                "goal_id": goal_id,
                "dataset_id": "00000000-0000-0000-0000-000000000001",
                "dataset_version": 1,
                "semantic_version": 1,
                "metric_id": metric_id,
                "metric_version": 1,
                "window": {"start": "2026-04-01", "end_exclusive": "2026-05-01"},
            }
        ],
    )


@pytest.mark.parametrize(
    "question",
    [
        BASE,
        "请汇总海港在 2026 年四月开票且状态为已结清的账单，按人民币元列示。",
        "只看海港的结清账单，开票日取 2026-04-01 至 2026-05-01 左闭右开，总计多少人民币元？",
        "雪松账单按开票日期取 2026 年七月，状态为已入账的金额合计是多少人民币元？",
        "以人民币元汇总雪松的已入账账单，开票日期从 2026-07-01 起且早于 2026-08-01。",
        "雪松在 2026 年七月份开的账单中，状态标为已入账的部分共多少人民币元？",
    ],
)
def test_covered_invoice_wording_preserves_scope(question):
    assert metric_scope_requirements(task(question)) == (False, [])


@pytest.mark.parametrize(
    "extra",
    [
        "只看客户甲。",
        "也列同比。",
        "也列环比。",
        "同时列出逐笔明细。",
        "同时列出逐行明细。",
        "日期改用收款日。",
        "改按付款日。",
    ],
)
def test_uncovered_invoice_requirement_enters_completion_scope(extra):
    causal, goals = metric_scope_requirements(task(f"{BASE} {extra}"))
    assert not causal and len(goals) == 1
    assert goals[0].goal_id != "metric_1"


def test_uncovered_invoice_requirements_share_one_stable_unused_goal():
    extras = ("只看客户甲。", "也列同比。", "同时列出逐笔明细。", "日期改用收款日。")
    question = " ".join((BASE, *extras))
    _, baseline = metric_scope_requirements(task(question))
    assert len(baseline) == 1
    request = task(question, goal_id=baseline[0].goal_id)
    first = metric_scope_requirements(request)
    assert first == metric_scope_requirements(request)
    causal, goals = first
    assert not causal and len(goals) == 1
    assert goals[0].goal_id != request.metrics[0].goal_id
    for extra in extras:
        _, single = metric_scope_requirements(task(f"{BASE} {extra}"))
        assert single[0].description in goals[0].description


def test_causal_explanation_and_existing_causal_flag():
    assert metric_scope_requirements(task(f"{BASE} 请解释造成变化的原因。")) == (True, [])
    assert metric_scope_requirements(task(BASE, causal=True)) == (True, [])


def test_unrelated_metrics_keep_their_existing_scope():
    question = "订阅流失率是多少？只看客户甲。也列同比。"
    assert metric_scope_requirements(task(question, metric_id="subscription_churn")) == (False, [])
