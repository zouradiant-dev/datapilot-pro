from contextlib import asynccontextmanager
from datetime import date
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from streamlit.testing.v1 import AppTest

from datapilot.contracts import AgentFailure
from datapilot.reporting.billing import BillingPair, BillingPin
from datapilot.semantics.contracts import (
    BILLING_INVOICE_IDS,
    BILLING_METRIC_IDS,
    BILLING_NATIVE_POLICY,
    MetricWindow,
)
from datapilot.web.billing_cues import features
from datapilot.web.billing_intent import clarification_for, resolve_billing_chat
from datapilot.web.chat_contracts import ChatSelection
from datapilot.web.client import APIClient
from datapilot.web.contracts import CreateTask
from datapilot.web.service import ProductService
from datapilot.web.ui_billing import matched_tables

QUESTION = "2025年5月有效开票金额、实际收款、重试发票数和多次成功付款发票数是多少？"
PAIR = BillingPair(
    invoices=BillingPin(
        dataset_id="12345678-0000-0000-0000-000000000001", dataset_version=1, semantic_version=2
    ),
    payments=BillingPin(
        dataset_id="12345678-0000-0000-0000-000000000002", dataset_version=3, semantic_version=4
    ),
    reviewed_same_ledger=True,
)


@pytest.mark.parametrize(
    "question,kind,period,month_hint",
    [
        ("2025年5月我们到底开了多少票？", "invoice_basis", "2025-05", None),
        ("2025年5月有没有重复收款？", "repeat_payment", "2025-05", None),
        ("五月实收了多少钱？", "missing_month", None, 5),
    ],
)
def test_billing_clarification_keeps_the_original_period(question, kind, period, month_hint):
    projection, issue = features(question)
    assert projection is None
    options = clarification_for(question, PAIR, issue)
    assert (options.kind, options.window_month, options.month_hint) == (kind, period, month_hint)
    assert options.billing_pair == PAIR
    if kind == "missing_month":
        assert [m.id for m in options.measures] == ["billing_collected"]


def test_billing_choices_never_drop_unrecognized_conditions():
    for question in (
        "2025年5月我们到底开了多少票，只看客户小陈？",
        "2025年5月有没有重复收款，还要计算手续费？",
        "五月实际银行到账多少？",
    ):
        projection, issue = features(question)
        assert projection is None
        assert clarification_for(question, PAIR, issue) is None


def catalog():
    datasets = []
    for pin, role in ((PAIR.invoices, "invoices"), (PAIR.payments, "payment_attempts")):
        datasets.append(
            {
                "schema": {"dataset_id": pin.dataset_id, "version": pin.dataset_version},
                "semantics": [
                    {
                        "semantic_version": pin.semantic_version,
                        "definition": {"entities": [{"entity": role, "currency_constant": "XXX"}]},
                    }
                ],
                "metrics": [
                    {
                        **pin.model_dump(),
                        "metric_id": metric,
                        "metric_version": 1,
                        "definition": {"policy": "billing_reconciliation_v1", "currency": "XXX"},
                    }
                    for metric in BILLING_METRIC_IDS
                    if (metric in BILLING_INVOICE_IDS) == (role == "invoices")
                ],
            }
        )
    return datasets


def test_monthly_billing_chat_binds_both_reviewed_sources_and_all_measures():
    request = resolve_billing_chat(QUESTION, ChatSelection(billing_pair=PAIR), catalog()).request
    assert request.billing_pair == PAIR and request.require_review
    assert [m.metric_id for m in request.metrics] == [
        "billing_valid_invoiced",
        "billing_collected",
        "billing_retry_invoices",
        "billing_multiple_success_invoices",
    ]
    for m in request.metrics:
        pin = PAIR.invoices if m.metric_id in BILLING_INVOICE_IDS else PAIR.payments
        assert (m.dataset_id, m.dataset_version, m.semantic_version) == (
            pin.dataset_id,
            pin.dataset_version,
            pin.semantic_version,
        )
        assert (m.window.start, m.window.end_exclusive) == (date(2025, 5, 1), date(2025, 6, 1))
    assert CreateTask.model_validate_json(request.model_dump_json()) == request
    assert "billing_pair" not in ChatSelection().model_dump()


