"""Settlement metrics through normal ingestion, Registry, PostgreSQL and scoped MCP."""

import os
from contextlib import closing
from datetime import date
from decimal import Decimal
from pathlib import Path

import pytest

from datapilot.datasets.contracts import ImportRequest
from datapilot.ingestion.confirmation import confirm_schema
from datapilot.ingestion.contracts import ParseOptions
from datapilot.ingestion.parser import parse_file
from datapilot.ingestion.profiling import propose_schema
from datapilot.ingestion.service import IngestionService
from datapilot.semantics.contracts import (
    EntityMapping,
    MetricDraft,
    MetricRequest,
    MetricWindow,
    SemanticDraft,
)
from datapilot.semantics.registry import RegistryStore
from datapilot.semantics.service import analyze

pytestmark = pytest.mark.integration
SOURCE = Path(__file__).parent / "fixtures/subscription_cash/invoices.csv"
SOURCE_SHA256 = "c7b082b97cd81ce2fcc69552572e7cb2580131de90d681f1ae3101ee915c343a"
STANDARD = "subscription_cash_v1"
FULL_REFUND = "subscription_cash_full_refund_v1"
BY_CURRENCY = "subscription_cash_by_currency_v1"
OCTOBER = MetricWindow(start=date(2024, 10, 1), end_exclusive=date(2024, 11, 1))
NOVEMBER = MetricWindow(start=date(2024, 11, 1), end_exclusive=date(2024, 12, 1))
FEBRUARY = MetricWindow(start=date(2025, 2, 1), end_exclusive=date(2025, 3, 1))


@pytest.fixture
def cash_registry(portable_pg, tmp_path):
    with (
        closing(RegistryStore(os.environ["DATAPILOT_REGISTRY_DATABASE_URL"])) as registry,
        closing(
            IngestionService(
                os.environ["DATAPILOT_INGEST_DATABASE_URL"], storage_dir=tmp_path / "sources"
            )
        ) as ingest,
    ):
        yield registry, ingest


def register_source(registry, ingest, source, name, *, refund_amount=None, currency_column=None):
    parsed = parse_file(source, options=ParseOptions(header="present"))
    confirmation = confirm_schema(parsed, propose_schema(parsed), reviewed=True)
    imported = ingest.import_file(source, confirmation, ImportRequest(name=name))
    fields = {
        "record_id": "id",
        "amount": "amount",
        "payment_status": "payment_status",
        "paid_at": "paid_at",
        "refunded_at": "refunded_at",
    }
    if refund_amount:
        fields["refund_amount"] = refund_amount
    if currency_column:
        fields["currency"] = currency_column
    mapping = EntityMapping(
        entity="invoices",
        table_id=confirmation.tables[0].table_id,
        fields=fields,
        grain=["id"],
        coverage_start=date(2024, 10, 1),
        coverage_end_exclusive=date(2025, 3, 1),
        amount_storage="major",
        currency_constant=None if currency_column else "USD",
        timezone="SOURCE_LOCAL_DATE",
    )
    return registry.confirm_semantics(
        SemanticDraft(
            dataset_id=imported.dataset_id,
            dataset_version=imported.version,
            entities=[mapping],
        ),
        reviewed=True,
    )


def metric_request(registry, semantic, metric_id, policy, window, goal_id, *, currency="USD"):
    definition = registry.confirm_metric(
        MetricDraft(
            dataset_id=semantic.dataset_id,
            dataset_version=semantic.dataset_version,
            semantic_version=semantic.semantic_version,
            metric_id=metric_id,
            currency=currency,
            policy=policy,
        ),
        reviewed=True,
    )
    return MetricRequest(
        goal_id=goal_id,
        dataset_id=semantic.dataset_id,
        dataset_version=semantic.dataset_version,
        semantic_version=semantic.semantic_version,
        metric_id=metric_id,
        metric_version=definition.metric_version,
        window=window,
    )


