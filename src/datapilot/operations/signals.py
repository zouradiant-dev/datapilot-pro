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

POS_SIGNAL_METRICS = (
    "pos_receipt_total",
    "pos_refund_total",
    "pos_receipt_less_refunds",
    "pos_member_recharge",
    "pos_member_spend",
)
BILLING_SIGNAL_METRICS = (
    "billing_collected",
    "billing_refunded",
    "billing_valid_invoiced",
)
CURRENCY_METRICS = frozenset({"paid_invoice_revenue", *POS_SIGNAL_METRICS, *BILLING_SIGNAL_METRICS})
Metric = Literal[
    "paid_invoice_revenue",
    "subscription_churn",
    "pos_receipt_total",
    "pos_refund_total",
    "pos_receipt_less_refunds",
    "pos_member_recharge",
    "pos_member_spend",
    "billing_collected",
    "billing_refunded",
    "billing_valid_invoiced",
]
Severity = Literal["warning", "critical"]
ALGORITHM = "median-28d-v1"
PARAMETERS = "p13-thresholds-v1"


class DetectorParams(DTO):
    """Bounded, versioned detector thresholds. Model proposals cannot escape these hard limits."""

    schema_version: Literal["p17-detector-params-v1"] = "p17-detector-params-v1"
    revenue_baseline_min: Decimal = Field(
        default=Decimal("100"), ge=Decimal("10"), le=Decimal("10000")
    )
    revenue_spread_max_rel: Decimal = Field(
        default=Decimal("0.20"), ge=Decimal("0.05"), le=Decimal("0.50")
    )
    revenue_warning_abs: Decimal = Field(
        default=Decimal("50"), ge=Decimal("10"), le=Decimal("10000")
    )
    revenue_warning_rel: Decimal = Field(
        default=Decimal("0.25"), ge=Decimal("0.10"), le=Decimal("0.50")
    )
    revenue_critical_abs: Decimal = Field(
        default=Decimal("100"), ge=Decimal("25"), le=Decimal("50000")
    )
    revenue_critical_rel: Decimal = Field(
        default=Decimal("0.50"), ge=Decimal("0.25"), le=Decimal("0.80")
    )
    churn_spread_max: Decimal = Field(
        default=Decimal("0.04"), ge=Decimal("0.01"), le=Decimal("0.15")
    )
    churn_warning_delta: Decimal = Field(
        default=Decimal("0.05"), ge=Decimal("0.02"), le=Decimal("0.20")
    )
    churn_critical_delta: Decimal = Field(
        default=Decimal("0.10"), ge=Decimal("0.05"), le=Decimal("0.35")
    )
    enable_monotonic_drift: bool = False
    drift_min_total_rel: Decimal = Field(
        default=Decimal("0.20"), ge=Decimal("0.10"), le=Decimal("0.50")
    )
    extra_excluded_days: list[date] = Field(default_factory=list, max_length=366)

    @model_validator(mode="after")
    def ordered_thresholds(self):
        if (
            self.revenue_critical_abs < self.revenue_warning_abs
            or self.revenue_critical_rel < self.revenue_warning_rel
            or self.churn_critical_delta < self.churn_warning_delta
        ):
            raise ValueError("Critical thresholds must be at least warning thresholds")
        if len(set(self.extra_excluded_days)) != len(self.extra_excluded_days):
            raise ValueError("Extra excluded calendar dates must be unique")
        return self


DEFAULT_P13_PARAMS = DetectorParams()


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
        if self.watermark < self.complete_from:
            raise ValueError("Invalid coverage or storage-unit receipt")
        if self.metric_id == "paid_invoice_revenue" and self.amount_storage is None:
            raise ValueError("Invalid coverage or storage-unit receipt")
        if self.metric_id == "subscription_churn" and self.amount_storage is not None:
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
    unit: Literal["CNY", "USD", "GBP", "ratio"]
    baseline: DecimalText
    current: DecimalText
    delta: DecimalText
    relative_change: DecimalText | None
    severity: Severity | None = None


class SignalEvent(DTO):
    signal_id: Digest
    detector: Literal["median-28d-v1"] = ALGORITHM
    parameters: Literal["p13-thresholds-v1"] = PARAMETERS
    detector_version: int = Field(default=0, ge=0, le=2**53 - 1)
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
    window_values: list[str] | None = Field(default=None, min_length=4, max_length=4)


class Detection(DTO):
    status: Literal["normal", "signal", "duplicate", "insufficient", "unavailable"]
    reason: Name | None = None
    comparison: Comparison | None = None
    event: SignalEvent | None = None
    signal_id: Digest | None = None


def windows(
    policy: SignalPolicy, end: date, today: date, *, params: DetectorParams | None = None
) -> list[MetricWindow]:
    if end.weekday() != 0 or end.year < 1901 or end > today:
        raise Held("insufficient", "incomparable_window")
    first = end - timedelta(days=112)
    if not policy.coverage_complete or policy.complete_from > first:
        raise Held("insufficient", "incomplete_coverage")
    if policy.watermark < end or policy.watermark > today:
        raise Held("insufficient", "watermark_not_ready")
    excluded = (
        [*policy.excluded_days, *params.extra_excluded_days] if params else policy.excluded_days
    )
    if not policy.calendar_comparable or any(first <= day < end for day in excluded):
        raise Held("insufficient", "calendar_exclusion")
    return [
        MetricWindow(
            start=first + timedelta(days=28 * i), end_exclusive=end - timedelta(days=28 * (3 - i))
        )
        for i in range(4)
    ]


def compare(
    metric: Metric, values: list[MetricValue], *, params: DetectorParams | None = None
) -> Comparison:
    cfg = params or DEFAULT_P13_PARAMS
    if len(values) != 4 or any(value.value is None or value.window_days != 28 for value in values):
        raise Held("insufficient", "missing_window")
    currency = metric in CURRENCY_METRICS
    if currency:
        unit = values[0].unit
        if unit not in ("CNY", "USD", "GBP") or any(value.unit != unit for value in values):
            raise Held("unavailable", "unit_mismatch")
    else:
        unit = "ratio"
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
        if currency and baseline < cfg.revenue_baseline_min:
            raise Held("insufficient", "baseline_too_small")
        spread_limit = (
            baseline * cfg.revenue_spread_max_rel if currency else Fraction(cfg.churn_spread_max)
        )
        if spread > spread_limit:
            raise Held("insufficient", "unstable_baseline")
        severity = None
        if currency:
            if (
                abs(delta) >= cfg.revenue_critical_abs
                and abs(delta) >= baseline * cfg.revenue_critical_rel
            ):
                severity = "critical"
            elif (
                abs(delta) >= cfg.revenue_warning_abs
                and abs(delta) >= baseline * cfg.revenue_warning_rel
            ):
                severity = "warning"
        elif abs(delta) >= Fraction(cfg.churn_critical_delta):
            severity = "critical"
        elif abs(delta) >= Fraction(cfg.churn_warning_delta):
            severity = "warning"
        if severity is None and cfg.enable_monotonic_drift:
            increasing = all(samples[i] < samples[i + 1] for i in range(3))
            decreasing = all(samples[i] > samples[i + 1] for i in range(3))
            if increasing or decreasing:
                total_change = abs(samples[3] - samples[0])
                if currency:
                    if (
                        samples[0] > 0
                        and total_change >= cfg.revenue_warning_abs
                        and total_change >= samples[0] * cfg.drift_min_total_rel
                    ):
                        severity = "warning"
                elif total_change >= Fraction(cfg.churn_warning_delta):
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
