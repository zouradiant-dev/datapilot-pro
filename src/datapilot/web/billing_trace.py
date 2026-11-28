"""Read and reconcile explicitly reviewed immutable billing sources using scoped MCP."""

import hashlib
import re
import time
from collections import defaultdict
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal, localcontext
from typing import Annotated, Literal

from fastapi import Request
from pydantic import Field, model_serializer, model_validator

from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import DatasetBinding, DatasetId, DatasetScope, Version
from datapilot.ingestion.common import digest
from datapilot.ingestion.contracts import DTO, Digest
from datapilot.persistence.session import run_async
from datapilot.reporting.billing import BillingPair
from datapilot.runtime.mcp_client import metric_session
from datapilot.semantics.billing import BillingDataUnavailable, billing_records
from datapilot.semantics.contracts import (
    BILLING_NATIVE_POLICY,
    BILLING_REFUND_ID,
    BillingCurrency,
    MetricRequest,
    MetricWindow,
)
from datapilot.semantics.recipes import literal, quote
from datapilot.tools.sql import SQLPolicy, validate_sql
from datapilot.web.store import dataset_payload, deny

SourceRole = Literal["invoices", "payment_attempts", "refund_events"]
DATE_FIELD = {
    "invoices": "invoice_date",
    "payment_attempts": "attempted_at",
    "refund_events": "refund_date",
}
METRIC_BY_ROLE = {
    "invoices": "billing_valid_invoiced",
    "payment_attempts": "billing_collected",
    "refund_events": BILLING_REFUND_ID,
}
MONTH_PAGE_SIZE = 50
MONTH_QUERY_LIMIT = 512
MONTH_ROW_LIMIT = 20_000
MONTH_BYTE_LIMIT = 8 * 1024**2


class TraceRequest(DTO):
    billing_pair: BillingPair
    invoice_id: Annotated[str, Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9_-]{0,63}$")] | None = None
    question: Annotated[str, Field(min_length=1, max_length=240)] | None = None

    @model_validator(mode="after")
    def one_lookup(self):
        if (self.invoice_id is None) == (self.question is None):
            raise ValueError("Provide one invoice ID or a single invoice lookup question")
        return self

    def target(self):
        if self.invoice_id:
            return self.invoice_id, None
        text = self.question.strip().rstrip("？?。").strip()
        match = re.fullmatch(
            r"(?:请)?(?:帮我)?(?:查一下|查|核对一下|核对|看一下|想看看)?\s*(?:发票|账单)?\s*"
            r"(?P<id>INV[A-Za-z0-9_-]{1,61})\s*(?:的)?\s*"
            r"(?:这张票逐笔的)?"
            r"(?:(?P<amount>[0-9]{1,24}(?:\.[0-9]{1,2})?)\s*)?"
            r"(?:(?:算在|记在|在)哪个月份?|收款明细|支付明细|开票和收款月份|支付记录"
            r"|支付尝试明细(?:[，,]\s*失败和成功的都列一下)?)?",
            text,
            re.ASCII | re.IGNORECASE,
        )
        if not match:
            deny("BILLING_TRACE_QUERY", "请提供一张发票的完整编号，或用单号查询支付明细。")
        hint = match["amount"]
        return match["id"], Decimal(hint) if hint else None


