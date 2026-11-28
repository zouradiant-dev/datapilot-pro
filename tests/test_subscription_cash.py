from datetime import date

import pytest
from pydantic import ValidationError

from datapilot.contracts import AgentFailure, QueryResult
from datapilot.datasets.contracts import DatasetColumn, DatasetSchema, DatasetTable
from datapilot.ingestion.common import digest
from datapilot.semantics.contracts import (
    NATIVE_CASH_CURRENCIES,
    NATIVE_CASH_POLICY,
    EntityMapping,
    MetricDraft,
    MetricRequest,
    MetricVersion,
    MetricWindow,
    SemanticDraft,
    SemanticVersion,
    computation_version,
)
from datapilot.semantics.recipes import build_context, compile_sql, metric_value, semantics_match
from datapilot.semantics.recompute import RecomputationUnavailable, compute_rows

DATASET = "9c7e7ad3-c058-41aa-ace3-23bc4b77bb80"
WINDOW = MetricWindow(start=date(2025, 10, 1), end_exclusive=date(2025, 11, 1))
FULL = "subscription_cash_full_refund_v1"


def cash_case(
    kind,
    policy="subscription_cash_v1",
    *,
    actual=False,
    currency_column=False,
    currency="USD",
    timezone="SOURCE_LOCAL_DATE",
    stamp_type="TIMESTAMP WITHOUT TIME ZONE",
):
    types = dict(
        record_id="INTEGER",
        amount="NUMERIC",
        payment_status="TEXT",
        paid_at="TIMESTAMP",
        refunded_at="TIMESTAMP",
    )
    if actual:
        types["refund_amount"] = "NUMERIC"
    if currency_column:
        types["currency"] = "TEXT"
    table = DatasetTable(
        table_id="t1",
        source_name="invoices",
        physical_name="cash_example",
        row_count=3,
        primary_key=["record_id"],
        columns=[
            DatasetColumn(
                position=i,
                source_column=k,
                normalized_name=k,
                original_name=k,
                logical_type=v,
                sql_type=stamp_type if v == "TIMESTAMP" else v,
            )
            for i, (k, v) in enumerate(types.items(), 1)
        ],
    )
    schema = DatasetSchema(
        dataset_id=DATASET,
        name="cash",
        version=1,
        source_sha256="a" * 64,
        tables=[table],
        row_count=3,
    )
    binding = dict(dataset_id=DATASET, dataset_version=1)
    mapping = EntityMapping(
        entity="invoices",
        table_id="t1",
        fields={k: k for k in types},
        grain=["record_id"],
        currency_constant=None if currency_column else currency,
        amount_storage="major",
        timezone=timezone,
        coverage_start=date(2025, 9, 1),
        coverage_end_exclusive=date(2025, 12, 1),
    )
    draft = SemanticDraft(**binding, entities=[mapping])
    semantic = SemanticVersion(
        **binding,
        definition=draft,
        semantic_version=1,
        definition_sha256=digest(draft),
        source_sha256=schema.source_sha256,
    )
    metric_binding = dict(**binding, semantic_version=1, metric_id=kind)
    definition = MetricDraft(
        **metric_binding, policy=policy, currency=NATIVE_CASH_CURRENCIES.get(kind, "USD")
    )
    metric = MetricVersion(
        **metric_binding,
        metric_version=1,
        semantic_sha256=digest(draft),
        definition=definition,
        definition_sha256=digest(definition),
    )
    request = MetricRequest(**metric_binding, metric_version=1, goal_id=kind, window=WINDOW)
    return build_context(schema, semantic, metric), request


def invoice(key, amount, status, paid=None, refunded=None, **fields):
    return dict(
        record_id=key,
        amount=amount,
        payment_status=status,
        paid_at=paid,
        refunded_at=refunded,
        **fields,
    )


