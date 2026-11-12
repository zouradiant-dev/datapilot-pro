"""Streamlit/HTTP Mock interaction tests; not a database or browser E2E."""

from pathlib import Path
from uuid import uuid4

import httpx
from streamlit.testing.v1 import AppTest

from datapilot.web.client import APIClient, ClientError
from datapilot.web.ui_components import pos_period_comparison, time_label


def test_pos_comparison_aligns_months_and_keeps_missing_amount_unverified():
    september = {
        "metric_id": "pos_refund_total",
        "window": {"start": "2026-09-01", "end_exclusive": "2026-10-01"},
    }
    october = {
        "metric_id": "pos_refund_total",
        "window": {"start": "2026-10-01", "end_exclusive": "2026-11-01"},
    }
    facts = [{"request": october, "value": {"value": "0.00", "unit": "CNY"}}]
    (row,) = pos_period_comparison([september, october], facts)
    assert row["单位"] == "CNY"
    assert row[time_label(september)] == "未验证"
    assert row[time_label(october)] == "0.00"
    assert (
        pos_period_comparison([september, {**october, "metric_id": "pos_order_count"}], facts) == []
    )


def test_document_only_answer_is_quoted_plain_text_and_has_no_financial_chart():
    ui = AppTest.from_string(
        "from datapilot.web.ui_components import render_report\n"
        "render_report({'business_completion':{'status':'completed'},'facts':[],"
        "'charts':[],'missing_requirements':[],'markdown':'文档引述，不证明因果',"
        "'citations':[{'quotation':'<script>not executed</script> 收入规则',"
        "'citation':{'line_start':1,'line_end':3,'chunk_id':'actual-chunk'}}]})"
    ).run(timeout=20)
    assert not ui.exception and not ui.metric
    assert any(x.value == "<script>not executed</script> 收入规则" for x in ui.text)
    assert any("actual-chunk" in x.value for x in ui.caption)


def test_chat_lost_message_ack_rerun_reconnect_and_safe_text(monkeypatch):
    cid, mid = str(uuid4()), str(uuid4())
    history, messages, keys = [], [], []

    def get(_, path):
        if path == "/health":
            return {"mode": "fake"}
        if path == "/conversations":
            return {"conversations": history}
        if path.startswith("/datasets?"):
            return {"datasets": [], "next_offset": None}
        if path == "/tasks":
            return {"run_ids": []}
        if "/messages?" in path:
            return {"messages": messages, "next_before": None}
        raise AssertionError(path)

    def post(_, path, body=None, *, key=None, **kwargs):
        if path == "/conversations":
            if not history:
                history.append({"conversation_id": cid, "created_at": "2026-10-23T12:00:00+08:00"})
            return history[0]
        assert path == f"/conversations/{cid}/messages" and key
        keys.append(key)
        if not messages:
            messages.append(
                {
                    "message_id": mid,
                    "sequence": 1,
                    "text": body["text"],
                    "upload_id": None,
                    "run_id": None,
                    "unavailable": False,
                    "draft": {"request": None, "missing": ["请确认业务映射"], "notes": []},
                }
            )
            raise httpx.ReadTimeout("Mock committed message, response lost")
        return messages[0]

    monkeypatch.setattr(APIClient, "__init__", lambda self: None)
    monkeypatch.setattr(APIClient, "get", get)
    monkeypatch.setattr(APIClient, "post", post)
    monkeypatch.setattr(APIClient, "close", lambda self: None)
    ui = AppTest.from_file(str(Path(__file__).parents[1] / "src/datapilot/web/ui.py"))
    ui.run(timeout=20)
    assert not ui.exception and ui.chat_input
    assert any("Fake" in x.value and "真实服务" in x.value for x in ui.info)
    text = '<script>alert("secret")</script> 分析2025年10月收入'
    ui.chat_input[0].set_value(text).run(timeout=20)
    assert not ui.exception
    key = ui.session_state["message_intent"]["key"]
    next(b for b in ui.button if b.label == "重新连接本地 API").click().run(timeout=20)
    assert ui.session_state["message_intent"]["key"] == key
    next(b for b in ui.button if b.label == "重试同一消息").click().run(timeout=20)
    assert not ui.exception and keys == [key, key] and len(messages) == 1
    assert any(x.value == text for x in ui.text)  # Plain text, never unsafe HTML/Markdown.
    ui.run(timeout=20)
    assert keys == [key, key]  # Rerender/history GET must not send another message.


