from datetime import date
from decimal import localcontext

import pytest
from pydantic import ValidationError

from datapilot.billing_columns import is_billing_currency_column
from datapilot.contracts import QueryResult
from datapilot.datasets.contracts import DatasetColumn, DatasetSchema, DatasetTable
from datapilot.ingestion.common import digest
from datapilot.ingestion.parser import normalize_name
from datapilot.semantics.contracts import (
    BILLING_COUNT_IDS,
    BILLING_INVOICE_IDS,
    BILLING_METRIC_IDS,
    BILLING_NATIVE_POLICY,
    BILLING_POLICY,
    BILLING_REFUND_ID,
    EntityMapping,
    MetricDraft,
    MetricRequest,
    MetricVersion,
    MetricWindow,
    SemanticDraft,
    SemanticVersion,
    computation_version,
)
from datapilot.semantics.recipes import (
    build_context,
    compile_sql,
    metric_value,
    request_missing,
    semantics_match,
)
from datapilot.semantics.recompute import RecomputationUnavailable, compute_rows
from datapilot.tools.sql import SQLPolicy, validate_sql
from datapilot.web.metric_cache import eligible


def billing_case(
    kind,
    *,
    history=True,
    currency="XXX",
    currency_col=False,
    unmapped=False,
    currency_header="currency",
    alternative_column=False,
    policy=BILLING_POLICY,
):
    types = {"record_id": "TEXT", "amount": "NUMERIC"}
    if kind in BILLING_INVOICE_IDS:
        entity = "invoices"
        types.update(invoice_date="DATE", invoice_status="TEXT")
    elif kind == BILLING_REFUND_ID:
        entity = "refund_events"
        types.update(payment_id="TEXT", refund_date="DATE", refund_status="TEXT")
    else:
        entity = "payment_attempts"
        types.update(invoice_id="TEXT", attempted_at="DATE", payment_status="TEXT")
    fields = {role: role for role in types}
    original_names = dict(fields)
    if currency_col:
        imported_name = normalize_name(currency_header, len(types) + 1, set(types))
        types[imported_name] = "TEXT"
        original_names[imported_name] = currency_header
        if not unmapped:
            fields["currency"] = imported_name
        if alternative_column:
            types["other_label"] = "TEXT"
            original_names["other_label"] = "other_label"
            fields["currency"] = "other_label"
    binding = {"dataset_id": "9c7e7ad3-c058-41aa-ace3-23bc4b77bb80", "dataset_version": 1}
    table = DatasetTable(
        table_id="t1",
        source_name="source",
        physical_name="billing_sample",
        row_count=5,
        primary_key=[],
        columns=[
            DatasetColumn(
                position=i,
                source_column=k,
                normalized_name=k,
                original_name=original_names[k],
                logical_type=t,
                sql_type=t,
            )
            for i, (k, t) in enumerate(types.items(), 1)
        ],
    )
    schema = DatasetSchema(
        dataset_id=binding["dataset_id"],
        name="billing",
        version=1,
        row_count=5,
        tables=[table],
        source_sha256="a" * 64,
    )
    mapping = EntityMapping(
        entity=entity,
        table_id="t1",
        grain=["record_id"],
        fields=fields,
        currency_constant=currency if not currency_col or unmapped else None,
        amount_storage="major",
        timezone="SOURCE_LOCAL_DATE",
        history_complete=history,
        coverage_start=date(2025, 1, 1),
        coverage_end_exclusive=date(2026, 1, 1),
    )
    draft = SemanticDraft(**binding, entities=[mapping])
    semantic = SemanticVersion(
        **binding,
        semantic_version=1,
        definition=draft,
        definition_sha256=digest(draft),
        source_sha256=schema.source_sha256,
    )
    ref = dict(**binding, semantic_version=1, metric_id=kind)
    definition = MetricDraft(**ref, policy=policy, currency=currency)
    metric = MetricVersion(
        **ref,
        metric_version=1,
        definition=definition,
        definition_sha256=digest(definition),
        semantic_sha256=digest(draft),
    )
    request = MetricRequest(
        **ref,
        metric_version=1,
        goal_id="goal",
        window=MetricWindow(start=date(2025, 5, 1), end_exclusive=date(2025, 6, 1)),
    )
    return build_context(schema, semantic, metric), request


def attempt(id_, day, status, amount="973.00", invoice="inv1"):
    return dict(
        record_id=id_, invoice_id=invoice, attempted_at=day, payment_status=status, amount=amount
    )


def refund(id_, day, status, amount, payment="p1"):
    return dict(
        record_id=id_, payment_id=payment, refund_date=day, refund_status=status, amount=amount
    )


