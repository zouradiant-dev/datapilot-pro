"""Model-selected billing goals through the ordinary Web review and P3 path."""

import json
from uuid import uuid4

import httpx
import pytest
from test_billing_intent_postgres import session
from test_billing_reconciliation_postgres import billing_pair
from test_chat_postgres import conversation, launch, message, request

from datapilot.persistence.session import run_async
from datapilot.web import billing_assist
from datapilot.web.config import HostPolicy
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration


def test_metered_goal_menu_requires_review_and_reuses_only_approved_context(
    portable_pg, tmp_path, monkeypatch
):
    policy = HostPolicy(
        owner="billing-goal-menu-" + uuid4().hex[:12],
        data_dir=tmp_path,
        api_host="testserver",
        ui_origin="http://localhost:8501",
        secret=uuid4().hex,
        billing_intent_assist=True,
    )
    monkeypatch.setenv(billing_assist.KEY_ENV, "synthetic-only-billing-key")
    calls = []

    def respond(req):
        assert str(req.url) == "https://api.deepseek.com/chat/completions"
        wire = json.loads(req.content)
        assert wire["messages"][0]["content"] == billing_assist.GOAL_MENU_SYSTEM
        prompt = json.loads(wire["messages"][1]["content"])
        assert set(prompt) == {"cues", "month_slot", "allowed_metrics"}
        assert prompt["month_slot"] == "selected"
        assert not any(
            literal in wire["messages"][1]["content"]
            for literal in ("2025", "看看", "150.00", "1073.00", "INV-", "XXX")
        )
        calls.append(prompt)
        if len(calls) == 1:
            assert prompt["allowed_metrics"] == ["billing_collected", "billing_valid_invoiced"]
            goals = ["billing_collected"]
        else:
            assert prompt["allowed_metrics"] == [
                "billing_retry_invoices",
                "billing_multiple_success_invoices",
            ]
            goals = ["billing_multiple_success_invoices"]
        choice = {"action": "propose", "metrics": goals, "month_slot": "selected"}
        return httpx.Response(
            200,
            json={
                "id": "local-billing-goal-menu",
                "object": "chat.completion",
                "created": 0,
                "model": "deepseek-flash",
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(choice)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 200, "completion_tokens": 30, "total_tokens": 230},
            },
        )

    monkeypatch.setattr(billing_assist, "_upstream", lambda: httpx.MockTransport(respond))
    with session(policy, portable_pg) as (client, app):
        pair, _ = billing_pair(client)
        cid = conversation(client)
        assisted = {"billing_pair": pair, "billing_intent_assist": True}
        text = "看看2025年5月的回款情况，推荐几个关键指标"
        aliased = "同月的付款稳定性呢？"
        no_anchor = message(client, cid, aliased, assisted)
        assert no_anchor["draft"]["request"] is None and not calls
        wrong_unit = message(client, cid, text.replace("回款", "美元回款"), assisted)
        assert wrong_unit["draft"]["request"] is None and not calls

        local = message(client, cid, text, {"billing_pair": pair})
        assert local["draft"]["request"] is None and not calls
        assert local["draft"]["billing_clarification"]["kind"] == "choose_measures"
        assert local["draft"]["billing_clarification"]["window_month"] == "2025-05"

        key = uuid4().hex
        result = message(client, cid, text, assisted, key=key)
        assert result["draft"]["billing_intent_assisted"] and len(calls) == 1
        assert result["run_id"] is None
        assert [m["metric_id"] for m in result["draft"]["request"]["metrics"]] == [
            "billing_collected"
        ]
        assert message(client, cid, text, assisted, key=key) == result and len(calls) == 1
        pending = message(client, cid, aliased, assisted)
        assert pending["draft"]["request"] is None and len(calls) == 1
        path = f"/api/v1/conversations/{cid}/messages/{result['message_id']}/launch"
        assert client.post(path, json={"confirmed": False}).status_code == 403

        run_id = launch(client, cid, result["message_id"])["run_id"]
        assert run_async(execute_one(portable_pg, app.state.store, run_id))
        task = client.get(f"/api/v1/tasks/{run_id}")
        assert task.status_code == 200 and task.json()["status"] == "awaiting_review", task.text

        next_draft = message(client, cid, aliased, assisted)
        assert next_draft["draft"]["billing_intent_assisted"] and len(calls) == 2
        (goal,) = next_draft["draft"]["request"]["metrics"]
        assert goal["metric_id"] == "billing_multiple_success_invoices"
        assert goal["window"] == {"start": "2025-05-01", "end_exclusive": "2025-06-01"}
        assert launch(client, cid, next_draft["message_id"])["accepted"]

        request(client, f"/tasks/{run_id}/approve", {"confirmed": True})
        assert run_async(execute_one(portable_pg, app.state.store, run_id))
        result = client.get(f"/api/v1/tasks/{run_id}/report")
        assert result.status_code == 200, result.text
        (fact,) = result.json()["facts"]
        assert fact["request"]["metric_id"] == "billing_collected"
        assert fact["value"]["value"] == "1073.00" and fact["verification_id"]
        assert len(calls) == 2