def test_approval_ack_loss_uses_original_key_after_rerender(monkeypatch):
    id_, keys = str(uuid4()), []

    def get(_, path):
        if path.endswith("/review"):
            return {
                "request": {"question": "验证审批", "metrics": [], "require_review": True},
                "definitions": [],
                "dataset_names": [],
                "document_scope": [],
                "model_mode": "fake",
                "max_model_calls": 8,
                "max_tokens": 18000,
                "cost": "Fake",
            }
        return {
            "status": "awaiting_review",
            "business_completion": None,
            "question": "验证审批",
            "tasks": [],
            "error": None,
            "report_available": False,
        }

    def post(_, path, body=None, *, key=None):
        assert path.endswith("/approve") and body == {"confirmed": True}
        keys.append(key)
        if len(keys) == 1:
            raise httpx.ReadTimeout("Mock approval committed, ACK lost")
        return {"run_id": id_}

    monkeypatch.setattr(APIClient, "__init__", lambda self: None)
    monkeypatch.setattr(APIClient, "get", get)
    monkeypatch.setattr(APIClient, "post", post)
    source = (
        "import httpx\nfrom datapilot.web.client import APIClient\n"
        "from datapilot.web.ui_components import render_run, show_error\n"
        "try:\n    render_run(APIClient(), '" + id_ + "', prefix='approval-test')\n"
        "except httpx.HTTPError as exc:\n    show_error(exc)\n"
    )
    ui = AppTest.from_string(source).run(timeout=20)
    assert next(b for b in ui.button if b.label == "批准执行").disabled
    ui.checkbox[0].check().run(timeout=20)
    next(b for b in ui.button if b.label == "批准执行").click().run(timeout=20)
    ui.run(timeout=20)
    next(b for b in ui.button if b.label == "批准执行").click().run(timeout=20)
    assert not ui.exception and len(keys) == 2 and keys[0] == keys[1]


def test_partial_business_result_keeps_successful_execution_distinct(monkeypatch):
    def get(_, path):
        if path.endswith("/report"):
            return {
                "business_completion": {"status": "partial"},
                "facts": [],
                "citations": [],
                "charts": [],
                "missing_requirements": ["CAUSAL_EVIDENCE_MISSING"],
                "markdown": "指标已核实；原因未证实。",
            }
        return {
            "status": "partial",
            "execution_status": "succeeded",
            "business_completion": {"status": "partial"},
            "question": "原因分析",
            "tasks": [],
            "error": None,
            "report_available": True,
        }

    monkeypatch.setattr(APIClient, "__init__", lambda self: None)
    monkeypatch.setattr(APIClient, "get", get)
    ui = AppTest.from_string(
        "from datapilot.web.client import APIClient\n"
        "from datapilot.web.ui_components import render_run\n"
        "render_run(APIClient(),'mock-partial',prefix='partial-test')"
    ).run(timeout=20)
    assert not ui.exception
    assert any("succeeded" in m.value and "partial" in m.value for m in ui.markdown)
    assert any("并非完整业务分析" in w.value for w in ui.warning)


def test_drycleaning_direct_link_shows_its_own_model_status(monkeypatch):
    def get(_, path):
        if path.startswith("/datasets?"):
            return {"datasets": [], "next_offset": None}
        return {
            "/health": {"mode": "fake"},
            "/conversations": {"conversations": []},
            "/tasks": {"run_ids": []},
            "/drycleaning/model": {"deepseek_enabled": True},
        }[path]

    monkeypatch.setattr(APIClient, "__init__", lambda self: None)
    monkeypatch.setattr(APIClient, "get", get)
    ui = AppTest.from_file(str(Path(__file__).parents[1] / "src/datapilot/web/ui.py"))
    ui.query_params["workspace"] = "drycleaning"
    ui.run(timeout=20)
    assert not ui.exception
    assert ui.radio(key="workspace").value == "干洗店问答"
    assert any("DeepSeek 已接入" in notice.value for notice in ui.success)
    assert all("Fake" not in notice.value for notice in ui.info)


def test_drycleaning_clarification_button_keeps_month_and_waits_for_submit(monkeypatch):
    calls = []

    def post(_, path, body, *, key):
        calls.append((path, body, key))
        raise ClientError(
            {
                "code": "P9_METRIC_AMBIGUOUS",
                "message": "请选择统计口径。",
                "choices": [
                    {"label": "实收列合计", "question": "九月份实收列"},
                    {"label": "普通订单实收", "question": "九月份普通订单实收"},
                ],
            }
        )

    monkeypatch.setattr(APIClient, "__init__", lambda self: None)
    monkeypatch.setattr(
        APIClient, "get", lambda *args: {"deepseek_enabled": True, "planner_mode": "deepseek"}
    )
    monkeypatch.setattr(APIClient, "post", post)
    ui = AppTest.from_string(
        "from datapilot.web.client import APIClient\n"
        "from datapilot.web.ui_drycleaning import render_drycleaning\n"
        "render_drycleaning(APIClient())"
    )
    ui.session_state["drycleaning_upload"] = {
        "upload": {"filename": "synthetic.xlsx"},
        "tables": [],
        "upload_id": "synthetic",
    }
    ui.session_state["drycleaning_dataset"] = {"version": 1}
    ui.session_state["drycleaning_adoption"] = {
        "review": {"coverage_start": "2026-09-01", "coverage_end_exclusive": "2026-10-01"}
    }
    ui.run(timeout=20)
    ui.text_input(key="drycleaning_question").set_value("九月份实际收入多少？")
    next(button for button in ui.button if button.label == "提问").click().run(timeout=20)
    assert not ui.exception and not ui.error
    assert any(item.value == "请选择统计口径。" for item in ui.info)
    assert calls[0][1] == {"question": "九月份实际收入多少？", "use_deepseek": False}
    ui.button(key="drycleaning_choice_1").click().run(timeout=20)
    assert not ui.exception
    assert ui.text_input(key="drycleaning_question").value == "九月份普通订单实收"
    assert len(calls) == 1
