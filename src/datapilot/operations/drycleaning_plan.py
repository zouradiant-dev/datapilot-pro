"""Trusted finite task binding for reviewed dry-cleaning POS snapshots."""

import re
from datetime import date

from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import DatasetSchema
from datapilot.operations.drycleaning import (
    COLUMN_DIFFERENCE,
    DETAIL_SHEET,
    HEADERS,
    _window,
)
from datapilot.semantics.contracts import (
    EntityMapping,
    MetricDraft,
    MetricRequest,
    MetricVersion,
    MetricWindow,
    SemanticDraft,
)
from datapilot.semantics.pos import POS_GRAIN_ROLES, POS_ROLE_HEADERS

PACK_VERSION = "drycleaning-1"
METRIC_POLICY = "drycleaning_pos_v1"
RECONCILIATION = ("pos_receipt_total", "pos_refund_total", "pos_receipt_less_refunds")
METRIC_LABELS = {
    "实收列": "pos_receipt_total",
    "退款列": "pos_refund_total",
    "退款": "pos_refund_total",
    "订单金额": "pos_order_amount",
    "订单总额": "pos_order_amount",
    "订单笔数": "pos_order_count",
    "订单量": "pos_order_count",
    "订单数": "pos_order_count",
    "笔数": "pos_order_count",
    "普通订单实收": "pos_ordinary_receipt",
    "充值": "pos_member_recharge",
    "会员充值": "pos_member_recharge",
    "会员消费": "pos_member_spend",
    "收衣": "pos_received_orders",
    "收衣订单数": "pos_received_orders",
    "取衣": "pos_picked_up_orders",
    "取衣订单数": "pos_picked_up_orders",
}
MONTH_TOKEN = re.compile(
    r"(?<!\d)(?:\d{4}年\s*)?(?:[0-9]{1,2}|[一二三四五六七八九十]{1,2})\s*月份?"
    r"|(?<!\d)\d{4}[-/]\d{1,2}(?![\d/-])"
)


def definitions(
    schema: DatasetSchema, coverage: MetricWindow
) -> tuple[SemanticDraft, list[MetricDraft]]:
    """Build versioned drafts from approved columns, never from a prompt or Excel text."""
    details = [table for table in schema.tables if table.source_name == DETAIL_SHEET]
    if (
        len(details) != 1
        or tuple(column.original_name for column in details[0].columns) != HEADERS
        or any(column.logical_type != "TEXT" for column in details[0].columns)
    ):
        raise AgentFailure("P9_SCHEMA", "导入后的报表结构不符合已审阅的干洗店口径。")
    table = details[0]
    names = {column.original_name: column.normalized_name for column in table.columns}
    fields = {role: names[name] for role, name in POS_ROLE_HEADERS.items()}
    identity = {"dataset_id": schema.dataset_id, "dataset_version": schema.version}
    semantic = SemanticDraft(
        **identity,
        domain_version=PACK_VERSION,
        entities=[
            EntityMapping(
                entity="pos_transactions",
                table_id=table.table_id,
                fields=fields,
                grain=[fields[role] for role in POS_GRAIN_ROLES],
                coverage_start=coverage.start,
                coverage_end_exclusive=coverage.end_exclusive,
                amount_storage="major",
                currency_constant="CNY",
                timezone="POS_LOCAL_DATE",
            )
        ],
    )
    drafts = [
        MetricDraft(**identity, semantic_version=1, metric_id=metric_id, policy=METRIC_POLICY)
        for metric_id in dict.fromkeys((*RECONCILIATION, *METRIC_LABELS.values()))
    ]
    return semantic, drafts


def _unsupported():
    return AgentFailure(
        "P9_QUESTION_UNSUPPORTED",
        "当前只执行已审阅的指标口径。请选择示例，并明确所需月份和指标。",
    )


def _next_month(start: date) -> date:
    if start.year == 9999 and start.month == 12:
        raise _unsupported()
    return date(start.year + (start.month == 12), start.month % 12 + 1, 1)


def _periods(window: tuple[int | None, int] | None, coverage: MetricWindow) -> list[MetricWindow]:
    if window and window[0] is not None:
        start = date(window[0], window[1], 1)
        return [MetricWindow(start=start, end_exclusive=_next_month(start))]
    start = coverage.start.replace(day=1)
    periods = []
    while start < coverage.end_exclusive:
        end = _next_month(start)
        if window is None or start.month == window[1]:
            periods.append(MetricWindow(start=start, end_exclusive=end))
        start = end
    if window and len(periods) != 1:
        raise AgentFailure("P9_MONTH_REQUIRED", "请注明具体年份和月份，例如 2026年10月。")
    return periods


def _metric_ids(text: str) -> tuple[str, ...]:
    if re.fullmatch(COLUMN_DIFFERENCE, text):
        return RECONCILIATION
    if text == "会员充值和消费":
        text = "会员充值和会员消费"
    phrases = re.split(r"[、，,]|和|及|与", text)
    selected = tuple(METRIC_LABELS.get(phrase.removesuffix("合计")) for phrase in phrases)
    if not selected or None in selected or len(set(selected)) != len(selected):
        raise _unsupported()
    return selected


def plan(
    question: str, schema: DatasetSchema, metrics: list[MetricVersion], coverage: MetricWindow
) -> list[MetricRequest]:
    """Bind exact measures and windows. Unsupported modifiers cannot disappear in planning."""
    if any(word in question for word in ("收入", "营收", "利润", "净实收", "超时率")):
        raise AgentFailure(
            "P9_METRIC_UNAVAILABLE",
            "这项经营口径尚未验证。若要按报表对账，请问「十月份实收列减退款列」。",
        )
    window = _window(question)
    grouped = "按月" in question or "每月" in question
    if window is False or (window is None and not grouped):
        raise AgentFailure("P9_MONTH_REQUIRED", "请注明具体月份，或选择按月汇总。")
    body = MONTH_TOKEN.sub("", question) if window else question
    body = re.sub(r"\s+", "", body).strip("，。？！,?.!")
    body = re.sub(
        r"^(?:请|帮我|给我|计算一下|计算|统计一下|统计|看一下|看看|看|汇总|的|按月|每月|，|,)+",
        "",
        body,
    )
    body = re.sub(r"(?:是多少|有多少|多少钱|多少)$", "", body).removesuffix("的")
    metric_ids = _metric_ids(body)
    periods = _periods(window, coverage)
    if len(metric_ids) * len(periods) > 6:
        raise AgentFailure("P9_GOAL_LIMIT", "本次最多可核验六个指标与月份组合，请缩小范围。")
    records = {record.metric_id: record for record in metrics}
    requests = []
    for period in periods:
        for metric_id in metric_ids:
            record = records.get(metric_id)
            if (
                record is None
                or record.definition.policy != METRIC_POLICY
                or (record.dataset_id, record.dataset_version)
                != (schema.dataset_id, schema.version)
            ):
                raise AgentFailure("P9_METRIC_UNAVAILABLE", "该指标缺少当前报表的审阅定义。")
            requests.append(
                MetricRequest(
                    goal_id=f"{metric_id}_{period.start:%Y%m}",
                    dataset_id=record.dataset_id,
                    dataset_version=record.dataset_version,
                    semantic_version=record.semantic_version,
                    metric_id=record.metric_id,
                    metric_version=record.metric_version,
                    window=period,
                )
            )
    return requests
