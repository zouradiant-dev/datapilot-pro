import json

import pytest
from pydantic import ValidationError

from datapilot.web import slo

START = "2026-11-09T08:00:00Z"
MID = "2026-11-09T08:01:00Z"
END = "2026-11-09T09:00:00Z"


def sample(**changes):
    return {"timestamp": MID, "tier": "basic", "policy_version": "host-v1", **changes}


def objective(metric, ratio, **changes):
    return {
        "tier": "basic",
        "policy_version": "host-v1",
        "metric": metric,
        "target_ratio": ratio,
        **changes,
    }


def test_admission_and_verified_business_are_separate_cohorts():
    group = slo.summarize(
        START,
        END,
        admissions=[
            sample(outcome="accepted", expected_denial=False, latency_ms=5),
            sample(outcome="queue_full", expected_denial=False, latency_ms=10),
            sample(outcome="forbidden", expected_denial=True, denied_without_side_effects=True),
            sample(outcome="unsupported", expected_denial=False, latency_ms=2),
        ],
        tasks=[
            sample(outcome="completed", verified=True, end_to_end_ms=25, queue_ms=5),
            sample(outcome="completed", verified=None, end_to_end_ms=20),
            sample(outcome="unavailable", lawful_unavailable=True, end_to_end_ms=15),
            sample(outcome="queue_timeout", end_to_end_ms=15, queue_ms=15),
            sample(outcome="uncertain", manual_intervention=True),
            sample(outcome="cancelled"),
            sample(outcome="unsupported"),
            sample(outcome="pending"),
        ],
        objectives=[objective("verified_business_completion", 0.8)],
    )["groups"][0]
    admission = group["rates"]["admission_available"]
    business = group["rates"]["verified_business_completion"]
    assert (admission["observed"], admission["positive"], admission["rate"]) == (2, 1, 0.5)
    assert (business["eligible"], business["observed"], business["missing"]) == (6, 4, 2)
    assert business["positive"] == 1 and business["rate"] == 0.25
    assert business["wilson_95"][0] < business["rate"] < business["wilson_95"][1]
    assert group["rates"]["lawful_unavailable"]["positive"] == 1
    assert group["rates"]["correct_security_denial"]["rate"] == 1
    assert group["uncertain_blocked"] == 1
    assert group["latency_ms"]["api_admission"]["p95"] == 10
    assert group["latency_ms"]["api_admission"]["missing"] == 1
    assert group["latency_ms"]["api_admission"]["rank_ci_95"]["p95"][1] is None
    assert group["latency_ms"]["task_end_to_end"]["p99"] == 25
    assert group["latency_ms"]["verified_end_to_end"]["observed"] == 1
    assert group["internal_error_budgets"]["verified_business_completion"]["status"] == (
        "insufficient_data"
    )


def test_conditioned_failure_denominators_usage_and_latency_burn():
    group = slo.summarize(
        START,
        END,
        tasks=[
            sample(
                outcome="completed",
                verified=True,
                recovery_attempted=True,
                recovery_proven=True,
                failover_eligible=True,
                failover_succeeded=True,
                cache_hit=True,
                cache_fresh=True,
                cache_false_hit=False,
                queue_ms=10,
                usage_source="mock",
                tokens=30,
                estimated_cost_microusd=2,
                estimate_price_ref="fixture-v1",
            ),
            sample(
                outcome="failed",
                recovery_attempted=True,
                recovery_proven=False,
                failover_eligible=False,
                cache_hit=True,
                cache_fresh=False,
                cache_false_hit=True,
                queue_ms=30,
                usage_source="provider",
            ),
        ],
        health=[sample(state="closed"), sample(state="unknown")],
        objectives=[
            objective("queue_wait", 0.75, max_latency_ms=15),
            objective("cache_false_hit", 1.0),
        ],
    )["groups"][0]
    rates = group["rates"]
    assert rates["recovery_proven"]["rate"] == 0.5
    assert rates["failover_eligible"]["rate"] == 0.5
    assert rates["failover_success"]["eligible"] == 1 and rates["failover_success"]["rate"] == 1
    assert rates["cache_false_hit"]["rate"] == rates["cache_freshness"]["rate"] == 0.5
    assert group["health_states"] == {"closed": 1, "unknown": 1}
    assert group["usage"]["mock"]["total_observed_tokens"] == 30
    assert group["usage"]["provider"]["tokens_per_task"]["missing"] == 1
    assert group["usage"]["provider"]["tokens_per_task"]["p50"] is None
    assert group["usage"]["provider"]["total_observed_tokens"] is None
    assert group["usage"]["provider"]["estimated_cost_missing"] == 1
    assert (
        group["usage"]["mock"]["estimated_cost_microusd_per_task_by_price_ref"]["fixture-v1"][
            "total_observed"
        ]
        == 2
    )
    budgets = group["internal_error_budgets"]
    assert budgets["queue_wait"]["allowed_bad_on_observed"] == 0.5
    assert budgets["queue_wait"]["observed_burn"] == 2.0
    assert budgets["cache_false_hit"]["observed_bad"] == 1
    assert budgets["cache_false_hit"]["observed_burn"] is None
    assert budgets["cache_false_hit"]["status"] == "breached"


