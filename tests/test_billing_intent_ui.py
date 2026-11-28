"""Streamlit + mocked product API. No provider, PG or model evidence is produced here."""

import json
from datetime import date
from pathlib import Path
from uuid import uuid4

import pytest
from streamlit.testing.v1 import AppTest

from datapilot.web.client import APIClient

ASSIST = "在当前会话对这组账单使用 DeepSeek"
REVIEW = "我已核对对账问题、指标和月份"
CANONICAL = "2025年5月实际收款是多少？"


def by_label(widgets, label):
    return next(w for w in widgets if w.label == label)


@pytest.fixture
def workspace(monkeypatch):
    data = [
        {
            "schema": {"name": role, "dataset_id": str(uuid4()), "version": 1},
            "semantics": [{"semantic_version": 1, "definition": {"entities": [{"entity": role}]}}],
            "metrics": [],
        }
        for role in ("invoices", "payment_attempts", "payment_attempts")
    ]
    data.append(
        {
            "schema": {"name": "退款明细", "dataset_id": str(uuid4()), "version": 2},
            "semantics": [
                {"semantic_version": v, "definition": {"entities": [{"entity": "refund_events"}]}}
                for v in (1, 2)
            ],
            "metrics": [],
        }
    )
    health = {"mode": "fake"}
    conversations, sent = {}, []
    make_draft = None

    def get(_, path):
        if path == "/health":
            return health
        if path.startswith("/datasets?"):
            return {"datasets": data}
        if path == "/tasks":
            return {"run_ids": []}
        if path == "/conversations":
            return {"conversations": []}
        if "/messages?" in path:
            return {"messages": conversations[path.split("/")[2]]}
        raise AssertionError(path)

    def post(_, path, body, *, key=None):
        sent.append((path, body))
        if path == "/conversations":
            cid = str(uuid4())
            conversations[cid] = []
            return {"conversation_id": cid}
        if path.endswith("/messages"):
            selection = body["selection"]
            assisted = selection.get("billing_intent_assist") is True
            draft = {
                "request": {
                    "question": CANONICAL if assisted else body["text"],
                    "billing_pair": selection["billing_pair"],
                    "metrics": [
                        {
                            "metric_id": "billing_collected",
                            "window": {"start": "2025-05-01", "end_exclusive": "2025-06-01"},
                        }
                    ],
                },
                "notes": [],
                "missing": [],
            }
            if assisted:
                draft["billing_intent_assisted"] = True
            if make_draft:
                draft = make_draft(body) or draft
            messages = conversations[path.split("/")[2]]
            messages.append(
                {
                    "message_id": str(uuid4()),
                    "text": body["text"],
                    "unavailable": False,
                    "upload_id": None,
                    "run_id": None,
                    "draft": draft,
                }
            )
            return messages[-1]
        if path.endswith("/launch"):
            return {"accepted": True, "run_id": str(uuid4())}
        if path == "/billing/invoice-trace":
            return {
                "invoice_id": "INV100",
                "currency": "XXX",
                "attempts": [],
                "sources": [],
                "multiple_success": False,
                "invoice": {
                    "date": "2025-05-01",
                    "month": "2025-05",
                    "status": "open",
                    "amount": "2.00",
                },
            }
        raise AssertionError(path)

    monkeypatch.setattr(APIClient, "__init__", lambda self: None)
    monkeypatch.setattr(APIClient, "get", get)
    monkeypatch.setattr(APIClient, "post", post)
    app = AppTest.from_file(str(Path(__file__).parents[1] / "src/datapilot/web/ui.py"))

    def ready(enabled, builder=None, *, host_default=False):
        nonlocal make_draft
        make_draft = builder
        health["billing_intent_assist"] = enabled
        health["billing_intent_default"] = host_default
        app.run(timeout=20)
        by_label(app.checkbox, "发票与支付对账").check().run()
        for label in ("发票快照", "支付尝试快照"):
            widget = by_label(app.selectbox, label)
            widget.select(widget.options[-1]).run()
        by_label(app.checkbox, "我已核对两份快照属于同一账套").check().run()
        assert not app.exception and not app.error
        return app, sent

    return ready


