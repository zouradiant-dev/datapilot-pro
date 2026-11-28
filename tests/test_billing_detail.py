from datetime import date
from types import SimpleNamespace
from uuid import NAMESPACE_URL, uuid5

import pytest

from datapilot.semantics.contracts import MetricWindow
from datapilot.web.billing_cues import SAFE_CUES, features
from datapilot.web.billing_detail import project_detail
from datapilot.web.billing_trace import RefundLink, TraceSource

QUESTION = "2025年5月美元净收款是多少？把涉及四月收款的退款单列出来"


@pytest.mark.parametrize(
    "question,window,expected_payment",
    [
        (QUESTION, None, date(2025, 4, 1)),
        (
            "五月美元净收款是多少？把涉及四月收款的退款单列出来",
            MetricWindow(start=date(2025, 5, 1), end_exclusive=date(2025, 6, 1)),
            date(2025, 4, 1),
        ),
        (
            "2025年1月美元净收款是多少？把涉及2024年12月收款的退款单列出来",
            None,
            date(2024, 12, 1),
        ),
    ],
)
def test_compound_question_resolves_two_months_locally(question, window, expected_payment):
    projected, issue = features(question, window)
    assert issue is None and projected is not None and projected.net
    assert set(projected.metrics) == {"billing_collected", "billing_refunded"}
    assert set(projected.cues) <= SAFE_CUES and question not in projected.cues
    assert projected.refund_detail.currency == "USD"
    assert projected.refund_detail.payment_window.start == expected_payment
    assert projected.refund_detail.payment_window.end_exclusive == projected.window.start
    assert projected.refund_detail.refund_window == projected.window


@pytest.mark.parametrize(
    "question",
    [
        QUESTION.replace("四月", "三月"),
        QUESTION.replace("四月", "2024年4月"),
        QUESTION.replace("美元", ""),
        QUESTION.replace("2025年5月", "五月"),
        QUESTION + "，只看客户 demo@example.invalid",
        QUESTION + "，还要按账单汇率折算",
    ],
)
def test_compound_question_does_not_silently_drop_new_conditions(question):
    projected, issue = features(question)
    assert projected is None and issue


def test_detail_distinguishes_empty_exhaustive_and_incomplete_results():
    projected, _ = features(QUESTION)
    goal = projected.refund_detail

    def source(role, start, end):
        return TraceSource(
            entity=role,
            purpose="month",
            dataset_id=str(uuid5(NAMESPACE_URL, role)),
            dataset_version=1,
            semantic_version=1,
            metric_version=1,
            source_sha256="a" * 64,
            context_sha256="b" * 64,
            query_sha256="c" * 64,
            result_sha256="d" * 64,
            coverage_start=start,
            coverage_end_exclusive=end,
        )

    monthly = SimpleNamespace(
        sources=[
            source("payment_attempts", date(2025, 4, 10), date(2025, 6, 1)),
            source("refund_events", date(2025, 5, 1), date(2025, 6, 1)),
        ],
        refund_links=[],
        successful_refunds=0,
    )
    withheld = project_detail(goal, monthly)
    assert withheld.status == "unavailable" and withheld.gaps == [
        "payment_attempts_coverage_incomplete"
    ]
    known = RefundLink(
        refund_id="REF-MAY",
        refund_date=date(2025, 5, 1),
        payment_id="PAY-APR",
        payment_date=date(2025, 4, 15),
        invoice_id="INV-APR",
        amount="15.00",
        currency="USD",
    )
    monthly.refund_links = [known]
    monthly.successful_refunds = 2
    result = project_detail(goal, monthly)
    assert result.status == "partial" and result.links == [known]
    assert "refund_links_unverified" in result.gaps
    monthly.sources[0] = source("payment_attempts", date(2025, 4, 1), date(2025, 6, 1))
    monthly.refund_links = []
    monthly.successful_refunds = 0
    assert project_detail(goal, monthly).status == "complete"
