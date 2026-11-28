"""Optional billing interpretation via real HTTP encoding + Mock, PG, MCP and Durable."""

import json
import os
from contextlib import contextmanager
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import UUID, uuid4, uuid5

import httpx
import pytest
from fastapi.testclient import TestClient
from test_billing_reconciliation_postgres import INVOICES, PAYMENTS, billing_pair
from test_chat_postgres import conversation, launch, request

from datapilot.contracts import AgentFailure
from datapilot.persistence.backend import Backend, execute
from datapilot.persistence.session import run_async
from datapilot.web import billing_assist, billing_cues
from datapilot.web.app import create_app
from datapilot.web.billing_trace import TraceRequest
from datapilot.web.config import HostPolicy
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration
ROOT = Path(__file__).resolve().parents[1]
CASES = ROOT / "tests/fixtures/billing_intent_cases.json"
PUBLIC_HASHES = (
    "5b7ca762921e440f08ab10c16053a680a15fbdd9d18531d0c6ae7c0b0ed89842",
    "adf83914969db3b5ebc155335483f4a970dda0dbad5225ecba5da3f1b9983f0e",
)
EXPECTED_CUES = {
    "票面金额合计",
    "有效发票",
    "按开票日期归月",
    "支付金额合计",
    "成功支付事件",
    "按付款日期归月",
    "询问开具票据的总金额",
}


def source_fixture():
    receipt = os.getenv("DATAPILOT_TEST_INTENT_RECEIPT")
    if not receipt:
        return INVOICES, PAYMENTS, ("2025-04-01", "2025-06-01"), (150, 1073)
    spec = json.loads(Path(receipt).with_name("inputs.json").read_bytes())
    invoice, payment = (Path(spec[key]).read_bytes() for key in ("invoices", "payments"))
    assert tuple(sha256(x).hexdigest() for x in (invoice, payment)) == PUBLIC_HASHES
    return invoice, payment, ("2023-01-01", "2026-01-01"), (52557, 57110)


@contextmanager
def session(policy, settings):
    app = create_app(policy=policy, settings=settings, dispatch=False)
    with TestClient(app) as client:
        client.headers["Origin"] = policy.ui_origin
        auth = client.post(
            "/api/v1/session", headers={"X-DataPilot-Host-Key": policy.secret.get_secret_value()}
        )
        assert auth.status_code == 200, auth.text
        client.headers["X-CSRF-Token"] = auth.json()["csrf_token"]
        yield client, app


@pytest.mark.parametrize(
    "case",
    json.loads(CASES.read_bytes())["cases"],
    ids=lambda case: case["id"],
)
async def test_frozen_billing_intent_over_http_mock(portable_pg, case, monkeypatch):
    calls = []
    outcome = case["outcome"]
    projected, issue = billing_cues.features(case["question"])

    def respond(http_request):
        body = json.loads(http_request.content)
        calls.append(body)
        system, user = body["messages"]
        assert system["role"] == "system" and user["role"] == "user"
        assert json.loads(user["content"]) == {
            "cues": list(projected.cues),
            "month_slot": "selected",
        }
        assert "select billing_valid_invoiced only when cues include 有效发票" in system["content"]
        assert "billing_void_invoiced only when cues include 已作废发票" in system["content"]
        assert (
            "Return both invoice totals only when both status cues are present."
            in system["content"]
        )
        if case["id"] in ("BILL-NL-02", "BILL-NL-06"):
            invoice_ids = {
                metric
                for cue, metric in {
                    "有效发票": "billing_valid_invoiced",
                    "已作废发票": "billing_void_invoiced",
                }.items()
                if cue in projected.cues
            }
            assert invoice_ids == set(case["metrics"])
        assert case["month"] not in user["content"] and case["question"] not in user["content"]
        answer = {"action": "propose", "metrics": case["metrics"], "month_slot": "selected"}
        if len(calls) == 2:
            # Replay the exact extra metric observed in Live for the void-only request.
            assert case["id"] == "BILL-NL-02"
            answer["metrics"] = ["billing_valid_invoiced", "billing_void_invoiced"]
        return httpx.Response(
            200,
            json={
                "id": "local-billing-regression",
                "object": "chat.completion",
                "created": 0,
                "model": billing_assist.MODEL,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(answer)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 200, "completion_tokens": 25, "total_tokens": 225},
            },
        )

    monkeypatch.setenv(billing_assist.KEY_ENV, "synthetic-regression-key")
    monkeypatch.setattr(billing_assist, "_upstream", lambda: httpx.MockTransport(respond))
    if outcome != "proposal":
        assert projected is None
        if outcome == "local_trace":
            pin = {"dataset_id": str(uuid4()), "dataset_version": 1, "semantic_version": 1}
            pair = {"invoices": pin, "payments": pin, "reviewed_same_ledger": True}
            trace = TraceRequest.model_validate(
                {"billing_pair": pair, "question": case["question"]}
            )
            assert (
                trace.target()[0]
                == {
                    "BILL-NL-08": "INV-SYN-0042",
                    "BILL-NL-09": "INV-SYN-0199",
                }[case["id"]]
            )
            assert issue == billing_cues.PRIVACY_ISSUE
        elif outcome == "clarify":
            assert issue in {billing_cues.AMBIGUOUS_ISSUE, billing_cues.MONTH_ISSUE}
        else:
            assert outcome == "unsupported"
            assert issue in {billing_cues.UNSUPPORTED_ISSUE, billing_cues.PRIVACY_ISSUE}
        assert not calls
        return

    assert issue is None
    assert list(projected.metrics) == case["metrics"]
    assert projected.window.start.strftime("%Y-%m") == case["month"]
    host = SimpleNamespace(
        settings=portable_pg,
        policy=SimpleNamespace(
            billing_intent_assist=True,
            owner="billing-mock-" + uuid4().hex,
            ttl_seconds=3600,
        ),
        admission=SimpleNamespace(enabled=False),
    )

    async def ask_mock():
        return await billing_assist.interpret(
            host,
            projected,
            conversation=str(uuid4()),
            key=uuid4().hex,
            request_hash=sha256(case["question"].encode()).hexdigest(),
            grant_hash="0" * 64,
            authorize=lambda: None,
        )

    assert await ask_mock() is None
    assert len(calls) == 1
    if case["id"] == "BILL-NL-02":
        assert await ask_mock() == billing_assist.UNAVAILABLE
        assert len(calls) == 2


