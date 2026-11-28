"""Check the bounded model reply and keep single-invoice questions local."""

import json
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from langchain_core.messages import AIMessage, HumanMessage
from pydantic import SecretStr

from datapilot.config import Settings
from datapilot.llm.provider import create_chat_model
from datapilot.web.billing_assist import (
    BASE_URL,
    CLARIFY,
    MODEL,
    UNAVAILABLE,
    _ScopedTransport,
    _verify_request,
    enabled,
    response_issue,
)
from datapilot.web.billing_trace import TraceRequest
from datapilot.web.config import HostPolicy

METRICS = ("billing_valid_invoiced", "billing_collected")


def propose(metrics=METRICS, month_slot="selected"):
    return json.dumps({"action": "propose", "metrics": metrics, "month_slot": month_slot})


@pytest.mark.parametrize(
    "content",
    [
        propose(METRICS[:1]),
        propose((*METRICS, "billing_void_invoiced")),
        propose((*METRICS, METRICS[0])),
        propose(month_slot="2025-06"),
        propose([123]),
        '{"action":"clarify","action":"propose","metrics":[],"month_slot":"selected"}',
        '{"action":"clarify","question":"arbitrary model text"}',
        "plain text",
    ],
)
def test_reply_cannot_add_or_remove_business_scope(content):
    message = AIMessage(content=content, response_metadata={"finish_reason": "stop"})
    assert response_issue(message, METRICS) == UNAVAILABLE


def test_only_complete_non_tool_replies_can_form_a_draft():
    def response(content, finish="stop", **kwargs):
        return AIMessage(content=content, response_metadata={"finish_reason": finish}, **kwargs)

    assert response_issue(response(propose(METRICS[::-1])), METRICS) is None
    assert response_issue(response('{"action":"clarify"}'), METRICS) == CLARIFY
    assert response_issue(response(propose(), "length"), METRICS) == UNAVAILABLE
    tool = {"id": "synthetic", "name": "unapproved", "args": {}}
    assert response_issue(response(propose(), tool_calls=[tool]), METRICS) == UNAVAILABLE


def test_host_opt_in_requires_own_configuration(monkeypatch):
    from datapilot.web.billing_assist import KEY_ENV

    host = SimpleNamespace(
        policy=SimpleNamespace(billing_intent_assist=True),
        settings=SimpleNamespace(runtime_database_url=True),
        admission=SimpleNamespace(enabled=False),
    )
    monkeypatch.delenv(KEY_ENV, raising=False)
    assert not enabled(host)
    monkeypatch.setenv(KEY_ENV, "synthetic-key")
    assert enabled(host)
    host.policy.billing_intent_assist = False
    assert not enabled(host)
    host.policy.billing_intent_assist = True
    host.admission.enabled = True
    assert not enabled(host)


def test_default_billing_requires_metering_and_local_execution(monkeypatch, tmp_path):
    from datapilot.web.billing_assist import KEY_ENV

    policy = {
        "secret": "synthetic-local-host",
        "data_dir": tmp_path,
        "billing_intent_assist": True,
        "billing_intent_default": True,
    }
    with pytest.raises(ValueError, match="metered local host"):
        HostPolicy(**policy)
    policy["billing_intent_daily_calls"] = 20
    with pytest.raises(ValueError, match="24-hour retention"):
        HostPolicy(**policy, ttl_seconds=3600)
    with pytest.raises(ValueError, match="telemetry off"):
        HostPolicy(**policy, telemetry="on")
    monkeypatch.setenv(KEY_ENV, "synthetic-key")
    host = SimpleNamespace(
        policy=HostPolicy(**policy),
        settings=SimpleNamespace(runtime_database_url=True, llm_mode="fake"),
        admission=SimpleNamespace(enabled=False),
    )
    assert enabled(host)
    host.settings.llm_mode = "live"
    assert not enabled(host)


async def test_only_deepseek_headers_cross_the_sdk_request_boundary(monkeypatch):
    for key, value in {
        "OPENAI_ORG_ID": "synthetic-org",
        "OPENAI_PROJECT_ID": "synthetic-project",
        "OPENAI_CUSTOM_HEADERS": "X-Custom: synthetic-value\nAuthorization: Bearer other-key",
    }.items():
        monkeypatch.setenv(key, value)
    expected = {
        "messages": [{"role": "user", "content": "测试线索"}],
        "model": MODEL,
        "max_tokens": 160,
        "stream": False,
        "temperature": 0,
        "thinking": {"type": "disabled"},
    }

    def verify(request):
        assert request.headers["OPENAI-ORGANIZATION"] == "synthetic-org"
        assert request.headers["X-Custom"] == "synthetic-value"
        return _verify_request(request, expected, "dedicated-synthetic-key")

    def respond(request):
        assert dict(request.headers) == {
            "host": "api.deepseek.com",
            "content-type": "application/json",
            "content-length": str(len(request.content)),
            "authorization": "Bearer dedicated-synthetic-key",
        }
        return httpx.Response(
            200,
            json={
                "id": "mock-reply",
                "object": "chat.completion",
                "created": 0,
                "model": MODEL,
                "choices": [
                    {
                        "index": 0,
                        "message": {"role": "assistant", "content": "{}"},
                        "finish_reason": "stop",
                    }
                ],
            },
        )

    settings = Settings(
        _env_file=None,
        llm_mode="live",
        model_provider="deepseek",
        model=MODEL,
        base_url=BASE_URL,
        api_key=SecretStr("dedicated-synthetic-key"),
        max_output_tokens=160,
    )
    async with httpx.AsyncClient(
        trust_env=False, transport=_ScopedTransport(httpx.MockTransport(respond), verify)
    ) as client:
        reply = await create_chat_model(settings, http_async_client=client).ainvoke(
            [HumanMessage(content="测试线索")]
        )
    assert reply.content == "{}"


def test_frozen_invoice_questions_use_only_a_local_id():
    gold = json.loads(
        (Path(__file__).parent / "fixtures" / "billing_intent_cases.json").read_text(
            encoding="utf-8"
        )
    )
    pin = {
        "dataset_id": "00000000-0000-0000-0000-000000000042",
        "dataset_version": 1,
        "semantic_version": 1,
    }
    pair = {"invoices": pin, "payments": pin, "reviewed_same_ledger": True}
    cases = [case for case in gold["cases"] if case["outcome"] == "local_trace"]
    assert [
        TraceRequest.model_validate({"billing_pair": pair, "question": case["question"]}).target()
        for case in cases
    ] == [("INV-SYN-0042", None), ("INV-SYN-0199", None)]
