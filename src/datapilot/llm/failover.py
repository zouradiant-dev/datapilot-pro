"""Fault observations and authenticated, attempt-bound rejection receipts."""

import hmac
import re
import socket
import ssl
from datetime import UTC, datetime
from email.utils import parsedate_to_datetime
from typing import Annotated

import httpx
from openai import APIConnectionError, APIStatusError, APITimeoutError
from pydantic import BaseModel, ConfigDict, Field, SecretStr, model_validator

from datapilot.contracts import AgentFailure


class PreIssueHealthUnavailable(AgentFailure):
    def __init__(self):
        super().__init__("MODEL_ROUTE_UNAVAILABLE", "All compatible endpoints are unavailable")


class FailoverPolicy(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    account_scope: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    window_seconds: Annotated[int, Field(strict=True, ge=1, le=3600)] = 60
    max_samples: Annotated[int, Field(strict=True, ge=1, le=128)] = 64
    min_samples: Annotated[int, Field(strict=True, ge=1, le=128)] = 4
    failure_percent: Annotated[int, Field(strict=True, ge=1, le=100)] = 50
    cooldown_seconds: Annotated[int, Field(strict=True, ge=1, le=3600)] = 30
    max_in_flight: Annotated[int, Field(strict=True, ge=1, le=16)] = 4
    max_backoff_ms: Annotated[int, Field(strict=True, ge=0, le=30000)] = 1500
    probe_calls: Annotated[int, Field(strict=True, ge=0, le=8)] = 0
    probe_tokens: Annotated[int, Field(strict=True, ge=0, le=8192)] = 0

    @model_validator(mode="after")
    def check_limits(self):
        if self.min_samples > self.max_samples or bool(self.probe_calls) != bool(self.probe_tokens):
            raise ValueError("Invalid health window or independent probe budget")
        return self


class RejectionContract(BaseModel):
    model_config = ConfigDict(extra="forbid", frozen=True, hide_input_in_errors=True)

    key_id: str = Field(pattern=r"^[a-z0-9][a-z0-9._-]{0,63}$")
    key: SecretStr = Field(exclude=True, repr=False)

    @model_validator(mode="after")
    def check_key(self):
        if len(self.key.get_secret_value().encode()) < 32:
            raise ValueError("Rejection signing key must contain at least 32 bytes")
        return self

    def signature(self, attempt):
        return hmac.digest(
            self.key.get_secret_value().encode(),
            f"p11b:429:not-executed:unbilled:{attempt}".encode(),
            "sha256",
        ).hex()

    def verifies(self, receipt, attempt):
        return (
            isinstance(receipt, dict)
            and set(receipt) == {"status", "attempt_id", "signature"}
            and receipt["status"] == 429
            and receipt["attempt_id"] == attempt
            and isinstance(receipt["signature"], str)
            and re.fullmatch(r"[0-9a-f]{64}", receipt["signature"]) is not None
            and hmac.compare_digest(receipt["signature"], self.signature(attempt))
        )

    def receipt(self, error, attempt):
        if not isinstance(error, APIStatusError) or error.status_code != 429:
            return None
        try:
            if len(error.response.content) > 4096:
                return None
            body = error.response.json()
        except (ValueError, httpx.ResponseNotRead):
            return None
        if (
            not isinstance(body, dict)
            or set(body) != {"error"}
            or not isinstance(body["error"], dict)
            or set(body["error"]) != {"code", "attempt_id", "billable"}
            or body["error"]["code"] != "datapilot_pre_execution_rejected"
            or body["error"]["attempt_id"] != attempt
            or body["error"]["billable"] is not False
        ):
            return None
        receipt = {
            "status": 429,
            "attempt_id": attempt,
            "signature": error.response.headers.get("X-DataPilot-Rejection-Signature", ""),
        }
        return receipt if self.verifies(receipt, attempt) else None


def classify_failure(exc, *, returned=False):
    if returned:
        return "persistence"
    if isinstance(exc, APIStatusError):
        code = exc.status_code
        if code in (401, 403):
            return "auth"
        if code == 429:
            return "rate_limited"
        if code == 408:
            return "timeout"
        return "provider_5xx" if code >= 500 else "client_error"
    if isinstance(exc, APITimeoutError) or (
        isinstance(exc, AgentFailure) and exc.error.code == "MODEL_TIMEOUT"
    ):
        return "timeout"
    if isinstance(exc, APIConnectionError):
        cause = exc.__cause__
        for _ in range(8):
            if isinstance(cause, socket.gaierror):
                return "dns"
            if isinstance(cause, ssl.SSLError):
                return "tls"
            if not cause:
                break
            cause = cause.__cause__
        return "connect" if isinstance(exc.__cause__, httpx.ConnectError) else "network"
    if isinstance(exc, AgentFailure):
        return "cancelled" if exc.error.code == "CANCELLED" else "host_abort"
    if not isinstance(exc, Exception):
        return "cancelled"
    return "invalid_response"


def backoff_ms(header, attempt, *, now=None):
    delay = 0
    header = header.strip() if header else ""
    if header.isascii() and header.isdecimal():
        seconds = header.lstrip("0") or "0"
        # Saturate beyond the supported deadline without parsing an unbounded integer.
        delay = int(seconds[:12]) * 1000
    elif header and len(header) <= 64:
        try:
            date = parsedate_to_datetime(header)
            if date.tzinfo is not None:
                delta = date - (now or datetime.now(UTC))
                delay = max(0, int(delta.total_seconds() * 1000 + 0.999))
        except (ValueError, TypeError, OverflowError):
            pass
    return delay + 25 + int(attempt[-4:], 16) % 76
