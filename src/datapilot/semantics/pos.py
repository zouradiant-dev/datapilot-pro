"""Closed, source-pinned dry-cleaning POS recipes and independent row arithmetic."""

from datetime import datetime
from types import MappingProxyType

from datapilot.contracts import AgentFailure
from datapilot.operations.drycleaning import (
    DETAIL_SHEET,
    EXTERNAL_METHODS,
    HEADERS,
    ORDER_TYPES,
    PAYMENT_METHODS,
    TRANSACTION_TYPES,
    _cents,
    _day,
    _format_cents,
)
from datapilot.semantics.contracts import MetricValue

POS_ROLE_HEADERS = MappingProxyType(
    {
        "record_id": "单号",
        "posting_date": "日期",
        "transaction_kind": "交易类型",
        "payment_method": "支付方式",
        "receipt_amount": "实收",
        "refund_amount": "退款",
        "order_amount": "订单金额",
        "recharge_amount": "充值",
        "spend_amount": "会员消费",
        "received_date": "收衣时间",
        "picked_date": "取衣时间",
    }
)
POS_GRAIN_ROLES = ("record_id", "posting_date", "transaction_kind", "payment_method")
POS_METRIC_TITLES = MappingProxyType(
    {
        "pos_receipt_total": "实收列合计",
        "pos_refund_total": "退款列合计",
        "pos_receipt_less_refunds": "实收减退款（报表口径）",
        "pos_order_amount": "订单金额",
        "pos_order_count": "订单笔数",
        "pos_ordinary_receipt": "普通订单实收",
        "pos_member_recharge": "会员充值",
        "pos_member_spend": "会员消费",
        "pos_received_orders": "收衣订单数",
        "pos_picked_up_orders": "取衣订单数",
    }
)
_COLUMNS = {"pos_receipt_total", "pos_refund_total", "pos_receipt_less_refunds"}
_ORDERS = {"pos_order_amount", "pos_order_count"}
_EVENTS = {"pos_received_orders": "received_date", "pos_picked_up_orders": "picked_date"}
POS_COUNT_METRICS = frozenset({"pos_order_count", *_EVENTS})
_POSTINGS = {
    "pos_ordinary_receipt": ("普通订单", "receipt_amount"),
    "pos_member_recharge": ("充值", "recharge_amount"),
    "pos_member_spend": ("会员消费", "spend_amount"),
}


class POSDataUnavailable(ValueError):
    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


def pos_required_roles(metric_id):
    if metric_id in _COLUMNS:
        amounts = ("receipt_amount", "refund_amount")
    elif metric_id in _ORDERS:
        amounts = ("order_amount",) if metric_id == "pos_order_amount" else ()
    elif metric_id in _EVENTS:
        amounts = ("received_date", "picked_date")
    else:
        amounts = (_POSTINGS[metric_id][1],)
    return (*POS_GRAIN_ROLES, *amounts)


def pos_source_matches(mapping, table):
    headers = tuple(c.original_name for c in table.columns)
    if table.source_name != DETAIL_SHEET or headers != HEADERS:
        return False
    fields = {c.original_name: c.normalized_name for c in table.columns if c.logical_type == "TEXT"}
    return all(
        fields.get(POS_ROLE_HEADERS.get(role)) == name for role, name in mapping.fields.items()
    )


def compile_pos_sql(context, request):
    from datapilot.semantics.recipes import literal, quote

    fields = context.entity.fields
    table = "uploads." + quote(context.table.physical_name)

    def col(role):
        return quote(fields[role])

    def amount(role):
        return f"CAST(NULLIF({col(role)},'') AS DECIMAL)"

    start, end = literal(request.window.start), literal(request.window.end_exclusive)
    kind = request.metric_id
    day = f"SUBSTRING({col(_EVENTS.get(kind, 'posting_date'))},1,10)"
    where = f"{day}>={start} AND {day}<{end}"
    if kind in _EVENTS:
        return f"SELECT COUNT(DISTINCT {col('record_id')}) AS value FROM {table} WHERE {where}"
    if kind in _ORDERS:
        orders = ",".join(literal(value) for value in sorted(ORDER_TYPES))
        where += f" AND {col('transaction_kind')} IN ({orders})"
        if kind == "pos_order_count":
            return f"SELECT COUNT(DISTINCT {col('record_id')}) AS value FROM {table} WHERE {where}"
        return (
            f"SELECT SUM(order_amount) AS value FROM ("
            f"SELECT MIN({amount('order_amount')}) AS order_amount FROM {table} WHERE {where} "
            f"GROUP BY {col('record_id')}) AS orders"
        )
    if kind in _POSTINGS:
        transaction_kind, role = _POSTINGS[kind]
        where += f" AND {col('transaction_kind')}={literal(transaction_kind)}"
        expression = amount(role)
    else:
        received = f"COALESCE({amount('receipt_amount')},0)"
        refunded = f"COALESCE({amount('refund_amount')},0)"
        expression = (
            received
            if kind == "pos_receipt_total"
            else refunded
            if kind == "pos_refund_total"
            else f"{received}-{refunded}"
        )
    return f"SELECT SUM({expression}) AS value FROM {table} WHERE {where}"


