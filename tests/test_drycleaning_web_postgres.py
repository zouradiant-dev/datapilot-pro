"""Synthetic POS workbook through the normal durable Agent on real PostgreSQL/MCP."""

import json
from decimal import Decimal
from uuid import uuid4

import httpx
import pytest
from sqlalchemy import text
from test_ingestion_parser import workbook_bytes
from test_web_postgres import api as api

from datapilot.datasets.contracts import DatasetBinding, DatasetScope
from datapilot.ingestion.common import digest
from datapilot.llm import drycleaning_planner
from datapilot.operations.drycleaning import DETAIL_SHEET, HEADERS
from datapilot.persistence.session import run_async
from datapilot.runtime.mcp_client import metric_session
from datapilot.semantics.contracts import LAYERS
from datapilot.web import drycleaning_routes
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration
QUESTION = "11月份实收列减退款列"


def _adopt_planner_fixture(client, *, coverage_start="2026-11-01", extra_rows=()):
    data = workbook_bytes(
        {
            DETAIL_SHEET: [
                list(HEADERS),
                *extra_rows,
                [
                    "2026-11-03",
                    "SYN-PRIVATE-P9-991",
                    "普通订单",
                    "微信",
                    "SYN-P9-ACCOUNT-KEEP-LOCAL",
                    947.23,
                    947.23,
                    0,
                    0,
                    0,
                    "",
                    "",
                ],
                [
                    "2026-11-07",
                    "SYN-PRIVATE-P9-991",
                    "退款",
                    "原路退回",
                    "",
                    0,
                    0,
                    0,
                    0,
                    10.31,
                    "",
                    "",
                ],
            ]
        }
    )
    uploaded = client.post(
        "/api/v1/uploads",
        data={"options": '{"header":"present"}', "purpose": "drycleaning"},
        files={"file": ("synthetic-p9-private-marker.xlsx", data)},
    )
    assert uploaded.status_code == 200, uploaded.text
    proposal = uploaded.json()
    path = f"/api/v1/drycleaning/uploads/{proposal['upload_id']}"
    review = {"proposal_sha256": proposal["proposal_sha256"], "reviewed": True}
    prepared = client.post(path + "/prepare", json=review)
    assert prepared.status_code == 200, prepared.text
    adopted = client.post(
        path + "/adopt",
        json={
            **review,
            "coverage_start": coverage_start,
            "coverage_end_exclusive": "2026-12-01",
        },
    )
    assert adopted.status_code == 200, adopted.text
    return path, prepared.json()


def _revoke_grant(store, dataset_id):
    with store.transaction() as conn:
        conn.execute(
            text(
                "UPDATE execution.web_datasets SET enabled=false "
                "WHERE owner=:owner AND dataset_id=:dataset_id"
            ),
            {"owner": store.policy.owner, "dataset_id": dataset_id},
        )


def _submit_report(client, app, settings, path, body, key, expected, *, verify_trace=False):
    accepted = client.post(path + "/ask", json=body, headers=key)
    assert accepted.status_code == 200, accepted.text
    assert accepted.json()["accepted"] is True
    run_id = accepted.json()["run_id"]
    task = f"/api/v1/tasks/{run_id}"
    if verify_trace:
        assert client.post(path + "/ask", json=body, headers=key).json() == accepted.json()
        assert client.get(task).json()["status"] == "pending"
    assert run_async(execute_one(settings, app.state.store, run_id))

    report = client.get(task + "/report")
    assert report.status_code == 200, report.text
    result = report.json()
    assert result["execution_status"] == "succeeded"
    assert result["business_completion"]["status"] == "completed"
    assert {
        fact["request"]["metric_id"]: Decimal(fact["value"]["value"]) for fact in result["facts"]
    } == {key: Decimal(value) for key, value in expected.items()}
    for private in ("SYN-01", "SYN-02", "SYN-ACCOUNT-PRIV", "candidate_sql", "query_sql"):
        assert private not in report.text

    if verify_trace:
        trace = client.get(task + "/trace")
        assert trace.status_code == 200, trace.text
        assert trace.json()["usage_source"] == "mock"
        assert {"planner", "worker", "verifier"} <= {
            route["node"] for route in trace.json()["routes"] if "node" in route
        }
        assert {fact["verification_id"] for fact in result["facts"]} <= {
            call.get("p3_verification_id") for call in trace.json()["calls"]
        }
    return task, result