async def test_public_csv_original_bytes_verified_usd_and_missing_refund_amount(
    portable_pg, cash_registry
):
    registry, ingest = cash_registry
    semantic = register_source(registry, ingest, SOURCE, "public-subscription-cash-v1")
    assert semantic.source_sha256 == SOURCE_SHA256
    goals = [
        ("usd_collections", STANDARD, OCTOBER, "oct_collection", "1121.54"),
        ("usd_refunds", FULL_REFUND, OCTOBER, "oct_refund", "97.07"),
        ("usd_collections", STANDARD, FEBRUARY, "feb_collection", "1126.12"),
        ("usd_refunds", FULL_REFUND, FEBRUARY, "feb_refund", "109.44"),
        ("usd_refunds", STANDARD, OCTOBER, "oct_explicit", None),
    ]
    report = await analyze(
        portable_pg,
        registry,
        [metric_request(registry, semantic, *goal[:4]) for goal in goals],
    )
    assert report.execution_mode == "deterministic"
    for outcome, (*_, expected) in zip(report.outcomes, goals, strict=True):
        evidence = registry.get_evidence(outcome.evidence_id)
        assert evidence.source_sha256 == SOURCE_SHA256
        assert evidence.computation_version == STANDARD
        assert (
            registry.get_verification(outcome.verification.verification_id) == outcome.verification
        )
        assert outcome.evidence_id in report.markdown
        if expected is None:
            assert outcome.verification.verdict == "unavailable"
            assert outcome.value is None
            assert any("invoices.refund_amount" in missing.fields for missing in outcome.missing)
        else:
            assert outcome.verification.verdict == "verified", outcome.model_dump_json()
            assert outcome.value.unit == "USD"
            assert Decimal(outcome.value.value) == Decimal(expected)
            assert evidence.proof.value == outcome.value
            assert evidence.proof.computation_version == STANDARD
            assert evidence.proof.source_rows == 987
            assert evidence.query_sha256 and evidence.result_sha256


async def test_explicit_partial_refund_uses_its_actual_amount_and_own_month(
    portable_pg, cash_registry, tmp_path
):
    registry, ingest = cash_registry
    source = tmp_path / "partial-refund.csv"
    source.write_text(
        "id,amount,payment_status,paid_at,refunded_at,refund_amount\n"
        "1,100.00,refunded,2024-10-31 23:59:59,2024-11-01 00:00:00,25.00\n"
        "2,50.00,paid,2024-10-31 15:00:00,,\n",
        encoding="utf-8",
    )
    semantic = register_source(
        registry, ingest, source, "partial-subscription-cash-v1", refund_amount="refund_amount"
    )
    cases = [
        ("usd_collections", OCTOBER, "oct_collection", "150"),
        ("usd_refunds", OCTOBER, "oct_refund", "0"),
        ("usd_refunds", NOVEMBER, "nov_refund", "25"),
    ]
    report = await analyze(
        portable_pg,
        registry,
        [
            metric_request(registry, semantic, metric, STANDARD, window, goal)
            for metric, window, goal, _ in cases
        ],
    )
    for outcome, (*_, expected) in zip(report.outcomes, cases, strict=True):
        assert outcome.verification.verdict == "verified", outcome.model_dump_json()
        assert outcome.value.unit == "USD"
        assert Decimal(outcome.value.value) == Decimal(expected)


@pytest.mark.parametrize("unrecognized_currency", [False, True], ids=["boundaries", "unknown"])
async def test_native_currency_verified_and_unknown_currency_is_unavailable(
    portable_pg, cash_registry, tmp_path, unrecognized_currency
):
    registry, ingest = cash_registry
    source = SOURCE.with_name("mixed_invoices.csv")
    if unrecognized_currency:
        changed = tmp_path / "unrecognized.csv"
        changed.write_bytes(source.read_bytes() + b"6,1.00,EUR,paid,2024-11-02 08:30:00,,\n")
        source = changed
    semantic = register_source(
        registry,
        ingest,
        source,
        f"native-cash-{source.stem}",
        refund_amount="refund_amount",
        currency_column="currency",
    )
    cases = [
        ("native_usd_collections", "USD", "0.00"),
        ("native_usd_refunds", "USD", "10.00"),
        ("native_cny_collections", "CNY", "0.00"),
        ("native_cny_refunds", "CNY", "0.00"),
    ]
    goals = [
        metric_request(
            registry, semantic, metric_id, BY_CURRENCY, NOVEMBER, metric_id, currency=ccy
        )
        for metric_id, ccy, _ in cases
    ]
    report = await analyze(portable_pg, registry, goals)
    for outcome, (_, ccy, expected) in zip(report.outcomes, cases, strict=True):
        evidence = registry.get_evidence(outcome.evidence_id)
        assert evidence.source_sha256 == semantic.source_sha256
        assert evidence.computation_version == BY_CURRENCY
        assert (
            registry.get_verification(outcome.verification.verification_id) == outcome.verification
        )
        if unrecognized_currency:
            assert outcome.verification.verdict == "unavailable"
            assert outcome.value is None
            assert "currency_unconfirmed" in {issue.code for issue in outcome.missing}
        else:
            assert outcome.verification.verdict == "verified", outcome.model_dump_json()
            assert outcome.value.unit == ccy and Decimal(outcome.value.value) == Decimal(expected)
            assert evidence.proof.value == outcome.value and evidence.proof.source_rows == 5
