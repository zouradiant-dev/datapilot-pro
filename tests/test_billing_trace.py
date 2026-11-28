"""Regression controls for single-invoice lookups; monthly amounts use the P3 suite."""

from contextlib import asynccontextmanager
from datetime import date
from decimal import Decimal
from hashlib import sha256
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from datapilot.contracts import AgentFailure
from datapilot.reporting.billing import BillingPair
from datapilot.web import billing_trace as trace


def pair():
    return BillingPair.model_validate(
        {
            role: {
                "dataset_id": f"00000000-0000-0000-0000-{n:012d}",
                "dataset_version": 1,
                "semantic_version": 1,
            }
            for n, role in enumerate(("invoices", "payments"), start=1)
        }
        | {"reviewed_same_ledger": True}
    )


def test_lookups_are_single_and_bounded():
    p = pair()
    assert trace.TraceRequest(
        billing_pair=p, question="INV0014684 的 973 算在哪个月？"
    ).target() == ("INV0014684", Decimal(973))
    assert trace.TraceRequest(billing_pair=p, invoice_id="A-2025_007").target() == (
        "A-2025_007",
        None,
    )
    with pytest.raises(AgentFailure):
        trace.TraceRequest(billing_pair=p, question="请查 INV0014684 和 INV002").target()
    with pytest.raises(ValidationError):
        trace.TraceRequest(billing_pair=p, question="INV002", invoice_id="INV001")


def test_month_reads_clip_coverage_and_empty_queries_never_scan_all_rows():
    context = SimpleNamespace(
        entity=SimpleNamespace(
            entity="invoices",
            fields={"record_id": "invoice_id", "invoice_date": "issued"},
            coverage_start=date(2025, 5, 16),
            coverage_end_exclusive=date(2025, 6, 1),
        ),
        table=SimpleNamespace(physical_name="invoice_test"),
    )
    april = trace.ReconciliationRequest(billing_pair=pair(), month="2025-04")
    may = trace.ReconciliationRequest(billing_pair=pair(), month="2025-05")
    assert "WHERE FALSE" in trace.lookup_sql(context, {}, april.window())
    assert "WHERE FALSE" in trace.lookup_sql(context, {"record_id": set()}, None)
    sql = trace.lookup_sql(context, {}, may.window())
    assert "'2025-05-16'" in sql and "'2025-06-01'" in sql and "'2025-05-01'" not in sql
    with pytest.raises(ValidationError):
        trace.ReconciliationRequest(billing_pair=pair(), month="2025-13")


@pytest.mark.asyncio
async def test_month_read_rejects_truncated_result_before_using_rows():
    context = SimpleNamespace(
        missing=[],
        entity=SimpleNamespace(
            entity="invoices",
            fields={"record_id": "invoice_id", "invoice_date": "issued"},
            coverage_start=date(2025, 5, 1),
            coverage_end_exclusive=date(2025, 6, 1),
        ),
        table=SimpleNamespace(physical_name="invoice_test"),
        source_sha256="s",
        semantic_sha256="d",
        metric_sha256="m",
    )

    class Tools:
        async def context(self, request):
            return context

        async def execute(self, dataset_id, sql):
            return SimpleNamespace(
                query_sha256=sha256(sql.encode()).hexdigest(),
                result=SimpleNamespace(columns=list(context.entity.fields), truncated=True),
            )

    month = trace.ReconciliationRequest(billing_pair=pair(), month="2025-05")
    with pytest.raises(AgentFailure) as error:
        await trace.read_events(
            Tools(),
            (SimpleNamespace(dataset_id="invoice"), "s", "d", "m", "r"),
            "invoices",
            window=month.window(),
            purpose="month",
        )
    assert error.value.error.code == "BILLING_TRACE_LIMIT"


@pytest.mark.parametrize(
    "scenario,code",
    [
        ("wrong_hint", "BILLING_TRACE_AMOUNT"),
        ("changed_grant", "WEB_FORBIDDEN"),
        ("orphan", "BILLING_TRACE_MISSING"),
        ("other_invoice", "BILLING_TRACE_CONFLICT"),
        ("other_currency", "BILLING_TRACE_CONFLICT"),
        ("valid", None),
    ],
)
@pytest.mark.asyncio
async def test_release_after_two_source_lookup(monkeypatch, scenario, code):
    identities = {"invoices": "reviewed-i", "payment_attempts": "reviewed-p"}
    snapshot = iter(
        [
            identities,
            identities
            | ({"payment_attempts": "new-generation"} if scenario == "changed_grant" else {}),
        ]
    )
    monkeypatch.setattr(trace, "authorized_contexts", lambda *_: next(snapshot))

    @asynccontextmanager
    async def session(_, scope):
        assert len(scope.bindings) == 2
        yield None

    monkeypatch.setattr(trace, "metric_session", session)
    p = pair()

    async def events(_, identity, entity, target):
        invoice = entity == "invoices"
        pin = p.invoices if invoice else p.payments
        source = trace.TraceSource(
            **pin.model_dump(),
            metric_version=1,
            source_sha256="0" * 64,
            context_sha256="1" * 64,
            query_sha256="2" * 64,
            result_sha256="3" * 64,
            coverage_start=date(2025, 4, 1),
            coverage_end_exclusive=date(2025, 6, 1),
        )
        if invoice:
            rows = (
                []
                if scenario == "orphan"
                else [
                    dict(
                        record_id=target,
                        invoice_date=date(2025, 4, 28),
                        invoice_status="paid",
                        amount=Decimal(973),
                    )
                ]
            )
            return rows, "XXX", source
        rows = [
            dict(
                record_id=key,
                invoice_id="INV0002" if scenario == "other_invoice" else target,
                attempted_at=day,
                payment_status=status,
                amount=Decimal(973),
            )
            for key, day, status in [
                ("P1", date(2025, 4, 29), "failed"),
                ("P2", date(2025, 5, 1), "succeeded"),
            ]
        ]
        return rows, "USD" if scenario == "other_currency" else "XXX", source

    monkeypatch.setattr(trace, "read_events", events)
    question = (
        "INV0014684 的 974 算在哪个月？"
        if scenario == "wrong_hint"
        else "INV0014684 的 973 算在哪个月？"
    )
    result = trace.invoice_trace(
        SimpleNamespace(settings=None),
        trace.TraceRequest(billing_pair=p, question=question),
        "actor",
    )
    if code:
        with pytest.raises(AgentFailure) as error:
            await result
        assert error.value.error.code == code
    else:
        view = await result
        assert view.invoice.month == "2025-04"
        assert [(p.month, p.status) for p in view.attempts] == [
            ("2025-04", "failed"),
            ("2025-05", "succeeded"),
        ]
        assert not view.multiple_success