@pytest.mark.parametrize(
    ("advertised", "host_default"), [(False, True), ("true", True), (True, "true"), (True, False)]
)
def test_assist_requires_host_flag_and_boolean_default(workspace, advertised, host_default):
    app, sent = workspace(advertised, host_default=host_default)
    controls = [w for w in app.checkbox if w.label == ASSIST]
    assert len(controls) == (advertised is True)
    assert all(not w.value for w in controls)
    app.chat_input[0].set_value(CANONICAL).run()
    assert not app.exception and not app.error
    assert set(sent[-1][1]["selection"]) == {"billing_pair"}


@pytest.mark.parametrize("host_default", [False, True])
def test_assisted_draft_requires_review_and_honors_opt_out(workspace, host_default):
    app, sent = workspace(True, host_default=host_default)
    assert by_label(app.checkbox, ASSIST).value is host_default
    assert any("DeepSeek 生成待审草案" in info.value for info in app.info) is host_default
    if not host_default:
        by_label(app.checkbox, ASSIST).check().run()
    assert any("脱敏" in c.value for c in app.caption)
    original = "帮我看看五月实际进来了多少钱"
    app.chat_input[0].set_value(original).run()
    assert not app.exception and not app.error
    assert sent[-1][1]["selection"]["billing_intent_assist"] is True
    assert sent[-1][1]["text"] == original
    assert {original, CANONICAL} <= {w.value for w in app.text}
    assert by_label(app.checkbox, ASSIST).value
    assert by_label(app.button, "提交并等待人工审批").disabled
    by_label(app.checkbox, REVIEW).check().run()
    by_label(app.button, "提交并等待人工审批").click().run()
    assert sent[-1][0].endswith("/launch") and sent[-1][1] == {"confirmed": True}
    assert sum(path.endswith("/messages") for path, _ in sent) == 1
    app.chat_input[0].set_value(CANONICAL).run()
    assert sent[-1][1]["selection"]["billing_intent_assist"] is True
    by_label(app.checkbox, ASSIST).uncheck().run()
    app.chat_input[0].set_value(CANONICAL).run()
    assert "billing_intent_assist" not in sent[-1][1]["selection"]


@pytest.mark.parametrize("host_default", [False, True])
def test_choice_is_bound_to_conversation_and_both_source_versions(workspace, host_default):
    app, _ = workspace(True, host_default=host_default)
    by_label(app.checkbox, ASSIST).set_value(not host_default).run()
    snapshot = by_label(app.selectbox, "支付尝试快照")
    old_choice = snapshot.options[-1]
    snapshot.select(snapshot.options[-2]).run()
    by_label(app.checkbox, "我已核对两份快照属于同一账套").check().run()
    assert by_label(app.checkbox, ASSIST).value is host_default
    by_label(app.selectbox, "支付尝试快照").select(old_choice).run()
    by_label(app.checkbox, "我已核对两份快照属于同一账套").check().run()
    assert by_label(app.checkbox, ASSIST).value is not host_default
    by_label(app.button, "新建对话").click().run()
    assert by_label(app.checkbox, ASSIST).value is host_default


def test_updated_host_default_applies_without_overwriting_an_explicit_choice():
    app = AppTest.from_string(
        "import streamlit as st\nfrom datapilot.web.ui_chat import billing_consent\n"
        "billing_consent('conversation', {}, default=st.session_state.get('host_default', False))"
    ).run()
    assert by_label(app.checkbox, ASSIST).value is False
    app.session_state.host_default = True
    app.run()
    assert by_label(app.checkbox, ASSIST).value is True
    by_label(app.checkbox, ASSIST).uncheck().run()
    app.session_state.host_default = False
    app.run()
    app.session_state.host_default = True
    app.run()
    assert by_label(app.checkbox, ASSIST).value is False


