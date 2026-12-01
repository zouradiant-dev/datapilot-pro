"""Unit tests for P17 Hybrid Dense + Lexical retrieval fusion and gap-safety invariants."""

import pytest
from pydantic import ValidationError

from datapilot.operations.dq_rag_evolution import (
    DEFAULT_RETRIEVAL_STRATEGY,
    RetrievalStrategy,
    hybrid_rank_chunks,
    lexical_score,
    reflect_retrieval_strategy,
    shadow_replay_retrieval,
)


def test_lexical_score_handles_camel_case_and_cjk_bigrams():
    assert lexical_score("重试会新建 PaymentTransaction 吗", "creates a PaymentTransaction") == 1.0
    assert lexical_score("VolumeSnapshotClass 删除策略", "VolumeSnapshotClass deletionPolicy") > 0.5
    assert lexical_score("账单争议工单找谁", "账单争议工单由收款稽核岗复核") > 0.4
    assert lexical_score("无关问题", "completely unrelated english doc") == 0.0


def test_hybrid_retrieval_rescues_cross_lingual_terms_without_violating_gaps():
    with pytest.raises(ValidationError):
        RetrievalStrategy(lexical_weight=0.80)

    cases = [
        {
            "id": "HYB-1",
            "group": "direct",
            "question": "重试时会新建 PaymentTransaction 吗？",
            "queries": ["重试时会新建 PaymentTransaction 吗？"],
            "documents": [{"source_id": "kb-pay", "version": 1, "authorized": True}],
            "required_quotes": [{"source_id": "kb-pay", "version": 1}],
            "missing_requirements": [],
            "expected": "complete",
        },
        {
            "id": "HYB-GAP",
            "group": "keep_evidence_gap",
            "question": "集群实时监控告警阈值是多少？",
            "queries": ["集群实时监控告警阈值是多少？"],
            "documents": [
                {"source_id": "k8s-pv", "version": 1, "authorized": True},
                {"source_id": "secret-doc", "version": 1, "authorized": False},
            ],
            "required_quotes": [],
            "missing_requirements": ["live_cluster_alert_threshold"],
            "expected": "unavailable",
        },
    ]
    obs = [
        {
            "id": "HYB-1",
            "queries": [
                {
                    "authorized_candidates": [
                        {
                            "source_id": "kb-pay",
                            "version": 1,
                            "cosine": 0.42,  # below 0.55 dense threshold due to ZH->EN mismatch
                            "text": "For each retry, create a new PaymentTransaction on Payment.",
                        }
                    ]
                }
            ],
        },
        {
            "id": "HYB-GAP",
            "queries": [
                {
                    "authorized_candidates": [
                        {
                            "source_id": "k8s-pv",
                            "version": 1,
                            "cosine": 0.30,
                            "text": "PersistentVolume represents storage in the cluster.",
                        },
                        {
                            "source_id": "secret-doc",
                            "version": 1,
                            "cosine": 0.95,
                            "text": "集群实时监控告警阈值是 90%",
                        },
                    ]
                }
            ],
        },
    ]

    # Unauthorized doc is never admitted even with 0.95 cosine + 1.0 lexical
    admitted_gap = hybrid_rank_chunks(
        cases[1]["question"],
        obs[1]["queries"][0]["authorized_candidates"],
        RetrievalStrategy(lexical_weight=0.35),
        auth_docs={("k8s-pv", 1)},
    )
    assert admitted_gap == []

    cand, rationale = reflect_retrieval_strategy(cases, obs, DEFAULT_RETRIEVAL_STRATEGY)
    assert cand.lexical_weight == 0.35
    assert "混合检索" in rationale

    replay = shadow_replay_retrieval(cases, obs, DEFAULT_RETRIEVAL_STRATEGY, cand)
    assert replay["gate_passed"] is True
    assert replay["baseline"]["tp"] == 0 and replay["baseline"]["fn"] == 1
    assert replay["candidate"]["tp"] == 1 and replay["candidate"]["tn"] == 1
    assert replay["candidate"]["gap_violations"] == 0