def test_reviewed_billing_assist_survives_interrupted_message(portable_pg, monkeypatch, tmp_path):
    invoice, payment, coverage, amounts = source_fixture()
    gold = {row["id"]: row for row in json.loads(CASES.read_bytes())["cases"]}
    case = gold["BILL-NL-01"]
    question = case["question"]
    mock_calls = []
    wire_headers = []
    monkeypatch.setenv(billing_assist.KEY_ENV, "synthetic-test-only")
    monkeypatch.setenv("OPENAI_ORG_ID", "synthetic-org-keep-local")
    monkeypatch.setenv("OPENAI_PROJECT_ID", "synthetic-project-keep-local")
    monkeypatch.setenv("OPENAI_CUSTOM_HEADERS", "X-Test-Account: synthetic-account-keep-local")
    policy = HostPolicy(
        owner="intent-" + uuid4().hex[:12],
        data_dir=tmp_path,
        api_host="testserver",
        ui_origin="http://localhost:8501",
        secret=uuid4().hex,
        billing_intent_assist=True,
    )

    def respond(http_request):
        assert str(http_request.url) == "https://api.deepseek.com/chat/completions"
        assert dict(http_request.headers) == {
            "host": "api.deepseek.com",
            "content-type": "application/json",
            "content-length": str(len(http_request.content)),
            "authorization": "Bearer synthetic-test-only",
        }
        wire_headers.append(sorted(http_request.headers))
        body = json.loads(http_request.content)
        assert [m["role"] for m in body["messages"]] == ["system", "user"]
        prompt = json.loads(body["messages"][1]["content"])
        assert set(prompt) == {"cues", "month_slot"} and prompt["month_slot"] == "selected"
        assert len(prompt["cues"]) == len(EXPECTED_CUES) and set(prompt["cues"]) == EXPECTED_CUES
        assert body["messages"][0]["content"] == billing_assist.SYSTEM
        assert body["model"] == "deepseek-flash" and body["response_format"] == {
            "type": "json_object"
        }
        assert "tools" not in body and "stream_options" not in body
        wire = json.dumps(body, ensure_ascii=False)
        assert all(
            token not in wire
            for token in (
                question,
                "2025",
                "973",
                "INV0014684",
                "SPAY0015068",
                "billing-demo@example.invalid",
                pair["invoices"]["dataset_id"],
                pair["payments"]["dataset_id"],
                sha256(invoice).hexdigest(),
                sha256(payment).hexdigest(),
            )
        )
        mock_calls.append(prompt)
        answer = {
            "action": "propose",
            "metrics": list(reversed(case["metrics"])),
            "month_slot": "selected",
        }
        return httpx.Response(
            200,
            json={
                "id": "local-http-mock",
                "object": "chat.completion",
                "created": 0,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(answer)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 160, "completion_tokens": 22, "total_tokens": 182},
            },
        )

    monkeypatch.setattr(billing_assist, "_upstream", lambda: httpx.MockTransport(respond))
    key = uuid4().hex
    with session(policy, portable_pg) as (client, app):
        cid = conversation(client)
        pair, _ = billing_pair(client, invoice, payment, coverage=coverage)
        path = f"/api/v1/conversations/{cid}/messages"
        selection = {"billing_pair": pair, "billing_intent_assist": True}
        body = {"text": question, "selection": selection}
        private = client.post(
            path,
            json={"text": gold["BILL-NL-17"]["question"], "selection": selection},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert private.status_code == 200, private.text
        assert private.json()["draft"]["request"] is None and private.json()["run_id"] is None
        assert not mock_calls

        async def interrupt_before_message_commit(*args, **kwargs):
            assert len(mock_calls) == 1
            raise AgentFailure("WEB_BUSY", "Synthetic interruption before message persistence")

        monkeypatch.setattr(app.state.chat.product, "task_payload", interrupt_before_message_commit)
        interrupted = client.post(path, json=body, headers={"Idempotency-Key": key})
        assert (
            interrupted.status_code == 409 and interrupted.json()["error"]["code"] == "WEB_BUSY"
        ), interrupted.text
        assert [m["text"] for m in client.get(path).json()["messages"]] == [
            gold["BILL-NL-17"]["question"]
        ]
        assert len(mock_calls) == 1

    with session(policy, portable_pg) as (new, restarted):
        resumed = new.post(path, json=body, headers={"Idempotency-Key": key})
        assert resumed.status_code == 200, resumed.text
        message = resumed.json()
        draft = message["draft"]
        assert draft.get("billing_intent_assisted") is True, draft
        task = draft["request"]
        assert message["text"] == question and task["question"] != question
        assert task["billing_pair"] == pair and task["require_review"] is True
        assert set(item["metric_id"] for item in task["metrics"]) == set(case["metrics"])
        assert all(
            m["window"] == {"start": "2025-05-01", "end_exclusive": "2025-06-01"}
            for m in task["metrics"]
        )
        assert message["run_id"] is None
        again = new.post(path, json=body, headers={"Idempotency-Key": key})
        assert again.json() == message and len(mock_calls) == 1
        mid = message["message_id"]
        denied = new.post(
            path + f"/{mid}/launch",
            json={"confirmed": False},
            headers={"Idempotency-Key": uuid4().hex},
        )
        assert denied.status_code == 403
        run_id = launch(new, cid, mid)["run_id"]
        assert launch(new, cid, mid)["run_id"] == run_id
        assert run_async(execute_one(portable_pg, restarted.state.store, run_id))
        url = f"/api/v1/tasks/{run_id}"
        assert new.get(url).json()["status"] == "awaiting_review"
        request(new, f"/tasks/{run_id}/approve", {"confirmed": True})
        assert run_async(execute_one(portable_pg, restarted.state.store, run_id))
        report_response = new.get(url + "/report")
        assert report_response.status_code == 200, report_response.text
        report = report_response.json()
        assert report["business_completion"]["status"] == "completed"
        facts = {f["request"]["metric_id"]: f for f in report["facts"]}
        assert len(report["facts"]) == len(facts) == 2
        for metric, role, raw, expected in zip(
            ("billing_valid_invoiced", "billing_collected"),
            ("invoices", "payments"),
            (invoice, payment),
            amounts,
            strict=True,
        ):
            fact = facts[metric]
            assert fact["request"]["dataset_id"] == pair[role]["dataset_id"]
            assert fact["source_sha256"] == sha256(raw).hexdigest()
            assert (
                fact["value"]["unit"] == "来源单位" and Decimal(fact["value"]["value"]) == expected
            )
            assert (
                fact["evidence_id"] in report["markdown"]
                and fact["verification_id"] in report["markdown"]
            )
        trace = new.get(url + "/trace").json()["calls"]
        assert {item["p3_verification_id"] for item in trace if item["p3_verification_id"]} == {
            f["verification_id"] for f in facts.values()
        }
        assert not any(item["model_call"] for item in trace) and len(mock_calls) == 1
        intent_run = str(uuid5(UUID(cid), billing_assist.RUN_NAMESPACE + "/" + key))
        backend = Backend(
            portable_pg.runtime_database_url.get_secret_value(), intent_run, policy.owner
        )
        try:
            with backend.engine.connect() as conn:
                calls = (
                    execute(
                        conn,
                        "SELECT status,usage FROM execution.calls WHERE run_id=:r AND kind='model'",
                        r=intent_run,
                    )
                    .mappings()
                    .all()
                )
                assert len(calls) == 1 and calls[0]["status"] == "complete"
                usage = calls[0]["usage"]
                assert usage["input_tokens"] == 160 and usage["output_tokens"] == 22
        finally:
            backend.close()
        if output := os.getenv("DATAPILOT_TEST_INTENT_RECEIPT"):
            receipt = {
                "case": case["id"],
                "external_provider_requests": 0,
                "http_mock_requests": len(mock_calls),
                "private_question_requests": 0,
                "replay_additional_requests": 0,
                "intent_run": intent_run,
                "report_run": run_id,
                "journal_usage": usage,
                "transmitted_user_content": mock_calls[0],
                "transmitted_header_names": wire_headers[0],
                "completion": report["business_completion"]["status"],
                "facts": list(facts.values()),
            }
            Path(output).write_text(
                json.dumps(receipt, ensure_ascii=False, indent=2), encoding="utf-8"
            )