def test_trace_uses_local_endpoint_even_when_monthly_assist_is_selected(workspace):
    app, sent = workspace(True, host_default=True)
    app.chat_input[0].set_value("INV100 的 2 算在哪个月？").run()
    assert not app.exception and not app.error
    path, body = sent[-1]
    assert path == "/billing/invoice-trace" and set(body) == {"billing_pair", "question"}
    assert not any(path.endswith("/messages") for path, _ in sent)


def test_default_assist_failure_returns_to_local_metric_selection(workspace):
    def unavailable(body):
        if not body["selection"].get("billing_intent_assist"):
            return None
        return {
            "request": None,
            "missing": ["问法辅助暂时无法确认"],
            "billing_clarification": {
                "kind": "choose_measures",
                "window_month": "2025-05",
                "measures": [{"id": "billing_collected", "label": "实际收款"}],
                "billing_pair": body["selection"]["billing_pair"],
            },
        }

    app, sent = workspace(True, unavailable, host_default=True)
    app.chat_input[0].set_value("看看2025年5月的回款情况").run()
    assert sent[-1][1]["selection"]["billing_intent_assist"] is True
    assert not any(path.endswith("/launch") for path, _ in sent)
    assert any("暂时无法确认" in info.value for info in app.info)
    by_label(app.multiselect, "选择本月要核对的指标").select("billing_collected").run()
    by_label(app.button, "作为新问题提交").click().run()
    assert not app.exception and not app.error
    assert sent[-1][1]["text"] == CANONICAL
    assert "billing_intent_assist" not in sent[-1][1]["selection"]
    assert by_label(app.checkbox, ASSIST).value is True


def test_optional_refunds_have_an_independent_review_and_consent(workspace):
    app, sent = workspace(True)
    chooser = by_label(app.selectbox, "退款快照（可选）")
    assert chooser.value is None
    by_label(app.checkbox, ASSIST).check().run()
    app.chat_input[0].set_value(CANONICAL).run()
    pair = sent[-1][1]["selection"]["billing_pair"]
    assert set(pair) == {"invoices", "payments", "reviewed_same_ledger"}

    by_label(app.selectbox, chooser.label).select(chooser.options[1]).run()
    assert not by_label(app.checkbox, "我已核对三份快照属于同一账套").value
    assert not any(w.label == ASSIST for w in app.checkbox)
    app.chat_input[0].set_value("2025年5月退款金额是多少？").run()
    assert sum(path.endswith("/messages") for path, _ in sent) == 1
    by_label(app.checkbox, "我已核对三份快照属于同一账套").check().run()
    assert not by_label(app.checkbox, ASSIST).value
    by_label(app.checkbox, ASSIST).check().run()
    assert any("净收款" in c.value for c in app.caption)
    net = "2025年5月净收款是多少？"
    app.chat_input[0].set_value(net).run()
    selection = sent[-1][1]["selection"]
    assert sent[-1][1]["text"] == net and selection["billing_intent_assist"] is True
    triplet = selection["billing_pair"]
    assert triplet == {**pair, "refunds": triplet["refunds"]}
    assert (
        triplet["refunds"]["dataset_version"] == 2 and triplet["refunds"]["semantic_version"] == 1
    )
    app.chat_input[0].set_value("INV100 的 2 算在哪个月？").run()
    assert sent[-1] == (
        "/billing/invoice-trace",
        {"billing_pair": triplet, "question": "INV100 的 2 算在哪个月？"},
    )
    by_label(app.selectbox, chooser.label).select(chooser.options[-1]).run()
    assert not by_label(app.checkbox, "我已核对三份快照属于同一账套").value
    by_label(app.checkbox, "我已核对三份快照属于同一账套").check().run()
    assert not by_label(app.checkbox, ASSIST).value
    app.chat_input[0].set_value("2025年5月退款金额是多少？").run()
    changed = sent[-1][1]["selection"]
    assert "billing_intent_assist" not in changed
    assert changed["billing_pair"]["refunds"] == {**triplet["refunds"], "semantic_version": 2}


