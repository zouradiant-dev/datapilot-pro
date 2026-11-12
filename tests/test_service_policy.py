import json
from types import SimpleNamespace

import pytest
from pydantic import ValidationError
from test_model_routing import routing_input

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.web.service_policy import ServicePolicy, TierPolicy


def tier(**updates):
    return TierPolicy(
        **({"max_active": 1, "max_pending": 4, "queue_timeout_seconds": 10} | updates)
    )


def policy(**updates):
    return ServicePolicy(
        **(
            {
                "version": "test-v1",
                "default_tier": "baseline",
                "tiers": {"baseline": tier(), "priority": tier(priority=2)},
                "owner_tiers": {"synthetic-reviewer": "priority"},
                "global_active": 2,
                "global_pending": 5,
                "aging_seconds": 2,
            }
            | updates
        )
    )


def test_resolution_uses_trusted_owner_and_binds_policy_changes():
    configured = policy()
    assert configured.resolve("browser-pro") == ("baseline", tier())
    assert configured.resolve("synthetic-reviewer") == ("priority", tier(priority=2))
    baseline = configured.binding("browser-pro")
    priority = configured.binding("synthetic-reviewer")
    assert baseline["policy_version"] == "test-v1"
    assert baseline["service_tier"] == "baseline"
    assert priority["rules"]["priority"] == 2
    assert priority["policy_sha256"] == baseline["policy_sha256"]
    downgrade = policy(owner_tiers={}).binding("synthetic-reviewer")
    assert downgrade["service_tier"] == "baseline"
    assert downgrade["policy_sha256"] != priority["policy_sha256"]


@pytest.mark.parametrize(
    "updates",
    [
        {"priority": True},
        {"max_pending": "2"},
        {"max_active": 0},
        {"allow_failover": "false"},
        {"allowed_profiles": []},
        {"allowed_profiles": ["same", "same"]},
        {"required_capabilities": ["json_contract", "json_contract"]},
        {"cache_mode": "semantic"},
        {"price": 1},
    ],
)
def test_tier_configuration_rejects_unknown_or_coerced_values(updates):
    with pytest.raises(ValidationError):
        tier(**updates)


@pytest.mark.parametrize(
    "updates",
    [
        {"default_tier": "undefined"},
        {"owner_tiers": {"synthetic-user": "undefined"}},
        {"global_pending": 0},
        {"aging_seconds": True},
    ],
)
def test_local_service_policy_validates_mappings_and_capacity(updates):
    with pytest.raises(ValidationError):
        policy(**updates)


def test_tier_only_tightens_existing_runtime_and_routing_limits():
    host = Settings(
        _env_file=None,
        llm_mode="live",
        model_routing=routing_input(),
        max_model_calls=6,
        max_total_tokens=6000,
        model_timeout_seconds=6,
    )
    selected = tier(
        allowed_profiles=["deepseek-local", "compatible-local"],
        required_capabilities=["tool_calling"],
        max_model_calls=3,
        max_total_tokens=8000,
        max_model_latency_ms=4000,
        max_cost_microusd=5000,
        allow_failover=True,
    ).effective_settings(host)
    assert (selected.max_model_calls, selected.max_total_tokens) == (3, 6000)
    assert selected.model_timeout_seconds == 4
    routing = selected.model_routing
    assert routing.allowed_profiles == ("deepseek-local",)
    assert routing.allowed_regions == host.model_routing.allowed_regions
    assert routing.business_policy == host.model_routing.business_policy
    assert (routing.max_latency_ms, routing.max_cost_microusd) == (4000, 5000)
    assert routing.failover is None
    assert "synthetic-deepseek-key" not in json.dumps(selected.execution_policy())
    assert host.model_routing.allowed_profiles == ("deepseek-local", "compatible-local")
    assert host.max_model_calls == 6


def test_tier_cannot_override_host_denied_profiles():
    host = Settings(
        _env_file=None,
        llm_mode="live",
        model_routing=routing_input() | {"allowed_profiles": ["deepseek-local"]},
    )
    with pytest.raises(AgentFailure) as error:
        tier(allowed_profiles=["compatible-local"]).effective_settings(host)
    assert error.value.error.code == "SERVICE_POLICY_MODEL_UNAVAILABLE"


def test_tier_rejects_unknown_profile_instead_of_silently_narrowing():
    host = Settings(_env_file=None, llm_mode="live", model_routing=routing_input())
    with pytest.raises(AgentFailure) as error:
        tier(allowed_profiles=["deepseek-local", "unconfigured"]).effective_settings(host)
    assert error.value.error.code == "SERVICE_POLICY_PROFILE_UNKNOWN"


def test_disabled_switch_keeps_breaker_for_one_approved_profile():
    host = Settings(
        _env_file=None,
        llm_mode="live",
        model_routing=routing_input() | {"failover": {"account_scope": "synthetic"}},
    )
    with pytest.raises(AgentFailure) as error:
        tier().effective_settings(host)
    assert error.value.error.code == "SERVICE_POLICY_FAILOVER_CONFLICT"
    single = tier(allowed_profiles=["deepseek-local"]).effective_settings(host)
    assert single.model_routing.failover == host.model_routing.failover
    assert single.model_routing.allowed_profiles == ("deepseek-local",)
    both = tier(allow_failover=True).effective_settings(host)
    assert both.model_routing.failover == host.model_routing.failover
    assert len(both.model_routing.allowed_profiles) == 2


def test_cost_limit_needs_reviewed_pricing_for_legacy_live_settings():
    live = Settings(
        _env_file=None,
        llm_mode="live",
        model_routing=None,
        api_key="fixture-key",
        model="fixture-model",
    )
    with pytest.raises(AgentFailure) as error:
        tier(max_cost_microusd=0).effective_settings(live)
    assert error.value.error.code == "SERVICE_POLICY_ROUTER_REQUIRED"
    fake = Settings(_env_file=None, llm_mode="fake", model_routing=None)
    assert tier(max_cost_microusd=0).effective_settings(fake).model_routing is None


def test_p11c_features_are_the_intersection_with_host_authority():
    host = SimpleNamespace(
        exact_metric_cache=True,
        structural_metric_cache=False,
        deterministic_metric_fallback=False,
    )
    assert tier(cache_mode="structure_exact", allow_degradation=True).effective_features(host) == {
        "exact_metric_cache": False,
        "structural_metric_cache": False,
        "deterministic_metric_fallback": False,
    }
    assert tier(cache_mode="wording_exact").effective_features(host)["exact_metric_cache"]
    assert not tier().effective_features(host)["exact_metric_cache"]
