"""Record which frozen allowed proposals cross the local SDK and Journal boundaries."""

import json
from hashlib import sha256
from types import SimpleNamespace
from uuid import uuid4

import httpx
import pytest
from test_billing_agent_next import CASES, selected_month

from datapilot.web import billing_assist
from datapilot.web.billing_cues import GOAL_MENU_METRICS, GoalMenu, goal_menu_request

pytestmark = pytest.mark.integration


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "case", [case for case in CASES if case["kind"] == "choice"], ids=lambda case: case["id"]
)
async def test_frozen_choice_over_local_http_mock(portable_pg, case, monkeypatch):
    intent = goal_menu_request(case["question"], selected_month(case))
    assert intent is not None
    # This fixture assumes the host has approved the full topic catalog. The Web
    # integration tests separately exercise source-review and month-coverage checks.
    menu = GoalMenu(intent, GOAL_MENU_METRICS[intent.topic])
    sent = []

    def respond(request):
        assert str(request.url) == "https://api.deepseek.com/chat/completions"
        raw = request.content.decode()
        body = json.loads(raw)
        system, user = body["messages"]
        assert system["content"] == billing_assist.GOAL_MENU_SYSTEM
        assert json.loads(user["content"]) == {
            "cues": list(menu.cues),
            "month_slot": "selected",
            "allowed_metrics": list(menu.metrics),
        }
        assert case["question"] not in raw and case["month"] not in raw
        assert case["month"].split("-")[0] not in user["content"]
        sent.append(1)
        proposal = {"action": "propose", "metrics": case["goals"], "month_slot": "selected"}
        return httpx.Response(
            200,
            json={
                "id": "synthetic-menu-completion",
                "object": "chat.completion",
                "created": 0,
                "model": billing_assist.MODEL,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": json.dumps(proposal)},
                        "finish_reason": "stop",
                    }
                ],
                "usage": {"prompt_tokens": 180, "completion_tokens": 20, "total_tokens": 200},
            },
        )

    monkeypatch.setenv(billing_assist.KEY_ENV, "synthetic-menu-test-key")
    monkeypatch.setattr(billing_assist, "_upstream", lambda: httpx.MockTransport(respond))
    host = SimpleNamespace(
        settings=portable_pg,
        policy=SimpleNamespace(
            billing_intent_assist=True,
            owner="billing-menu-mock-" + uuid4().hex,
            ttl_seconds=3600,
        ),
        admission=SimpleNamespace(enabled=False),
    )
    result = await billing_assist.interpret(
        host,
        menu,
        conversation=str(uuid4()),
        key=uuid4().hex,
        request_hash=sha256(case["question"].encode()).hexdigest(),
        grant_hash="0" * 64,
        authorize=lambda: None,
    )
    assert sent == [1] and result.issue is None
    assert set(result.metrics) == set(case["goals"])