@pytest.mark.parametrize(
    ("kind", "expected"), [("usd_collections", "37.10"), ("usd_refunds", "3.15")]
)
def test_cash_uses_independent_event_windows(kind, expected):
    context, request = cash_case(kind, actual=True)
    rows = [
        invoice(
            1,
            "10.15",
            "refunded",
            "2025-09-30T23:59:59",
            "2025-10-01T00:00:00",
            refund_amount="3.15",
        ),
        invoice(
            2,
            "7.10",
            "refunded",
            "2025-10-31T23:59:59",
            "2025-11-01T00:00:00",
            refund_amount="7.10",
        ),
        invoice(3, "30", "paid", "2025-10-01T00:00:00", refund_amount=None),
        invoice(4, "40", "failed", refund_amount=None),
        invoice(5, "40", "paid", "2025-11-01T00:00:00", refund_amount="0"),
    ]
    value = compute_rows(context, request, rows)
    assert (value.value, value.unit, value.window_days) == (expected, "USD", 31)
    sql = compile_sql(context, request)
    assert semantics_match(sql, context, request)
    event = "paid_at" if kind == "usd_collections" else "refunded_at"
    assert not semantics_match(sql.replace(event, "record_id"), context, request)
    assert (
        metric_value(
            context,
            request,
            QueryResult(
                columns=["value"], rows=[[expected]], row_count=1, truncated=False, elapsed_ms=0
            ),
        )
        == value
    )


def test_refunds_require_either_actual_amount_or_explicit_full_refund_policy():
    context, request = cash_case("usd_refunds")
    assert [p.code for p in context.missing] == ["field_missing"]
    with pytest.raises(AgentFailure):
        compile_sql(context, request)
    full, request = cash_case("usd_refunds", FULL)
    row = invoice(1, "10.15", "refunded", "2025-09-30T12:00:00", "2025-10-01T08:00:00")
    assert semantics_match(compile_sql(full, request), full, request)
    assert compute_rows(full, request, [row]).value == "10.15"
    assert compute_rows(full, request, []).value == "0.00"
    conflicting, _ = cash_case("usd_refunds", FULL, actual=True)
    assert "refund_policy_conflict" in [p.code for p in conflicting.missing]


@pytest.mark.parametrize(
    ("options", "code"),
    [
        ({"currency": "CNY"}, "currency_unconfirmed"),
        ({"timezone": "UTC"}, "calendar_unconfirmed"),
        ({"stamp_type": "TIMESTAMP WITH TIME ZONE"}, "calendar_unconfirmed"),
    ],
)
def test_source_must_confirm_units_and_calendar(options, code):
    context, request = cash_case("usd_collections", **options)
    assert code in [p.code for p in context.missing]
    with pytest.raises(AgentFailure):
        compile_sql(context, request)


@pytest.mark.parametrize(
    ("updates", "code"),
    [
        ({"currency": "EUR"}, "currency_unconfirmed"),
        ({"payment_status": "pending"}, "cash_event_invalid"),
        ({"paid_at": None}, "cash_event_invalid"),
        ({"refunded_at": "2025-09-01T08:00:00"}, "cash_event_invalid"),
        ({"paid_at": "2025-10-01T08:00:00+00:00"}, "calendar_unconfirmed"),
        ({"amount": "1.235"}, "cash_amount_invalid"),
        ({"refund_amount": "10.01"}, "refund_amount_invalid"),
        ({"refund_amount": None}, "cash_amount_missing"),
        ({"refund_amount": "0.00"}, "refund_amount_invalid"),
    ],
)
def test_inconsistent_source_is_unavailable(updates, code):
    context, request = cash_case("usd_refunds", actual=True, currency_column=True)
    row = invoice(
        1,
        "10",
        "refunded",
        "2025-10-01T07:00:00",
        "2025-10-01T08:00:00",
        currency="USD",
        refund_amount="1.00",
    )
    with pytest.raises(RecomputationUnavailable) as exc:
        compute_rows(context, request, [row | updates])
    assert exc.value.reason.code == code


def test_duplicate_charge_rejected_even_if_outside_window():
    context, request = cash_case("usd_collections")
    row = invoice(1, "12.34", "paid", "2025-09-01T08:00:00")
    with pytest.raises(RecomputationUnavailable) as exc:
        compute_rows(context, request, [row, row])
    assert exc.value.reason.code == "duplicate_record_grain"


