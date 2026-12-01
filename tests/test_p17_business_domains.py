"""Domain tests for P13/P17 proactive monitoring & evolution on drycleaning POS and billing."""

import json
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest

from datapilot.operations.evolution import (
    PlaybookReplayCase,
    ReplayCase,
    default_domain_playbook,
    evaluate_signal_cases,
    reflect_playbook,
    reflect_signal_policy,
    shadow_replay_playbook,
    shadow_replay_signal,
)
from datapilot.operations.investigation import match_playbook
from datapilot.operations.signals import (
    DEFAULT_P13_PARAMS,
    Held,
    SignalEvent,
    SignalPolicy,
    compare,
)
from datapilot.semantics.contracts import MetricValue


def _signal_event(metric_id: str, direction: str, severity: str, unit: str = "CNY") -> SignalEvent:
    base = date(2025, 2, 10)
    return SignalEvent.model_validate_json(
        json.dumps(
            {
                "signal_id": "a" * 64,
                "policy_id": f"pol_{metric_id}",
                "approval_sha256": "b" * 64,
                "dataset_id": "00000000-0000-4000-8000-000000000017",
                "dataset_version": 1,
                "source_sha256": "c" * 64,
                "metric_id": metric_id,
                "metric_version": 1,
                "metric_sha256": "d" * 64,
                "semantic_version": 1,
                "semantic_sha256": "e" * 64,
                "watermark": "2025-06-02",
                "direction": direction,
                "severity": severity,
                "comparison": {
                    "unit": unit,
                    "baseline": "5000",
                    "current": "3200" if direction == "decrease" else "7800",
                    "delta": "-1800" if direction == "decrease" else "2800",
                    "relative_change": "-0.36" if direction == "decrease" else "0.56",
                    "severity": severity,
                },
                "references": [
                    {
                        "evidence_id": f"00000000-0000-4000-8000-00000000000{i + 1}",
                        "verification_id": f"00000000-0000-4000-8000-00000000001{i + 1}",
                        "window": {
                            "start": (base + timedelta(days=28 * i)).isoformat(),
                            "end_exclusive": (base + timedelta(days=28 * (i + 1))).isoformat(),
                        },
                        "evidence_sha256": "1" * 64,
                        "verification_sha256": "2" * 64,
                    }
                    for i in range(4)
                ],
            }
        )
    )


def test_drycleaning_pos_signal_evolution_and_playbook():
    # POS SignalPolicy does not require SaaS amount_storage
    policy = SignalPolicy(
        schema_version="p13-signal-policy-v1",
        policy_id="drycleaning_net_receipt",
        dataset_id="00000000-0000-4000-8000-000000000017",
        dataset_version=1,
        source_sha256="0" * 64,
        metric_id="pos_receipt_less_refunds",
        metric_version=1,
        metric_sha256="1" * 64,
        semantic_version=1,
        semantic_sha256="2" * 64,
        amount_storage=None,
        complete_from=date(2024, 1, 1),
        watermark=date(2024, 11, 25),
        coverage_complete=True,
        calendar_comparable=True,
    )
    assert policy.metric_id == "pos_receipt_less_refunds"

    cases = [
        # Slow seasonal decline in dry-cleaning net receipts (missed by static P13)
        ReplayCase(
            case_id="pos-drift-1",
            metric_id="pos_receipt_less_refunds",
            end=date(2024, 6, 3),
            values=["10000", "9200", "8450", "7600"],
            expected_incident=True,
        ),
        # Sharp refund surge (caught by static & evolved)
        ReplayCase(
            case_id="pos-refund-spike-1",
            metric_id="pos_refund_total",
            end=date(2024, 7, 1),
            values=["400", "410", "390", "720"],
            expected_incident=True,
        ),
        # Borderline normal fluctuation (~26.5% noise)
        ReplayCase(
            case_id="pos-noise-1",
            metric_id="pos_receipt_less_refunds",
            end=date(2024, 8, 5),
            values=["10000", "10100", "9900", "7350"],
            expected_incident=False,
        ),
        # Isolated Double-11 promotional recharge spike (calendar event)
        ReplayCase(
            case_id="pos-promo-1",
            metric_id="pos_member_recharge",
            end=date(2024, 11, 18),
            values=["3000", "3050", "2980", "6500"],
            expected_incident=False,
            calendar_event=True,
        ),
    ]
    feedback = [
        {
            "delivery_id": str(uuid4()),
            "metric_id": "pos_receipt_less_refunds",
            "label": "missed_drift",
            "note": "淡季连续四周净实收缓步下滑未告警",
        },
        {
            "delivery_id": str(uuid4()),
            "metric_id": "pos_receipt_less_refunds",
            "label": "false_positive_threshold",
            "note": "26%左右门店日常波动属正常",
        },
        {
            "delivery_id": str(uuid4()),
            "metric_id": "pos_member_recharge",
            "label": "false_positive_calendar",
            "note": "双十一充值活动日",
        },
    ]

    proposal = reflect_signal_policy(feedback, cases, DEFAULT_P13_PARAMS)
    assert proposal.detector_params is not None
    assert proposal.detector_params.enable_monotonic_drift is True
    assert proposal.detector_params.revenue_warning_rel == Decimal("0.30")
    assert date(2024, 11, 17) in proposal.detector_params.extra_excluded_days

    replay = shadow_replay_signal(cases, DEFAULT_P13_PARAMS, proposal.detector_params)
    assert replay.gate_passed is True
    assert replay.baseline.fn == 1 and replay.baseline.fp == 2
    assert replay.candidate.fn == 0 and replay.candidate.fp == 0

    pb_proposal = reflect_playbook(feedback, None)
    assert pb_proposal.playbook is not None
    assert pb_proposal.playbook.playbook_id == "proactive_drycleaning_playbook"
    assert shadow_replay_playbook(
        None,
        pb_proposal.playbook,
        [
            PlaybookReplayCase(
                case_id="pos-pb-1",
                metric_id="pos_receipt_less_refunds",
                direction="decrease",
                severity="warning",
                expected_followup=True,
            )
        ],
    ).gate_passed
    matched = match_playbook(
        pb_proposal.playbook, _signal_event("pos_receipt_less_refunds", "decrease", "warning")
    )
    assert matched is not None
    assert matched.follow_up_metrics == ["pos_receipt_less_refunds", "pos_refund_total"]


