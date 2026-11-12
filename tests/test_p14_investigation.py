"""A mismatched cached result must not produce an investigation report."""

from types import SimpleNamespace as Record

import pytest

from datapilot.operations.investigation import project
from datapilot.semantics.contracts import MetricValue


@pytest.mark.parametrize(("version_hash", "number"), [("old", "210"), ("approved", "999999")])
def test_cache_cannot_change_signal_version_or_numbers(version_hash, number):
    metric = MetricValue(value="210", unit="CNY", window_days=28)
    event = Record(
        signal_id="approved-signal",
        source_sha256="data",
        metric_sha256="approved",
        semantic_sha256="semantics",
    )
    request = Record(goal_id="current")
    scope = Record(metrics=[request])
    fact = Record(
        source_sha256="data",
        request=request,
        value=metric.model_copy(update={"value": number}),
        context=Record(metric_sha256=version_hash, semantic_sha256="semantics"),
    )
    report = Record(
        business_completion=Record(status="completed"),
        authorization_scope=scope,
        claims=[Record(kind="metric", metric=fact)],
    )
    result = {
        "usage": {"usage_complete": True},
        "state": {},
        "unknown": False,
        "next": False,
        "report": report,
    }
    outcome = project(result, "run", event, scope, [metric], reused=True)
    assert outcome["status"] == "stale" and outcome["reason"] == "P3_REPORT_MISMATCH"
    assert "report" not in outcome
