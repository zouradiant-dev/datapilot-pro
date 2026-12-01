"""Canonical source events and independent arithmetic for invoice/payment reconciliation."""

from collections import defaultdict
from datetime import date
from decimal import Decimal, localcontext

from datapilot.semantics.contracts import (
    BILLING_COUNT_IDS,
    BILLING_NATIVE_POLICY,
    BILLING_REFUND_ID,
    MetricValue,
)
from datapilot.semantics.recipes import scalar, unit


class BillingDataUnavailable(ValueError):
    def __init__(self, code, message):
        self.code = code
        super().__init__(message)


_EVENT_FIELDS = {
    "invoices": ("invoice_date", "invoice_status", {"paid", "open", "void"}, ("record_id",)),
    "payment_attempts": (
        "attempted_at",
        "payment_status",
        {"succeeded", "failed"},
        ("record_id", "invoice_id"),
    ),
    "refund_events": (
        "refund_date",
        "refund_status",
        {"succeeded", "failed", "pending"},
        ("record_id", "payment_id"),
    ),
}


def billing_records(rows, entity, currency, *, currency_column=False, native=False):
    """Validate all projected facts; collapse a replay only when its reviewed fields agree."""
    if entity not in _EVENT_FIELDS:
        raise ValueError("Unknown billing entity")
    date_field, status_field, statuses, keys = _EVENT_FIELDS[entity]
    refund = entity == "refund_events"
    records = {}
    for row in rows:
        required_keys = (*keys, "invoice_id") if refund and "invoice_id" in row else keys
        if any(
            type(row.get(k)) not in (str, int) or not str(row[k]).strip() for k in required_keys
        ):
            raise BillingDataUnavailable(
                "billing_id_missing",
                "缺少退款事件或关联标识" if refund else "缺少发票或支付尝试的唯一标识",
            )
        event_currency = row.get("currency", None if currency_column else currency)
        if native and (not currency_column or event_currency not in ("USD", "CNY", "GBP")):
            raise BillingDataUnavailable(
                "currency_unconfirmed", "每笔账务记录须明确标注原币 USD、CNY 或 GBP"
            )
        if not native and event_currency != currency:
            raise BillingDataUnavailable("currency_unconfirmed", "流水币种与确认的单一来源单位不符")
        status = row.get(status_field)
        if status not in statuses:
            raise BillingDataUnavailable(
                "billing_status_unknown",
                "退款状态不属于已确认的枚举" if refund else "账单或支付状态不属于已确认的枚举",
            )
        try:
            amount = scalar(row.get("amount"))
            day_value = row.get(date_field)
            # A pending/failed event can legitimately have no completion date.
            day = (
                None
                if refund and status != "succeeded" and day_value is None
                else date.fromisoformat(day_value)
            )
        except (ValueError, TypeError, ArithmeticError) as exc:
            raise BillingDataUnavailable(
                "billing_event_invalid", "必须提供精确金额和来源日历日期"
            ) from exc
        with localcontext() as arithmetic:
            arithmetic.prec = 84
            if amount < 0 or amount != amount.quantize(Decimal(".01")):
                raise BillingDataUnavailable(
                    "billing_amount_invalid", "金额必须非负，最多精确到百分之一来源单位"
                )
            if refund and status == "succeeded" and amount == 0:
                raise BillingDataUnavailable(
                    "billing_amount_invalid", "成功退款须有明确的正退款金额"
                )
        # Compare all bound money/status/date/foreign-key facts after lossless typing.
        value = {**row, "amount": amount, date_field: day}
        key = row["record_id"]
        if key in records and records[key] != value:
            raise BillingDataUnavailable(
                "billing_id_conflict",
                "同一记录 ID 的金额、日期、状态或关联不一致，请核对来源。",
            )
        records[key] = value
    return records


def compute_billing_rows(context, request, rows):
    native = context.definition.policy == BILLING_NATIVE_POLICY
    records = billing_records(
        rows,
        context.entity.entity,
        context.definition.currency,
        currency_column="currency" in context.entity.fields,
        native=native,
    )
    if native:
        # Validate and deduplicate the full projection before applying the same
        # currency selection independently of the SQL recipe.
        records = {
            key: row
            for key, row in records.items()
            if row["currency"] == context.definition.currency
        }
    window = request.window
    kind = request.metric_id
    if kind in BILLING_COUNT_IDS:
        dates = defaultdict(list)
        for row in records.values():
            if kind == "billing_retry_invoices" or row["payment_status"] == "succeeded":
                dates[row["invoice_id"]].append(row["attempted_at"])
        # Ties share a calendar day, so ordering tied IDs cannot change the month.
        count = sum(
            window.start <= sorted(days)[1] < window.end_exclusive
            for days in dates.values()
            if len(days) >= 2
        )
        value = str(count)
    else:
        date_field, status_field, _, _ = _EVENT_FIELDS[context.entity.entity]
        statuses = {
            "billing_valid_invoiced": {"paid", "open"},
            "billing_void_invoiced": {"void"},
            "billing_collected": {"succeeded"},
            BILLING_REFUND_ID: {"succeeded"},
        }[kind]
        with localcontext() as arithmetic:
            arithmetic.prec = 90
            total = sum(
                (
                    row["amount"]
                    for row in records.values()
                    if row[status_field] in statuses
                    and window.start <= row[date_field] < window.end_exclusive
                ),
                Decimal(0),
            )
            value = format(total, ".2f")
    return MetricValue(
        value=value, unit=unit(context), window_days=(window.end_exclusive - window.start).days
    )