def test_billing_reconciliation_usd_signal_evolution_and_currency_safety():
    # Mixing USD and CNY across windows must fail closed
    mixed = [
        MetricValue(value="5000", unit="USD", window_days=28),
        MetricValue(value="5050", unit="USD", window_days=28),
        MetricValue(value="4980", unit="USD", window_days=28),
        MetricValue(value="3000", unit="CNY", window_days=28),
    ]
    with pytest.raises(Held) as exc:
        compare("billing_collected", mixed)
    assert exc.value.status == "unavailable"
    assert exc.value.reason == "unit_mismatch"

    # Pure USD billing reconciliation cases work cleanly through P13 + P17
    cases = [
        ReplayCase(
            case_id="bill-drift-usd-1",
            metric_id="billing_collected",
            end=date(2025, 6, 2),
            values=["10000", "9200", "8450", "7650"],
            unit="USD",
            expected_incident=True,
        ),
        ReplayCase(
            case_id="bill-refund-usd-1",
            metric_id="billing_refunded",
            end=date(2025, 7, 7),
            values=["500", "510", "495", "950"],
            unit="USD",
            expected_incident=True,
        ),
        ReplayCase(
            case_id="bill-normal-usd-1",
            metric_id="billing_collected",
            end=date(2025, 8, 4),
            values=["10000", "10100", "9950", "10800"],
            unit="USD",
            expected_incident=False,
        ),
    ]
    base_metrics = evaluate_signal_cases(cases, DEFAULT_P13_PARAMS)
    assert base_metrics.fn == 1 and base_metrics.fp == 0

    feedback = [
        {
            "delivery_id": str(uuid4()),
            "metric_id": "billing_collected",
            "label": "missed_drift",
            "note": "美元实收连续四周缓步下滑",
        }
    ]
    proposal = reflect_signal_policy(feedback, cases, DEFAULT_P13_PARAMS)
    assert proposal.detector_params is not None
    replay = shadow_replay_signal(cases, DEFAULT_P13_PARAMS, proposal.detector_params)
    assert replay.gate_passed is True
    assert replay.candidate.f1 == 1.0

    pb = default_domain_playbook("billing")
    matched = match_playbook(pb, _signal_event("billing_collected", "decrease", "warning", "USD"))
    assert matched is not None
    assert matched.follow_up_metrics == ["billing_collected", "billing_refunded"]