@pytest.mark.parametrize(
    "text",
    [
        "5月开票金额",
        "2025年4月和5月有效开票金额",
        "2025年5月开了多少票、实际收了多少、有没有重复收款？",
        "2025年5月有效开票金额折算美元",
        "2025年5月退款后实际收款",
        "2025年5月某个客户的实际收款",
        "2025年5月有效开票金额和费用",
        "2025年5月有没有重复收款？",
    ],
)
def test_unclear_or_unsupported_qualifiers_require_clarification(text):
    draft = resolve_billing_chat(text, ChatSelection(billing_pair=PAIR), catalog())
    assert draft.request is None and draft.missing


@pytest.mark.parametrize(
    ("phrases", "expected"),
    [
        ("作废开票金额", ["billing_void_invoiced"]),
        ("有效开票金额和作废开票金额", ["billing_valid_invoiced", "billing_void_invoiced"]),
        ("多次成功收款发票数", ["billing_multiple_success_invoices"]),
        ("首次出现多次成功付款的发票数", ["billing_multiple_success_invoices"]),
        (
            "实际收款和多次成功收款发票数",
            ["billing_collected", "billing_multiple_success_invoices"],
        ),
        ("实际收了多少钱", ["billing_collected"]),
    ],
)
def test_overlapping_phrases_bind_only_the_requested_measures(phrases, expected):
    draft = resolve_billing_chat(
        f"2025年5月{phrases}？", ChatSelection(billing_pair=PAIR), catalog()
    )
    assert [m.metric_id for m in draft.request.metrics] == expected


def test_requires_pair_and_correct_version_window_and_role():
    selection = ChatSelection(billing_pair=PAIR)
    assert not resolve_billing_chat(QUESTION, ChatSelection(), catalog()).request
    window = MetricWindow(start=date(2025, 6, 1), end_exclusive=date(2025, 7, 1))
    assert not resolve_billing_chat(
        QUESTION, selection.model_copy(update={"window": window}), catalog()
    ).request
    sources = catalog()
    sources[1]["metrics"][0]["semantic_version"] += 1
    assert not resolve_billing_chat(QUESTION, selection, sources).request
    request = resolve_billing_chat(QUESTION, selection, catalog()).request.model_dump(mode="json")
    with pytest.raises(ValidationError):
        CreateTask.model_validate({**request, "billing_pair": None})
    with pytest.raises(ValidationError):
        CreateTask.model_validate({**request, "require_review": False})
    request["metrics"][0]["dataset_id"] = PAIR.payments.dataset_id
    with pytest.raises(ValidationError):
        CreateTask.model_validate(request)


@pytest.mark.asyncio
async def test_direct_host_rejects_a_narrower_or_different_window_before_dispatch():
    request = resolve_billing_chat(QUESTION, ChatSelection(billing_pair=PAIR), catalog()).request
    for invalid in ({"metrics": request.metrics[:1]}, {"question": QUESTION.replace("5月", "6月")}):
        with pytest.raises(AgentFailure) as failure:
            await ProductService.task_payload(None, request.model_copy(update=invalid))
        assert failure.value.error.code == "WEB_SCOPE"


@pytest.mark.asyncio
@pytest.mark.parametrize("selected", ["USD", None])
async def test_direct_host_rechecks_native_policy_and_currency(selected, monkeypatch):
    request = resolve_billing_chat(
        "2025年5月实际收款", ChatSelection(billing_pair=PAIR), catalog()
    ).request
    request = request.model_copy(
        update={"billing_pair": PAIR.model_copy(update={"currency": selected})}
    )
    sources = {}
    for dataset in catalog():
        dataset["schema"]["source_sha256"] = "a" * 64
        dataset["semantics"][0]["definition"]["entities"][0]["fields"] = {"currency": "currency"}
        sources[dataset["schema"]["dataset_id"]] = dataset

    async def context(_):
        return SimpleNamespace(
            source_sha256="a" * 64,
            definition=SimpleNamespace(policy=BILLING_NATIVE_POLICY, currency="CNY"),
        )

    @asynccontextmanager
    async def session(*_):
        yield SimpleNamespace(context=context)

    monkeypatch.setattr("datapilot.runtime.mcp_client.metric_session", session)
    with pytest.raises(AgentFailure) as failure:
        await ProductService.task_payload(
            SimpleNamespace(settings=None), request, verified_billing_sources=sources
        )
    assert failure.value.error.code == "WEB_SCOPE"


