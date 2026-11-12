"""Small provider profiles; transport, tool authorization and budgets stay shared."""

from contextlib import asynccontextmanager

import httpx
from langchain_openai import ChatOpenAI

from datapilot.config import Settings


def create_chat_model(settings: Settings, *, http_async_client=None) -> ChatOpenAI:
    if settings.model_routing is not None:
        raise ValueError("Routed models require the durable Gateway")
    if not settings.api_key or not settings.model:
        raise ValueError("Live model requires an API key and model name")
    options = {"max_tokens": settings.max_output_tokens}
    if settings.model_provider == "deepseek":
        # langchain-openai 1.7.2 rewrites max_tokens to max_completion_tokens.
        # Public extra_body passes DeepSeek's native field without private SDK hooks.
        # Thinking needs reasoning_content round-tripping, outside this minimal profile.
        options = {
            "use_responses_api": False,
            "extra_body": {
                "max_tokens": settings.max_output_tokens,
                "thinking": {"type": "disabled"},
            },
        }
    if http_async_client is not None:
        options.update(use_responses_api=False, http_async_client=http_async_client)
    return ChatOpenAI(
        model=settings.model,
        api_key=settings.api_key.get_secret_value(),
        base_url=settings.base_url,
        temperature=0,
        timeout=settings.model_timeout_seconds,
        max_retries=0,
        stream_usage=False,
        **options,
    )


class ProviderAdapter:
    """Reuse the native transport factory for explicitly selected host profiles."""

    def __init__(self, settings, client):
        self.settings, self.client = settings, client
        self.models = {}

    def chat(self, profile, output_tokens):
        key = profile.profile_id, output_tokens
        if key not in self.models:
            self.models[key] = create_chat_model(
                self.settings.model_copy(
                    update={
                        "model_routing": None,
                        "model_provider": profile.provider,
                        "base_url": profile.endpoint.get_secret_value(),
                        "api_key": profile.api_key,
                        "model": profile.model,
                        "max_output_tokens": output_tokens,
                        "model_timeout_seconds": profile.timeout_ms / 1000,
                    }
                ),
                http_async_client=self.client,
            )
        return self.models[key]


@asynccontextmanager
async def provider_adapters(settings):
    # A redirect or environment proxy must not send data outside the approved endpoint.
    async with httpx.AsyncClient(follow_redirects=False, trust_env=False) as client:
        yield ProviderAdapter(settings, client)
