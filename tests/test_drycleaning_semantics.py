from datetime import date

import pytest

from datapilot.agents.sql import SQLAgent
from datapilot.datasets.contracts import DatasetColumn, DatasetSchema, DatasetTable
from datapilot.harness.metric_verification import make_evidence, verify_execution
from datapilot.ingestion.common import digest
from datapilot.operations.drycleaning import DETAIL_SHEET, HEADERS
from datapilot.semantics.contracts import (
    LAYERS,
    POS_COMPUTATION_VERSION,
    EntityMapping,
    MetricDraft,
    MetricProof,
    MetricRequest,
    MetricVersion,
    MetricWindow,
    MissingRequirement,
    SemanticDraft,
    SemanticVersion,
)
from datapilot.semantics.pos import POS_GRAIN_ROLES, POS_ROLE_HEADERS
from datapilot.semantics.recipes import build_context, compile_sql, semantics_match
from datapilot.semantics.recompute import RecomputationUnavailable, compute_rows

DATASET = "c98ff08b-0111-4d8d-8491-693cf639d5cf"


def pos_case(metric_id):
    columns = [
        DatasetColumn(
            position=i,
            source_column=f"c{i}",
            original_name=name,
            normalized_name=f"c{i}",
            logical_type="TEXT",
            sql_type="TEXT",
        )
        for i, name in enumerate(HEADERS, 1)
    ]
    fields = {
        role: next(column.normalized_name for column in columns if column.original_name == header)
        for role, header in POS_ROLE_HEADERS.items()
    }
    schema = DatasetSchema(
        dataset_id=DATASET,
        name="pos-synthetic",
        version=1,
        source_sha256="a" * 64,
        row_count=5,
        tables=[
            DatasetTable(
                table_id="t1",
                source_name=DETAIL_SHEET,
                physical_name="pos_synthetic",
                row_count=5,
                primary_key=[],
                columns=columns,
            )
        ],
    )
    draft = SemanticDraft(
        dataset_id=DATASET,
        dataset_version=1,
        domain_version="drycleaning-1",
        entities=[
            EntityMapping(
                entity="pos_transactions",
                table_id="t1",
                fields=fields,
                grain=[fields[role] for role in POS_GRAIN_ROLES],
                amount_storage="major",
                currency_constant="CNY",
                timezone="POS_LOCAL_DATE",
                coverage_start=date(2026, 9, 1),
                coverage_end_exclusive=date(2026, 12, 1),
            )
        ],
    )
    semantic = SemanticVersion(
        dataset_id=DATASET,
        dataset_version=1,
        semantic_version=1,
        source_sha256=schema.source_sha256,
        definition_sha256=digest(draft),
        definition=draft,
    )
    definition = MetricDraft(
        dataset_id=DATASET,
        dataset_version=1,
        semantic_version=1,
        metric_id=metric_id,
        policy="drycleaning_pos_v1",
    )
    metric = MetricVersion(
        dataset_id=DATASET,
        dataset_version=1,
        semantic_version=1,
        metric_id=metric_id,
        metric_version=1,
        definition_sha256=digest(definition),
        semantic_sha256=semantic.definition_sha256,
        definition=definition,
    )
    request = MetricRequest(
        goal_id=metric_id,
        dataset_id=DATASET,
        dataset_version=1,
        semantic_version=1,
        metric_id=metric_id,
        metric_version=1,
        window=MetricWindow(start=date(2026, 10, 1), end_exclusive=date(2026, 11, 1)),
    )
    return build_context(schema, semantic, metric), request


def posting(kind, key, day, method, **amounts):
    return {
        "transaction_kind": kind,
        "record_id": key,
        "posting_date": day,
        "payment_method": method,
        "receipt_amount": None,
        "refund_amount": None,
        "order_amount": None,
        "recharge_amount": None,
        "spend_amount": None,
        "received_date": None,
        "picked_date": None,
        **amounts,
    }


