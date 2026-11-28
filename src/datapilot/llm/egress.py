"""Trusted approvals for exact generic Web model input scopes and destinations."""

from typing import Annotated, NoReturn
from urllib.parse import urlsplit

from pydantic import BaseModel, ConfigDict, Field, model_validator

from datapilot.contracts import AgentFailure
from datapilot.ingestion.common import digest

Digest = Annotated[str, Field(pattern=r"^[a-f0-9]{64}$")]
DENIED_MESSAGE = "当前问题和来源未获准发往此模型。请用本机模型，或请管理员审阅来源和模型端点。"


def scope_sha256(payload: dict) -> str:
    return digest(
        {key: payload[key] for key in ("question", "report_scope", "rag_scope", "sources")}
    )


def destination_sha256(provider: str, model: str, endpoint: str) -> str:
    return digest({"provider": provider, "model": model, "endpoint": endpoint})


def deny_model_egress() -> NoReturn:
    raise AgentFailure("MODEL_EGRESS_DENIED", DENIED_MESSAGE)


class ModelEgressReview(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    scope_sha256: Digest
    destination_sha256s: tuple[Digest, ...] = Field(min_length=1, max_length=8)

    @model_validator(mode="after")
    def distinct_destinations(self):
        if len(set(self.destination_sha256s)) != len(self.destination_sha256s):
            raise ValueError("Reviewed model destinations must be distinct")
        return self


class ModelEgress(BaseModel):
    """Per-Run policy built by the Web host after server-side source binding."""

    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    review: ModelEgressReview | None = None
    sealed_admission: bool = False

    def permits(self, provider: str, model: str, endpoint: str) -> bool:
        if urlsplit(endpoint).hostname in {"127.0.0.1", "::1", "localhost"}:
            return True
        return self.sealed_admission or (
            self.review is not None
            and destination_sha256(provider, model, endpoint) in self.review.destination_sha256s
        )

    def check(self, provider: str, model: str, endpoint: str) -> None:
        if not self.permits(provider, model, endpoint):
            deny_model_egress()

    def binding(self):
        if self.review is None:
            return {}
        return {
            "version": "web-source-and-destination-v1",
            "review": self.review.model_dump(mode="json"),
        }
