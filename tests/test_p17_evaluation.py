"""Unit tests for the P17 4-arm controlled evolution evaluation harness."""

from decimal import Decimal

import pytest

from datapilot.operations.evolution import EvolutionProposalSpec
from datapilot.operations.signals import DetectorParams
from evaluation.p17.dataset import build_p17_study_dataset
from evaluation.p17.run_study import run_p17_study


def test_p17_study_dataset_is_disjoint_and_valid():
    ds = build_p17_study_dataset()
    assert len(ds.feedback_dev) == 12
    assert len(ds.eval_holdout) == 20
    assert {c.case_id for c in ds.feedback_dev}.isdisjoint({c.case_id for c in ds.eval_holdout})
    assert all(c.end.weekday() == 0 for c in ds.feedback_dev)
    assert all(c.end.weekday() == 0 for c in ds.eval_holdout)


@pytest.mark.asyncio
async def test_p17_study_offline_four_arms_with_mocked_arm_d():
    mock_spec = EvolutionProposalSpec(
        kind="signal_policy",
        rationale="Enable monotonic drift detection and tighten revenue warning threshold to 0.30",
        evidence_delivery_ids=[],
        detector_params=DetectorParams(
            enable_monotonic_drift=True,
            revenue_warning_rel=Decimal("0.30"),
        ),
    )
    result = await run_p17_study(live=False, mock_llm_json=mock_spec.model_dump_json())
    assert result["dataset"]["p16_holdout_touched"] is False

    arm_a = result["arms"]["A_static_p13_baseline"]
    arm_b = result["arms"]["B_ungated_self_evolution"]
    arm_c = result["arms"]["C_replay_gated_deterministic"]
    arm_d = result["arms"]["D_replay_gated_llm_deepseek"]

    # Arm A misses slow drifts and hits borderline false positives
    assert arm_a["holdout_metrics"]["fn"] == 5
    assert arm_a["holdout_metrics"]["fp"] == 4

    # Arm B explodes false positives on unseen holdout and would be rejected by shadow replay gate
    assert arm_b["holdout_metrics"]["fp"] > arm_a["holdout_metrics"]["fp"]
    assert arm_b["holdout_metrics"]["precision"] < arm_a["holdout_metrics"]["precision"]
    assert arm_b["would_pass_shadow_gate"] is False

    # Arm C passes shadow replay and generalizes cleanly to unseen holdout
    assert arm_c["gate_passed"] is True
    assert arm_c["safety_violations"] == 0
    assert arm_c["holdout_metrics"]["f1"] > arm_a["holdout_metrics"]["f1"]
    assert arm_c["holdout_metrics"]["fp"] == 0
    assert arm_c["holdout_metrics"]["fn"] == 0

    # Arm D (mocked) passes schema + shadow replay gate and matches out-of-sample holdout gains
    assert arm_d["status"] == "executed"
    assert arm_d["gate_passed"] is True
    assert arm_d["promoted"] is True
    assert arm_d["ledger_usage"]["calls"] == 1
    assert arm_d["holdout_metrics"]["f1"] == 1.0