def test_mapping_and_streamlit_review_of_both_pins():
    table = {
        "columns": [
            {"normalized_name": n}
            for n in ("invoice_id", "invoice_date", "invoice_status", "amount_due")
        ]
    }
    assert matched_tables({"tables": [table]}) == {"invoices": [table]}
    ds = catalog()
    for d, name in zip(ds, ["账单", "支付"], strict=True):
        d["schema"]["name"] = name
    app = AppTest.from_string(
        "import streamlit as st\nfrom datapilot.web.ui_billing import pair_picker\n"
        "enabled,pair=pair_picker(st.session_state.datasets)\nif pair: st.json(pair)\n"
    )
    app.session_state.datasets = ds
    app.run()
    app.checkbox[0].check().run()
    assert not app.json
    for i in (0, 1):
        app.selectbox[i].select(app.selectbox[i].options[-1]).run()
    assert not app.json
    app.checkbox[1].check().run()
    assert not app.exception
    assert BillingPair.model_validate_json(app.json[0].value) == PAIR


@pytest.mark.asyncio
async def test_single_measure_requires_current_authorization_for_the_other_side_of_the_pair():
    request = resolve_billing_chat(
        "2025年5月作废开票金额", ChatSelection(billing_pair=PAIR), catalog()
    ).request
    seen = []

    def authorized_dataset(id_, version):
        seen.append((id_, version))
        if id_ == PAIR.payments.dataset_id:
            raise AgentFailure("WEB_FORBIDDEN", "Payment access revoked")
        ds = catalog()[0]
        ds["schema"]["source_sha256"] = "a" * 64
        return ds

    with pytest.raises(AgentFailure) as failure:
        await ProductService.task_payload(
            SimpleNamespace(store=SimpleNamespace(dataset=authorized_dataset)), request
        )
    assert failure.value.error.code == "WEB_FORBIDDEN"
    assert seen == [(p.dataset_id, p.dataset_version) for p in (PAIR.invoices, PAIR.payments)]


def test_original_currency_header_and_exact_invoice_id_form(monkeypatch):
    columns = [
        {"normalized_name": n}
        for n in ("invoice_id", "invoice_date", "invoice_status", "amount_due")
    ]
    columns.append({"normalized_name": "column_5", "original_name": "币种"})
    app = AppTest.from_string(
        "import streamlit as st\nfrom datapilot.web.ui_billing import guided_mapping\n"
        "guided_mapping(st.session_state.schema)"
    )
    app.session_state.schema = {
        "dataset_id": PAIR.invoices.dataset_id,
        "version": 1,
        "tables": [{"table_id": "t1", "source_name": "发票", "columns": columns}],
    }
    app.run()
    assert not app.exception
    assert next(s for s in app.selectbox if s.label == "发票币种列").value == "column_5"
    assert next(s for s in app.selectbox if "金额单位" in s.label).disabled
    sent = []

    def post(_, path, body):
        sent.append((path, body))
        return {
            "invoice_id": "A-2025_007",
            "currency": "XXX",
            "invoice": {
                "date": "2025-04-01",
                "month": "2025-04",
                "status": "paid",
                "amount": "1.00",
            },
            "attempts": [],
            "multiple_success": False,
            "sources": [],
        }

    monkeypatch.setattr(APIClient, "__init__", lambda self: None)
    monkeypatch.setattr(APIClient, "post", post)
    ui = AppTest.from_string(
        "import streamlit as st\nfrom datapilot.web.client import APIClient\n"
        "from datapilot.web.ui_billing import trace_lookup_form\n"
        "trace_lookup_form(APIClient(),st.session_state.pair)"
    )
    ui.session_state.pair = PAIR.model_dump()
    ui.run()
    assert not ui.table
    ui.text_input[0].set_value("A-2025_007")
    ui.button[0].click().run()
    assert not ui.exception and ui.table
    assert sent == [
        ("/billing/invoice-trace", {"billing_pair": PAIR.model_dump(), "invoice_id": "A-2025_007"})
    ]
    ui.run()
    assert not ui.table and len(sent) == 1


