"""Validated settings; management credentials never enter model or graph state."""

from typing import Literal
from uuid import UUID

from pydantic import Field, SecretStr, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict
from sqlalchemy.engine import make_url

from datapilot.llm.egress import ModelEgress
from datapilot.llm.routing import RoutingConfig


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="DATAPILOT_", env_file=".env", extra="ignore", hide_input_in_errors=True
    )

    llm_mode: Literal["live", "fake"] = "live"
    model_provider: Literal["openai_compatible", "deepseek"] = "openai_compatible"
    api_key: SecretStr | None = None
    base_url: str = "https://api.openai.com/v1"
    model: str = ""
    model_routing: RoutingConfig | None = Field(default=None, exclude=True, repr=False)
    model_egress: ModelEgress | None = Field(default=None, exclude=True, repr=False)
    reader_database_url: SecretStr | None = None
    upload_reader_database_url: SecretStr | None = None
    runtime_database_url: SecretStr | None = None
    rag_reader_database_url: SecretStr | None = None
    tenant_cell_id: UUID | None = None
    model_timeout_seconds: float = Field(default=30, gt=0, le=120)
    query_timeout_seconds: float = Field(default=2, gt=0, le=30)
    mcp_timeout_seconds: float = Field(default=10, gt=0, le=60)
    max_model_calls: int = Field(default=8, ge=1, le=20)
    max_input_chars: int = Field(default=16000, ge=100, le=64000)
    max_context_tokens: int = Field(default=18000, ge=256, le=100000)
    max_tool_view_chars: int = Field(default=4096, ge=768, le=12000)
    context_compression: bool = True
    context_trigger_ratio: float = Field(default=0.8, ge=0.5, le=1)
    context_keep_batches: int = Field(default=2, ge=1, le=4)
    context_idle_seconds: float = Field(default=300, ge=0, le=3600)
    context_allow_summary: bool = True
    max_output_tokens: int = Field(default=1200, ge=16, le=4096)
    max_total_tokens: int = Field(default=18000, ge=100, le=100000)
    max_sql_attempts: int = Field(default=2, ge=1, le=3)
    max_steps: int = Field(default=20, ge=1, le=30)
    max_rows: int = Field(default=100, ge=1, le=1000)
    max_tasks: int = Field(default=8, ge=1, le=12)
    max_parallel_workers: int = Field(default=2, ge=1, le=4)
    max_worker_turns: int = Field(default=4, ge=2, le=20)
    max_replans: int = Field(default=1, ge=0, le=3)

    @model_validator(mode="after")
    def validate_configuration(self):
        if self.rag_reader_database_url:
            rag = make_url(self.rag_reader_database_url.get_secret_value())
            if rag.drivername != "postgresql+psycopg" or rag.username != "datapilot_rag_reader":
                raise ValueError("RAG MCP requires the isolated document reader")
        if self.runtime_database_url:
            runtime = make_url(self.runtime_database_url.get_secret_value())
            if (
                runtime.drivername != "postgresql+psycopg"
                or runtime.username != "datapilot_runtime"
            ):
                raise ValueError("Durable execution requires the isolated runtime role")
        if self.reader_database_url:
            url = make_url(self.reader_database_url.get_secret_value())
            if url.drivername != "postgresql+psycopg" or url.username != "datapilot_reader":
                raise ValueError("MCP requires the PostgreSQL psycopg reader role")
        if self.upload_reader_database_url:
            url = make_url(self.upload_reader_database_url.get_secret_value())
            if url.drivername != "postgresql+psycopg" or url.username != "datapilot_upload_reader":
                raise ValueError("Dataset MCP requires the isolated upload reader role")
        if self.model_routing and self.llm_mode != "live":
            raise ValueError("Model routing requires the explicit durable live transport mode")
        if self.llm_mode == "live" and self.model_routing is None:
            if not self.api_key or not self.api_key.get_secret_value().strip() or not self.model:
                raise ValueError("Live mode requires DATAPILOT_API_KEY and DATAPILOT_MODEL")
            if not self.base_url.startswith(("https://", "http://localhost:", "http://127.0.0.1:")):
                raise ValueError("Use HTTPS for remote model endpoints")
        return self

    def execution_policy(self):
        excluded = {
            "api_key",
            "reader_database_url",
            "upload_reader_database_url",
            "runtime_database_url",
            "rag_reader_database_url",
        }
        if self.tenant_cell_id is None:
            excluded.add("tenant_cell_id")
        egress = self.model_egress.binding() if self.model_egress else {}
        policy = {"model_egress": egress} if egress else {}
        if self.model_routing is None:
            return {**self.model_dump(mode="json", exclude=excluded), **policy}
        return {
            **self.model_dump(
                mode="json", exclude=excluded | {"base_url", "model", "model_provider"}
            ),
            "model_routing": self.model_routing.binding(),
            **policy,
        }
