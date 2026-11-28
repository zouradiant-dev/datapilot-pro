import json

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.llm import drycleaning_planner as provider
from datapilot.reporting.opaque_planner import (
    MODEL,
    NATURAL_POLICY,
    POLICY,
    model_messages,
    ordered_menu,
)


@pytest.mark.asyncio
async def test_native_sdk_sends_only_anonymous_planner_slots(monkeypatch):
    requests = []

    def complete(request):
        requests.append(request)
        return httpx.Response(
            200,
            json={
                "id": "chatcmpl-mock",
                "object": "chat.completion",
                "created": 1,
                "model": MODEL,
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": '{"order":["g2","g1"]}'},
                    }
                ],
                "usage": {"prompt_tokens": 55, "completion_tokens": 13, "total_tokens": 68},
            },
        )

    def client(**kwargs):
        assert kwargs["trust_env"] is False and kwargs["follow_redirects"] is False
        return httpx.AsyncClient(transport=httpx.MockTransport(complete), **kwargs)

    monkeypatch.setattr(provider, "AsyncClient", client)
    monkeypatch.setenv(provider.ENABLED_ENV, "1")
    monkeypatch.setenv(provider.KEY_ENV, "synthetic-api-key")
    settings = provider.planner_settings(
        Settings(llm_mode="fake", _env_file=None), {"planner_policy": POLICY}
    )
    async with provider.planner_transport(settings, 2) as transport:
        with pytest.raises(AgentFailure) as error:
            await transport.respond([HumanMessage(content="unapproved local question")], [])
        assert error.value.error.code == "P9_PLANNER_EGRESS"
        with pytest.raises(AgentFailure) as error:
            await transport.client.post(
                provider.BASE_URL + "/chat/completions",
                json={**provider.expected_body(2), "metadata": {"local": "private evidence"}},
            )
        assert error.value.error.code == "P9_PLANNER_EGRESS"
        assert requests == []
        reply = await transport.respond(model_messages(2), [])
    assert len(requests) == 1
    assert json.loads(requests[0].content) == provider.expected_body(2)
    assert ordered_menu(["private-goal-oct", "private-goal-nov"], reply) == [
        "private-goal-nov",
        "private-goal-oct",
    ]
    assert "api_key" not in settings.execution_policy()
    monkeypatch.delenv(provider.KEY_ENV)
    assert (
        provider.planner_settings(
            Settings(llm_mode="fake", _env_file=None), {"planner_policy": POLICY}
        ).execution_policy()
        == settings.execution_policy()
    )


@pytest.mark.parametrize(
    ("content", "model", "usage", "error_code"),
    [
        ('{"order":["g1","g1"]}', MODEL, (5, 3, 8), "PLAN_COVERAGE"),
        ('{"order":["g1","g3"]}', MODEL, (5, 3, 8), "PLAN_COVERAGE"),
        ('{"order":["g1","g2"],"instruction":"untrusted"}', MODEL, (5, 3, 8), "PLAN_INVALID"),
        ('{"order":["g1","g2"]}', "other-model", (5, 3, 8), "MODEL_ROUTE_RESPONSE"),
        ('{"order":["g1","g2"]}', MODEL, None, "P9_PLANNER_USAGE"),
        ('{"order":["g1","g2"]}', MODEL, (5, 3, 7), "P9_PLANNER_USAGE"),
    ],
)
def test_private_planner_refuses_unapproved_order_model_or_usage(content, model, usage, error_code):
    reply = AIMessage(
        content=content,
        response_metadata={"model_name": model},
        usage_metadata=dict(
            zip(("input_tokens", "output_tokens", "total_tokens"), usage, strict=True)
        )
        if usage
        else None,
    )
    with pytest.raises(AgentFailure) as error:
        ordered_menu(["one", "two"], reply)
    assert error.value.error.code == error_code


def test_natural_planner_refuses_a_different_metric_and_unknown_cues():
    with pytest.raises(AgentFailure, match="allowlist"):
        provider.expected_body(1, ("<期间>", "local amount 947.23"))
    cues = ("<期间>", "普通订单实际上收了多少钱")
    expected = provider.expected_body(1, cues)
    assert json.loads(expected["messages"][1]["content"]) == {"slots": ["g1"], "cues": list(cues)}
    reply = AIMessage(
        content='{"intents":["pos_order_amount"],"order":["g1"]}',
        response_metadata={"model_name": MODEL},
        usage_metadata={"input_tokens": 17, "output_tokens": 8, "total_tokens": 25},
    )
    with pytest.raises(AgentFailure) as error:
        ordered_menu(["approved-goal"], reply, intents=["pos_ordinary_receipt"])
    assert error.value.error.code == "P9_PLANNER_INTENT"
    local = Settings(llm_mode="fake", _env_file=None)
    assert provider.planner_settings(
        local, {"planner_policy": NATURAL_POLICY}
    ).execution_policy() == (
        provider.planner_settings(local, {"planner_policy": POLICY}).execution_policy()
    )
