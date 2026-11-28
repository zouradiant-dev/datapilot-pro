"""Trusted local P11D policy for the existing Web outbox and Runtime budget."""

from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StrictBool, model_validator

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.ingestion.common import digest
from datapilot.llm.routing import Capability, Label

CacheMode = Literal["off", "wording_exact", "structure_exact"]
LocalOwner = Annotated[str, Field(min_length=1, max_length=64)]


class TierPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    priority: Annotated[int, Field(strict=True, ge=0, le=16)] = 0
    max_active: Annotated[int, Field(strict=True, ge=1, le=16)]
    max_pending: Annotated[int, Field(strict=True, ge=1, le=100)]
    queue_timeout_seconds: Annotated[int, Field(strict=True, ge=1, le=3600)]
    max_model_calls: Annotated[int, Field(strict=True, ge=1, le=20)] | None = None
    max_total_tokens: Annotated[int, Field(strict=True, ge=100, le=100_000)] | None = None
    max_model_latency_ms: Annotated[int, Field(strict=True, gt=0, le=120_000)] | None = None
    max_cost_microusd: Annotated[int, Field(strict=True, ge=0)] | None = None
    allowed_profiles: tuple[Label, ...] | None = Field(default=None, min_length=1, max_length=8)
    required_capabilities: tuple[Capability, ...] = Field(default=(), max_length=3)
    allow_failover: StrictBool = False
    allow_degradation: StrictBool = False
    cache_mode: CacheMode = "off"

    @model_validator(mode="after")
    def unique_capabilities_and_profiles(self):
        if len(set(self.required_capabilities)) != len(self.required_capabilities) or (
            self.allowed_profiles and len(set(self.allowed_profiles)) != len(self.allowed_profiles)
        ):
            raise ValueError("Tier capabilities and profile IDs must be distinct")
        return self

    def effective_settings(self, settings: Settings) -> Settings:
        """Narrow the existing ledger and router without introducing a new authority."""
        updates = {}
        if self.max_model_calls is not None:
            updates["max_model_calls"] = min(settings.max_model_calls, self.max_model_calls)
        if self.max_total_tokens is not None:
            updates["max_total_tokens"] = min(settings.max_total_tokens, self.max_total_tokens)
        if self.max_model_latency_ms is not None:
            updates["model_timeout_seconds"] = min(
                settings.model_timeout_seconds, self.max_model_latency_ms / 1000
            )

        routing = settings.model_routing
        if routing is None:
            if (
                self.allowed_profiles
                or self.required_capabilities
                or (settings.llm_mode == "live" and self.max_cost_microusd is not None)
            ):
                raise AgentFailure(
                    "SERVICE_POLICY_ROUTER_REQUIRED",
                    "Tier constraints require an approved model registry",
                )
        else:
            registered = {profile.profile_id for profile in routing.profiles}
            if self.allowed_profiles and not set(self.allowed_profiles) <= registered:
                raise AgentFailure(
                    "SERVICE_POLICY_PROFILE_UNKNOWN", "Tier references an unregistered profile"
                )
            approved = tuple(
                p.profile_id
                for p in routing.profiles
                if p.profile_id in routing.allowed_profiles
                and p.data_region in routing.allowed_regions
                and routing.business_policy in p.business_policies
                and (self.allowed_profiles is None or p.profile_id in self.allowed_profiles)
                and all(getattr(p, name) for name in self.required_capabilities)
            )
            if not approved:
                raise AgentFailure(
                    "SERVICE_POLICY_MODEL_UNAVAILABLE", "No trusted profile fits the tier"
                )
            if routing.failover and not self.allow_failover and len(approved) != 1:
                raise AgentFailure(
                    "SERVICE_POLICY_FAILOVER_CONFLICT",
                    "A tier without switching requires one approved profile when health is enabled",
                )
            limits = {"allowed_profiles": approved}
            if self.max_model_latency_ms is not None:
                limits["max_latency_ms"] = min(routing.max_latency_ms, self.max_model_latency_ms)
            if self.max_cost_microusd is not None:
                limits["max_cost_microusd"] = min(routing.max_cost_microusd, self.max_cost_microusd)
            updates["model_routing"] = routing.model_copy(update=limits)
        return settings.model_copy(update=updates)

    def effective_features(self, host) -> dict[str, bool]:
        """Retain only explicitly allowed P11C modes that the host already enables."""
        return {
            "exact_metric_cache": host.exact_metric_cache and self.cache_mode == "wording_exact",
            "structural_metric_cache": host.structural_metric_cache
            and self.cache_mode == "structure_exact",
            "deterministic_metric_fallback": host.deterministic_metric_fallback
            and self.allow_degradation,
        }


class ServicePolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    version: Label
    default_tier: Label
    tiers: dict[Label, TierPolicy] = Field(min_length=1, max_length=8)
    owner_tiers: dict[LocalOwner, Label] = Field(default_factory=dict, max_length=64)
    global_active: Annotated[int, Field(strict=True, ge=1, le=16)]
    global_pending: Annotated[int, Field(strict=True, ge=1, le=100)]
    aging_seconds: Annotated[int, Field(strict=True, ge=1, le=3600)]

    @model_validator(mode="after")
    def known_tiers(self):
        if {self.default_tier, *self.owner_tiers.values()} - self.tiers.keys():
            raise ValueError("Every trusted owner mapping must reference a defined tier")
        return self

    def resolve(self, owner: str) -> tuple[str, TierPolicy]:
        tier = self.owner_tiers.get(owner, self.default_tier)
        return tier, self.tiers[tier]

    def binding(self, owner: str) -> dict:
        tier, rules = self.resolve(owner)
        return {
            "policy_version": self.version,
            "policy_sha256": digest(self.model_dump(mode="json")),
            "service_tier": tier,
            "rules": rules.model_dump(mode="json"),
        }