class ReconciliationRequest(DTO):
    billing_pair: BillingPair
    month: Annotated[str, Field(pattern=r"^[0-9]{4}-(?:0[1-9]|1[0-2])$")]
    page: Annotated[int, Field(ge=1, le=MONTH_ROW_LIMIT)] = 1
    snapshot_sha256: Digest | None = None

    @model_validator(mode="after")
    def valid_month(self):
        self.window()
        return self

    def window(self):
        start = date.fromisoformat(self.month + "-01")
        end = date(start.year + start.month // 12, start.month % 12 + 1, 1)
        return MetricWindow(start=start, end_exclusive=end)


class EventView(DTO):
    date: date
    month: str
    amount: str
    status: Literal["paid", "open", "void"]


class AttemptView(DTO):
    payment_id: str
    date: date
    month: str
    amount: str
    status: Literal["succeeded", "failed"]


class RefundView(DTO):
    refund_id: str
    payment_id: str
    date: date | None
    month: str | None
    amount: str
    currency: str
    status: Literal["succeeded", "failed", "pending"]


class ReconciliationIssue(DTO):
    code: Literal[
        "multiple_success",
        "invoice_missing",
        "payment_currency_mismatch",
        "invoice_history_uncovered",
        "payment_missing",
        "payment_history_uncovered",
        "refund_history_uncovered",
        "refund_payment_failed",
        "refund_before_payment",
        "refund_invoice_conflict",
        "refund_currency_unconfirmed",
        "refund_currency_mismatch",
        "refund_exceeds_payment",
    ]
    invoice_id: str | None = None
    payment_id: str | None = None
    refund_id: str | None = None


class TraceSource(DTO):
    dataset_id: DatasetId
    dataset_version: Version
    semantic_version: Version
    metric_version: Version
    source_sha256: Digest
    context_sha256: Digest
    query_sha256: Digest
    result_sha256: Digest
    coverage_start: date
    coverage_end_exclusive: date
    history_complete: bool = False
    entity: SourceRole | None = None
    purpose: Literal["invoice", "month", "related"] = "invoice"
    query_count: int | None = None

    @model_serializer(mode="wrap")
    def preserve_single_query(self, handler):
        result = handler(self)
        if self.query_count is None:
            result.pop("query_count", None)
        return result


class InvoiceTrace(DTO):
    invoice_id: str
    invoice: EventView
    attempts: list[AttemptView]
    multiple_success: bool
    currency: str
    sources: list[TraceSource]
    refunds: list[RefundView] | None = None
    issues: list[ReconciliationIssue] = Field(default_factory=list)


class RefundLink(DTO):
    refund_id: str
    refund_date: date
    payment_id: str
    payment_date: date
    invoice_id: str
    amount: str
    currency: Literal["USD", "CNY"]


class MonthReconciliation(DTO):
    window: MetricWindow
    observed_invoice_ids: list[str]
    successful_payments: int
    failed_payments: int
    successful_refunds: int | None
    refund_links: list[RefundLink]
    uncovered_sources: list[SourceRole]
    issues: list[ReconciliationIssue]
    sources: list[TraceSource]
    page: int
    total_pages: int
    total_invoice_count: int
    total_issue_count: int
    total_refund_link_count: int
    snapshot_sha256: Digest
    currency: BillingCurrency | None = None

    @model_serializer(mode="wrap")
    def preserve_legacy_projection(self, handler):
        result = handler(self)
        if self.currency is None:
            result.pop("currency", None)
        return result


def authorized_contexts(product, pair, actor):
    with product.store.transaction() as conn:
        product.store.active_session(conn, actor)
        product.store.check_host_settings(product.settings, conn=conn)
        pins = sorted(pair.roles(), key=lambda item: item[0].dataset_id)
        identities = {}
        for pin, entity in pins:
            metric_id = METRIC_BY_ROLE[entity]
            grant = product.store.dataset_grant(conn, pin.dataset_id, pin.dataset_version)
            payload = dataset_payload(grant)
            semantics = [
                s for s in payload["semantics"] if s["semantic_version"] == pin.semantic_version
            ]
            metrics = [
                m
                for m in payload["metrics"]
                if m["semantic_version"] == pin.semantic_version
                and m["metric_id"] == metric_id
                and pair.allows_metric(m["definition"]["policy"], m["definition"]["currency"])
            ]
            if len(semantics) != 1 or not metrics or (pair.currency is None and len(metrics) != 1):
                deny("BILLING_TRACE_REVIEW", "每份审核来源需要相应原币的已确认指标定义。")
            semantic, metric = semantics[0], max(metrics, key=lambda m: m["metric_version"])
            mappings = [e for e in semantic["definition"]["entities"] if e["entity"] == entity]
            if len(mappings) != 1 or not mappings[0]["coverage_start"]:
                deny("BILLING_TRACE_REVIEW", "请先确认所选来源的观测范围。")
            start = date.fromisoformat(mappings[0]["coverage_start"])
            request = MetricRequest(
                **pin.model_dump(),
                goal_id="invoice_trace",
                metric_id=metric_id,
                metric_version=metric["metric_version"],
                window=MetricWindow(start=start, end_exclusive=start + timedelta(days=1)),
            )
            identities[entity] = (
                request,
                grant["source_sha256"],
                semantic["definition_sha256"],
                metric["definition_sha256"],
                str(grant["cache_generation"]),
            )
        return identities


def lookup_sql(context, targets, window):
    fields = context.entity.fields
    table = "uploads." + quote(context.table.physical_name)
    projection = ", ".join(f"{quote(col)} AS {quote(role)}" for role, col in sorted(fields.items()))
    key = quote(fields["record_id"])
    predicates = []
    for role, ids in targets.items():
        if role in fields and ids:
            values = ", ".join(literal(value) for value in sorted(ids))
            predicates.append(f"CAST({quote(fields[role])} AS TEXT) IN ({values})")
    if window:
        start = max(window.start, context.entity.coverage_start)
        end = min(window.end_exclusive, context.entity.coverage_end_exclusive)
        if start < end:
            day = quote(fields[DATE_FIELD[context.entity.entity]])
            predicates.append(f"({day} >= {literal(start)} AND {day} < {literal(end)})")
    predicate = " OR ".join(predicates) or "FALSE"
    # A conflicting second occurrence may be outside the date or foreign-key predicate.
    if predicates and (window or targets.keys() != {"record_id"}):
        predicate = f"({predicate}) OR {key} IN (SELECT {key} FROM {table} WHERE {predicate})"
    order = ", ".join(quote(role) for role in sorted(fields))
    sql = f"SELECT DISTINCT {projection} FROM {table} WHERE {predicate} ORDER BY {order}"
    if len(sql) > 12000:
        deny("BILLING_TRACE_LIMIT", "所选范围的关联记录超过查询上限，请改查单张发票。")
    return validate_sql(sql, SQLPolicy("uploads", frozenset({context.table.physical_name})))


def verified_query(result, sql, columns):
    if result.query_sha256 != hashlib.sha256(sql.encode()).hexdigest() or set(
        result.result.columns
    ) != set(columns):
        deny("BILLING_TRACE_EVIDENCE", "无法核验本次来源查询。")
    if result.result.truncated:
        deny("BILLING_TRACE_LIMIT", "所选范围的记录超过核对上限，请缩小范围或查询单张发票。")
    return result.result


def lookup_batches(context, targets, window):
    if window is not None:
        yield lookup_sql(context, {}, window)
    for role, ids in sorted(targets.items()):
        if role not in context.entity.fields:
            continue
        part, length = set(), 0
        for value in sorted(ids):
            size = len(literal(value)) + 2
            if part and length + size > 4200:
                yield lookup_sql(context, {role: part}, None)
                part, length = set(), 0
            part.add(value)
            length += size
        if part:
            yield lookup_sql(context, {role: part}, None)


class MonthQueries:
    """Bound all physical reads, retaining whole-window SQL counts and page proofs."""

    def __init__(self, tools, max_rows):
        self.tools = tools
        self.page_size = max_rows
        self.query_count = self.row_count = self.bytes = 0
        self.deadline = time.monotonic() + 25
        self.counts = {}

    async def execute(self, request, sql, columns):
        if self.query_count >= MONTH_QUERY_LIMIT or time.monotonic() > self.deadline:
            deny("BILLING_TRACE_LIMIT", "整月核对超过查询预算，请查询单张发票。")
        result = await self.tools.execute(request.dataset_id, sql)
        data = verified_query(result, sql, columns)
        self.query_count += 1
        self.row_count += data.row_count
        self.bytes += len(data.model_dump_json().encode("utf-8"))
        if self.row_count > MONTH_ROW_LIMIT or self.bytes > MONTH_BYTE_LIMIT:
            deny("BILLING_TRACE_LIMIT", "整月核对超过行数或数据量预算，请查询单张发票。")
        return data, (result.query_sha256, result.result_sha256)

    async def read(self, request, context, targets, window):
        policy = SQLPolicy("uploads", frozenset({context.table.physical_name}))
        fields = context.entity.fields
        rows, proof = [], []
        for base in lookup_batches(context, targets, window):
            offset = 0
            while True:
                sql = validate_sql(f"{base} LIMIT {self.page_size} OFFSET {offset}", policy)
                page, hashes = await self.execute(request, sql, fields)
                proof.append(hashes)
                rows.extend(dict(zip(page.columns, row, strict=True)) for row in page.rows)
                if page.row_count < self.page_size:
                    break
                offset += self.page_size
        return rows, proof

    async def count_statuses(self, request, context, window):
        entity = context.entity.entity
        statuses = ("succeeded", "failed") if entity == "payment_attempts" else ("succeeded",)
        status = quote("payment_status" if entity == "payment_attempts" else "refund_status")
        counts = ", ".join(
            f"COUNT(*) FILTER (WHERE {status} = {literal(value)}) AS {value}" for value in statuses
        )
        day = quote(DATE_FIELD[entity])
        filters = [f"{day} >= {literal(window.start)}", f"{day} < {literal(window.end_exclusive)}"]
        if context.definition.policy == BILLING_NATIVE_POLICY:
            filters.append(f'"currency" = {literal(context.definition.currency)}')
        base = lookup_sql(context, {}, window)
        sql = validate_sql(
            f"SELECT {counts} FROM ({base}) AS month_events WHERE " + " AND ".join(filters),
            SQLPolicy("uploads", frozenset({context.table.physical_name})),
        )
        result, hashes = await self.execute(request, sql, statuses)
        if result.row_count != 1 or any(type(n) is not int or n < 0 for n in result.rows[0]):
            deny("BILLING_TRACE_EVIDENCE", "无法核验整月事件计数。")
        self.counts[entity] = dict(zip(result.columns, result.rows[0], strict=True))
        return hashes


async def read_events(
    tools,
    identity,
    entity,
    invoice_id=None,
    *,
    targets=None,
    window=None,
    purpose="invoice",
    monthly=None,
):
    request, source_hash, semantic_hash, metric_hash, _ = identity
    context = await tools.context(request)
    if (
        context.missing
        or not context.entity
        or not context.table
        or context.entity.entity != entity
        or (context.source_sha256, context.semantic_sha256, context.metric_sha256)
        != (source_hash, semantic_hash, metric_hash)
    ):
        deny("BILLING_TRACE_REVIEW", "来源或指标口径未通过核验。")
    if invoice_id is not None:
        role = "record_id" if entity == "invoices" else "invoice_id"
        targets = {role: {invoice_id}}
    if monthly is None:
        sql = lookup_sql(context, targets or {}, window)
        result = await tools.execute(request.dataset_id, sql)
        data = verified_query(result, sql, context.entity.fields)
        rows = [dict(zip(data.columns, row, strict=True)) for row in data.rows]
        query_hash, result_hash, query_count = result.query_sha256, result.result_sha256, None
    else:
        rows, proof = await monthly.read(request, context, targets or {}, window)
        if window is not None and entity != "invoices":
            proof.append(await monthly.count_statuses(request, context, window))
        query_hash = digest([query for query, _ in proof])
        result_hash = digest([result for _, result in proof])
        query_count = len(proof)
    currency = context.definition.currency
    try:
        records = billing_records(
            rows,
            entity,
            currency,
            currency_column="currency" in context.entity.fields,
            native=context.definition.policy == BILLING_NATIVE_POLICY,
        )
    except BillingDataUnavailable as exc:
        # Source values in exception details must not escape the scope of this lookup.
        raise AgentFailure(
            "BILLING_TRACE_CONFLICT", "该单号关联的来源记录缺失、冲突或口径不符。"
        ) from exc
    date_key = DATE_FIELD[entity]
    mapping = context.entity
    if any(
        r[date_key] is not None
        and not mapping.coverage_start <= r[date_key] < mapping.coverage_end_exclusive
        for r in records.values()
    ):
        deny("BILLING_TRACE_REVIEW", "该单号的事件超出确认的观测范围。")
    source = TraceSource(
        dataset_id=request.dataset_id,
        dataset_version=request.dataset_version,
        semantic_version=request.semantic_version,
        metric_version=request.metric_version,
        source_sha256=source_hash,
        context_sha256=context.context_sha256,
        query_sha256=query_hash,
        result_sha256=result_hash,
        coverage_start=mapping.coverage_start,
        coverage_end_exclusive=mapping.coverage_end_exclusive,
        history_complete=mapping.history_complete,
        entity=entity,
        purpose=purpose,
        query_count=query_count,
    )
    return list(records.values()), currency, source


def event_values(row, day_key, status_key):
    day = row[day_key]
    return dict(
        date=day,
        month=day.strftime("%Y-%m") if day is not None else None,
        amount=format(row["amount"], ".2f"),
        status=row[status_key],
    )


@asynccontextmanager
async def authorized_billing_tools(product, pair, actor, *, read_snapshot=False):
    before = authorized_contexts(product, pair, actor)
    scope = DatasetScope(
        bindings=[
            DatasetBinding(dataset_id=k, version=v)
            for k, v in sorted({(pin.dataset_id, pin.dataset_version) for pin, _ in pair.roles()})
        ]
    )
    try:
        session = (
            metric_session(product.settings, scope, read_snapshot=True)
            if read_snapshot
            else metric_session(product.settings, scope)
        )
        async with session as tools:
            yield tools, before
    finally:
        # A lookup error can reveal whether a record exists, so recheck on that path too.
        if authorized_contexts(product, pair, actor) != before:
            deny()


def row_ids(rows, role="record_id"):
    return {str(row[role]) for row in rows if role in row}


def in_currency(rows, currency):
    return [row for row in rows if row["currency"] == currency] if currency else rows


def history_covers(source, day):
    return (
        source.history_complete
        and day is not None
        and source.coverage_start <= day < source.coverage_end_exclusive
    )


def payment_issues(invoices, payments, invoice_source, *, native=False):
    by_id = {str(row["record_id"]): row for row in invoices}
    successful = defaultdict(int)
    issues = []
    for row in payments:
        invoice_id, payment_id = str(row["invoice_id"]), str(row["record_id"])
        invoice = by_id.get(invoice_id)
        if invoice is None:
            code = (
                "invoice_missing"
                if history_covers(invoice_source, row["attempted_at"])
                else "invoice_history_uncovered"
            )
            issues.append(
                ReconciliationIssue(code=code, invoice_id=invoice_id, payment_id=payment_id)
            )
        elif native and invoice["currency"] != row["currency"]:
            issues.append(
                ReconciliationIssue(
                    code="payment_currency_mismatch", invoice_id=invoice_id, payment_id=payment_id
                )
            )
            continue
        if row["payment_status"] == "succeeded":
            successful[invoice_id] += 1
    issues.extend(
        ReconciliationIssue(code="multiple_success", invoice_id=invoice_id)
        for invoice_id, count in sorted(successful.items())
        if count > 1
    )
    return issues


def refund_issues(
    payments, refunds, payment_source, refund_source, currency, refund_currency, *, extra_parents=()
):
    found_payments = {str(row["record_id"]): row for row in (*payments, *extra_parents)}
    successful_refunds = defaultdict(list)
    issues = []
    for row in refunds:
        payment_id, refund_id = str(row["payment_id"]), str(row["record_id"])
        payment = found_payments.get(payment_id)
        mapped_invoice = str(row["invoice_id"]) if "invoice_id" in row else None
        invoice_id = str(payment["invoice_id"]) if payment else mapped_invoice
        day = row["refund_date"]
        if payment is None:
            code = (
                "payment_missing"
                if history_covers(payment_source, day)
                else "payment_history_uncovered"
            )
        elif mapped_invoice is not None and mapped_invoice != invoice_id:
            code = "refund_invoice_conflict"
            invoice_id = mapped_invoice
        elif row["refund_status"] != "succeeded":
            continue
        elif payment["payment_status"] != "succeeded":
            code = "refund_payment_failed"
        elif day < payment["attempted_at"]:
            code = "refund_before_payment"
        elif payment.get("currency", currency) != row.get("currency", refund_currency):
            code = "refund_currency_mismatch"
        elif currency == "XXX":
            code = "refund_currency_unconfirmed"
        else:
            successful_refunds[payment_id].append(row["amount"])
            continue
        issues.append(
            ReconciliationIssue(
                code=code, invoice_id=invoice_id, payment_id=payment_id, refund_id=refund_id
            )
        )

    with localcontext() as arithmetic:
        arithmetic.prec = 96
        for payment in payments:
            if payment["payment_status"] != "succeeded":
                continue
            payment_id = str(payment["record_id"])
            keys = {"invoice_id": str(payment["invoice_id"]), "payment_id": payment_id}
            if (
                not refund_source.coverage_start
                <= payment["attempted_at"]
                < (refund_source.coverage_end_exclusive)
            ):
                issues.append(ReconciliationIssue(code="refund_history_uncovered", **keys))
            if sum(successful_refunds.get(payment_id, ()), Decimal(0)) > payment["amount"]:
                issues.append(ReconciliationIssue(code="refund_exceeds_payment", **keys))
    return issues


def refund_views(rows, currency):
    return [
        RefundView(
            refund_id=str(row["record_id"]),
            payment_id=str(row["payment_id"]),
            currency=row.get("currency", currency),
            **event_values(row, "refund_date", "refund_status"),
        )
        for row in sorted(
            rows, key=lambda row: (row["refund_date"] or date.max, str(row["record_id"]))
        )
    ]


async def read_extra_parents(tools, identities, payments, refunds, *, monthly=None):
    parent_ids = row_ids(refunds, "payment_id") - row_ids(payments)
    if not parent_ids:
        return [], []
    rows, _, source = await read_events(
        tools,
        identities["payment_attempts"],
        "payment_attempts",
        targets={"record_id": parent_ids},
        purpose="related",
        monthly=monthly,
    )
    return rows, [source]


def monthly_refund_links(invoices, payments, month_refunds, issues, currency):
    # The matching result covers a pinned row link, not a P3 amount or lifecycle total.
    if currency not in {"USD", "CNY"}:
        return []
    invoice_ids = row_ids(invoices)
    invalid_refunds = {issue.refund_id for issue in issues if issue.refund_id}
    over_refunded_payments = {
        issue.payment_id for issue in issues if issue.code == "refund_exceeds_payment"
    }
    linked_payments = {
        str(row["record_id"]): row
        for row in payments
        if row["payment_status"] == "succeeded"
        and str(row["record_id"]) not in over_refunded_payments
        and str(row["invoice_id"]) in invoice_ids
    }
    links = []
    for row in month_refunds:
        refund_id = str(row["record_id"])
        payment_id = str(row["payment_id"])
        payment = linked_payments.get(payment_id)
        if row["refund_status"] == "succeeded" and payment and refund_id not in invalid_refunds:
            links.append(
                RefundLink(
                    refund_id=refund_id,
                    refund_date=row["refund_date"],
                    payment_id=payment_id,
                    payment_date=payment["attempted_at"],
                    invoice_id=str(payment["invoice_id"]),
                    amount=format(row["amount"], ".2f"),
                    currency=currency,
                )
            )
    return sorted(links, key=lambda link: (link.refund_date, link.refund_id))


async def invoice_trace(product, request, actor):
    invoice_id, hint = request.target()
    pair = request.billing_pair
    async with authorized_billing_tools(product, pair, actor) as (tools, before):
        invoices, currency, invoice_source = await read_events(
            tools, before["invoices"], "invoices", invoice_id
        )
        payments, payment_currency, payment_source = await read_events(
            tools, before["payment_attempts"], "payment_attempts", invoice_id
        )
        invoices = in_currency(invoices, pair.currency)
        if len(invoices) != 1 or str(invoices[0]["record_id"]) != invoice_id:
            deny("BILLING_TRACE_MISSING", "已确认的发票来源中没有唯一匹配的记录。")
        if currency != payment_currency or any(
            str(row["invoice_id"]) != invoice_id for row in payments
        ):
            deny("BILLING_TRACE_CONFLICT", "两份来源的币种或支付记录关联不一致。")
        if hint is not None and hint != invoices[0]["amount"]:
            deny("BILLING_TRACE_AMOUNT", "问题中的金额与该单号的票面金额不符，请核对后查询。")
        sources = [invoice_source, payment_source]
        native = pair.currency is not None
        issues = payment_issues(invoices, payments, invoice_source, native=native)
        refunds = None
        if pair.refunds:
            refund_rows, refund_currency, refund_source = await read_events(
                tools,
                before["refund_events"],
                "refund_events",
                targets={"payment_id": row_ids(payments), "invoice_id": {invoice_id}},
            )
            extra_parents, related_sources = await read_extra_parents(
                tools, before, payments, refund_rows
            )
            refunds = refund_views(refund_rows, refund_currency)
            issues.extend(
                refund_issues(
                    payments,
                    refund_rows,
                    payment_source,
                    refund_source,
                    currency,
                    refund_currency,
                    extra_parents=extra_parents,
                )
            )
            sources.extend([refund_source, *related_sources])
        return InvoiceTrace(
            invoice_id=invoice_id,
            invoice=EventView(**event_values(invoices[0], "invoice_date", "invoice_status")),
            attempts=[
                AttemptView(
                    payment_id=str(row["record_id"]),
                    **event_values(row, "attempted_at", "payment_status"),
                )
                for row in sorted(
                    in_currency(payments, pair.currency),
                    key=lambda r: (r["attempted_at"], str(r["record_id"])),
                )
            ],
            multiple_success=any(issue.code == "multiple_success" for issue in issues),
            currency=currency,
            sources=sources,
            refunds=refunds,
            issues=issues,
        )


async def reconcile_month(product, request, actor):
    pair = request.billing_pair
    window = request.window()
    native = pair.currency is not None
    async with authorized_billing_tools(product, pair, actor, read_snapshot=True) as (
        tools,
        before,
    ):
        sources = []
        monthly = MonthQueries(tools, product.settings.max_rows)

        async def read(entity, **filters):
            rows, currency, source = await read_events(
                tools, before[entity], entity, monthly=monthly, **filters
            )
            sources.append(source)
            return rows, currency, source

        month_invoices, _, invoice_coverage = await read("invoices", window=window, purpose="month")
        month_invoices = in_currency(month_invoices, pair.currency)
        month_refunds = []
        if pair.refunds:
            month_refunds, _, _ = await read("refund_events", window=window, purpose="month")
            month_refunds = in_currency(month_refunds, pair.currency)
        payment_ids = row_ids(month_refunds, "payment_id")
        activities, _, payment_coverage = await read(
            "payment_attempts",
            window=window,
            targets={"record_id": payment_ids},
            purpose="month",
        )
        invoice_ids = (
            row_ids(month_invoices)
            | row_ids(in_currency(activities, pair.currency), "invoice_id")
            | row_ids(month_refunds, "invoice_id")
            | {str(row["invoice_id"]) for row in activities if str(row["record_id"]) in payment_ids}
        )
        invoices, currency, invoice_source = await read(
            "invoices", targets={"record_id": invoice_ids}, purpose="related"
        )
        payments, payment_currency, payment_source = await read(
            "payment_attempts", targets={"invoice_id": invoice_ids}, purpose="related"
        )
        if currency != payment_currency:
            deny("BILLING_TRACE_CONFLICT", "发票和支付来源须经确认使用同一金额单位。")
        currency_payments = in_currency(payments, pair.currency)
        issues = payment_issues(invoices, currency_payments, invoice_source, native=native)
        coverages = {"invoices": invoice_coverage, "payment_attempts": payment_coverage}
        refund_links = []
        if pair.refunds:
            refunds, refund_currency, refund_source = await read(
                "refund_events",
                targets={
                    "payment_id": row_ids(currency_payments) | payment_ids,
                    "invoice_id": invoice_ids,
                },
                purpose="related",
            )
            refunds = in_currency(refunds, pair.currency)
            extra_parents, related_sources = await read_extra_parents(
                tools, before, payments, refunds, monthly=monthly
            )
            if native:
                extra_parents.extend(row for row in payments if row["currency"] != currency)
            sources.extend(related_sources)
            issues.extend(
                refund_issues(
                    currency_payments,
                    refunds,
                    payment_source,
                    refund_source,
                    currency,
                    refund_currency,
                    extra_parents=extra_parents,
                )
            )
            coverages["refund_events"] = refund_source
            if currency == refund_currency:
                refund_links = monthly_refund_links(
                    in_currency(invoices, pair.currency),
                    currency_payments,
                    month_refunds,
                    issues,
                    currency,
                )
        payments_in_month = [
            row
            for row in in_currency(activities, pair.currency)
            if window.start <= row["attempted_at"] < window.end_exclusive
        ]
        counts = monthly.counts["payment_attempts"]
        if any(
            count != sum(row["payment_status"] == status for row in payments_in_month)
            for status, count in counts.items()
        ):
            deny("BILLING_TRACE_EVIDENCE", "整月支付计数与已核对的事件不一致。")
        successful_refunds = None
        if pair.refunds:
            successful_refunds = monthly.counts["refund_events"]["succeeded"]
            if successful_refunds != sum(
                row["refund_status"] == "succeeded" for row in month_refunds
            ):
                deny("BILLING_TRACE_EVIDENCE", "整月退款计数与已核对的事件不一致。")
        ordered_ids = sorted(invoice_ids)
        issues.sort(
            key=lambda item: (
                item.invoice_id or "",
                item.payment_id or "",
                item.refund_id or "",
                item.code,
            )
        )
        total_pages = max(
            1, (max(len(ordered_ids), len(issues), len(refund_links)) - 1) // MONTH_PAGE_SIZE + 1
        )
        snapshot = digest(
            {
                "billing_pair": pair.model_dump(mode="json"),
                "window": window.model_dump(mode="json"),
                "sources": [source.model_dump(mode="json") for source in sources],
                "generations": {entity: identity[-1] for entity, identity in before.items()},
            }
        )
        if request.snapshot_sha256 is not None and request.snapshot_sha256 != snapshot:
            deny("BILLING_TRACE_SNAPSHOT_CHANGED", "整月核对来源已更新，请重新打开第 1 页。")
        if request.page > total_pages:
            deny("BILLING_TRACE_PAGE_RANGE", "该账套当月没有这一页，请选择更靠前的页码。")
        display = slice((request.page - 1) * MONTH_PAGE_SIZE, request.page * MONTH_PAGE_SIZE)
        return MonthReconciliation(
            window=window,
            observed_invoice_ids=ordered_ids[display],
            successful_payments=counts["succeeded"],
            failed_payments=counts["failed"],
            successful_refunds=successful_refunds,
            refund_links=refund_links[display],
            uncovered_sources=[
                entity
                for entity, source in coverages.items()
                if window.start < source.coverage_start
                or source.coverage_end_exclusive < window.end_exclusive
            ],
            issues=issues[display],
            sources=sources,
            page=request.page,
            total_pages=total_pages,
            total_invoice_count=len(ordered_ids),
            total_issue_count=len(issues),
            total_refund_link_count=len(refund_links),
            snapshot_sha256=snapshot,
            currency=pair.currency,
        )


def register_billing_trace(app, product):
    @app.post("/api/v1/billing/invoice-trace", response_model=InvoiceTrace)
    def trace(request: TraceRequest, http: Request):
        return run_async(invoice_trace(product, request, http.state.actor_session_hash))

    @app.post("/api/v1/billing/reconciliation-month", response_model=MonthReconciliation)
    def reconciliation_month(request: ReconciliationRequest, http: Request):
        return run_async(reconcile_month(product, request, http.state.actor_session_hash))