@pytest.mark.parametrize("kind", BILLING_METRIC_IDS)
def test_billing_primary_shape_and_replay_safe_independent_recomputation(kind):
    context, request = billing_case(kind)
    assert not context.missing
    assert computation_version(kind) == BILLING_POLICY
    sql = compile_sql(context, request)
    assert "SELECT DISTINCT" in sql and semantics_match(sql, context, request)
    approved = validate_sql(sql, SQLPolicy("uploads", frozenset({context.table.physical_name})))
    assert semantics_match(approved, context, request)
    assert not semantics_match(sql.replace("SELECT DISTINCT", "SELECT", 1), context, request)
    if kind in BILLING_INVOICE_IDS:
        rows = [
            dict(record_id=id_, amount=amount, invoice_status=status, invoice_date=day)
            for id_, amount, status, day in (
                ("a", "100.00", "open", "2025-05-01"),
                ("b", "49.00", "void", "2025-05-08"),
                ("c", "973.00", "paid", "2025-04-28"),
                ("d", "100.00", "paid", "2025-05-20"),
            )
        ]
    elif kind == BILLING_REFUND_ID:
        rows = [
            refund("r1", "2025-04-30", "succeeded", "4.00"),
            refund("r2", "2025-05-01", "succeeded", "23.16"),
            refund("r3", "2025-05-21", "succeeded", "4.84"),
            refund("r4", None, "pending", "90.00"),
            refund("r5", "2025-05-01", "failed", "100.00"),
            refund("r6", "2025-06-01", "succeeded", "6.00"),
        ]
    else:
        rows = [
            attempt("p1", "2025-04-29", "failed"),
            attempt("p2", "2025-05-01", "succeeded"),
            attempt("p3", "2025-05-03", "succeeded", "2.00"),
            attempt("p4", "2025-06-01", "succeeded"),
            attempt("p5", "2025-05-23", "succeeded", invoice="inv2"),
        ]
    expected = {
        "billing_valid_invoiced": "200.00",
        "billing_void_invoiced": "49.00",
        "billing_collected": "1948.00",
        BILLING_REFUND_ID: "28.00",
        "billing_retry_invoices": "1",
        "billing_multiple_success_invoices": "1",
    }[kind]
    replayed = compute_rows(context, request, list(reversed(rows)) + rows)
    assert replayed == metric_value(
        context,
        request,
        QueryResult(
            columns=["value"], rows=[[expected]], row_count=1, elapsed_ms=0, truncated=False
        ),
    )
    assert (replayed.value, replayed.unit) == (
        expected,
        "invoices" if kind in BILLING_COUNT_IDS else "来源单位",
    )


@pytest.mark.parametrize("kind", ["billing_collected", *BILLING_COUNT_IDS])
@pytest.mark.parametrize(
    "updates",
    [
        {"attempted_at": "2025-04-30"},
        {"amount": "0"},
        {"payment_status": "succeeded"},
        {"invoice_id": "another"},
    ],
)
def test_replayed_id_with_conflicting_facts_stops_even_outside_month(kind, updates):
    context, request = billing_case(kind)
    row = attempt("pay1", "2025-04-28", "failed")
    with pytest.raises(RecomputationUnavailable) as exc:
        compute_rows(context, request, [row, row | updates])
    assert exc.value.reason.code == "billing_id_conflict"
    assert row["record_id"] not in exc.value.reason.message


@pytest.mark.parametrize(
    "updates",
    [
        {"payment_id": "p2"},
        {"refund_date": "2025-04-29"},
        {"refund_status": "failed"},
        {"amount": "1.01"},
    ],
)
def test_refund_replay_conflicts_block_all_windows_even_if_failure_is_out_of_window(updates):
    context, request = billing_case(BILLING_REFUND_ID, currency="USD")
    row = refund("r-private", "2025-04-28", "pending", "2.00")
    with pytest.raises(RecomputationUnavailable) as exc:
        compute_rows(context, request, [row, row | updates])
    assert exc.value.reason.code == "billing_id_conflict"
    assert "r-private" not in exc.value.reason.message


@pytest.mark.parametrize(
    ("updates", "reason"),
    [
        ({"refund_date": None}, "billing_event_invalid"),
        ({"amount": "0"}, "billing_amount_invalid"),
        ({"amount": "-1.30"}, "billing_amount_invalid"),
        ({"amount": "1.201"}, "billing_amount_invalid"),
        ({"payment_id": ""}, "billing_id_missing"),
        ({"record_id": None}, "billing_id_missing"),
        ({"refund_status": "unknown"}, "billing_status_unknown"),
        ({"currency": "USD"}, "currency_unconfirmed"),
    ],
)
def test_invalid_refund_event_cannot_verify_as_zero_in_empty_month(updates, reason):
    context, request = billing_case(BILLING_REFUND_ID, currency_col=True, currency="CNY")
    row = refund("r1", "2025-04-21", "succeeded", "23.40") | {"currency": "CNY"}
    with pytest.raises(RecomputationUnavailable) as exc:
        compute_rows(context, request, [row | updates])
    assert exc.value.reason.code == reason


