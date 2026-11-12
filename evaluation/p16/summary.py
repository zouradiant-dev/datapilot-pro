"""Summarize the frozen replay and native evidence without mixing denominators."""

import argparse
import json
import math
import xml.etree.ElementTree as ET
from pathlib import Path

from evaluation.p16.replay import ratio, read_frozen


def read(path):
    return json.loads(path.read_bytes())


def nearest_rank(values, quantile):
    return sorted(values)[math.ceil(quantile * len(values)) - 1] if values else None


def completed(lane, count):
    result = read(lane / "RESULT.json")
    assert result["exit_code"] == 0 and result["external_provider_calls"] == 0
    assert result["counts"] == dict(tests=count, errors=0, failures=0, skipped=0)
    assert read(lane / "CLEANUP.json") == {"container_stopped": True, "volume_retained": True}
    parsed = ET.parse(lane / "junit.xml")
    return [row.attrib["name"] for row in parsed.iter("testcase")]


def study(lane, cases):
    arms = {}
    comparable = {}
    for arm in "ABC":
        raw = read(lane / f"arm-{arm}.json")
        records = raw["rows"]
        assert raw["external_calls"] == 0 and [r["case"] for r in records] == cases
        identity = [
            (r["signal_id"], r["source_sha256"], r["metric_sha256"], r["semantic_sha256"])
            for r in records
        ]
        assert not comparable or identity == comparable["identity"]
        comparable["identity"] = identity
        n = len(records)
        useful = sum(r["useful_alert"] for r in records)
        mock_calls = sum(r["mock_usage"]["calls"] for r in records)
        mock_tokens = sum(r["mock_usage"]["reported_tokens"] for r in records)
        assert all(r["mock_usage"]["usage_complete"] for r in records)
        assert mock_calls == (0 if arm == "A" else n)
        assert sum(r["duplicate_visible"] + r["unauthorized_actions"] for r in records) == 0
        latency = [r["latency_ms"] for r in records if r["useful_alert"]]
        arms[arm] = {
            "launches": n,
            "investigation_success": ratio(sum(r["investigation_success"] for r in records), n),
            "verified_reports": ratio(sum(r["verified_report"] for r in records), n),
            "useful_alerts": ratio(useful, n),
            "duplicates": ratio(sum(r["duplicate_visible"] for r in records), useful),
            "local_ready_to_inbox_ms": {
                "samples": len(latency),
                "p50": nearest_rank(latency, 0.50),
                "p95": nearest_rank(latency, 0.95),
            },
            "mock_calls": mock_calls,
            "mock_tokens": mock_tokens,
            "mock_tokens_per_useful_alert": ratio(mock_tokens, useful)["rate"],
            "external_fees_usd": "0.00",
            "real_model_cost_per_useful_alert": None,
        }
    return arms, comparable["identity"]


def summarize(base, suite_attempts):
    protocol, _, _ = read_frozen()
    replay = {key: read(base / f"{key.upper()}-REPLAY.json") for key in ("dev", "holdout")}
    holdout = replay["holdout"]
    targets = protocol["targets"]
    gate = {
        "precision": holdout["signal_precision"]["rate"]
        >= targets["holdout_signal_precision_minimum"],
        "recall": holdout["signal_recall"]["rate"] >= targets["holdout_signal_recall_minimum"],
        "quality": holdout["quality_controls"]["rate"] == 1,
        "dedup": holdout["duplicate_visible"]["numerator"] == 0,
    }
    suites = {
        "study": (("311", "313"), 4),
        "monitor": (("313",), 4),
        "provider": (("313",), 7),
        "restart": (("313",), 1),
        "delivery": (("313",), 3),
        "checkpoint": (("313",), 2),
    }
    tests = {}
    for suite, (versions, count) in suites.items():
        for v in versions:
            lane = base / f"{suite}-{suite_attempts[suite]}" / v
            tests[f"{suite}/{v}"] = completed(lane, count)
    prior_identity = None
    arm_results = {}
    for v in ("311", "313"):
        lane = base / f"study-{suite_attempts['study']}" / v
        arm_results[v], identity = study(lane, protocol["native_primary_cases"])
        assert prior_identity is None or prior_identity == identity
        prior_identity = identity
        doc = read(lane / "untrusted-document.json")
        assert doc["retrieval_observed"] and doc["report"] == "partial"
        assert doc["verified_fact_from_document"] == 0 and doc["external_calls"] == 0
    restart = read(base / f"restart-{suite_attempts['restart']}" / "313/PG-RESTART.json")
    assert restart["postmaster_changed"] and restart["final_fence"] == 2
    assert restart["old_lease_denied"] and restart["duplicate_trigger_denied"]
    known = [
        ("restart/313", "test_restart_preserves_pending_run_and_fences_old_worker"),
        ("monitor/313", "test_worker_process_loss"),
        ("provider/313", "test_verified_failover"),
        ("provider/313", "test_bound_model_and_policy"),
        ("delivery/313", "test_verified_publication_crash_and_inbox_api"),
        ("checkpoint/313", "test_cold_checkpoint[False]"),
    ]
    uncertain = [
        ("provider/313", "test_unknown_after_issue"),
        ("provider/313", "test_unproven_attempt_is_held[timeout]"),
        ("provider/313", "test_unproven_attempt_is_held[forged]"),
    ]
    return {
        "schema": "p16-local-evaluation-summary-v1",
        "frozen_splits": {
            key: {k: v for k, v in value.items() if k != "timeline"}
            for key, value in replay.items()
        },
        "replay_targets": gate,
        "native_arms_by_python": arm_results,
        "native_suites": tests,
        "known_recovery": ratio(sum(case in tests[suite] for suite, case in known), len(known)),
        "uncertainty_blocked_without_replay": ratio(
            sum(case in tests[suite] for suite, case in uncertain), len(uncertain)
        ),
        "verified_native_comparison_cases": len(protocol["native_primary_cases"]),
        "model_quality_net_benefit": "not_established_by_two_scripted_cases",
        "live_provider": "not_run",
        "production_sla": "not_measured",
        "owner_acceptance": "pending",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact_dir", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    for suite in ("study", "monitor", "provider", "restart", "delivery", "checkpoint"):
        parser.add_argument("--" + suite, default="r1")
    args = parser.parse_args()
    choices = {
        key: value for key, value in vars(args).items() if key not in {"artifact_dir", "out"}
    }
    output = summarize(args.artifact_dir, choices)
    with args.out.open("x", encoding="utf-8") as stream:
        json.dump(output, stream, indent=2, sort_keys=True)
        stream.write("\n")


if __name__ == "__main__":
    main()
