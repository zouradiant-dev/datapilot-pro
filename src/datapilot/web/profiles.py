"""Load the local model allowlist and project only its public display fields."""

import json
import os
import stat
from pathlib import Path
from typing import Annotated
from urllib.parse import urlsplit

from dotenv import dotenv_values
from pydantic import Field, SecretStr, model_validator

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.ingestion.contracts import DTO
from datapilot.web.contracts import (
    ModelMode,
    ModelProfileId,
    ModelProfilesView,
    ModelProfileView,
    ModelProvider,
)

PROFILE_FILE = "model_profiles.json"
BUILTIN_PROFILE_IDS = frozenset({"fake", "env-live"})
MAX_PROFILE_BYTES = 32 * 1024
FAKE_DESCRIPTION = "不调用付费模型；PostgreSQL、MCP 与 P3 验证均为真实服务"
LIVE_BILLING = "后续新任务按供应商实际用量计费。"


def require_local(policy):
    if policy.tenant:
        raise AgentFailure("WEB_FORBIDDEN", "Model profiles require a trusted local host")


def endpoint_host(url: str) -> str:
    if "\\" in url or any(char.isspace() or ord(char) < 32 or ord(char) == 127 for char in url):
        raise ValueError("Invalid model endpoint")
    parsed = urlsplit(url)
    host, port = parsed.hostname, parsed.port
    if (
        not host
        or len(host) > 253
        or "%" in host
        or parsed.username is not None
        or parsed.password is not None
        or parsed.query
        or parsed.fragment
        or port == 0
        or not (
            url.startswith("https://")
            or (parsed.scheme == "http" and host in {"localhost", "127.0.0.1"} and port)
        )
    ):
        raise ValueError("Invalid model endpoint")
    host = f"[{host}]" if ":" in host else host
    return f"{host}:{port}" if port is not None else host


class ModelProfile(DTO):
    id: ModelProfileId
    label: str = Field(min_length=1, max_length=64)
    llm_mode: ModelMode
    model_provider: ModelProvider = "openai_compatible"
    model: str = Field(max_length=128)
    base_url: str = "https://api.openai.com/v1"
    api_key_env: Annotated[str, Field(pattern=r"^[A-Z][A-Z0-9_]{1,63}$")] | None = None
    description: str | None = Field(default=None, max_length=160)

    @model_validator(mode="after")
    def validate_live(self):
        if self.llm_mode == "live":
            if not self.model.strip():
                raise ValueError("Live profiles require a model")
            endpoint_host(self.base_url)
        return self


class ProfileFile(DTO):
    profiles: list[ModelProfile]


def unique_keys(pairs):
    result = dict(pairs)
    if len(result) != len(pairs):
        raise ValueError("Duplicate key in profile file")
    return result


def read_profiles(path: Path, *, required: bool) -> list[ModelProfile]:
    try:
        info = path.lstat()
    except FileNotFoundError:
        if not required:
            return []
        raise ValueError("Local model profile file is absent") from None
    except OSError:
        raise ValueError("Invalid local model profile file") from None

    try:
        if (
            not stat.S_ISREG(info.st_mode)
            or getattr(info, "st_file_attributes", 0) & stat.FILE_ATTRIBUTE_REPARSE_POINT
            or info.st_size > MAX_PROFILE_BYTES
        ):
            raise ValueError("Invalid model profile file type or size")
        with path.open("rb") as stream:
            raw = stream.read(MAX_PROFILE_BYTES + 1)
        if len(raw) > MAX_PROFILE_BYTES:
            raise ValueError("Model profile file exceeds its size limit")
        return ProfileFile.model_validate(json.loads(raw, object_pairs_hook=unique_keys)).profiles
    except (OSError, ValueError, RecursionError):
        raise ValueError("Invalid local model profile file") from None


