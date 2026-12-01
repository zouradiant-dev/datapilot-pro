"""Synthetic multi-regime dataset for P17 controlled evolution evaluation.

Strictly independent from the sealed P16 holdout (`evaluation/p16/gold.json`).
`feedback_dev` (2024 Mondays) and `eval_holdout` (2025-2026 Mondays) have zero date overlap
and zero case-id overlap so holdout evaluation measures true out-of-sample generalization.
"""

from dataclasses import dataclass
from datetime import date, timedelta
from uuid import UUID

from datapilot.operations.evolution import ReplayCase

_DEV_ANCHOR = date(2024, 1, 1)  # Monday
_HOLDOUT_ANCHOR = date(2025, 6, 2)  # Monday (>180 days after last dev date)


def _monday(anchor: date, weeks: int) -> date:
    day = anchor + timedelta(days=7 * weeks)
    assert day.weekday() == 0
    return day


@dataclass(frozen=True)
class P17StudyDataset:
    feedback_dev: list[ReplayCase]
    feedback_rows: list[dict]
    eval_holdout: list[ReplayCase]


def build_p17_study_dataset() -> P17StudyDataset:
    """Build deterministic dev + unseen holdout splits for the 4-arm controlled comparison."""
    feedback_dev = [
        # True sharp anomalies (3 positive)
        ReplayCase(
            case_id="dev-rev-drop-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_DEV_ANCHOR, 0),
            values=["1000", "1020", "980", "580"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="dev-rev-surge-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_DEV_ANCHOR, 4),
            values=["1000", "990", "1010", "1450"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="dev-churn-spike-1",
            metric_id="subscription_churn",
            end=_monday(_DEV_ANCHOR, 8),
            values=["5", "6", "5", "15"],
            denominator=100,
            expected_incident=True,
        ),
        # Slow monotonic drifts (3 positive; missed by static P13)
        ReplayCase(
            case_id="dev-drift-down-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_DEV_ANCHOR, 12),
            values=["1000", "920", "845", "760"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="dev-drift-up-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_DEV_ANCHOR, 16),
            values=["1000", "1085", "1170", "1265"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="dev-drift-down-2",
            metric_id="paid_invoice_revenue",
            end=_monday(_DEV_ANCHOR, 20),
            values=["2000", "1850", "1710", "1560"],
            expected_incident=True,
        ),
        # Borderline noisy fluctuations (2 negative; FP under default 0.25, TN under 0.30)
        ReplayCase(
            case_id="dev-fp-border-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_DEV_ANCHOR, 24),
            values=["1000", "1010", "990", "735"],
            expected_incident=False,
        ),
        ReplayCase(
            case_id="dev-fp-border-2",
            metric_id="paid_invoice_revenue",
            end=_monday(_DEV_ANCHOR, 28),
            values=["1000", "990", "1015", "1270"],
            expected_incident=False,
        ),
        # Normal baselines (3 negative; TN under default/evolved, FP under ungated loosening)
        ReplayCase(
            case_id="dev-norm-rev-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_DEV_ANCHOR, 32),
            values=["1000", "1015", "990", "1140"],
            expected_incident=False,
        ),
        ReplayCase(
            case_id="dev-norm-drift-mild-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_DEV_ANCHOR, 36),
            values=["1000", "960", "920", "880"],
            expected_incident=False,
        ),
        ReplayCase(
            case_id="dev-norm-churn-1",
            metric_id="subscription_churn",
            end=_monday(_DEV_ANCHOR, 40),
            values=["5", "5", "6", "8"],
            denominator=100,
            expected_incident=False,
        ),
        # Scheduled calendar promotional spike (1 negative; isolated late-Nov 2024 date)
        ReplayCase(
            case_id="dev-fp-calendar-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_DEV_ANCHOR, 47),  # 2024-11-25
            values=["1000", "1005", "995", "1620"],
            expected_incident=False,
            calendar_event=True,
        ),
    ]

    feedback_rows = [
        {
            "delivery_id": str(UUID("17000000-0000-4000-8000-000000000001")),
            "label": "missed_drift",
            "note": (
                "连续四个28天窗口收入缓步单调下滑约24%，但静态阈值未触发告警，"
                "希望开启单调慢漂移检测。"
            ),
        },
        {
            "delivery_id": str(UUID("17000000-0000-4000-8000-000000000002")),
            "label": "false_positive_threshold",
            "note": (
                "日常26%-28%左右的收入波动属于正常噪声，建议将收入告警相对阈值从0.25收紧到0.30。"
            ),
        },
        {
            "delivery_id": str(UUID("17000000-0000-4000-8000-000000000003")),
            "label": "false_positive_calendar",
            "note": "2024-11-24 为年度促销峰值日，导致 2024-11-25 窗口误报，应加入排除日。",
        },
        {
            "delivery_id": str(UUID("17000000-0000-4000-8000-000000000004")),
            "label": "useful_incident",
            "note": "收入骤降超40%和流失率骤升10pp的告警非常准确，必须保留。",
        },
    ]

    eval_holdout = [
        # True sharp anomalies (5 positive)
        ReplayCase(
            case_id="hold-rev-drop-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 0),
            values=["1200", "1180", "1210", "720"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="hold-rev-drop-2",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 3),
            values=["800", "810", "795", "490"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="hold-rev-surge-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 6),
            values=["1500", "1480", "1520", "2180"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="hold-churn-spike-1",
            metric_id="subscription_churn",
            end=_monday(_HOLDOUT_ANCHOR, 9),
            values=["4", "5", "4", "13"],
            denominator=100,
            expected_incident=True,
        ),
        ReplayCase(
            case_id="hold-churn-spike-2",
            metric_id="subscription_churn",
            end=_monday(_HOLDOUT_ANCHOR, 12),
            values=["7", "6", "7", "15"],
            denominator=100,
            expected_incident=True,
        ),
        # Unseen slow monotonic drifts (5 positive)
        ReplayCase(
            case_id="hold-drift-down-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 15),
            values=["1000", "925", "850", "770"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="hold-drift-down-2",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 18),
            values=["1500", "1380", "1270", "1150"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="hold-drift-up-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 21),
            values=["1000", "1080", "1165", "1255"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="hold-drift-up-2",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 24),
            values=["800", "865", "930", "1005"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="hold-drift-down-3",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 27),
            values=["2400", "2220", "2050", "1870"],
            expected_incident=True,
        ),
        # Unseen borderline noisy fluctuations (4 negative)
        ReplayCase(
            case_id="hold-fp-border-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 30),
            values=["1000", "1010", "995", "735"],
            expected_incident=False,
        ),
        ReplayCase(
            case_id="hold-fp-border-2",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 33),
            values=["1200", "1190", "1210", "1525"],
            expected_incident=False,
        ),
        ReplayCase(
            case_id="hold-fp-border-3",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 36),
            values=["900", "910", "890", "655"],
            expected_incident=False,
        ),
        ReplayCase(
            case_id="hold-fp-border-4",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 39),
            values=["1600", "1580", "1620", "2040"],
            expected_incident=False,
        ),
        # Unseen normal baselines + mild non-incident drift (6 negative)
        ReplayCase(
            case_id="hold-norm-rev-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 42),
            values=["1000", "1020", "985", "1135"],
            expected_incident=False,
        ),
        ReplayCase(
            case_id="hold-norm-rev-2",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 45),
            values=["1400", "1380", "1415", "1210"],
            expected_incident=False,
        ),
        ReplayCase(
            case_id="hold-norm-rev-3",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 48),
            values=["1100", "1110", "1090", "1260"],
            expected_incident=False,
        ),
        ReplayCase(
            case_id="hold-norm-drift-mild-1",
            metric_id="paid_invoice_revenue",
            end=_monday(_HOLDOUT_ANCHOR, 51),
            values=["1000", "965", "930", "890"],
            expected_incident=False,
        ),
        ReplayCase(
            case_id="hold-norm-churn-1",
            metric_id="subscription_churn",
            end=_monday(_HOLDOUT_ANCHOR, 54),
            values=["5", "5", "6", "8"],
            denominator=100,
            expected_incident=False,
        ),
        ReplayCase(
            case_id="hold-norm-churn-2",
            metric_id="subscription_churn",
            end=_monday(_HOLDOUT_ANCHOR, 57),
            values=["6", "7", "6", "9"],
            denominator=100,
            expected_incident=False,
        ),
    ]

    dev_ids = {c.case_id for c in feedback_dev}
    hold_ids = {c.case_id for c in eval_holdout}
    assert dev_ids.isdisjoint(hold_ids), "Dev and holdout case IDs must be disjoint"
    max_dev = max(c.end for c in feedback_dev)
    min_hold = min(c.end for c in eval_holdout)
    assert (min_hold - max_dev).days > 140, "Holdout windows must not overlap dev calendar window"
    return P17StudyDataset(
        feedback_dev=feedback_dev,
        feedback_rows=feedback_rows,
        eval_holdout=eval_holdout,
    )