@pytest.mark.parametrize(
    ("metric_id", "expected"),
    [
        ("pos_receipt_total", "69.07"),
        ("pos_refund_total", "73.00"),
        ("pos_receipt_less_refunds", "-3.93"),
        ("pos_order_amount", "21.57"),
        ("pos_order_count", "2"),
        ("pos_ordinary_receipt", "19.07"),
        ("pos_member_recharge", "50.00"),
        ("pos_member_spend", "2.50"),
        ("pos_received_orders", "2"),
        ("pos_picked_up_orders", "1"),
    ],
)
def test_pos_closed_recipe_and_distinct_grain(metric_id, expected):
    context, request = pos_case(metric_id)
    rows = [
        posting(
            "普通订单",
            "a",
            "2026-10-31T16:11:02",
            "微信",
            receipt_amount="14.07",
            order_amount="19.07",
            received_date="2026-10-31T17:11:02",
            picked_date="2026-11-01T16:11:02",
        ),
        posting(
            "普通订单",
            "a",
            "2026-10-31T16:11:02",
            "现金",
            receipt_amount="5",
            order_amount="19.07",
            received_date="2026-10-31T17:11:02",
            picked_date="2026-11-01T16:11:02",
        ),
        posting("充值", "b", "2026-10-01", "支付宝", receipt_amount="50", recharge_amount="50"),
        posting("退款", "z", "2026-10-01", "原路退回", refund_amount="73"),
        posting(
            "会员消费",
            "d",
            "2026-09-27",
            "会员余额",
            order_amount="0.50",
            spend_amount="0.50",
            received_date="2026-10-01",
            picked_date="2026-10-08",
        ),
        posting(
            "会员消费", "e", "2026-10-07", "会员余额", order_amount="2.50", spend_amount="2.50"
        ),
        posting("退款", "a", "2026-11-01", "原路退回", refund_amount="1"),
    ]
    assert not context.missing
    sql = compile_sql(context, request)
    assert semantics_match(sql, context, request)
    assert not semantics_match(sql.replace("2026-10-01", "2026-10-02"), context, request)
    assert compute_rows(context, request, rows).value == expected


@pytest.mark.parametrize(
    ("rows", "code"),
    [
        ([], "no_pos_observation"),
        ([posting("退款", "a", "2026-10-01", "原路退回")], "invalid_pos_amount"),
        (
            [posting("退款", "a", "2026-10-01", "原路退回", refund_amount="1")] * 2,
            "invalid_pos_grain",
        ),
        (
            [posting("退款", "a", "2026-10-01T01:02:03+08:00", "原路退回", refund_amount="1")],
            "invalid_pos_date",
        ),
    ],
)
def test_pos_recomputation_refuses_unproved_data(rows, code):
    context, request = pos_case("pos_receipt_less_refunds")
    with pytest.raises(RecomputationUnavailable) as failure:
        compute_rows(context, request, rows)
    assert failure.value.reason.code == code


def test_pos_event_counts_reject_conflicting_dates_and_reversed_times():
    context, request = pos_case("pos_picked_up_orders")
    source = posting(
        "普通订单",
        "a",
        "2026-09-28",
        "微信",
        received_date="2026-10-01T09:00:00",
        picked_date="2026-10-01T10:00:00",
    )
    with pytest.raises(RecomputationUnavailable) as failure:
        compute_rows(context, request, [source, {**source, "picked_date": "2026-10-02"}])
    assert failure.value.reason.code == "conflicting_pos_event"
    with pytest.raises(RecomputationUnavailable) as failure:
        compute_rows(context, request, [{**source, "picked_date": "2026-10-01T08:00:00"}])
    assert failure.value.reason.code == "pos_event_date_order"
    with pytest.raises(RecomputationUnavailable) as failure:
        compute_rows(
            context,
            request,
            [
                {**source, "received_date": "2026-10-02", "picked_date": None},
                {**source, "received_date": None},
            ],
        )
    assert failure.value.reason.code == "pos_event_date_order"


@pytest.mark.asyncio
async def test_pos_unavailable_proof_blocks_primary_query_and_rejects_wrong_version():
    context, request = pos_case("pos_receipt_total")

    class Tools:
        async def context(self, _):
            return context

        async def recompute(self, _):
            return MetricProof(
                context_sha256=context.context_sha256,
                request_sha256=digest(request),
                computation_version=POS_COMPUTATION_VERSION,
                status="unavailable",
                missing=[MissingRequirement(code="invalid_pos_amount", message="Invalid amount")],
                source_rows=5,
                page_hashes=["b" * 64],
            )

        async def execute(self, *_):
            pytest.fail("Primary SQL must not run after an unavailable POS proof")

    execution = await SQLAgent(None, Tools()).run_metric(request)
    evidence = make_evidence(execution)
    record = verify_execution(execution, evidence, evidence)
    assert record.verdict == "unavailable"
    assert tuple(check.layer for check in record.checks) == LAYERS
    assert evidence.value is None and evidence.query_sha256 is None
    execution.proof.computation_version = "saas-metrics-1"
    evidence = make_evidence(execution)
    record = verify_execution(execution, evidence, evidence)
    assert record.verdict == "rejected"
    assert record.checks[3].codes == ["proof_identity_invalid"]
