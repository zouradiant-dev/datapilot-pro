"""Host-pinned DeepSeek Planner transport with a final HTTP egress check."""

import json
import os
from contextlib import asynccontextmanager

import httpx
from httpx import AsyncClient
from pydantic import SecretStr

from datapilot.contracts import AgentFailure
from datapilot.llm.provider import create_chat_model
from datapilot.orchestration.model import NativeTransport
from datapilot.reporting.opaque_planner import (
    MODEL,
    NATURAL_POLICY,
    POLICY,
    model_messages,
    wire_messages,
)

BASE_URL = "https://api.deepseek.com"
KEY_ENV = "DATAPILOT_P9_DEEPSEEK_API_KEY"
ENABLED_ENV = "DATAPILOT_P9_DEEPSEEK_PLANNER"
OUTPUT_TOKENS = 192
RUN_TOKENS = 2048


def planner_policy():
    return POLICY if os.environ.get(ENABLED_ENV) == "1" else None


def planner_settings(host_settings, report_scope):
    if report_scope.get("planner_policy") not in (POLICY, NATURAL_POLICY):
        return host_settings
    key = os.environ.get(KEY_ENV, "").strip()
    return host_settings.model_copy(
        update={
            "llm_mode": "live",
            "model_provider": "deepseek",
            "base_url": BASE_URL,
            "model": MODEL,
            "api_key": SecretStr(key) if key else None,
            "max_model_calls": 1,
            "max_total_tokens": RUN_TOKENS,
            "max_context_tokens": RUN_TOKENS,
            "max_output_tokens": OUTPUT_TOKENS,
            "model_timeout_seconds": 20,
            "context_allow_summary": False,
        }
    )


def expected_body(count, cues=None):
    return {
        "messages": wire_messages(count, cues),
        "model": MODEL,
        "max_tokens": OUTPUT_TOKENS,
        "response_format": {"type": "json_object"},
        "stream": False,
        "temperature": 0,
        "thinking": {"type": "disabled"},
    }


def _unique_keys(items):
    result = dict(items)
    if len(result) != len(items):
        raise ValueError("Duplicate request fields")
    return result


class PrivatePlannerTransport:
    def __init__(self, settings, client, count, cues):
        self.settings, self.client = settings, client
        self.expected_messages = model_messages(count, cues)

    def preflight(self, messages, tools):
        if tools or messages != self.expected_messages:
            raise AgentFailure("P9_PLANNER_EGRESS", "Private Planner input exceeded its allowlist")
        if planner_policy() != POLICY:
            raise AgentFailure("P9_PLANNER_DISABLED", "Local DeepSeek Planner dispatch is disabled")
        if not self.settings.api_key:
            raise AgentFailure("P9_PLANNER_KEY", "Local DeepSeek Planner credential is missing")

    async def respond(self, messages, tools):
        self.preflight(messages, tools)
        chat = create_chat_model(self.settings, http_async_client=self.client).bind(
            response_format={"type": "json_object"}
        )
        return await NativeTransport(chat).respond(messages, [])


@asynccontextmanager
async def planner_transport(settings, count, cues=None):
    expected = expected_body(count, cues)

    async def check(request):
        try:
            body = json.loads(request.content, object_pairs_hook=_unique_keys)
        except (ValueError, TypeError, httpx.RequestNotRead):
            body = None
        if (
            request.method != "POST"
            or request.url != httpx.URL(BASE_URL + "/chat/completions")
            or body != expected
        ):
            raise AgentFailure(
                "P9_PLANNER_EGRESS", "Private Planner request exceeded its allowlist"
            )

    async with AsyncClient(
        follow_redirects=False, trust_env=False, event_hooks={"request": [check]}
    ) as client:
        yield PrivatePlannerTransport(settings, client, count, cues)
