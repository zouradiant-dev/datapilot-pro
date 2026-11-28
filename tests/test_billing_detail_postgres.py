"""Real PG/MCP and Web approvals with a mocked outbound DeepSeek request."""

import json
from uuid import uuid4

import httpx
import pytest
from test_billing_detail import QUESTION
from test_billing_intent_postgres import session
from test_billing_reconciliation_postgres import revoke_billing_grant
from test_billing_refund_postgres import adopt_ledgers
from test_chat_postgres import conversation, launch, message, request

from datapilot.persistence.session import run_async
from datapilot.web import billing_assist, billing_detail
from datapilot.web.config import HostPolicy
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration


def test_billing_compound_assist_reviews_and_reads_pinned_refunds(
    portable_pg, tmp_path, monkeypatch
):
    policy = HostPolicy(
        owner="billing-details-" + uuid4().hex[:12],
        data_dir=tmp_path,
        api_host="testserver",
        ui_origin="http://localhost:8501",
        secret=uuid4().hex,
        billing_intent_assist=True,
    )
    monkeypatch.setenv(billing_assist.KEY_ENV, "synthetic-test-only")
    calls = []

    def respond(http_request):
        assert str(http_request.url) == "https://api.deepseek.com/chat/completions"
        body = json.loads(http_request.content)
        assert body["messages"][0]["content"] == billing_assist.REFUND_DETAIL_SYSTEM
        prompt = json.loads(body["messages"][1]["content"])
        assert set(prompt) == {"cues", "month_slot"} and prompt["month_slot"] == "selected"
        assert "列出退款期内与上一付款期对应的成功退款" in prompt["cues"]
        assert all(
            value not in http_request.content.decode()
            for value in (QUESTION, "2025", "USD", "REF-MAY", "PAY-APR", "30.00", "INV-APR")
        )
        calls.append(prompt)
        reply = {
            "action": "propose",
            "metrics": ["billing_collected", "billing_refunded"],
            "month_slot": "selected",
            "detail": "unknown_detail" if len(calls) == 1 else "prior_payment_month_refunds",
        }
        return httpx.Response(
            200,
            json={
                "id": "local-billing-detail-mock",
                "object": "chat.completion",
                "created": 0,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(reply)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230},
            },
        )

    monkeypatch.setattr(billing_assist, "_upstream", lambda: httpx.MockTransport(respond))
    with session(policy, portable_pg) as (client, app):
        pair, hashes = adopt_ledgers(client, tmp_path, "USD")
        cid = conversation(client)
        selection = {"billing_pair": pair, "billing_intent_assist": True}
        mismatch = message(client, cid, QUESTION.replace("美元", "人民币"), selection)
        assert mismatch["draft"]["request"] is None and not calls
        invalid = message(client, cid, QUESTION, selection)
        assert invalid["draft"]["request"] is None and len(calls) == 1
        key = uuid4().hex
        candidate = message(client, cid, QUESTION, selection, key=key)
        assert candidate["draft"]["billing_intent_assisted"] and len(calls) == 2
        settled = message(client, cid, QUESTION, selection, key=key)
        assert settled["message_id"] == candidate["message_id"] and len(calls) == 2
        goal = candidate["draft"]["request"]["billing_refund_detail"]
        assert goal["refund_window"]["start"] == "2025-05-01"
        assert goal["payment_window"]["start"] == "2025-04-01"
        run_id = launch(client, cid, candidate["message_id"])["run_id"]
        path = f"/api/v1/tasks/{run_id}"
        details_url = path + "/billing-refund-detail"
        assert run_async(execute_one(portable_pg, app.state.store, run_id))
        review = client.get(path + "/review")
        assert review.status_code == 200, review.text
        assert review.json()["request"]["billing_refund_detail"] == goal
        assert client.get(details_url).status_code != 200
        request(client, f"/tasks/{run_id}/approve", {"confirmed": True})
        assert run_async(execute_one(portable_pg, app.state.store, run_id))
        report = client.get(path + "/report")
        assert report.status_code == 200 and report.json()["billing_refund_detail"] == goal
        assert report.json()["billing_net"]["value"] == "155.00"
        result = client.get(details_url)
        assert result.status_code == 200, result.text
        detail = result.json()
        assert detail["status"] == "complete"
        assert [
            (row["refund_id"], row["payment_id"], row["amount"]) for row in detail["links"]
        ] == [
            ("REF-MAY1", "PAY-APR", "30.00"),
            ("REF-MAY2", "PAY-APR", "15.00"),
        ]
        assert {row["source_sha256"] for row in detail["sources"]} == set(hashes.values())
        assert len(calls) == 2

        original = billing_detail.reconcile_month

        async def revoke_after_lookup(*args, **kwargs):
            result = await original(*args, **kwargs)
            revoke_billing_grant(app, pair["refunds"]["dataset_id"])
            return result

        monkeypatch.setattr(billing_detail, "reconcile_month", revoke_after_lookup)
        denied = client.get(details_url)
        assert denied.status_code == 403 and "REF-MAY" not in denied.text
        assert len(calls) == 2
