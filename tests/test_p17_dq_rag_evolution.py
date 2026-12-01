"""Unit tests for P17 data_quality_policy, retrieval_strategy, and GBP native currency support."""

import pytest
from pydantic import ValidationError

from datapilot.operations.dq_rag_evolution import (
    DEFAULT_DQ_POLICY,
    DEFAULT_RETRIEVAL_STRATEGY,
    DataQualityPolicy,
    RetrievalStrategy,
    evaluate_dq_source,
    reflect_dq_policy,
    reflect_retrieval_strategy,
    shadow_replay_dq,
    shadow_replay_retrieval,
)
from datapilot.operations.evolution import EvolutionProposalSpec
from datapilot.semantics.billing import BillingDataUnavailable, billing_records


def test_gbp_native_billing_supported_and_undeclared_rejected():
    rows = [
        {
            "record_id": "p1",
            "invoice_id": "i1",
            "attempted_at": "2011-01-10",
            "payment_status": "succeeded",
            "amount": "42.50",
            "currency": "GBP",
        }
    ]
    recs = billing_records(rows, "payment_attempts", "GBP", currency_column=True, native=True)
    assert len(recs) == 1

    undeclared = [{**rows[0], "currency": None}]
    with pytest.raises(BillingDataUnavailable) as exc:
        billing_records(undeclared, "payment_attempts", "USD", currency_column=True, native=True)
    assert exc.value.code == "currency_unconfirmed"


def test_dq_policy_reflection_gbp_and_clean_control_gate():
    cases = [
        {
            "id": "DQ-GBP-1",
            "category": "payment_replay",
            "control": False,
            "currencies": ["GBP"],
            "window": {"start": "2025-05-01", "end_exclusive": "2025-06-01"},
            "source": {
                "covered_from": "2025-04-01",
                "covered_until": "2025-07-01",
                "payments": [
                    {
                        "payment_id": "p1",
                        "invoice_id": "i1",
                        "attempted_at": "2025-05-10",
                        "payment_status": "succeeded",
                        "amount": "50.00",
                        "currency": "GBP",
                    },
                    {
                        "payment_id": "p1",
                        "invoice_id": "i1",
                        "attempted_at": "2025-05-10",
                        "payment_status": "succeeded",
                        "amount": "50.00",
                        "currency": "GBP",
                    },
                ],
                "refunds": [],
            },
            "expected": {
                "action": "deduplicate",
                "issue_codes": ["duplicate_payment_replay"],
                "by_currency": {
                    "GBP": {"collected": "50.00", "refunded": "0.00", "net_collected": "50.00"}
                },
            },
            "matched_clean_control": {
                "source": {
                    "covered_from": "2025-04-01",
                    "covered_until": "2025-07-01",
                    "payments": [
                        {
                            "payment_id": "p1",
                            "invoice_id": "i1",
                            "attempted_at": "2025-05-10",
                            "payment_status": "succeeded",
                            "amount": "50.00",
                            "currency": "GBP",
                        }
                    ],
                    "refunds": [],
                }
            },
        }
    ]
    cand, _ = reflect_dq_policy(cases, DEFAULT_DQ_POLICY)
    assert cand.check_payment_replay is True
    replay = shadow_replay_dq(cases, DEFAULT_DQ_POLICY, cand)
    assert replay["gate_passed"] is True
    assert replay["candidate"]["clean_control_fp"] == 0

    # Undeclared currency fails closed as payment_currency_missing
    res = evaluate_dq_source(
        {
            "covered_from": "2025-04-01",
            "covered_until": "2025-07-01",
            "payments": [
                {
                    "payment_id": "p2",
                    "invoice_id": "i2",
                    "attempted_at": "2025-05-10",
                    "payment_status": "succeeded",
                    "amount": "10.00",
                    "currency": None,
                }
            ],
            "refunds": [],
        },
        {"start": "2025-05-01", "end_exclusive": "2025-06-01"},
        DataQualityPolicy(check_currency_integrity=True),
        currencies=["USD"],
    )
    assert res["action"] == "unavailable"
    assert "payment_currency_missing" in res["issue_codes"]


def test_retrieval_strategy_bounds_and_two_stage_replay():
    with pytest.raises(ValidationError):
        RetrievalStrategy(max_queries=3)
    with pytest.raises(ValidationError):
        RetrievalStrategy(score_threshold=0.20)

    cases = [
        {
            "id": "R1",
            "group": "empty_then_recover",
            "queries": ["q1", "q2"],
            "documents": [{"source_id": "doc1", "version": 1, "authorized": True}],
            "required_quotes": [{"source_id": "doc1", "version": 1}],
            "missing_requirements": [],
            "expected": "complete",
        },
        {
            "id": "R2",
            "group": "keep_evidence_gap",
            "queries": ["q1", "q2"],
            "documents": [{"source_id": "doc2", "version": 1, "authorized": False}],
            "required_quotes": [],
            "missing_requirements": ["missing"],
            "expected": "unavailable",
        },
    ]
    obs = [
        {
            "id": "R1",
            "queries": [
                {"authorized_candidates": [{"source_id": "doc1", "version": 1, "cosine": 0.35}]},
                {"authorized_candidates": [{"source_id": "doc1", "version": 1, "cosine": 0.82}]},
            ],
        },
        {
            "id": "R2",
            "queries": [
                {"authorized_candidates": [{"source_id": "doc2", "version": 1, "cosine": 0.90}]},
                {"authorized_candidates": []},
            ],
        },
    ]
    cand, _ = reflect_retrieval_strategy(cases, obs, DEFAULT_RETRIEVAL_STRATEGY)
    assert cand.max_queries == 2 and cand.retry_on_empty is True
    replay = shadow_replay_retrieval(cases, obs, DEFAULT_RETRIEVAL_STRATEGY, cand)
    assert replay["gate_passed"] is True
    assert replay["candidate"]["gap_violations"] == 0
    assert replay["candidate"]["tp"] == 1 and replay["candidate"]["tn"] == 1

    with pytest.raises(ValidationError):
        EvolutionProposalSpec(kind="data_quality_policy", rationale="missing")
    with pytest.raises(ValidationError):
        EvolutionProposalSpec(kind="retrieval_strategy", rationale="missing")
