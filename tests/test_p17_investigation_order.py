"""Unit tests for P17 staged investigation-order evolution and efficiency gating."""

import pytest
from pydantic import ValidationError

from datapilot.operations.evolution import (
    InvestigationOrderCase,
    reflect_investigation_order,
    shadow_replay_investigation_order,
)
from datapilot.operations.investigation import (
    InvestigationPlaybook,
    InvestigationStep,
    PlaybookRule,
    ordered_followup_metrics,
)


def test_investigation_step_validation_and_conditional_ordering():
    with pytest.raises(ValidationError):
        InvestigationStep(step_kind="metric", metric_id=None)
    with pytest.raises(ValidationError):
        InvestigationStep(step_kind="document", metric_id="billing_collected")
    with pytest.raises(ValidationError):
        InvestigationStep(step_kind="metric", metric_id="mrr")  # unimplemented metric rejected

    rule = PlaybookRule(
        metric_id="billing_collected",
        direction="decrease",
        follow_up_metrics=["billing_collected", "billing_refunded"],
        steps=[
            InvestigationStep(
                step_kind="metric", metric_id="billing_collected", condition="always"
            ),
            InvestigationStep(step_kind="metric", metric_id="billing_refunded", condition="always"),
            InvestigationStep(
                step_kind="metric",
                metric_id="billing_retry_invoices",
                condition="on_unresolved",
            ),
            InvestigationStep(
                step_kind="metric",
                metric_id="billing_multiple_success_invoices",
                condition="on_critical",
            ),
            InvestigationStep(step_kind="document", condition="on_unresolved"),
        ],
    )
    # Normal warning pass only dispatches the two fast "always" metrics
    assert ordered_followup_metrics(rule, severity="warning", unresolved=False) == [
        "billing_collected",
        "billing_refunded",
    ]
    # Unresolved warning escalates to on_unresolved retry check
    assert ordered_followup_metrics(rule, severity="warning", unresolved=True) == [
        "billing_collected",
        "billing_refunded",
        "billing_retry_invoices",
    ]
    # Critical alert includes on_critical check immediately
    assert ordered_followup_metrics(rule, severity="critical", unresolved=False) == [
        "billing_collected",
        "billing_refunded",
        "billing_multiple_success_invoices",
    ]


def test_investigation_order_evolution_improves_latency_and_tool_calls():
    # Naive baseline checks expensive document & retry queries BEFORE fast payment/refund totals
    baseline = InvestigationPlaybook(
        playbook_id="naive_billing_order",
        rules=[
            PlaybookRule(
                metric_id="billing_collected",
                direction="decrease",
                follow_up_metrics=[
                    "billing_retry_invoices",
                    "billing_collected",
                    "billing_refunded",
                ],
                steps=[
                    InvestigationStep(step_kind="document", condition="always"),
                    InvestigationStep(
                        step_kind="metric",
                        metric_id="billing_retry_invoices",
                        condition="always",
                    ),
                    InvestigationStep(
                        step_kind="metric", metric_id="billing_collected", condition="always"
                    ),
                    InvestigationStep(
                        step_kind="metric", metric_id="billing_refunded", condition="always"
                    ),
                ],
            )
        ],
    )

    lat = {
        "billing_collected": 120,
        "billing_refunded": 130,
        "billing_retry_invoices": 350,
        "document": 900,
    }
    tools = {
        "billing_collected": 1,
        "billing_refunded": 1,
        "billing_retry_invoices": 2,
        "document": 3,
    }
    # 6 historical net-collection drop investigations:
    # 3 resolved by billing_collected, 2 by billing_refunded, 1 by billing_retry_invoices, 1 by doc
    cases = [
        InvestigationOrderCase(
            case_id="inv-1",
            metric_id="billing_collected",
            direction="decrease",
            severity="warning",
            resolving_steps=["billing_collected"],
            step_latency_ms=lat,
            step_tool_calls=tools,
        ),
        InvestigationOrderCase(
            case_id="inv-2",
            metric_id="billing_collected",
            direction="decrease",
            severity="warning",
            resolving_steps=["billing_collected"],
            step_latency_ms=lat,
            step_tool_calls=tools,
        ),
        InvestigationOrderCase(
            case_id="inv-3",
            metric_id="billing_collected",
            direction="decrease",
            severity="warning",
            resolving_steps=["billing_collected"],
            step_latency_ms=lat,
            step_tool_calls=tools,
        ),
        InvestigationOrderCase(
            case_id="inv-4",
            metric_id="billing_collected",
            direction="decrease",
            severity="warning",
            resolving_steps=["billing_refunded"],
            step_latency_ms=lat,
            step_tool_calls=tools,
        ),
        InvestigationOrderCase(
            case_id="inv-5",
            metric_id="billing_collected",
            direction="decrease",
            severity="warning",
            resolving_steps=["billing_refunded"],
            step_latency_ms=lat,
            step_tool_calls=tools,
        ),
        InvestigationOrderCase(
            case_id="inv-6",
            metric_id="billing_collected",
            direction="decrease",
            severity="critical",
            resolving_steps=["billing_retry_invoices"],
            step_latency_ms=lat,
            step_tool_calls=tools,
        ),
        InvestigationOrderCase(
            case_id="inv-7",
            metric_id="billing_collected",
            direction="decrease",
            severity="warning",
            resolving_steps=["document"],
            step_latency_ms=lat,
            step_tool_calls=tools,
        ),
    ]

    proposal = reflect_investigation_order(cases, baseline)
    assert proposal.playbook is not None
    report, details = shadow_replay_investigation_order(cases, baseline, proposal.playbook)
    assert report.gate_passed is True
    assert details["baseline"]["verified_conclusion_rate"] == 1.0
    assert details["candidate"]["verified_conclusion_rate"] == 1.0
    # Evolved order puts billing_collected + billing_refunded first -> cuts latency & tool calls!
    assert details["candidate"]["avg_tool_calls"] < details["baseline"]["avg_tool_calls"] * 0.5
    assert details["candidate"]["avg_latency_ms"] < details["baseline"]["avg_latency_ms"] * 0.5

    # Regressed order that drops document/retry (losing conclusions) is rejected!
    dropped = InvestigationPlaybook(
        playbook_id="incomplete_order",
        rules=[
            PlaybookRule(
                metric_id="billing_collected",
                direction="decrease",
                follow_up_metrics=["billing_collected"],
                steps=[
                    InvestigationStep(
                        step_kind="metric", metric_id="billing_collected", condition="always"
                    )
                ],
            )
        ],
    )
    bad_report, _ = shadow_replay_investigation_order(cases, baseline, dropped)
    assert bad_report.gate_passed is False
    assert "conclusion_rate_regressed" in bad_report.gate_reasons