class ModelProfileCatalog:
    def __init__(self, base_settings: Settings, profiles: list[ModelProfile]):
        self.default_id = "fake" if base_settings.llm_mode == "fake" else "env-live"
        self._base_settings = base_settings
        fake = ModelProfile(
            id="fake",
            label="Fake 演示模式",
            llm_mode="fake",
            model="",
            description=FAKE_DESCRIPTION,
        )
        self._profiles = {"fake": fake}
        self._keys: dict[str, SecretStr] = {}
        if base_settings.model or base_settings.llm_mode == "live":
            try:
                self._profiles["env-live"] = ModelProfile(
                    id="env-live",
                    label="默认 Live（.env）",
                    llm_mode="live",
                    model_provider=base_settings.model_provider,
                    model=base_settings.model,
                    base_url=base_settings.base_url,
                )
            except ValueError:
                if base_settings.llm_mode == "live":
                    raise ValueError("Invalid default Live model profile") from None
            else:
                key = base_settings.api_key
                if key and key.get_secret_value().strip():
                    self._keys["env-live"] = key

        names = {p.api_key_env for p in profiles if p.llm_mode == "live" and p.api_key_env}
        dotenv = dotenv_values(".env", interpolate=False) if names.difference(os.environ) else {}
        for profile in profiles:
            if profile.id in self._profiles or profile.id in BUILTIN_PROFILE_IDS:
                raise ValueError("Duplicate or reserved model profile ID")
            self._profiles[profile.id] = profile
            if profile.llm_mode == "live" and profile.api_key_env:
                value = os.environ.get(profile.api_key_env, dotenv.get(profile.api_key_env))
                if value and value.strip():
                    self._keys[profile.id] = SecretStr(value)

    @classmethod
    def load(cls, policy_file: Path | str, base_settings: Settings):
        override = os.environ.get("DATAPILOT_WEB_PROFILES_FILE")
        path = Path(override) if override else Path(policy_file).parent / PROFILE_FILE
        return cls(base_settings, read_profiles(path, required=bool(override)))

    @classmethod
    def for_host(cls, policy_file, settings, policy):
        if policy.tenant or policy.smoke_admission_file or settings.model_routing is not None:
            return None
        if settings.llm_mode == "live":
            # Keep legacy host endpoints usable by the existing runtime.
            try:
                endpoint_host(settings.base_url)
            except ValueError:
                return None
            if not settings.model.strip() or len(settings.model) > 128:
                return None
        return cls.load(policy_file, settings)

    def get(self, profile_id: str) -> ModelProfile | None:
        return self._profiles.get(profile_id)

    def configured(self, profile_id: str) -> bool:
        profile = self.get(profile_id)
        return profile is not None and (profile.llm_mode == "fake" or profile_id in self._keys)

    def settings_for(self, profile_id: str) -> Settings:
        if not self.configured(profile_id):
            raise ValueError("Model profile is unavailable")
        profile = self._profiles[profile_id]
        update = {"llm_mode": profile.llm_mode}
        if profile.llm_mode == "live":
            update.update(
                model_provider=profile.model_provider,
                model=profile.model,
                base_url=profile.base_url,
                api_key=self._keys[profile_id],
            )
        candidate = self._base_settings.model_copy(update=update)
        try:
            return Settings.model_validate(candidate.model_dump())
        except ValueError:
            raise ValueError("Invalid settings for model profile") from None

    def view(self, active_id: str) -> ModelProfilesView:
        return ModelProfilesView(
            active_profile_id=active_id,
            profiles=[
                ModelProfileView(
                    id=p.id,
                    label=p.label,
                    llm_mode=p.llm_mode,
                    model_provider=p.model_provider,
                    model=p.model,
                    endpoint_host=endpoint_host(p.base_url) if p.llm_mode == "live" else "",
                    configured=self.configured(p.id),
                    active=p.id == active_id,
                    description=p.description or "",
                    billing_notice=LIVE_BILLING if p.llm_mode == "live" else "不调用付费模型。",
                )
                for p in self._profiles.values()
            ],
        )
