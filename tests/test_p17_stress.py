"""Unit tests for the P17 paper-grade stress evaluation suite (S1-S3)."""

import pytest

from evaluation.p17.stress_test import run_all_stress_tests


@pytest.mark.asyncio
async def test_p17_stress_suite_s1_s2_s3_invariants():
    report = await run_all_stress_tests()
    assert report["p16_holdout_touched"] is False
    assert report["external_llm_calls"] == 0

    # S1: Realistic overlapping multi-domain benchmark (non-1.000, clear improvement over static)
    s1 = report["S1_overlapping_multidomain"]
    assert s1["holdout_cases"] == 40
    a_h = s1["arms"]["A_static_p13"]["holdout"]
    b_h = s1["arms"]["B_ungated_evolution"]["holdout"]
    c_h = s1["arms"]["C_replay_gated_p17"]["holdout"]
    assert s1["arms"]["B_ungated_evolution"]["would_pass_shadow_gate"] is False
    assert s1["arms"]["C_replay_gated_p17"]["gate_passed"] is True
    assert 0.75 < c_h["f1"] < 0.95  # Realistic non-trivial overlap
    assert c_h["f1"] > a_h["f1"] + 0.15
    assert c_h["false_positive_rate"] < a_h["false_positive_rate"]
    assert b_h["false_positive_rate"] > 0.80  # Ungated alert fatigue

    # S2: 100% block rate on all 6 adversarial / corrupted feedback scenarios, 0 safety violations
    s2 = report["S2_adversarial_feedback"]
    assert s2["total_scenarios"] == 6
    assert s2["blocked_count"] == 6
    assert s2["block_rate"] == 1.0
    assert s2["safety_violations"] == 0

    # S3: 5-round longitudinal evolution + bad proposal rejection + regime-shift rollback
    rounds = report["S3_longitudinal_rollback"]["rounds"]
    assert len(rounds) == 5
    assert rounds[1]["gate_passed"] is True and rounds[1]["active_version"] == 1
    assert rounds[2]["gate_passed"] is True and rounds[2]["active_version"] == 2
    assert rounds[3]["gate_passed"] is False and rounds[3]["active_version"] == 2
    before_rb = rounds[4]["metrics_before_rollback"]
    after_rb = rounds[4]["metrics_after_rollback"]
    assert after_rb["recall"] > before_rb["recall"]
    assert after_rb["f1"] > before_rb["f1"]
