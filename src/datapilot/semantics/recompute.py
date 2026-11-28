"""Independent raw-row arithmetic; no SQL predicates or model-generated expressions."""

from datetime import date, datetime
from decimal import ROUND_HALF_EVEN, Decimal, localcontext

from datapilot.semantics.billing import BillingDataUnavailable, compute_billing_rows
from datapilot.semantics.contracts import (
    BILLING_METRIC_IDS,
    CASH_METRIC_IDS,
    CASH_REFUND_IDS,
    NATIVE_CASH_CURRENCIES,
    POS_METRIC_IDS,
    MetricContext,
    MetricRequest,
    MetricValue,
    MissingRequirement,
)
from datapilot.semantics.pos import POSDataUnavailable, compute_pos_rows
from datapilot.semantics.recipes import missing, scalar, unit


class RecomputationUnavailable(ValueError):
    """A known business refusal, retaining ValueError compatibility and the existing DTO."""

    def __init__(self, reason: MissingRequirement):
        self.reason = reason
        super().__init__(reason.message)


def _cash_amount(value, currency):
    if value is None:
        message = "缺少流水的美元金额" if currency == "USD" else "缺少流水的人民币金额"
        raise RecomputationUnavailable(missing("cash_amount_missing", message))
    number = scalar(value)
    if number < 0 or number * 100 != (number * 100).to_integral_value():
        raise RecomputationUnavailable(
            missing(
                "cash_amount_invalid",
                "金额必须为非负美元且精确到美分"
                if currency == "USD"
                else "金额必须为非负人民币且精确到分",
            )
        )
    return number


def _cash_timestamp(value):
    if value is None:
        return None
    stamp = datetime.fromisoformat(value)
    if stamp.tzinfo is not None:
        raise RecomputationUnavailable(
            missing("calendar_unconfirmed", "源日历不得混用带偏移的时间戳")
        )
    return stamp


def _compute_cash(context, request, rows):
    window = request.window
    native_cash = request.metric_id in NATIVE_CASH_CURRENCIES
    target_currency = context.definition.currency
    total = Decimal(0)
    with localcontext() as arithmetic:
        arithmetic.prec = 90
        for row in rows:
            if isinstance(row["record_id"], str) and not row["record_id"].strip():
                raise RecomputationUnavailable(missing("cash_id_missing", "流水缺少账单标识"))
            currency = (
                row.get("currency")
                if native_cash
                else row.get("currency", context.entity.currency_constant)
            )
            if native_cash and currency not in ("USD", "CNY"):
                raise RecomputationUnavailable(
                    missing(
                        "currency_unconfirmed",
                        "每条流水必须明确标注原币 USD 或 CNY",
                        "invoices.currency",
                    )
                )
            if not native_cash and currency != "USD":
                raise RecomputationUnavailable(
                    missing("currency_unconfirmed", "流水币种必须全部为美元")
                )
            status = row["payment_status"]
            paid = _cash_timestamp(row["paid_at"])
            refunded = _cash_timestamp(row["refunded_at"])
            if (
                status not in {"paid", "failed", "refunded"}
                or (paid is not None) != (status != "failed")
                or (refunded is not None) != (status == "refunded")
                or (refunded is not None and refunded < paid)
            ):
                raise RecomputationUnavailable(
                    missing("cash_event_invalid", "收款状态与付款、退款时间不一致")
                )
            amount = _cash_amount(row["amount"], currency)
            if request.metric_id not in CASH_REFUND_IDS:
                event = paid
            else:
                event = refunded
                if context.definition.policy != "subscription_cash_full_refund_v1":
                    actual = row["refund_amount"]
                    if refunded is None and actual is None:
                        continue
                    refund = _cash_amount(actual, currency)
                    if refund > amount or (refund > 0) != (refunded is not None):
                        raise RecomputationUnavailable(
                            missing("refund_amount_invalid", "实际退款金额与状态或原收款金额不符")
                        )
                    amount = refund
                elif refunded is not None and amount == 0:
                    raise RecomputationUnavailable(
                        missing("refund_amount_invalid", "退款记录须有正金额")
                    )
            if (
                currency == target_currency
                and event is not None
                and window.start <= event.date() < window.end_exclusive
            ):
                total += amount
    return MetricValue(
        value=format(total, ".2f"),
        unit=target_currency,
        window_days=(window.end_exclusive - window.start).days,
    )