def test_partial_refunds_are_events_and_payments_can_predate_the_month():
    context, request = billing_case(BILLING_REFUND_ID, currency="USD", history=False)
    assert not request_missing(context, request)
    rows = [
        refund("r1", "2025-04-30", "succeeded", "19.99"),
        refund("r2", "2025-05-01", "succeeded", "20.00"),
        refund("r3", "2025-05-01", "succeeded", "20.00"),
    ]
    assert compute_rows(context, request, rows + rows).value == "40.00"
    assert compute_rows(context, request, []).value == "0.00"
    sql = compile_sql(context, request)
    assert not semantics_match(
        sql.replace("refund_status = 'succeeded'", "refund_status = 'pending'"), context, request
    )
    assert not semantics_match(sql.replace("SUM(amount)", "SUM(DISTINCT amount)"), context, request)


@pytest.mark.parametrize("header", ["refund_currency", "退款币种", "退款幣種"])
def test_refund_currency_column_cannot_be_replaced_with_unknown_constant(header):
    context, _ = billing_case(
        BILLING_REFUND_ID,
        currency_col=True,
        currency_header=header,
        unmapped=True,
    )
    assert "currency_unconfirmed" in {problem.code for problem in context.missing}


@pytest.mark.parametrize("event_currency", [{"currency": "CNY"}, {"currency": None}, {}])
def test_currency_metadata_and_row_validation(event_currency):
    for cfg in (
        {"currency_col": True},
        {"currency_col": True, "unmapped": True, "currency": "USD"},
    ):
        context, _ = billing_case("billing_collected", **cfg)
        assert "currency_unconfirmed" in {item.code for item in context.missing}
    context, request = billing_case("billing_collected", currency_col=True, currency="USD")
    row = attempt("p1", "2025-04-01", "failed") | event_currency
    with pytest.raises(RecomputationUnavailable) as exc:
        compute_rows(context, request, [row])
    assert exc.value.reason.code == "currency_unconfirmed"
    with pytest.raises(ValidationError):
        MetricDraft(
            dataset_id=request.dataset_id,
            dataset_version=1,
            semantic_version=1,
            metric_id=request.metric_id,
            policy=BILLING_POLICY,
        )


@pytest.mark.parametrize(("currency", "expected"), [("USD", "21.00"), ("CNY", "250.00")])
def test_native_billing_matches_sql_and_raw_replay_by_currency(currency, expected):
    context, request = billing_case(
        "billing_collected", currency_col=True, policy=BILLING_NATIVE_POLICY, currency=currency
    )
    sql = compile_sql(context, request)
    assert (
        computation_version(request.metric_id, context.definition.policy) == BILLING_NATIVE_POLICY
    )
    filter_ = f""" "currency" = '{currency}'"""
    other_currency = "CNY" if currency == "USD" else "USD"
    assert filter_ in sql
    assert not semantics_match(
        sql.replace(filter_, f""" "currency" = '{other_currency}'"""),
        context,
        request,
    )
    usd = attempt("usd", "2025-05-10", "succeeded", "21.00") | {"currency": "USD"}
    cny = attempt("cny", "2025-05-12", "succeeded", "250.00") | {"currency": "CNY"}
    rows = [usd, usd, cny]
    proof = compute_rows(context, request, rows)
    assert (proof.value, proof.unit) == (expected, currency)
    with pytest.raises(RecomputationUnavailable) as conflict:
        compute_rows(context, request, [*rows, usd | {"currency": "CNY"}])
    assert conflict.value.reason.code == "billing_id_conflict"


def test_native_billing_count_history_never_spans_currencies():
    context, request = billing_case(
        "billing_retry_invoices", currency_col=True, policy=BILLING_NATIVE_POLICY, currency="CNY"
    )
    rows = [
        attempt("usd", "2025-04-30", "failed") | {"currency": "USD"},
        attempt("cny", "2025-05-02", "succeeded") | {"currency": "CNY"},
    ]
    assert compute_rows(context, request, rows).value == "0"
    assert (
        compute_rows(
            context, request, [*rows, attempt("cny2", "2025-05-03", "failed") | {"currency": "CNY"}]
        ).value
        == "1"
    )