def test_partition_by_policy_and_half_open_timestamp():
    result = slo.summarize(
        START,
        END,
        tasks=[
            sample(timestamp=START, outcome="completed", verified=True, sample_id="one"),
            sample(outcome="failed", policy_version="host-v2", sample_id="two"),
            sample(timestamp=END, outcome="completed", verified=True, sample_id="three"),
        ],
        context="offline_replay",
    )
    assert result["context"] == "offline_replay"
    assert result["commercial_sla"] == "not_implemented"
    assert result["out_of_window"] == {"TaskSample": 1}
    assert [(g["policy_version"], g["task_outcomes"]) for g in result["groups"]] == [
        ("host-v1", {"completed": 1}),
        ("host-v2", {"failed": 1}),
    ]
    with pytest.raises(ValueError, match="Duplicate TaskSample"):
        slo.summarize(
            START,
            END,
            tasks=[
                sample(outcome="failed", sample_id="one"),
                sample(outcome="failed", policy_version="host-v2", sample_id="one"),
            ],
        )
    with pytest.raises(ValidationError):
        slo.summarize(START, END, tasks=[sample(outcome="failed", verified=True)])


def test_local_append_allowlist_and_malformed_evidence(tmp_path, monkeypatch):
    path = tmp_path / "service-observations.jsonl"
    assert slo.append_observation(
        path, "admission", sample(outcome="accepted", expected_denial=False, latency_ms=1)
    )
    assert not slo.append_observation(path, "task", sample(outcome="failed", raw_prompt="secret"))
    assert not slo.append_observation(
        tmp_path / "missing" / "nested", "health", sample(state="open")
    )
    assert not slo.append_observation(path, "arbitrary", sample())
    assert "secret" not in path.read_text(encoding="utf-8")
    monkeypatch.setattr(slo, "MAX_RECORD_BYTES", 1)
    assert not slo.append_observation(path, "health", sample(state="open"))
    monkeypatch.undo()

    with path.open("ab") as stream:
        stream.write(b'{"kind":"health","sample":{"bad":true}}\n')
    summary = slo.render_stream(path, START, END, objectives=[objective("admission_available", 1)])
    assert summary["invalid_stream_rows"] == 1
    budgets = summary["groups"][0]["internal_error_budgets"]
    assert budgets["admission_available"]["status"] == "insufficient_data"


def test_cli_renders_normalized_json(tmp_path, monkeypatch, capsys):
    path = tmp_path / "input.json"
    path.write_text(
        json.dumps(
            {
                "window_start": START,
                "window_end": END,
                "tasks": [sample(outcome="completed", verified=True)],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr("sys.argv", ["slo", "--input", str(path)])
    slo.main()
    result = json.loads(capsys.readouterr().out)
    assert result["groups"][0]["rates"]["verified_business_completion"]["rate"] == 1


def test_full_stream_latches_loss_and_prevents_a_false_slo_pass(tmp_path, monkeypatch):
    path = tmp_path / "observations.jsonl"
    good = sample(outcome="completed", verified=True, sample_id="good")
    bad = sample(outcome="failed", sample_id="bad")
    assert slo.append_observation(path, "task", good)
    objectives = [objective("verified_business_completion", 1.0)]
    before = slo.render_stream(path, START, END, objectives=objectives)
    assert (
        before["groups"][0]["internal_error_budgets"]["verified_business_completion"]["status"]
        == "met"
    )
    with monkeypatch.context() as patch:
        patch.setattr(slo, "MAX_STREAM_BYTES", path.stat().st_size)
        assert not slo.append_observation(path, "task", bad)

    assert slo.append_observation(path, "task", {**good, "sample_id": "later-good"})
    report = slo.render_stream(path, START, END, objectives=objectives)
    budget = report["groups"][0]["internal_error_budgets"]["verified_business_completion"]
    assert report["observation_loss_recorded"] is True and report["invalid_stream_rows"] == 0
    assert budget["observed"] == 2 and budget["status"] == "insufficient_data"


def test_stream_keeps_latest_run_revision_without_inflating_denominator(tmp_path):
    path = tmp_path / "service-observations.jsonl"
    first = sample(sample_id="run", outcome="uncertain", revision=2)
    later = sample(
        sample_id="run",
        outcome="completed",
        revision=3,
        verified=True,
        route_versions=["route-v1"],
        provider_attempts=["f" * 64],
        cache_decision="miss",
        queue_deadline=END,
        budget_token_limit=100,
        budget_calls_limit=2,
        charged_tokens=45,
    )
    assert slo.append_observation(path, "task", later)
    assert slo.append_observation(path, "task", first)
    assert slo.append_observation(path, "task", later)
    summary = slo.render_stream(path, START, END)
    group = summary["groups"][0]
    assert group["task_outcomes"] == {"completed": 1}
    assert group["runtime_audit"]["distinct_provider_attempts"] == 1
    assert group["runtime_audit"]["charged_tokens_per_task"]["p50"] == 45
    assert group["usage"]["provider"]["total_observed_tokens"] is None
    assert summary["conflicting_task_revisions"] == 0
    assert slo.append_observation(path, "task", {**later, "charged_tokens": 1})
    assert slo.append_observation(path, "task", {**later, "tier": "forged", "revision": 4})
    summary = slo.render_stream(
        path, START, END, objectives=[objective("verified_business_completion", 1.0)]
    )
    assert summary["conflicting_task_revisions"] == 2
    assert summary["groups"][0]["runtime_audit"]["charged_tokens_per_task"]["p50"] == 45
    budgets = summary["groups"][0]["internal_error_budgets"]
    assert budgets["verified_business_completion"]["status"] == "insufficient_data"
