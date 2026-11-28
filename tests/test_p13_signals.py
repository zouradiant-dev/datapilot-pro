import json
from pathlib import Path

import pytest

from datapilot.operations.signals import Held, SignalPolicy, compare
from datapilot.semantics.contracts import MetricValue

ROOT = Path(__file__).resolve().parents[1]


def revenue(values):
    return [MetricValue(value=str(value), unit="CNY", window_days=28) for value in values]


def churn(counts, denominator):
    return [
        MetricValue(
            value="0", unit="ratio", window_days=28, numerator=count, denominator=denominator
        )
        for count in counts
    ]


@pytest.mark.parametrize(
    ("values", "severity"),
    [
        ([100, 100, 100, 149], None),
        ([100, 100, 100, 150], "warning"),
        ([200, 200, 200, 300], "critical"),
        ([200, 200, 200, 0], "critical"),
        (
            [
                *["200000000000000000000000.000000000000000000"] * 3,
                "299999999999999999999999.999999999999999999",
            ],
            "warning",
        ),
    ],
)
def test_revenue_dual_threshold_and_verified_zero(values, severity):
    assert compare("paid_invoice_revenue", revenue(values)).severity == severity


def test_exact_churn_boundary_and_zero_baseline():
    exact = compare("subscription_churn", churn([17, 17, 17, 20], 60))
    assert exact.severity == "warning" and exact.delta == "0.05"
    zero = compare("subscription_churn", churn([0, 0, 0, 2], 20))
    assert zero.severity == "critical" and zero.relative_change is None


def test_missing_sample_small_cohort_and_unstable_baseline():
    for metric, values, code in (
        ("subscription_churn", churn([0, 1, 1, 3], 19), "small_denominator"),
        ("paid_invoice_revenue", revenue([90, 100, 112, 180]), "unstable_baseline"),
        ("paid_invoice_revenue", revenue([0, 0, 0, 150]), "baseline_too_small"),
        ("paid_invoice_revenue", revenue([100, 100, 100]), "missing_window"),
    ):
        with pytest.raises(Held) as error:
            compare(metric, values)
        assert (error.value.status, error.value.reason) == ("insufficient", code)


def test_configuration_example_is_strict():
    body = (ROOT / "docs/examples/p13-signal-policy.json").read_text(encoding="utf-8")
    assert SignalPolicy.model_validate_json(body).metric_id == "paid_invoice_revenue"
    with pytest.raises(ValueError):
        SignalPolicy.model_validate_json(json.dumps({**json.loads(body), "sql": "select 1"}))