@pytest.mark.parametrize(
    ("kind", "expected", "currency"),
    [
        ("native_usd_collections", "100.50", "USD"),
        ("native_usd_refunds", "0.00", "USD"),
        ("native_cny_collections", "500.25", "CNY"),
        ("native_cny_refunds", "65.10", "CNY"),
    ],
)
def test_mixed_source_splits_events_by_currency_and_window(kind, expected, currency):
    context, request = cash_case(kind, NATIVE_CASH_POLICY, actual=True, currency_column=True)
    assert not context.missing
    assert computation_version(kind) == NATIVE_CASH_POLICY
    rows = [
        invoice(
            1,
            "100.50",
            "refunded",
            "2025-10-31T23:59:59",
            "2025-11-01T00:00:00",
            currency="USD",
            refund_amount="23.00",
        ),
        invoice(
            2,
            "500.25",
            "refunded",
            "2025-10-01T00:00:00",
            "2025-10-31T23:59:59",
            currency="CNY",
            refund_amount="50.00",
        ),
        invoice(
            3,
            "80.60",
            "refunded",
            "2025-09-30T23:59:59",
            "2025-10-01T00:00:00",
            currency="CNY",
            refund_amount="15.10",
        ),
        invoice(4, "99.01", "failed", currency="USD", refund_amount=None),
    ]
    value = compute_rows(context, request, rows)
    assert (value.unit, value.value) == (currency, expected)
    sql = compile_sql(context, request)
    assert f"'{currency}'" in sql and semantics_match(sql, context, request)
    wrong_currency = "CNY" if currency == "USD" else "USD"
    assert not semantics_match(
        sql.replace(f"'{currency}'", f"'{wrong_currency}'"), context, request
    )
    assert (
        metric_value(
            context,
            request,
            QueryResult(
                columns=["value"], rows=[[expected]], row_count=1, truncated=False, elapsed_ms=0
            ),
        )
        == value
    )


@pytest.mark.parametrize("bad_currency", [None, "", "usd", "人民币", "EUR"])
def test_native_cash_rejects_unclassified_currency_outside_window(bad_currency):
    context, request = cash_case("native_usd_collections", NATIVE_CASH_POLICY, currency_column=True)
    rows = [
        invoice(1, "10", "paid", "2025-10-10T00:00:00", currency="USD"),
        invoice(2, "22", "paid", "2025-09-10T00:00:00", currency=bad_currency),
    ]
    with pytest.raises(RecomputationUnavailable) as exc:
        compute_rows(context, request, rows)
    assert exc.value.reason.code == "currency_unconfirmed"


def test_native_cash_requires_real_currency_column_and_actual_refund_mapping():
    context, request = cash_case("native_cny_refunds", NATIVE_CASH_POLICY, currency="CNY")
    assert {tuple(p.fields) for p in context.missing} == {
        ("invoices.currency",),
        ("invoices.refund_amount",),
    }
    with pytest.raises(AgentFailure):
        compile_sql(context, request)


@pytest.mark.parametrize(
    ("kind", "policy", "currency"),
    [
        ("native_usd_collections", NATIVE_CASH_POLICY, "CNY"),
        ("native_cny_refunds", NATIVE_CASH_POLICY, "USD"),
        ("native_usd_refunds", FULL, "USD"),
        ("native_usd_refunds", "subscription_cash_v1", "USD"),
        ("usd_refunds", NATIVE_CASH_POLICY, "USD"),
    ],
)
def test_native_cash_definitions_pin_policy_identity_and_currency(kind, policy, currency):
    with pytest.raises(ValidationError):
        MetricDraft(
            dataset_id=DATASET,
            dataset_version=1,
            semantic_version=1,
            metric_id=kind,
            policy=policy,
            currency=currency,
        )
    assert computation_version("usd_refunds") == "subscription_cash_v1"
