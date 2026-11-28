"""Project the approved refund subset from scoped reconciliation after report verification."""

from typing import Literal

from datapilot.contracts import AgentFailure
from datapilot.ingestion.contracts import DTO
from datapilot.reporting.billing import BillingRefundDetail
from datapilot.web.billing_trace import (
    ReconciliationRequest,
    RefundLink,
    TraceSource,
    reconcile_month,
)
from datapilot.web.store import deny


class RefundDetailView(DTO):
    goal: BillingRefundDetail
    status: Literal["complete", "partial", "unavailable"]
    links: list[RefundLink]
    sources: list[TraceSource]
    gaps: list[str]


def project_detail(goal, monthly):
    window = goal.payment_window
    links = [
        row
        for row in monthly.refund_links
        if row.currency == goal.currency and window.start <= row.payment_date < window.end_exclusive
    ]
    gaps = []
    coverage = {source.entity: source for source in monthly.sources if source.purpose == "month"}
    for role, required in (("payment_attempts", window), ("refund_events", goal.refund_window)):
        source = coverage.get(role)
        if (
            not source
            or source.coverage_start > required.start
            or source.coverage_end_exclusive < required.end_exclusive
        ):
            gaps.append(role + "_coverage_incomplete")
    if monthly.successful_refunds != len(monthly.refund_links):
        gaps.append("refund_links_unverified")
    return RefundDetailView(
        goal=goal,
        status=("partial" if links else "unavailable") if gaps else "complete",
        links=links,
        sources=monthly.sources,
        gaps=gaps,
    )


async def approved_refund_detail(product, run_id, actor):
    row = product.store.run(run_id)
    payload = row["payload"]
    _, generations = product.check_dispatch_authority(run_id, payload)
    view, report = await product.inspect(run_id, actor=actor)
    if not (view.report_available and report):
        deny("REPORT_NOT_READY", "No currently verified authorized report is available")
    scope = report.authorization_scope
    goal = scope.billing_refund_detail
    if not goal or not scope.billing_pair:
        deny("BILLING_TRACE_REVIEW", "报告未批准此退款明细目标。")
    try:
        monthly = await reconcile_month(
            product,
            ReconciliationRequest(
                billing_pair=scope.billing_pair, month=goal.refund_window.start.isoformat()[:7]
            ),
            actor,
        )
        detail = project_detail(goal, monthly)
    except AgentFailure as exc:
        if exc.error.code not in {
            "BILLING_TRACE_CONFLICT",
            "BILLING_TRACE_EVIDENCE",
            "BILLING_TRACE_LIMIT",
            "BILLING_TRACE_REVIEW",
        }:
            raise
        detail = RefundDetailView(
            goal=goal, status="unavailable", links=[], sources=[], gaps=[exc.error.code]
        )
    reviewed = None
    if product.policy.reviewed_metric_policy and row.get("cache_approval"):
        from datapilot.web.metric_cache import ReviewedMetric

        reviewed = ReviewedMetric(product.store, row)
    with product.store.transaction() as conn:
        current, _ = product.publication_guard(conn, run_id, payload, generations, reviewed)
        product.store.active_session(conn, actor)
        if current["processed_seq"] < current["command_seq"]:
            deny("REPORT_NOT_READY", "No currently verified authorized report is available")
    return detail