def test_native_billing_demands_a_mapped_row_currency():
    context, _ = billing_case("billing_collected", policy=BILLING_NATIVE_POLICY, currency="USD")
    assert "currency_unconfirmed" in {item.code for item in context.missing}
    with pytest.raises(ValidationError, match="Confirm the billing unit"):
        billing_case("billing_collected", policy=BILLING_NATIVE_POLICY, currency="XXX")


@pytest.mark.parametrize("kind", BILLING_COUNT_IDS)
def test_milestone_requires_complete_attempt_history(kind):
    context, _ = billing_case(kind, history=False)
    assert "history_unconfirmed" in {item.code for item in context.missing}


@pytest.mark.parametrize(
    "updates",
    [
        {"amount": "2.001"},
        {"amount": "-1"},
        {"payment_status": "pending"},
        {"attempted_at": None},
        {"invoice_id": " "},
        {"record_id": None},
    ],
)
def test_invalid_attempt_never_yields_verified_empty_window(updates):
    context, request = billing_case("billing_collected")
    with pytest.raises(RecomputationUnavailable):
        compute_rows(context, request, [attempt("p", "2025-04-10", "succeeded") | updates])


@pytest.mark.parametrize("kind", BILLING_COUNT_IDS)
def test_lifetime_milestone_enters_one_month_only_and_refuses_unobserved_month(kind):
    context, request = billing_case(kind)
    rows = [
        attempt("june", "2025-06-01", "succeeded"),
        attempt("april", "2025-04-30", "succeeded"),
        attempt("may", "2025-05-01", "succeeded"),
        attempt("may", "2025-05-01", "succeeded"),
    ]
    for month, expected in [(4, "0"), (5, "1"), (6, "0")]:
        window = MetricWindow(start=date(2025, month, 1), end_exclusive=date(2025, month + 1, 1))
        query = request.model_copy(update={"window": window})
        assert not request_missing(context, query)
        assert compute_rows(context, query, rows).value == expected
    outside = MetricWindow(start=date(2024, 12, 1), end_exclusive=date(2025, 1, 1))
    problems = request_missing(context, request.model_copy(update={"window": outside}))
    assert [problem.code for problem in problems] == ["outside_coverage"]


def test_exact_major_amounts_and_sql_shape_ignore_process_decimal_precision():
    context, request = billing_case("billing_collected")
    rows = [
        attempt("p1", "2025-05-01", "succeeded", "9007199254740993.27"),
        attempt("p2", "2025-05-01", "succeeded", "0.74"),
    ]
    result = QueryResult(
        columns=["value"],
        rows=[["9007199254740994.01"]],
        row_count=1,
        elapsed_ms=0,
        truncated=False,
    )
    with localcontext() as process:
        process.prec = 6
        total = compute_rows(context, request, rows + rows)
        assert total == metric_value(context, request, result)
        assert total.value == "9007199254740994.01"


@pytest.mark.parametrize("kind", BILLING_METRIC_IDS)
def test_billing_requests_cannot_reuse_cached_single_invoice_revenue(kind):
    _, request = billing_case(kind)
    scope = {
        "datasets": {"bindings": [{"dataset_id": request.dataset_id, "version": 1}]},
        "metrics": [request.model_dump(mode="json")],
    }
    payload = {"require_review": True, "report_scope": scope}
    assert eligible(payload) is None
    scope["metrics"][0]["metric_id"] = "paid_invoice_revenue"
    assert eligible(payload) == scope["metrics"][0]


@pytest.mark.parametrize("header", ["币种", "货币代码", "结算币种", "Ｃｕｒｒｅｎｃｙ Ｃｏｄｅ"])
def test_original_currency_header_is_preserved_through_ingestion_review_and_proof(header):
    options = {"currency_col": True, "currency_header": header}
    hidden, _ = billing_case("billing_collected", unmapped=True, **options)
    assert "currency_unconfirmed" in {problem.code for problem in hidden.missing}
    misleading, _ = billing_case(
        "billing_collected", currency="USD", alternative_column=True, **options
    )
    assert "currency_unconfirmed" in {problem.code for problem in misleading.missing}

    context, request = billing_case("billing_collected", currency="USD", **options)
    assert not context.missing
    column = next(c for c in context.table.columns if c.original_name == header)
    assert column.normalized_name == context.entity.fields["currency"]
    assert is_billing_currency_column(column.model_dump(mode="json"))  # same UI predicate
    with pytest.raises(RecomputationUnavailable) as exc:
        compute_rows(
            context,
            request,
            [
                attempt("p1", "2025-05-01", "succeeded", "1.00") | {"currency": "USD"},
                attempt("p2", "2025-05-01", "succeeded", "7.00") | {"currency": "CNY"},
            ],
        )
    assert exc.value.reason.code == "currency_unconfirmed"