def test_refund_mapping_guides_refund_id_status_completion_date_and_original_currency():
    schema = {
        "dataset_id": str(uuid4()),
        "version": 4,
        "tables": [
            {
                "source_name": "退款",
                "table_id": "refunds",
                "columns": [
                    {"normalized_name": n}
                    for n in ("refund_id", "payment_id", "refund_date", "refund_status", "amount")
                ]
                + [{"normalized_name": "column_6", "original_name": "退款币种"}],
            }
        ],
    }
    app = AppTest.from_string(
        "import streamlit as st\nfrom datapilot.web.ui_billing import guided_mapping\n"
        "mapping=guided_mapping(st.session_state.schema)\nif mapping: st.json(mapping)"
    )
    app.session_state.schema = schema
    app.run()
    assert not app.exception and by_label(app.selectbox, "退款币种列").value == "column_6"
    assert any("成功退款须有正金额和完成日期" in w.value for w in app.caption)
    by_label(app.date_input, "覆盖起日（含）").set_value(date(2025, 4, 1)).run()
    by_label(app.date_input, "覆盖截止日（不含）").set_value(date(2025, 7, 1)).run()
    by_label(app.button, "填入下方映射供审阅").click().run()
    mapping = json.loads(app.json[-1].value)["entities"][0]
    assert mapping["entity"] == "refund_events" and mapping["grain"] == ["refund_id"]
    assert mapping["fields"] == {
        "record_id": "refund_id",
        "payment_id": "payment_id",
        "refund_date": "refund_date",
        "refund_status": "refund_status",
        "amount": "amount",
        "currency": "column_6",
    }
    assert "currency_constant" not in mapping


def test_management_registers_refund_metric_in_reviewed_source_currency(monkeypatch):
    pin = str(uuid4())
    dataset = {
        "schema": {"dataset_id": pin, "name": "退款导出", "version": 2, "tables": []},
        "semantics": [
            {"semantic_version": 3, "definition": {"entities": [{"entity": "refund_events"}]}}
        ],
        "metrics": [],
    }
    posted = []

    def get(_, path):
        if path.startswith("/datasets?"):
            return {"datasets": [dataset], "next_offset": None}
        if path == "/tasks":
            return {"run_ids": []}
        raise AssertionError(path)

    def post(_, path, body):
        posted.append((path, body))
        return {"metric_version": 1}

    monkeypatch.setattr(APIClient, "__init__", lambda self: None)
    monkeypatch.setattr(APIClient, "get", get)
    monkeypatch.setattr(APIClient, "post", post)
    app = AppTest.from_string(
        "from datapilot.web.client import APIClient\n"
        "from datapilot.web.ui_management import render_management\nrender_management(APIClient())"
    ).run()
    by_label(app.selectbox, "指标").select("billing_refunded").run()
    assert any("pending 和 failed 金额不计入" in w.value for w in app.caption)
    assert by_label(app.selectbox, "对账来源金额单位").value is None
    by_label(app.selectbox, "对账来源金额单位").select("USD")
    by_label(app.checkbox, "我已确认该指标口径和单位").check()
    by_label(app.button, "确认指标定义").click().run()
    assert not app.error and not app.exception
    assert posted == [
        (
            "/metrics/confirm",
            {
                "reviewed": True,
                "draft": {
                    "dataset_id": pin,
                    "dataset_version": 2,
                    "semantic_version": 3,
                    "metric_id": "billing_refunded",
                    "currency": "USD",
                    "policy": "billing_reconciliation_v1",
                },
            },
        )
    ]


