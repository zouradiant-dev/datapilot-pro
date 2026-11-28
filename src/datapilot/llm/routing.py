"""Trusted, versioned P11A configuration and deterministic model selection."""

from datetime import date
from typing import Annotated, Literal
from urllib.parse import urlsplit

from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    StrictBool,
    model_serializer,
    model_validator,
)

from datapilot.contracts import AgentFailure
from datapilot.ingestion.common import digest
from datapilot.llm.failover import FailoverPolicy, RejectionContract

Label = Annotated[str, Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")]
TaskKind = Literal["planner", "sql", "rag", "report", "analysis", "summarizer"]
Capability = Literal["tool_calling", "json_contract", "token_usage"]
PositiveInt = Annotated[int, Field(strict=True, gt=0)]
NonnegativeInt = Annotated[int, Field(strict=True, ge=0)]


class RoutingDTO(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)


class ModelProfile(RoutingDTO):
    profile_id: Label
    version: Label
    provider: Literal["deepseek", "openai_compatible"]
    model: str = Field(pattern=r"^[A-Za-z0-9][A-Za-z0-9._:/-]{0,127}$")
    endpoint_alias: Label
    endpoint: SecretStr = Field(exclude=True, repr=False)
    api_key: SecretStr = Field(exclude=True, repr=False)
    task_kinds: tuple[TaskKind, ...] = Field(min_length=1, max_length=6)
    business_policies: tuple[Label, ...] = Field(min_length=1, max_length=8)
    data_region: Label
    available: StrictBool
    tool_calling: StrictBool
    json_contract: StrictBool
    streaming: StrictBool
    token_usage: StrictBool
    cache_usage: StrictBool
    context_tokens: PositiveInt
    output_tokens: PositiveInt
    timeout_ms: Annotated[int, Field(strict=True, gt=0, le=120_000)]
    latency_hint_ms: PositiveInt
    input_microusd_per_million: NonnegativeInt
    output_microusd_per_million: NonnegativeInt
    price_source: Label
    price_effective: date
    rejection: RejectionContract | None = None

    @model_validator(mode="after")
    def check_endpoint_and_limits(self):
        url = urlsplit(self.endpoint.get_secret_value())
        if (
            not url.hostname
            or url.username is not None
            or url.password is not None
            or url.query
            or url.fragment
            or not (
                url.scheme == "https"
                or (url.scheme == "http" and url.hostname in {"localhost", "127.0.0.1", "::1"})
            )
            or not self.api_key.get_secret_value().strip()
        ):
            raise ValueError("Use a trusted HTTPS or loopback endpoint and a nonempty key")
        if self.output_tokens >= self.context_tokens or self.latency_hint_ms > self.timeout_ms:
            raise ValueError("Profile output and latency must fit its limits")
        return self

    def binding(self):
        return {
            **self.model_dump(mode="json", exclude_none=True),
            "endpoint_sha256": digest(self.endpoint.get_secret_value()),
        }

    def input_output_price(self, request):
        return (
            request.input_tokens * self.input_microusd_per_million
            + request.output_tokens * self.output_microusd_per_million
        )


class RouteRequest(RoutingDTO):
    task_kind: TaskKind
    required_capabilities: tuple[Capability, ...] = Field(min_length=2, max_length=3)
    input_tokens: PositiveInt
    output_tokens: PositiveInt
    run_token_limit: PositiveInt
    business_policy: Label
    service_tier: Literal["local"] = "local"
    max_latency_ms: NonnegativeInt
    max_cost_microusd: NonnegativeInt
    egress_profile_ids: tuple[Label, ...] | None = Field(default=None, min_length=1, max_length=8)

    @model_serializer(mode="wrap")
    def preserve_unscoped_request(self, handler):
        result = handler(self)
        if self.egress_profile_ids is None:
            result.pop("egress_profile_ids", None)
        return result

    @model_validator(mode="after")
    def check_contract(self):
        basic = ("json_contract", "token_usage")
        if self.required_capabilities not in (basic, (*basic, "tool_calling")) or (
            self.task_kind in {"sql", "rag"} and "tool_calling" not in self.required_capabilities
        ):
            raise ValueError("Incomplete task protocol requirements")
        if self.egress_profile_ids and len(set(self.egress_profile_ids)) != len(
            self.egress_profile_ids
        ):
            raise ValueError("Egress scoped profiles must be unique")
        return self


class RoutingConfig(RoutingDTO):
    version: Label
    business_policy: Label
    allowed_profiles: tuple[Label, ...] = Field(min_length=1, max_length=8)
    allowed_regions: tuple[Label, ...] = Field(min_length=1, max_length=8)
    max_latency_ms: Annotated[int, Field(strict=True, gt=0, le=120_000)]
    max_cost_microusd: NonnegativeInt
    profiles: tuple[ModelProfile, ...] = Field(min_length=1, max_length=8)
    failover: FailoverPolicy | None = None

    @model_validator(mode="after")
    def check_registry(self):
        profiles = {p.profile_id for p in self.profiles}
        if len(profiles) != len(self.profiles) or not set(self.allowed_profiles) <= profiles:
            raise ValueError("Profile registry and allowlist must use distinct registered IDs")
        if len({p.endpoint_alias for p in self.profiles}) != len(self.profiles):
            raise ValueError("Each profile needs a distinct endpoint alias")
        return self

    def binding(self):
        return {
            "protocol": "p11a-routing-v1",
            **self.model_dump(mode="json", exclude={"profiles"}, exclude_none=True),
            "profiles": [p.binding() for p in self.profiles],
        }

    def request(self, task_kind, tools, input_tokens, output_tokens, token_limit, timeout_ms):
        return RouteRequest(
            task_kind=task_kind,
            required_capabilities=("json_contract", "token_usage", "tool_calling")
            if tools or task_kind in {"sql", "rag"}
            else ("json_contract", "token_usage"),
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            run_token_limit=token_limit,
            business_policy=self.business_policy,
            max_latency_ms=min(timeout_ms, self.max_latency_ms),
            max_cost_microusd=self.max_cost_microusd,
        )

    def candidates(self, request: RouteRequest) -> list[ModelProfile]:
        if (
            request.business_policy != self.business_policy
            or request.max_latency_ms > self.max_latency_ms
            or request.max_cost_microusd != self.max_cost_microusd
            or (
                request.egress_profile_ids is not None
                and not set(request.egress_profile_ids) <= set(self.allowed_profiles)
            )
        ):
            raise AgentFailure("MODEL_ROUTE_POLICY", "Request differs from trusted routing policy")
        allowed = [
            p
            for p in self.profiles
            if p.profile_id in self.allowed_profiles
            and p.data_region in self.allowed_regions
            and request.business_policy in p.business_policies
            and (request.egress_profile_ids is None or p.profile_id in request.egress_profile_ids)
        ]
        if not allowed:
            raise AgentFailure("MODEL_ROUTE_POLICY", "No approved provider for this data policy")
        capable = [
            p
            for p in allowed
            if request.task_kind in p.task_kinds
            and all(getattr(p, cap) for cap in request.required_capabilities)
            and request.input_tokens + request.output_tokens <= p.context_tokens
            and request.output_tokens <= p.output_tokens
        ]
        if not capable:
            raise AgentFailure("MODEL_ROUTE_CAPABILITY", "No approved model fits the task contract")
        affordable = [
            p
            for p in capable
            if request.input_tokens + request.output_tokens <= request.run_token_limit
            and request.run_token_limit
            * max(p.input_microusd_per_million, p.output_microusd_per_million)
            <= request.max_cost_microusd * 1_000_000
            and p.timeout_ms <= request.max_latency_ms
        ]
        if not affordable:
            raise AgentFailure(
                "MODEL_ROUTE_BUDGET", "No compatible model fits cost and time limits"
            )
        available = [p for p in affordable if p.available]
        if not available:
            raise AgentFailure("MODEL_ROUTE_UNAVAILABLE", "No eligible model is enabled")
        return sorted(
            available,
            key=lambda p: (p.input_output_price(request), p.latency_hint_ms, p.profile_id),
        )

    def select(self, request: RouteRequest) -> ModelProfile:
        return self.candidates(request)[0]

    def decision(self, request, run_id, logical_key, *, bypassed=None, prior_rejection=None):
        candidates = self.candidates(request)
        bypassed = bypassed or {}
        if self.failover is None and (bypassed or prior_rejection):
            raise ValueError("Failover requires the bound host policy")
        if not set(bypassed) <= {p.profile_id for p in candidates} or not set(
            bypassed.values()
        ) <= {"open", "busy", "half_open", "probe_budget", "rejected", "same_endpoint"}:
            raise ValueError("Invalid bypassed profile observations")
        if prior_rejection is None and set(bypassed.values()) & {"rejected", "same_endpoint"}:
            raise ValueError("A retry requires a committed rejection")
        profile = next((p for p in candidates if p.profile_id not in bypassed), None)
        if profile is None:
            raise AgentFailure(
                "MODEL_ROUTE_UNAVAILABLE", "All compatible endpoints are unavailable"
            )
        profile_hash = digest(profile.binding())
        record = {
            "policy_version": self.version,
            "policy_sha256": digest(self.binding()),
            "profile_id": profile.profile_id,
            "profile_version": profile.version,
            "parameters_capabilities_sha256": profile_hash,
            "request": request.model_dump(mode="json"),
            "provider": profile.provider,
            "model": profile.model,
            "endpoint_alias": profile.endpoint_alias,
            "timeout_ms": profile.timeout_ms,
        }
        attempt = 2 if prior_rejection else 1
        if self.failover is not None:
            record.update(
                attempt_number=attempt, bypassed=bypassed, prior_rejection=prior_rejection
            )
        route_id = digest({"run_id": run_id, "logical_key": logical_key, "route": record})
        return profile, {
            **record,
            "route_decision_id": route_id,
            "attempt_id": digest({"route_decision_id": route_id, "attempt": attempt}),
        }


def verify_response_model(response, model):
    if response.response_metadata.get("model_name") != model:
        raise AgentFailure("MODEL_ROUTE_RESPONSE", "Response model differs from the routed model")