def compute_rows(context: MetricContext, request: MetricRequest, rows: list[dict]) -> MetricValue:
    if request.metric_id in BILLING_METRIC_IDS:
        try:
            return compute_billing_rows(context, request, rows)
        except BillingDataUnavailable as exc:
            raise RecomputationUnavailable(missing(exc.code, str(exc))) from exc
    if request.metric_id in POS_METRIC_IDS:
        try:
            return compute_pos_rows(context, request, rows)
        except POSDataUnavailable as exc:
            raise RecomputationUnavailable(missing(exc.code, str(exc))) from exc
    ids = [r.get("record_id") for r in rows]
    if any(v is None or v == "" for v in ids):
        raise ValueError("Record IDs must be nonnull and unique; duplicate grain cannot be summed")
    if len(ids) != len(set(ids)):
        raise RecomputationUnavailable(
            missing(
                "duplicate_record_grain",
                "Record IDs must be nonnull and unique; duplicate grain cannot be summed",
            )
        )
    if request.metric_id in CASH_METRIC_IDS:
        return _compute_cash(context, request, rows)
    date_roles = {"invoice_date", "event_date", "start_date", "end_date"}
    for row in rows:
        for role in context.entity.fields:
            value = row[role]
            if value is None:
                if role != "end_date":
                    raise ValueError("Required semantic field is null")
                continue
            if (
                role in {"record_id", "customer_id"}
                and isinstance(value, str)
                and not value.strip()
            ):
                raise ValueError("Business identifiers cannot be empty")
            if role in date_roles:
                row[role] = date.fromisoformat(value)
            elif role in {"amount", "event_count"}:
                number = scalar(value)
                if number < 0 or (role == "event_count" and number != number.to_integral_value()):
                    raise ValueError(
                        "Negative amounts/refunds and fractional usage need another policy"
                    )
                if (
                    role == "amount"
                    and context.entity.amount_storage == "minor"
                    and number != number.to_integral_value()
                ):
                    raise ValueError("Minor currency units must be integral")
                row[role] = number
        if (
            "start_date" in row
            and row.get("end_date") is not None
            and row["end_date"] < row["start_date"]
        ):
            raise ValueError("Subscription interval ends before it starts")
        if request.metric_id == "subscription_churn" and row.get("end_date") is not None:
            allowed = context.definition.churn_values + context.definition.non_churn_end_values
            if row["termination_kind"] not in allowed:
                raise ValueError("Ended subscription has an unclassified termination kind")
    start = request.window.start if request.window else None
    end = request.window.end_exclusive if request.window else None
    days = (end - start).days if start else None
    with localcontext() as arithmetic:
        arithmetic.prec = 60
        if request.metric_id == "paid_invoice_revenue":
            selected = [
                r
                for r in rows
                if r["payment_status"] in context.definition.paid_values
                and start <= r["invoice_date"] < end
                and r.get("currency", context.entity.currency_constant)
                == context.definition.currency
            ]
            number = sum((r["amount"] for r in selected), Decimal(0))
            if context.entity.amount_storage == "minor":
                number /= Decimal(100)
        elif request.metric_id == "usage":
            number = sum(
                (
                    r["event_count"]
                    for r in rows
                    if start <= r["event_date"] < end
                    and (
                        context.definition.feature is None
                        or r["feature"] == context.definition.feature
                    )
                ),
                Decimal(0),
            )
        elif request.metric_id == "active_subscriptions":
            number = Decimal(
                sum(
                    r["start_date"] <= request.as_of
                    and (r["end_date"] is None or r["end_date"] > request.as_of)
                    for r in rows
                )
            )
        else:
            cohort = [
                r
                for r in rows
                if r["start_date"] < start and (r["end_date"] is None or r["end_date"] >= start)
            ]
            if request.metric_id == "subscription_churn":
                denominator = len(cohort)
                numerator = sum(
                    r["end_date"] is not None
                    and start <= r["end_date"] < end
                    and r["termination_kind"] in context.definition.churn_values
                    for r in cohort
                )
            elif request.metric_id == "customer_churn":
                customers = {r["customer_id"] for r in cohort}
                retained = {
                    r["customer_id"]
                    for r in rows
                    if r["start_date"] < end and (r["end_date"] is None or r["end_date"] >= end)
                }
                denominator, numerator = len(customers), len(customers - retained)
            else:
                raise ValueError("No deterministic recipe")
            if not denominator:
                raise RecomputationUnavailable(
                    missing(
                        "zero_denominator",
                        "Empty starting cohort: churn denominator is zero",
                    )
                )
            ratio = (Decimal(numerator) / Decimal(denominator)).quantize(
                Decimal("0.000000000001"), rounding=ROUND_HALF_EVEN
            )
            return MetricValue(
                value=format(ratio, "f"),
                unit="ratio",
                numerator=numerator,
                denominator=denominator,
                window_days=days,
            )
    return MetricValue(value=format(number, "f"), unit=unit(context), window_days=days)
