from datetime import UTC, datetime
from decimal import Decimal

import pytest
from pydantic import ValidationError

from datapilot.datasets.contracts import DatasetBinding, DatasetScope
from datapilot.persistence.session import serializer
from datapilot.reporting.contracts import ReportScope, RevenueProcedureRef, RevenueRevisionBinding
from datapilot.reporting.service import ReportService
from datapilot.semantics.contracts import MetricRequest, MetricValue
from datapilot.web.contracts import MetricFact
from datapilot.web.metric_cache import eligible
from datapilot.web.revenue_revision import (
    RevisionRequest,
    RevisionSide,
    comparison_status,
    revenue_basis,
)

ID = "00000000-0000-4000-8000-000000000001"
HASH = "a" * 64
WHEN = datetime(2025, 11, 5, tzinfo=UTC)


def metric_request(side):
    return MetricRequest.model_validate_json(
        '{"dataset_id":"' + ID + '","dataset_version":1,"semantic_version":1,'
        '"metric_version":1,"metric_id":"paid_invoice_revenue","goal_id":"revision_' + side + '",'
        '"window":{"start":"2025-10-01","end_exclusive":"2025-11-01"}}'
    )


def side(name, value, status="completed"):
    fact = None
    if value is not None:
        fact = MetricFact(
            goal_id="revision_" + name,
            request=metric_request(name),
            value=MetricValue(value=value, unit="CNY"),
            evidence_id=ID,
            verification_id=ID,
            source_sha256=HASH,
            semantic_sha256=HASH,
            metric_sha256=HASH,
            evidence_sha256=HASH,
            verification_sha256=HASH,
            query_sha256=HASH,
            result_sha256=HASH,
            verified_at=WHEN,
            filters={},
        )
    return RevisionSide(run_id=ID, status=status, fact=fact)


def test_delta_is_exact_and_requires_both_verified_sides():
    before = side("before", "123456789012345678901234567890.01")
    after = side("after", "123456789012345678901234567890.02")
    status, delta = comparison_status(before, after)
    assert status == "completed" and Decimal(delta) == Decimal("0.01")
    assert comparison_status(before, side("after", None, "unavailable")) == ("partial", None)
    assert comparison_status(before, side("after", None, "blocked")) == ("blocked", None)


def test_comparability_matches_p3_required_fields_and_rejects_unit_changes():
    metric = {"policy": "saas_metrics_v1", "currency": "CNY", "paid_values": ["paid"]}
    mapping = {
        "table_id": "invoices",
        "grain": ["invoice_id"],
        "amount_storage": "minor",
        "timezone": "UTC",
        "currency_constant": "CNY",
        "null_policy": "reject_required",
        "fields": {
            "record_id": "invoice_id",
            "amount": "amount_cents",
            "invoice_date": "invoice_date",
            "payment_status": "payment_status",
        },
    }
    with_unused_field = {**mapping, "fields": {**mapping["fields"], "customer_id": "customer_id"}}
    assert revenue_basis(metric, with_unused_field) == revenue_basis(metric, mapping)
    assert revenue_basis(metric, mapping) != revenue_basis(
        metric, {**mapping, "amount_storage": "major"}
    )


@pytest.mark.parametrize("cutoff", ["2025-11-05T00:00:00", "2025-11-06T00:00:00Z"])
def test_cutoffs_require_timezones_and_chronological_order(cutoff):
    with pytest.raises(ValidationError):
        RevisionRequest(
            dataset_id=ID,
            month="2025-10",
            before_known_at=cutoff,
            after_known_at="2025-11-05T00:00:00Z",
        )


@pytest.mark.asyncio
async def test_revision_scope_uses_existing_fixed_plan_after_checkpoint_roundtrip():
    scope = ReportScope(
        question="月度收入修订核对",
        metrics=[metric_request("before")],
        datasets=DatasetScope(bindings=[DatasetBinding(dataset_id=ID, version=1)]),
        revenue_revision=RevenueRevisionBinding(
            procedure=RevenueProcedureRef(),
            side="before",
            known_at=WHEN,
            publication_event_id=1,
            basis_sha256=HASH,
            grant_generation=ID,
        ),
    )
    serde = serializer()
    restored = serde.loads_typed(serde.dumps_typed(scope))
    assert restored == scope
    assert not eligible({"require_review": True, "report_scope": scope.model_dump(mode="json")})
    # The plan path depends only on the restored scope and uses no Gateway call.
    reporting = ReportService(None, restored, None, {}, {}, {})
    plan = await reporting.plan(None)
    assert {task.task_id: task.dependencies for task in plan.tasks} == {
        "revision_before": [],
        "report": ["revision_before"],
    }
