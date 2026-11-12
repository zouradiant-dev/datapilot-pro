import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.llm.routing import RouteRequest, RoutingConfig
from datapilot.web.contracts import CreateTask
from datapilot.web.store import WebStore


def routing_input(deepseek="http://127.0.0.1:18001/v1", compatible="http://127.0.0.1:18002/v1"):
    common = {
        "version": "v1",
        "business_policies": ["local-synthetic"],
        "data_region": "local",
        "available": True,
        "json_contract": True,
        "token_usage": True,
        "streaming": False,
        "cache_usage": False,
        "output_tokens": 1200,
        "timeout_ms": 5000,
        "latency_hint_ms": 200,
        "price_source": "fixture-rate",
        "price_effective": "2026-11-08",
    }
    return {
        "version": "local-v1",
        "business_policy": "local-synthetic",
        "allowed_profiles": ["deepseek-local", "compatible-local"],
        "allowed_regions": ["local"],
        "max_latency_ms": 5000,
        "max_cost_microusd": 10000,
        "profiles": [
            {
                **common,
                "profile_id": "deepseek-local",
                "provider": "deepseek",
                "model": "deepseek-fixture",
                "endpoint_alias": "deepseek-http-mock",
                "endpoint": deepseek,
                "api_key": "synthetic-deepseek-key",
                "task_kinds": ["sql", "rag", "report", "planner"],
                "tool_calling": True,
                "context_tokens": 18000,
                "input_microusd_per_million": 200000,
                "output_microusd_per_million": 400000,
            },
            {
                **common,
                "profile_id": "compatible-local",
                "provider": "openai_compatible",
                "model": "compatible-fixture",
                "endpoint_alias": "compatible-http-mock",
                "endpoint": compatible,
                "api_key": "synthetic-compatible-key",
                "task_kinds": ["planner", "report", "summarizer"],
                "tool_calling": False,
                "context_tokens": 6000,
                "input_microusd_per_million": 100000,
                "output_microusd_per_million": 200000,
            },
        ],
    }


@pytest.mark.parametrize(
    "kind,tools,estimate,expected",
    [
        ("planner", [], 2800, "compatible-local"),
        ("sql", [{}], 3500, "deepseek-local"),
        ("rag", [{}], 12000, "deepseek-local"),
        ("report", [], 12000, "deepseek-local"),
        ("summarizer", [], 3000, "compatible-local"),
    ],
)
def test_task_capabilities_and_decisions_are_deterministic(kind, tools, estimate, expected):
    config = RoutingConfig.model_validate(routing_input())
    request = config.request(kind, tools, estimate, 1200, 18000, 10000)
    profile, record = config.decision(request, "run", "logical")
    assert profile.profile_id == expected
    assert config.decision(request, "run", "logical") == (profile, record)
    assert (
        config.decision(request, "another-run", "logical")[1]["attempt_id"] != record["attempt_id"]
    )
    assert "127.0.0.1" not in json.dumps(record) and "synthetic-deepseek-key" not in repr(config)


@pytest.mark.parametrize(
    "update,code",
    [
        ({"allowed_regions": ["unapproved"]}, "MODEL_ROUTE_POLICY"),
        ({"business_policy": "unapproved"}, "MODEL_ROUTE_POLICY"),
        ({"allowed_profiles": ["compatible-local"]}, "MODEL_ROUTE_CAPABILITY"),
        ({"max_cost_microusd": 1}, "MODEL_ROUTE_BUDGET"),
        ({"max_latency_ms": 1}, "MODEL_ROUTE_BUDGET"),
    ],
)
def test_routing_rejects_incompatible_authority_or_budget(update, code):
    config = RoutingConfig.model_validate(routing_input() | update)
    with pytest.raises(AgentFailure) as failure:
        config.select(config.request("sql", [{}], 3200, 1200, 18000, 10000))
    assert failure.value.error.code == code


@pytest.mark.parametrize("field", ["json_contract", "tool_calling", "token_usage", "available"])
def test_unverified_capability_or_static_unavailability_is_not_accepted(field):
    data = routing_input()
    data["profiles"][0][field] = False
    config = RoutingConfig.model_validate(data)
    with pytest.raises(AgentFailure) as failure:
        config.select(config.request("sql", [{}], 3200, 1200, 18000, 10000))
    assert failure.value.error.code == (
        "MODEL_ROUTE_UNAVAILABLE" if field == "available" else "MODEL_ROUTE_CAPABILITY"
    )


def test_host_settings_and_public_dto_keep_the_policy_boundary():
    data = routing_input()
    settings = Settings(_env_file=None, llm_mode="live", model_routing=data)
    rotated = routing_input()
    rotated["profiles"][0]["api_key"] = "rotated-local-key"
    same_policy = Settings(_env_file=None, llm_mode="live", model_routing=rotated)
    changed = Settings(
        _env_file=None,
        llm_mode="live",
        model_routing=routing_input(deepseek="http://127.0.0.1:18003/v1"),
    )
    store = SimpleNamespace(policy=SimpleNamespace(owner="local", rag_embedding_profile=None))
    assert WebStore.host_settings_hash(store, settings) == WebStore.host_settings_hash(
        store, same_policy
    )
    assert WebStore.host_settings_hash(store, settings) != WebStore.host_settings_hash(
        store, changed
    )
    policy = json.dumps(settings.execution_policy())
    assert "endpoint_sha256" in policy and "127.0.0.1" not in policy and "synthetic-" not in policy
    assert "model_routing" not in Settings(_env_file=None, llm_mode="fake").execution_policy()
    for field in ("service_tier", "provider", "model_routing"):
        assert field not in CreateTask.model_json_schema()["properties"]
    request = settings.model_routing.request("planner", [], 1800, 1200, 18000, 10000)
    with pytest.raises(ValidationError, match="service_tier"):
        RouteRequest.model_validate(request.model_dump() | {"service_tier": "enterprise"})
    with pytest.raises(ValidationError):
        RoutingConfig.model_validate(routing_input(deepseek="https://user:key@example.test/v1"))
