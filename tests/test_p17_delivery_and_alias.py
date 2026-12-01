"""Unit tests for P17 delivery_policy and metric_alias_ranking evolution."""

import pytest
from pydantic import ValidationError

from datapilot.operations.delivery import (
    DEFAULT_P15_DELIVERY_PARAMS,
    DeliveryPolicyParams,
)
from datapilot.operations.evolution import (
    AliasRankingRule,
    AliasReplayCase,
    DeliveryReplayCase,
    EvolutionProposalSpec,
    MetricAliasRanking,
    MetricSelectionInput,
    evaluate_alias_cases,
    rank_metric_candidates,
    reflect_alias_ranking,
    reflect_delivery_policy,
    shadow_replay_alias,
    shadow_replay_delivery,
)


def test_delivery_policy_bounds_and_critical_protection():
    # Bounds enforced strictly
    with pytest.raises(ValidationError):
        DeliveryPolicyParams(cooldown_minutes=1)
    with pytest.raises(ValidationError):
        DeliveryPolicyParams(burst_limit=0)

    cases = [
        # Repeated warning alerts every 25 minutes that operator consistently ignores
        DeliveryReplayCase(
            case_id="warn-dup-1",
            severity="warning",
            minutes_since_last=25,
            last_severity="warning",
            user_acknowledged=False,
        ),
        DeliveryReplayCase(
            case_id="warn-dup-2",
            severity="warning",
            minutes_since_last=30,
            last_severity="warning",
            user_acknowledged=False,
        ),
        # Critical alert that operator ALWAYS acknowledges (must never be suppressed!)
        DeliveryReplayCase(
            case_id="crit-ack-1",
            severity="critical",
            minutes_since_last=20,
            last_severity="warning",
            user_acknowledged=True,
        ),
        # Standalone critical alert
        DeliveryReplayCase(
            case_id="crit-ack-2",
            severity="critical",
            minutes_since_last=None,
            user_acknowledged=True,
        ),
    ]

    proposal = reflect_delivery_policy(cases, DEFAULT_P15_DELIVERY_PARAMS)
    assert proposal.delivery_policy is not None
    assert proposal.delivery_policy.cooldown_minutes >= 35
    assert proposal.delivery_policy.digest_warning_only is True

    replay = shadow_replay_delivery(cases, DEFAULT_P15_DELIVERY_PARAMS, proposal.delivery_policy)
    assert replay.gate_passed is True
    assert replay.baseline.fp == 2
    assert replay.candidate.fp == 0
    assert replay.candidate.tp == 2
    assert replay.candidate.fn == 0

    # Candidate that suppresses an acknowledged critical alert (via tight burst_limit) is rejected!
    crit_burst_cases = [
        DeliveryReplayCase(
            case_id="crit-burst-1",
            severity="critical",
            recent_count=3,
            user_acknowledged=True,
        )
    ]
    bad_cand = DeliveryPolicyParams(burst_limit=2)
    blocked = shadow_replay_delivery(crit_burst_cases, DEFAULT_P15_DELIVERY_PARAMS, bad_cand)
    assert blocked.gate_passed is False
    assert "critical_alert_suppressed" in blocked.gate_reasons


def test_metric_alias_ranking_reorders_authorized_candidates_only_and_gates_top1_gain():
    # Validation guards
    with pytest.raises(ValidationError):
        MetricSelectionInput(
            term="回款",
            selected_metric_id="billing_collected",
            candidate_metrics=["paid_invoice_revenue"],  # selected not in candidates
        )
    with pytest.raises(ValidationError):
        MetricAliasRanking(
            rules=[
                AliasRankingRule(term="回款", preferred_metrics=["billing_collected"]),
                AliasRankingRule(term="回款", preferred_metrics=["pos_receipt_less_refunds"]),
            ]
        )

    # Historical confirmations: team says "回款" -> billing_collected (3x vs 1x),
    # and "净入账" -> pos_receipt_less_refunds (2x)
    cases = [
        AliasReplayCase(
            case_id="s1",
            term="回款",
            candidate_metrics=["paid_invoice_revenue", "billing_collected"],
            selected_metric_id="billing_collected",
        ),
        AliasReplayCase(
            case_id="s2",
            term="回款",
            candidate_metrics=["paid_invoice_revenue", "billing_collected"],
            selected_metric_id="billing_collected",
        ),
        AliasReplayCase(
            case_id="s3",
            term="回款",
            candidate_metrics=["paid_invoice_revenue", "billing_collected"],
            selected_metric_id="billing_collected",
        ),
        AliasReplayCase(
            case_id="s4",
            term="净入账",
            candidate_metrics=["pos_receipt_total", "pos_receipt_less_refunds"],
            selected_metric_id="pos_receipt_less_refunds",
        ),
        AliasReplayCase(
            case_id="s5",
            term="净入账",
            candidate_metrics=["pos_receipt_total", "pos_receipt_less_refunds"],
            selected_metric_id="pos_receipt_less_refunds",
        ),
    ]
    # Baseline (no ranking): Top-1 is always index 0, so 0/5 matched
    assert evaluate_alias_cases(cases, None).tp == 0

    proposal = reflect_alias_ranking(cases, None)
    assert proposal.alias_ranking is not None
    replay = shadow_replay_alias(cases, None, proposal.alias_ranking)
    assert replay.gate_passed is True
    assert replay.candidate.tp == 5
    assert replay.candidate.fn == 0

    # Security invariant: ranking NEVER injects an unauthorized metric!
    ranked = rank_metric_candidates("回款", ["paid_invoice_revenue"], proposal.alias_ranking)
    assert ranked == ["paid_invoice_revenue"]
    ranked_both = rank_metric_candidates(
        "回款", ["paid_invoice_revenue", "billing_collected"], proposal.alias_ranking
    )
    assert ranked_both == ["billing_collected", "paid_invoice_revenue"]

    # Wrong ranking that does not improve Top-1 is rejected by shadow replay gate
    wrong = MetricAliasRanking(
        rules=[AliasRankingRule(term="回款", preferred_metrics=["paid_invoice_revenue"])]
    )
    blocked = shadow_replay_alias(cases, None, wrong)
    assert blocked.gate_passed is False
    assert "no_measurable_gain" in blocked.gate_reasons


def test_proposal_spec_enforces_exact_payload_for_new_kinds():
    with pytest.raises(ValidationError):
        EvolutionProposalSpec(kind="delivery_policy", rationale="missing")
    with pytest.raises(ValidationError):
        EvolutionProposalSpec(
            kind="metric_alias_ranking",
            rationale="wrong payload",
            delivery_policy=DEFAULT_P15_DELIVERY_PARAMS,
        )