def test_pos_upload_review_and_ask_use_only_the_private_snapshot(api, monkeypatch):
    monkeypatch.delenv("DATAPILOT_P9_DEEPSEEK_API_KEY", raising=False)
    client, app, settings = api
    data = workbook_bytes(
        {
            DETAIL_SHEET: [
                list(HEADERS),
                [
                    "2026-10-31",
                    "SYN-01",
                    "普通订单",
                    "微信",
                    "SYN-ACCOUNT-PRIV",
                    48,
                    48,
                    0,
                    0,
                    0,
                    "2026-10-31T09:00:00",
                    "2026-11-01T10:00:00",
                ],
                [
                    "2026-11-01",
                    "SYN-02",
                    "充值",
                    "现金",
                    "SYN-ACCOUNT-PRIV",
                    0,
                    100,
                    100,
                    0,
                    0,
                    "",
                    "",
                ],
                ["2026-11-02", "SYN-01", "退款", "原路退回", "", 0, 0, 0, 0, 18, "", ""],
                [
                    "2026-11-03",
                    "SYN-03",
                    "普通订单",
                    "支付宝",
                    "",
                    22.35,
                    22.35,
                    0,
                    0,
                    0,
                    "2026-11-03",
                    "2026-11-10",
                ],
                [
                    "2026-11-05",
                    "SYN-04",
                    "会员消费",
                    "会员余额",
                    "SYN-ACCOUNT-PRIV",
                    12.10,
                    0,
                    0,
                    12.10,
                    0,
                    "2026-11-05",
                    "",
                ],
            ]
        }
    )
    upload = client.post(
        "/api/v1/uploads",
        data={"options": '{"header":"present"}', "purpose": "drycleaning"},
        files={"file": ("synthetic-pos.xlsx", data)},
    )
    assert upload.status_code == 200, upload.text
    assert "SYN-ACCOUNT-PRIV" not in upload.text
    preview = upload.json()
    path = f"/api/v1/drycleaning/uploads/{preview['upload_id']}"
    body = {"question": QUESTION}
    ask_key = {"Idempotency-Key": uuid4().hex}
    assert client.post(path + "/ask", json=body, headers=ask_key).is_error
    review = {"proposal_sha256": preview["proposal_sha256"], "reviewed": True}
    assert client.post(f"/api/v1/uploads/{preview['upload_id']}/confirm", json=review).is_error
    imported = client.post(path + "/prepare", json=review)
    assert imported.status_code == 200, imported.text
    again = client.post(path + "/prepare", json=review)
    assert again.status_code == 200 and again.json()["reused"] is True
    assert imported.json()["dataset_id"] == again.json()["dataset_id"]
    pin = imported.json()
    assert pin["dataset_id"] not in client.get("/api/v1/datasets").text
    assert client.post(path + "/ask", json=body, headers=ask_key).is_error
    adopted = client.post(
        path + "/adopt",
        json={
            **review,
            "coverage_start": "2026-10-01",
            "coverage_end_exclusive": "2026-12-01",
        },
    )
    assert adopted.status_code == 200, adopted.text
    assert adopted.json()["source_sha256"] == pin["source_sha256"]
    assert pin["dataset_id"] not in client.get("/api/v1/datasets").text
    for unsupported in (
        "计算一下十月份的总收入，要减去退款",
        "准确利润是多少",
        "列出会员账号",
    ):
        refused = client.post(
            path + "/ask",
            json={"question": unsupported},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert refused.is_error
        assert "run_id" not in refused.json()

    task, result = _submit_report(
        client,
        app,
        settings,
        path,
        body,
        ask_key,
        {
            "pos_receipt_total": "122.35",
            "pos_refund_total": "18.00",
            "pos_receipt_less_refunds": "104.35",
        },
        verify_trace=True,
    )
    _, orders = _submit_report(
        client,
        app,
        settings,
        path,
        {"question": "11月订单金额和笔数、普通订单实收、会员充值和会员消费"},
        {"Idempotency-Key": uuid4().hex},
        {
            "pos_order_amount": "34.45",
            "pos_order_count": "2",
            "pos_ordinary_receipt": "22.35",
            "pos_member_recharge": "100.00",
            "pos_member_spend": "12.10",
        },
    )
    _, delivery = _submit_report(
        client,
        app,
        settings,
        path,
        {"question": "11月收衣和取衣多少"},
        {"Idempotency-Key": uuid4().hex},
        {"pos_received_orders": "2", "pos_picked_up_orders": "2"},
    )
    scope = DatasetScope(
        bindings=[DatasetBinding(dataset_id=pin["dataset_id"], version=pin["version"])]
    )

    async def verify_published_facts():
        async with metric_session(settings, scope) as mcp:
            for fact in result["facts"] + orders["facts"] + delivery["facts"]:
                assert fact["source_sha256"] == pin["source_sha256"]
                evidence = await mcp.evidence(pin["dataset_id"], fact["evidence_id"])
                verification = await mcp.verification(pin["dataset_id"], fact["verification_id"])
                assert evidence.evidence_id == verification.evidence_id
                assert evidence.source_sha256 == pin["source_sha256"]
                assert evidence.request.window.model_dump(mode="json") == {
                    "start": "2026-11-01",
                    "end_exclusive": "2026-12-01",
                }
                assert digest(evidence) == fact["evidence_sha256"]
                assert digest(verification) == fact["verification_sha256"]
                assert verification.request_sha256 == digest(evidence.request)
                assert verification.verdict == "verified"
                assert [(check.layer, check.status) for check in verification.checks] == [
                    (layer, "passed") for layer in LAYERS
                ]

    run_async(verify_published_facts())

    generic = client.post(
        "/api/v1/tasks",
        json={"question": QUESTION, "metrics": [fact["request"] for fact in result["facts"]]},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert generic.status_code == 403, generic.text

    _revoke_grant(app.state.store, pin["dataset_id"])
    assert client.get(task + "/report").status_code == 403
    assert client.get(task + "/trace").status_code == 403


def test_pos_pack_adoption_and_new_task_require_current_private_grant(api):
    client, app, _ = api
    data = workbook_bytes(
        {
            DETAIL_SHEET: [
                list(HEADERS),
                ["2026-11-03", "SYN-01", "普通订单", "微信", "", 2, 2, 0, 0, 0, "", ""],
            ]
        }
    )
    upload = client.post(
        "/api/v1/uploads",
        data={"options": '{"header":"present"}', "purpose": "drycleaning"},
        files={"file": ("synthetic-adoption.xlsx", data)},
    )
    assert upload.status_code == 200, upload.text
    proposal = upload.json()
    path = f"/api/v1/drycleaning/uploads/{proposal['upload_id']}"
    review = {"proposal_sha256": proposal["proposal_sha256"], "reviewed": True}
    prepared = client.post(path + "/prepare", json=review)
    assert prepared.status_code == 200, prepared.text
    adoption = {
        **review,
        "coverage_start": "2026-11-01",
        "coverage_end_exclusive": "2026-12-01",
    }
    accepted = client.post(path + "/adopt", json=adoption)
    assert accepted.status_code == 200, accepted.text
    receipt = accepted.json()
    assert len(receipt["metric_versions"]) == 10
    assert receipt["source_sha256"] == prepared.json()["source_sha256"]
    assert client.post(path + "/adopt", json=adoption).json() == receipt
    assert client.post(path + "/adopt", json=adoption | {"coverage_start": "2026-10-01"}).is_error

    question = {"question": "11月普通订单实收"}
    key = {"Idempotency-Key": uuid4().hex}
    acknowledged = client.post(path + "/ask", json=question, headers=key)
    assert acknowledged.status_code == 200, acknowledged.text
    run = acknowledged.json()
    assert client.post(path + "/ask", json=question, headers=key).json() == run
    assert client.get(f"/api/v1/tasks/{run['run_id']}").json()["status"] == "pending"

    _revoke_grant(app.state.store, receipt["dataset_id"])
    assert (
        client.post(
            path + "/ask", json=question, headers={"Idempotency-Key": uuid4().hex}
        ).status_code
        == 403
    )
    assert client.get(f"/api/v1/tasks/{run['run_id']}").status_code == 403


def test_pos_private_deepseek_planner_keeps_business_evidence_local(api, monkeypatch):
    client, app, settings = api
    monkeypatch.setenv("DATAPILOT_P9_DEEPSEEK_PLANNER", "1")
    monkeypatch.setenv("DATAPILOT_P9_DEEPSEEK_API_KEY", "mock-only-p9-key")
    path, pin = _adopt_planner_fixture(client)
    question = "2026年11月普通订单实收、退款"
    sent = []

    async def respond(request):
        assert request.method == "POST"
        assert request.url == httpx.URL("https://api.deepseek.com/chat/completions")
        body = json.loads(request.content)
        assert body == drycleaning_planner.expected_body(2)
        assert json.loads(body["messages"][1]["content"]) == {"slots": ["g1", "g2"]}
        assert not any(
            marker in request.content.decode()
            for marker in (
                question,
                "2026",
                "pos_ordinary_receipt",
                "synthetic-p9-private-marker.xlsx",
                "SYN-PRIVATE-P9-991",
                "SYN-P9-ACCOUNT-KEEP-LOCAL",
                "947.23",
                "10.31",
                pin["dataset_id"],
                pin["source_sha256"],
            )
        )
        sent.append(body)
        return httpx.Response(
            200,
            json={
                "id": "p9-opaque-planner-mock",
                "object": "chat.completion",
                "created": 0,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": '{"order":["g2","g1"]}'},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 55, "completion_tokens": 12, "total_tokens": 67},
            },
        )

    def mock_client(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        assert kwargs["event_hooks"].get("request")
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs)

    async def reject_separate_intent(*args, **kwargs):
        pytest.fail("The legacy optional intent path must never dispatch alongside the Planner")

    monkeypatch.setattr(drycleaning_planner, "AsyncClient", mock_client)
    monkeypatch.setattr(drycleaning_routes, "interpret", reject_separate_intent)
    assert client.get("/api/v1/drycleaning/model").json()["planner_mode"] == "deepseek"
    # Even an old client that still asks for the optional intent call gets only the Planner call.
    payload = {"question": question, "use_deepseek": True}
    key = {"Idempotency-Key": uuid4().hex}
    accepted = client.post(path + "/ask", json=payload, headers=key)
    assert accepted.status_code == 200, accepted.text
    assert sent == []
    run_id = accepted.json()["run_id"]
    assert run_async(execute_one(settings, app.state.store, run_id))
    task = f"/api/v1/tasks/{run_id}"
    report = client.get(task + "/report")
    assert report.status_code == 200, report.text
    assert report.json()["execution_status"] == "succeeded"
    facts = report.json()["facts"]
    assert {fact["request"]["metric_id"]: Decimal(fact["value"]["value"]) for fact in facts} == {
        "pos_ordinary_receipt": Decimal("947.23"),
        "pos_refund_total": Decimal("10.31"),
    }
    assert all(fact["source_sha256"] == pin["source_sha256"] for fact in facts)
    assert "SYN-P9-ACCOUNT-KEEP-LOCAL" not in report.text
    assert "SYN-PRIVATE-P9-991" not in report.text

    scope = DatasetScope(
        bindings=[DatasetBinding(dataset_id=pin["dataset_id"], version=pin["version"])]
    )

    async def verify_local_evidence():
        async with metric_session(settings, scope) as mcp:
            for fact in facts:
                evidence = await mcp.evidence(pin["dataset_id"], fact["evidence_id"])
                verified = await mcp.verification(pin["dataset_id"], fact["verification_id"])
                assert digest(evidence) == fact["evidence_sha256"]
                assert digest(verified) == fact["verification_sha256"]
                assert verified.verdict == "verified"
                assert [(layer.layer, layer.status) for layer in verified.checks] == [
                    (layer, "passed") for layer in LAYERS
                ]

    run_async(verify_local_evidence())
    trace = client.get(task + "/trace")
    assert trace.status_code == 200, trace.text
    assert trace.json()["usage_source"] == "provider"
    assert {"planner", "worker", "verifier"} <= {
        route["node"] for route in trace.json()["routes"] if "node" in route
    }
    calls = [call for call in trace.json()["calls"] if call.get("model_call")]
    assert len(calls) == 1
    assert (calls[0]["provider_id"], calls[0]["model_id"]) == ("deepseek", "deepseek-flash")
    assert (calls[0]["input_tokens"], calls[0]["output_tokens"]) == (55, 12)
    assert client.post(path + "/ask", json=payload, headers=key).json() == accepted.json()
    assert not run_async(execute_one(settings, app.state.store, run_id))
    assert len(sent) == 1


def test_pos_natural_planner_sends_only_redacted_cues_and_publishes_local_evidence(
    api, monkeypatch
):
    from datapilot.operations.drycleaning import _window
    from datapilot.operations.drycleaning_natural import project

    client, app, settings = api
    monkeypatch.setenv("DATAPILOT_P9_DEEPSEEK_PLANNER", "1")
    monkeypatch.setenv("DATAPILOT_P9_DEEPSEEK_API_KEY", "mock-only-p9-natural-key")
    path, pin = _adopt_planner_fixture(client, coverage_start="2026-09-01")
    question = "2026年11月普通订单实际上收了多少钱？"
    projection = project(question)
    assert projection.cues == ("<期间>", "普通订单实际上收了多少钱")
    sent = []

    async def respond(request):
        assert request.method == "POST"
        assert request.url == httpx.URL("https://api.deepseek.com/chat/completions")
        body = json.loads(request.content)
        assert body == drycleaning_planner.expected_body(1, cues=projection.cues)
        content = json.loads(body["messages"][1]["content"])
        assert content == {"slots": ["g1"], "cues": list(projection.cues)}
        assert content["cues"]
        assert not any(
            marker in request.content.decode()
            for marker in (
                question,
                "2026",
                "11月",
                "synthetic-p9-private-marker.xlsx",
                "SYN-PRIVATE-P9-991",
                "SYN-P9-ACCOUNT-KEEP-LOCAL",
                "947.23",
                "10.31",
                "会员张三",
                "500元",
                pin["dataset_id"],
                pin["source_sha256"],
            )
        )
        sent.append(body)
        return httpx.Response(
            200,
            json={
                "id": "p9-natural-planner-mock",
                "object": "chat.completion",
                "created": 0,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": '{"intents":["pos_ordinary_receipt"],"order":["g1"]}',
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 66, "completion_tokens": 17, "total_tokens": 83},
            },
        )

    def mock_client(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        assert kwargs["event_hooks"].get("request")
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs)

    async def reject_separate_intent(*args, **kwargs):
        pytest.fail("Natural understanding must share the single durable Planner call")

    monkeypatch.setattr(drycleaning_planner, "AsyncClient", mock_client)
    monkeypatch.setattr(drycleaning_routes, "interpret", reject_separate_intent)
    ambiguous = client.post(
        path + "/ask",
        json={"question": "九月份实际收入多少?"},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert ambiguous.status_code == 422, ambiguous.text
    assert "run_id" not in ambiguous.json()
    error = ambiguous.json()["error"]
    assert error["code"] == "P9_METRIC_AMBIGUOUS"
    assert {choice["label"] for choice in error["choices"]} == {
        "实收列合计",
        "普通订单实收",
        "实收列减退款列",
    }
    for choice in error["choices"]:
        assert _window(choice["question"]) in {(None, 9), (2026, 9)}
    private = client.post(
        path + "/ask",
        json={"question": question + "只看会员张三，不含500元订单"},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert 400 <= private.status_code < 500
    assert "run_id" not in private.json()
    assert sent == []

    payload = {"question": question, "use_deepseek": True}
    key = {"Idempotency-Key": uuid4().hex}
    accepted = client.post(path + "/ask", json=payload, headers=key)
    assert accepted.status_code == 200, accepted.text
    assert sent == []
    run_id = accepted.json()["run_id"]
    assert run_async(execute_one(settings, app.state.store, run_id))
    task = f"/api/v1/tasks/{run_id}"
    report = client.get(task + "/report")
    assert report.status_code == 200, report.text
    assert report.json()["execution_status"] == "succeeded"
    assert report.json()["business_completion"]["status"] == "completed"
    (fact,) = report.json()["facts"]
    assert fact["request"]["metric_id"] == "pos_ordinary_receipt"
    assert Decimal(fact["value"]["value"]) == Decimal("947.23")
    assert fact["source_sha256"] == pin["source_sha256"]
    assert "SYN-P9-ACCOUNT-KEEP-LOCAL" not in report.text

    scope = DatasetScope(
        bindings=[DatasetBinding(dataset_id=pin["dataset_id"], version=pin["version"])]
    )

    async def verify_local_evidence():
        async with metric_session(settings, scope) as mcp:
            evidence = await mcp.evidence(pin["dataset_id"], fact["evidence_id"])
            verified = await mcp.verification(pin["dataset_id"], fact["verification_id"])
            assert digest(evidence) == fact["evidence_sha256"]
            assert digest(verified) == fact["verification_sha256"]
            assert evidence.source_sha256 == pin["source_sha256"]
            assert evidence.request.window.start.isoformat() == "2026-11-01"
            assert evidence.request.window.end_exclusive.isoformat() == "2026-12-01"
            assert verified.verdict == "verified"
            assert [(layer.layer, layer.status) for layer in verified.checks] == [
                (layer, "passed") for layer in LAYERS
            ]

    run_async(verify_local_evidence())
    trace = client.get(task + "/trace")
    assert trace.status_code == 200, trace.text
    assert trace.json()["usage_source"] == "provider"
    assert {"planner", "worker", "verifier"} <= {
        route["node"] for route in trace.json()["routes"] if "node" in route
    }
    (call,) = [call for call in trace.json()["calls"] if call.get("model_call")]
    assert (call["provider_id"], call["model_id"]) == ("deepseek", "deepseek-flash")
    assert (call["input_tokens"], call["output_tokens"]) == (66, 17)
    assert client.post(path + "/ask", json=payload, headers=key).json() == accepted.json()
    assert not run_async(execute_one(settings, app.state.store, run_id))
    assert len(sent) == 1


def _assert_private_comparison(api, monkeypatch, *, include_recharge):
    from datapilot.operations.drycleaning_natural import project

    client, app, settings = api
    monkeypatch.setenv("DATAPILOT_P9_DEEPSEEK_PLANNER", "1")
    monkeypatch.setenv("DATAPILOT_P9_DEEPSEEK_API_KEY", "mock-only-p9-comparison-key")
    path, pin = _adopt_planner_fixture(
        client,
        coverage_start="2026-09-01",
        extra_rows=(
            [
                "2026-09-03",
                "SYN-SEP",
                "普通订单",
                "微信",
                "SYN-PRIVATE",
                251.02,
                251.02,
                0,
                0,
                0,
                "",
                "",
            ],
            ["2026-09-14", "SYN-SEP", "退款", "原路退回", "", 0, 0, 0, 0, 7.11, "", ""],
            [
                "2026-09-15",
                "SYN-TOPUP-SEP",
                "充值",
                "现金",
                "SYN-PRIVATE",
                0,
                21.03,
                21.03,
                0,
                0,
                "",
                "",
            ],
            ["2026-10-09", "SYN-OCT", "普通订单", "现金", "", 509.13, 509.13, 0, 0, 0, "", ""],
            ["2026-10-12", "SYN-SEP", "退款", "原路退回", "", 0, 0, 0, 0, 16.22, "", ""],
            [
                "2026-10-12",
                "SYN-TOPUP",
                "充值",
                "现金",
                "SYN-PRIVATE",
                0,
                39.07,
                39.07,
                0,
                0,
                "",
                "",
            ],
        ),
    )
    question = "对比九月份和十月份，普通订单实际上收了多少钱，以及退款总额"
    intents = ("pos_ordinary_receipt", "pos_refund_total")
    measures = "普通订单实收、退款"
    if include_recharge:
        question += "，以及会员充值金额"
        intents += ("pos_member_recharge",)
        measures += "、会员充值"
    projection = project(question)
    assert projection.period_questions == ("九月份" + measures, "十月份" + measures)
    assert projection.intents == intents
    assert projection.cues.count("<期间>") == 2
    slots = [f"g{i}" for i in range(1, len(intents) * 2 + 1)]
    sent = []

    async def respond(request):
        assert request.method == "POST"
        assert request.url == httpx.URL("https://api.deepseek.com/chat/completions")
        body = json.loads(request.content)
        assert body == drycleaning_planner.expected_body(len(slots), cues=projection.cues)
        assert json.loads(body["messages"][1]["content"]) == {
            "slots": slots,
            "cues": list(projection.cues),
        }
        assert not any(
            marker in request.content.decode()
            for marker in (
                question,
                "九月",
                "十月",
                "2026-",
                "SYN-SEP",
                "SYN-OCT",
                "SYN-PRIVATE",
                "synthetic-p9-private-marker.xlsx",
                "251.02",
                "509.13",
                "7.11",
                "16.22",
                "21.03",
                "39.07",
                pin["dataset_id"],
                pin["source_sha256"],
            )
        )
        sent.append(body)
        return httpx.Response(
            200,
            json={
                "id": "p9-comparison-planner-mock",
                "object": "chat.completion",
                "created": 0,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {
                            "role": "assistant",
                            "content": json.dumps(
                                {
                                    "intents": list(reversed(intents)),
                                    "order": list(reversed(slots)),
                                }
                            ),
                        },
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 81, "completion_tokens": 22, "total_tokens": 103},
            },
        )

    def mock_client(**kwargs):
        assert kwargs["follow_redirects"] is False and kwargs["trust_env"] is False
        assert kwargs["event_hooks"].get("request")
        return httpx.AsyncClient(transport=httpx.MockTransport(respond), **kwargs)

    async def reject_separate_intent(*args, **kwargs):
        pytest.fail("Comparison must share the single durable Planner call")

    monkeypatch.setattr(drycleaning_planner, "AsyncClient", mock_client)
    monkeypatch.setattr(drycleaning_routes, "interpret", reject_separate_intent)
    for rejected in (
        question + "，只看会员张三，不含500元订单",
        question + "，涨了百分之多少",
        question.replace("十月份", "9月"),
    ):
        result = client.post(
            path + "/ask",
            json={"question": rejected, "use_deepseek": True},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert 400 <= result.status_code < 500
        assert "run_id" not in result.json()
    if include_recharge:
        over_limit = client.post(
            path + "/ask",
            json={"question": question + "，以及订单金额"},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert 400 <= over_limit.status_code < 500
        assert over_limit.json()["error"]["code"] == "P9_GOAL_LIMIT"
        assert "run_id" not in over_limit.json()
    assert sent == []

    payload = {"question": question, "use_deepseek": True}
    key = {"Idempotency-Key": uuid4().hex}
    accepted = client.post(path + "/ask", json=payload, headers=key)
    assert accepted.status_code == 200, accepted.text
    assert sent == []
    run_id = accepted.json()["run_id"]
    assert run_async(execute_one(settings, app.state.store, run_id))
    task = f"/api/v1/tasks/{run_id}"
    report = client.get(task + "/report")
    assert report.status_code == 200, report.text
    assert report.json()["execution_status"] == "succeeded"
    assert report.json()["business_completion"]["status"] == "completed"
    facts = report.json()["facts"]
    assert len(facts) == len(slots)
    expected = {
        ("pos_ordinary_receipt", "2026-09-01", "2026-10-01"): Decimal("251.02"),
        ("pos_refund_total", "2026-09-01", "2026-10-01"): Decimal("7.11"),
        ("pos_ordinary_receipt", "2026-10-01", "2026-11-01"): Decimal("509.13"),
        ("pos_refund_total", "2026-10-01", "2026-11-01"): Decimal("16.22"),
    }
    if include_recharge:
        expected.update(
            {
                ("pos_member_recharge", "2026-09-01", "2026-10-01"): Decimal("21.03"),
                ("pos_member_recharge", "2026-10-01", "2026-11-01"): Decimal("39.07"),
            }
        )
    assert {
        (
            f["request"]["metric_id"],
            f["request"]["window"]["start"],
            f["request"]["window"]["end_exclusive"],
        ): Decimal(f["value"]["value"])
        for f in facts
    } == expected
    assert "SYN-PRIVATE" not in report.text and "SYN-SEP" not in report.text

    scope = DatasetScope(
        bindings=[DatasetBinding(dataset_id=pin["dataset_id"], version=pin["version"])]
    )

    async def verify_local_evidence():
        async with metric_session(settings, scope) as mcp:
            for fact in facts:
                evidence = await mcp.evidence(pin["dataset_id"], fact["evidence_id"])
                verified = await mcp.verification(pin["dataset_id"], fact["verification_id"])
                assert evidence.source_sha256 == fact["source_sha256"] == pin["source_sha256"]
                assert evidence.request.model_dump(mode="json") == fact["request"]
                assert digest(evidence) == fact["evidence_sha256"]
                assert digest(verified) == fact["verification_sha256"]
                assert verified.verdict == "verified"
                assert [(layer.layer, layer.status) for layer in verified.checks] == [
                    (layer, "passed") for layer in LAYERS
                ]

    run_async(verify_local_evidence())
    trace = client.get(task + "/trace")
    assert trace.status_code == 200, trace.text
    assert {"planner", "worker", "verifier"} <= {
        route["node"] for route in trace.json()["routes"] if "node" in route
    }
    (call,) = [call for call in trace.json()["calls"] if call.get("model_call")]
    assert (call["provider_id"], call["model_id"]) == ("deepseek", "deepseek-flash")
    assert (call["input_tokens"], call["output_tokens"]) == (81, 22)
    assert client.post(path + "/ask", json=payload, headers=key).json() == accepted.json()
    assert not run_async(execute_one(settings, app.state.store, run_id))
    _revoke_grant(app.state.store, pin["dataset_id"])
    assert client.get(task + "/report").status_code == 403
    assert len(sent) == 1


def test_pos_natural_comparison_uses_one_private_plan_for_four_local_facts(api, monkeypatch):
    _assert_private_comparison(api, monkeypatch, include_recharge=False)


def test_pos_natural_comparison_accepts_six_goals_and_refuses_eight(api, monkeypatch):
    _assert_private_comparison(api, monkeypatch, include_recharge=True)
