"""P13 contracts and descriptive, deterministic comparisons of verified values."""

from datetime import date, timedelta
from decimal import Decimal, localcontext
from fractions import Fraction
from statistics import median
from typing import Literal

from pydantic import Field, model_validator

from datapilot.datasets.contracts import DatasetId, Version
from datapilot.ingestion.contracts import DTO, Digest, Name
from datapilot.semantics.contracts import DecimalText, MetricValue, MetricWindow

Metric = Literal["paid_invoice_revenue", "subscription_churn"]
Severity = Literal["warning", "critical"]
ALGORITHM = "median-28d-v1"
PARAMETERS = "p13-thresholds-v1"


class Held(Exception):
    """Safe, bounded reason for a result without business numbers."""

    def __init__(self, status, reason):
        super().__init__(reason)
        self.status, self.reason = status, reason


class SignalPolicy(DTO):
    schema_version: Literal["p13-signal-policy-v1"]
    policy_id: Name
    dataset_id: DatasetId
    dataset_version: Version
    source_sha256: Digest
    metric_id: Metric
    metric_version: Version
    metric_sha256: Digest
    semantic_version: Version
    semantic_sha256: Digest
    amount_storage: Literal["major", "minor"] | None
    complete_from: date
    watermark: date
    coverage_complete: bool
    calendar_comparable: bool
    excluded_days: list[date] = Field(default_factory=list, max_length=366)

    @model_validator(mode="after")
    def coherent_receipt(self):
        if self.watermark < self.complete_from or (
            (self.metric_id == "paid_invoice_revenue") != (self.amount_storage is not None)
        ):
            raise ValueError("Invalid coverage or storage-unit receipt")
        if len(set(self.excluded_days)) != len(self.excluded_days):
            raise ValueError("Excluded calendar dates must be unique")
        return self


class EvidenceLink(DTO):
    evidence_id: DatasetId
    verification_id: DatasetId


class WindowReference(EvidenceLink):
    window: MetricWindow
    evidence_sha256: Digest
    verification_sha256: Digest


class Comparison(DTO):
    unit: Literal["CNY", "ratio"]
    baseline: DecimalText
    current: DecimalText
    delta: DecimalText
    relative_change: DecimalText | None
    severity: Severity | None = None


class SignalEvent(DTO):
    signal_id: Digest
    detector: Literal["median-28d-v1"] = ALGORITHM
    parameters: Literal["p13-thresholds-v1"] = PARAMETERS
    policy_id: Name
    approval_sha256: Digest
    dataset_id: DatasetId
    dataset_version: Version
    source_sha256: Digest
    metric_id: Metric
    metric_version: Version
    metric_sha256: Digest
    semantic_version: Version
    semantic_sha256: Digest
    watermark: date
    direction: Literal["increase", "decrease"]
    severity: Severity
    comparison: Comparison
    references: list[WindowReference] = Field(min_length=4, max_length=4)


class Detection(DTO):
    status: Literal["normal", "signal", "duplicate", "insufficient", "unavailable"]
    reason: Name | None = None
    comparison: Comparison | None = None
    event: SignalEvent | None = None
    signal_id: Digest | None = None


def windows(policy: SignalPolicy, end: date, today: date) -> list[MetricWindow]:
    if end.weekday() != 0 or end.year < 1901 or end > today:
        raise Held("insufficient", "incomparable_window")
    first = end - timedelta(days=112)
    if not policy.coverage_complete or policy.complete_from > first:
        raise Held("insufficient", "incomplete_coverage")
    if policy.watermark < end or policy.watermark > today:
        raise Held("insufficient", "watermark_not_ready")
    if not policy.calendar_comparable or any(first <= day < end for day in policy.excluded_days):
        raise Held("insufficient", "calendar_exclusion")
    return [
        MetricWindow(
            start=first + timedelta(days=28 * i), end_exclusive=end - timedelta(days=28 * (3 - i))
        )
        for i in range(4)
    ]


def compare(metric: Metric, values: list[MetricValue]) -> Comparison:
    if len(values) != 4 or any(value.value is None or value.window_days != 28 for value in values):
        raise Held("insufficient", "missing_window")
    currency = metric == "paid_invoice_revenue"
    unit = "CNY" if currency else "ratio"
    if any(value.unit != unit for value in values):
        raise Held("unavailable", "unit_mismatch")
    with localcontext() as context:
        # Leave room for exact threshold arithmetic on bounded P3 fixed-point values.
        context.prec = 100
        samples = []
        for value in values:
            if currency:
                samples.append(Decimal(value.value))
            elif not value.denominator or value.denominator < 20:
                raise Held("insufficient", "small_denominator")
            elif value.numerator is None or value.numerator > value.denominator:
                raise Held("unavailable", "ratio_inconsistent")
            else:
                samples.append(Fraction(value.numerator, value.denominator))
        reference = samples[:3]
        baseline = median(reference)
        delta = samples[3] - baseline
        spread = max(reference) - min(reference)
        if currency and baseline < 100:
            raise Held("insufficient", "baseline_too_small")
        if spread > (baseline * Decimal("0.20") if currency else Fraction(1, 25)):
            raise Held("insufficient", "unstable_baseline")
        severity = None
        if currency:
            if abs(delta) >= 100 and abs(delta) >= baseline * Decimal("0.50"):
                severity = "critical"
            elif abs(delta) >= 50 and abs(delta) >= baseline * Decimal("0.25"):
                severity = "warning"
        elif abs(delta) >= Fraction(1, 10):
            severity = "critical"
        elif abs(delta) >= Fraction(1, 20):
            severity = "warning"

        def display(value):
            if isinstance(value, Fraction):
                value = Decimal(value.numerator) / Decimal(value.denominator)
            return format(value, "f")

        with localcontext() as presentation:
            presentation.prec = 32
            relative = delta / baseline if baseline else None
            return Comparison(
                unit=unit,
                baseline=display(baseline),
                current=display(samples[3]),
                delta=display(delta),
                relative_change=display(relative) if relative is not None else None,
                severity=severity,
            )
