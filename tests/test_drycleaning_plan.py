from datetime import date
from uuid import uuid4

import pytest

from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import DatasetColumn, DatasetSchema, DatasetTable
from datapilot.operations.drycleaning import DETAIL_SHEET, HEADERS
from datapilot.operations.drycleaning_plan import definitions, plan
from datapilot.semantics.contracts import MetricVersion, MetricWindow


@pytest.fixture
def reviewed_pos():
    schema = DatasetSchema(
        dataset_id=str(uuid4()),
        version=1,
        name="synthetic-pos",
        source_sha256="a" * 64,
        row_count=1,
        tables=[
            DatasetTable(
                table_id="pos",
                source_name=DETAIL_SHEET,
                physical_name="synthetic_pos_v1",
                row_count=1,
                columns=[
                    DatasetColumn(
                        position=i,
                        source_column=f"c_{i}",
                        original_name=name,
                        normalized_name=f"c_{i}",
                        logical_type="TEXT",
                        sql_type="text",
                    )
                    for i, name in enumerate(HEADERS, 1)
                ],
                primary_key=[],
            )
        ],
    )
    coverage = MetricWindow(start=date(2026, 10, 1), end_exclusive=date(2027, 1, 1))
    semantic, drafts = definitions(schema, coverage)
    assert semantic.domain_version == "drycleaning-1"
    assert "c_5" not in semantic.entities[0].fields.values()
    records = [
        MetricVersion(
            dataset_id=draft.dataset_id,
            dataset_version=draft.dataset_version,
            metric_id=draft.metric_id,
            metric_version=2,
            semantic_version=1,
            definition_sha256="b" * 64,
            semantic_sha256="c" * 64,
            definition=draft,
        )
        for draft in drafts
    ]
    return schema, records, coverage


def test_explicit_difference_creates_three_source_bound_p3_requests(reviewed_pos):
    schema, records, coverage = reviewed_pos
    requests = plan("请计算一下十月份的实收列减去退款列", schema, records, coverage)
    assert [r.metric_id for r in requests] == [
        "pos_receipt_total",
        "pos_refund_total",
        "pos_receipt_less_refunds",
    ]
    assert {r.dataset_id for r in requests} == {schema.dataset_id}
    assert {r.metric_version for r in requests} == {2}
    assert all(
        r.window == MetricWindow(start=date(2026, 10, 1), end_exclusive=date(2026, 11, 1))
        for r in requests
    )


def test_order_and_member_questions_reuse_the_same_finite_binding(reviewed_pos):
    assert len(plan("按月统计订单金额和笔数", *reviewed_pos)) == 6
    assert [r.metric_id for r in plan("10月会员充值和消费", *reviewed_pos)] == [
        "pos_member_recharge",
        "pos_member_spend",
    ]
    assert plan("11月普通订单实收多少", *reviewed_pos)[0].metric_id == "pos_ordinary_receipt"
    assert {r.metric_id for r in plan("按月收衣和取衣多少", *reviewed_pos)} == {
        "pos_received_orders",
        "pos_picked_up_orders",
    }


@pytest.mark.parametrize(
    ("question", "code"),
    [
        ("十月份的总收入，减去退款", "P9_METRIC_UNAVAILABLE"),
        ("十月份微信实收列减退款列", "P9_QUESTION_UNSUPPORTED"),
        ("十月份退款按原交易日期", "P9_QUESTION_UNSUPPORTED"),
        ("11月5日退款", "P9_QUESTION_UNSUPPORTED"),
        ("十月份或十一月退款", "P9_MONTH_REQUIRED"),
        ("按月实收列减退款列", "P9_GOAL_LIMIT"),
    ],
)
def test_question_binding_preserves_explicit_scope_and_bounds(question, code, reviewed_pos):
    with pytest.raises(AgentFailure) as err:
        plan(question, *reviewed_pos)
    assert err.value.error.code == code