def compute_pos_rows(context, request, rows):
    start, end = request.window.start, request.window.end_exclusive
    kind = request.metric_id
    orders, postings = {}, set()
    events = {"received_date": {}, "picked_date": {}}
    values = []
    for row in rows:
        transaction, method = row["transaction_kind"], row["payment_method"]
        if transaction not in TRANSACTION_TYPES or (method and method not in PAYMENT_METHODS):
            raise POSDataUnavailable("invalid_pos_category", "报表含未确认的交易类型或支付方式。")
        try:
            day = _day(row["posting_date"])
        except AgentFailure as exc:
            raise POSDataUnavailable("invalid_pos_date", "报表包含无法核验的流水日期。") from exc
        if kind in _EVENTS:
            for by_order, event_day in zip(events.values(), _pos_event_days(row), strict=True):
                if event_day is None:
                    continue
                key = row["record_id"]
                if not key or not key.strip():
                    raise POSDataUnavailable("missing_pos_order", "收取衣流水缺少单号。")
                if key in by_order and by_order[key] != event_day:
                    raise POSDataUnavailable(
                        "conflicting_pos_event", "同一订单的收取衣日期存在冲突。"
                    )
                by_order[key] = event_day
            continue
        if kind in _ORDERS and transaction in ORDER_TYPES:
            key = row["record_id"]
            if not key or not key.strip():
                raise POSDataUnavailable("missing_pos_order", "报表订单缺少单号。")
            amount = _pos_cents(row["order_amount"]) if kind == "pos_order_amount" else 0
            if key in orders and orders[key] != (day, amount):
                raise POSDataUnavailable("conflicting_pos_order", "同一订单的日期或金额存在冲突。")
            orders[key] = day, amount
        if not start <= day < end:
            continue
        if kind in _COLUMNS:
            received = (
                _pos_cents(row["receipt_amount"])
                if row["receipt_amount"] or transaction in {"普通订单", "充值"}
                else 0
            )
            refunded = (
                _pos_cents(row["refund_amount"])
                if row["refund_amount"] or transaction == "退款"
                else 0
            )
            if received or refunded:
                _unique_posting(row, postings)
            values.append(
                received
                if kind == "pos_receipt_total"
                else refunded
                if kind == "pos_refund_total"
                else received - refunded
            )
        elif kind in _POSTINGS and transaction == _POSTINGS[kind][0]:
            if kind == "pos_ordinary_receipt" and method not in EXTERNAL_METHODS:
                raise POSDataUnavailable(
                    "invalid_pos_receipt_method", "无法确认普通订单的实收渠道。"
                )
            _unique_posting(row, postings)
            values.append(_pos_cents(row[_POSTINGS[kind][1]]))
    if kind in _ORDERS:
        values = [
            1 if kind == "pos_order_count" else amount
            for day, amount in orders.values()
            if start <= day < end
        ]
    elif kind in _EVENTS:
        received, picked = events.values()
        if any(key in picked and day > picked[key] for key, day in received.items()):
            raise POSDataUnavailable("pos_event_date_order", "收衣与取衣时间顺序存在冲突。")
        values = [1 for day in events[_EVENTS[kind]].values() if start <= day < end]
    if not values:
        raise POSDataUnavailable("no_pos_observation", "所选期间没有可确认的报表记录。")
    total = sum(values)
    count = kind in POS_COUNT_METRICS
    return MetricValue(
        value=str(total) if count else _format_cents(total),
        unit="orders" if count else context.definition.currency,
        window_days=(end - start).days,
    )


def _pos_cents(value):
    try:
        return _cents(value)
    except AgentFailure as exc:
        raise POSDataUnavailable(
            "invalid_pos_amount", "报表缺少必要金额或金额格式无法核验。"
        ) from exc


def _unique_posting(row, postings):
    key = tuple(row[role] for role in POS_GRAIN_ROLES)
    if not key[0] or not key[0].strip() or key in postings:
        raise POSDataUnavailable("invalid_pos_grain", "报表流水缺少单号或无法唯一识别。")
    postings.add(key)


def _pos_event_days(row):
    received, picked = row["received_date"], row["picked_date"]
    try:
        received_day = _day(received) if received else None
        picked_day = _day(picked) if picked else None
    except AgentFailure as exc:
        raise POSDataUnavailable("invalid_pos_event_date", "收衣或取衣时间无法核验。") from exc
    if (
        received_day
        and picked_day
        and (
            received_day > picked_day
            or (
                len(received) > 10
                and len(picked) > 10
                and datetime.fromisoformat(received) > datetime.fromisoformat(picked)
            )
        )
    ):
        raise POSDataUnavailable("pos_event_date_order", "收衣与取衣时间顺序存在冲突。")
    return received_day, picked_day