@pytest.mark.parametrize(
    ("kind", "month", "hint"),
    [
        ("invoice_basis", "2025-05", None),
        ("repeat_payment", "2025-05", None),
        ("missing_month", None, 5),
        ("missing_month", None, None),
    ],
)
def test_only_server_requested_clarification_is_displayed_and_posts_a_separate_question(
    workspace, kind, month, hint
):
    original = "原问题"

    def proposal(body):
        if body["text"] != original:
            return None
        return {
            "request": None,
            "missing": ["请补充对账口径"],
            "notes": [],
            "billing_clarification": {
                "kind": kind,
                "window_month": month,
                "month_hint": hint,
                "measures": [{"id": "billing_collected", "label": "实际收款"}],
                "billing_pair": body["selection"]["billing_pair"],
            },
        }

    app, sent = workspace(True, proposal)
    by_label(app.checkbox, ASSIST).check().run()
    app.chat_input[0].set_value(original).run()
    selection = sent[-1][1]["selection"]
    assert not any(b.label == "作为新问题提交" for b in app.button)
    assert not any(b.label == "提交并等待人工审批" for b in app.button)
    assert not app.exception and not app.error
    expected = "实际收款"
    if kind == "invoice_basis":
        choices = by_label(app.radio, "“开了多少票”是想核对什么？")
        assert choices.value is None
        choices.set_value("发票张数").run()
        assert any("张数尚未登记" in i.value for i in app.info)
        assert not any(b.label == "作为新问题提交" for b in app.button)
        by_label(app.radio, choices.label).set_value("有效开票金额").run()
        expected += "、有效开票金额"
    elif kind == "repeat_payment":
        choices = by_label(app.radio, "怎样核对这笔收款？")
        assert choices.value is None
        choices.set_value("按单号逐笔核对付款").run()
        assert not any(b.label == "作为新问题提交" for b in app.button)
        by_label(app.text_input, "完整发票编号").set_value("A-2025_003").run()
        by_label(app.button, "查询这张发票").click().run()
        assert sent[-1] == (
            "/billing/invoice-trace",
            {"billing_pair": selection["billing_pair"], "invoice_id": "A-2025_003"},
        )
        by_label(app.radio, choices.label).set_value("首次出现多次成功付款的发票数").run()
        expected += "、首次出现多次成功付款的发票数"
    elif hint:
        by_label(app.text_input, "要核对哪一年的 5 月？").set_value("2025").run()
    else:
        field = by_label(app.text_input, "对账年月（YYYY-MM）")
        field.set_value("2025-15").run()
        assert not any(b.label == "作为新问题提交" for b in app.button)
        by_label(app.text_input, field.label).set_value("2025-05").run()
    text = f"2025年5月{expected}是多少？"
    assert text in {w.value for w in app.text}
    assert sum(p.endswith("/messages") for p, _ in sent) == 1
    by_label(app.button, "作为新问题提交").click().run()
    assert sent[-1][1] == {"text": text, "selection": selection}
    assert original in {w.value for w in app.text}


def test_host_local_normalization_requires_explicit_review(workspace):
    def normalized(body):
        return {
            "request": {
                "question": CANONICAL,
                "billing_pair": body["selection"]["billing_pair"],
                "metrics": [
                    {
                        "metric_id": "billing_collected",
                        "window": {"start": "2025-05-01", "end_exclusive": "2025-06-01"},
                    }
                ],
            },
            "missing": [],
            "notes": [],
            "billing_intent_normalized": True,
        }

    app, sent = workspace(False, normalized)
    original = "想看看那个月收进来多少钱"
    app.chat_input[0].set_value(original).run()
    assert {original, CANONICAL} <= {w.value for w in app.text}
    assert by_label(app.button, "提交并等待人工审批").disabled
    assert not any(path.endswith("/launch") for path, _ in sent)