@pytest.mark.parametrize("native", [False, True], ids=["single", "native-groups"])
def test_monthly_differences_render_coverage_and_invoice_drill_down(monkeypatch, native):
    sent = []

    def post(_, path, body):
        sent.append((path, body))
        return {
            "observed_invoice_ids": ["INV-D1"],
            "successful_payments": 2,
            "failed_payments": 0,
            "successful_refunds": 0,
            "uncovered_sources": ["refund_events"],
            "issues": [{"code": "multiple_success", "invoice_id": "INV-D1"}],
            "sources": [],
        }

    monkeypatch.setattr(APIClient, "__init__", lambda self: None)
    monkeypatch.setattr(APIClient, "post", post)
    ui = AppTest.from_string(
        "import streamlit as st\nfrom datapilot.web.client import APIClient\n"
        "from datapilot.web.ui_billing import trace_lookup_form\n"
        "trace_lookup_form(APIClient(), st.session_state.pair)"
    )
    pair = PAIR.model_dump()
    selections = (
        [{**pair, "currency": currency} for currency in ("USD", "CNY")] if native else [pair]
    )
    ui.session_state.pair = selections[0]
    ui.run()
    next(field for field in ui.text_input if field.label == "对账月份").set_value("2025-05")
    next(button for button in ui.button if button.label == "查当月差异").click().run()
    assert not ui.exception and len(ui.table) == len(selections)
    assert any("未覆盖整月" in call.value for call in ui.warning)
    assert any("上方单号查询" in call.value for call in ui.caption)
    assert sent == [
        ("/billing/reconciliation-month", {"billing_pair": selection, "month": "2025-05"})
        for selection in selections
    ]
    ui.run()
    assert not ui.table and len(sent) == len(selections)


def test_monthly_differences_use_whole_month_totals_on_each_page(monkeypatch):
    requests = []

    def post(_, path, body):
        requests.append((path, body))
        page = body.get("page", 1)
        return {
            "page": page,
            "total_pages": 3,
            "snapshot_sha256": "a" * 64,
            "total_invoice_count": 135,
            "total_issue_count": 1,
            "observed_invoice_ids": [f"INV-P{page}"],
            "successful_payments": 120,
            "failed_payments": 17,
            "successful_refunds": None,
            "uncovered_sources": [],
            "issues": [{"code": "invoice_missing", "invoice_id": "INV-P1"}] if page == 1 else [],
            "sources": [],
        }

    monkeypatch.setattr(APIClient, "__init__", lambda self: None)
    monkeypatch.setattr(APIClient, "post", post)
    app = AppTest.from_string(
        "import streamlit as st\nfrom datapilot.web.client import APIClient\n"
        "from datapilot.web.ui_billing import trace_lookup_form\n"
        "trace_lookup_form(APIClient(),st.session_state.pair)"
    )
    pair = PAIR.model_dump()
    app.session_state.pair = pair
    app.run()
    next(field for field in app.text_input if field.label == "对账月份").set_value("2025-04")
    next(button for button in app.button if button.label == "查当月差异").click().run()
    assert not app.exception and app.table
    assert any("第 1 / 3 页" in item.value for item in app.caption)
    next(field for field in app.number_input if field.label == "明细页码").set_value(2)
    next(button for button in app.button if button.label == "查当月差异").click().run()
    assert not app.exception and not app.table
    assert any("涉及发票 135 张，成功支付 120 笔" in item.value for item in app.markdown)
    assert any("本页无差异，整月共 1 项差异" in item.value for item in app.markdown)
    assert any("第 2 / 3 页" in item.value for item in app.caption)
    assert requests == [
        ("/billing/reconciliation-month", {"billing_pair": pair, "month": "2025-04"}),
        (
            "/billing/reconciliation-month",
            {
                "billing_pair": pair,
                "month": "2025-04",
                "page": 2,
                "snapshot_sha256": "a" * 64,
            },
        ),
    ]
