import asyncio
import socket
import ssl
from datetime import UTC, datetime

import httpx
import pytest
from openai import APIConnectionError, APIStatusError, APITimeoutError

from datapilot.llm.failover import (
    FailoverPolicy,
    RejectionContract,
    backoff_ms,
    classify_failure,
)
from datapilot.persistence.provider_health import HealthWindow

KEY = "local-synthetic-rejection-proof-key-not-a-credential"
ATTEMPT = "a" * 64


def receipt_http(contract, attempt, *, retry_after="0"):
    return (
        429,
        {
            "error": {
                "code": "datapilot_pre_execution_rejected",
                "attempt_id": attempt,
                "billable": False,
            }
        },
        {
            "X-DataPilot-Rejection-Signature": contract.signature(attempt),
            "Retry-After": retry_after,
        },
    )


def fault(code, body=None, headers=None):
    request = httpx.Request("POST", "http://127.0.0.1:18001")
    return APIStatusError(
        "opaque",
        response=httpx.Response(code, request=request, json=body, headers=headers),
        body=body,
    )


@pytest.mark.parametrize(
    "code,category",
    [
        (401, "auth"),
        (403, "auth"),
        (408, "timeout"),
        (429, "rate_limited"),
        (500, "provider_5xx"),
        (502, "provider_5xx"),
        (503, "provider_5xx"),
        (504, "provider_5xx"),
        (400, "client_error"),
    ],
)
def test_status_classification_does_not_prove_nonexecution(code, category):
    contract = RejectionContract(key_id="test", key=KEY)
    error = fault(code, {"error": "ordinary HTTP response"})
    assert classify_failure(error) == category
    assert contract.receipt(error, ATTEMPT) is None


@pytest.mark.parametrize(
    "cause,category",
    [
        (socket.gaierror(), "dns"),
        (ssl.SSLError(), "tls"),
        (httpx.ConnectError("x"), "connect"),
        (httpx.ReadError("x"), "network"),
    ],
)
def test_transport_classification_without_retry_inference(cause, category):
    error = APIConnectionError(request=httpx.Request("POST", "https://example.test"))
    error.__cause__ = cause
    assert classify_failure(error) == category
    assert classify_failure(error, returned=True) == "persistence"
    assert classify_failure(asyncio.CancelledError()) == "cancelled"
    assert classify_failure(APITimeoutError(error.request)) == "timeout"


def test_receipt_is_signed_and_bound_to_exact_status_and_attempt():
    contract = RejectionContract(key_id="test", key=KEY)
    code, body, headers = receipt_http(contract, ATTEMPT)
    accepted = contract.receipt(fault(code, body, headers), ATTEMPT)
    assert contract.verifies(accepted, ATTEMPT)
    assert contract.receipt(fault(code, body, headers), "b" * 64) is None
    assert contract.receipt(fault(503, body, headers), ATTEMPT) is None
    assert contract.receipt(fault(code, body, {}), ATTEMPT) is None
    assert contract.receipt(fault(code, {**body, "usage": {}}, headers), ATTEMPT) is None
    body["error"]["billable"] = True
    assert contract.receipt(fault(code, body, headers), ATTEMPT) is None
    assert KEY not in repr(contract) and "key" not in contract.model_dump()


def test_retry_after_is_not_shortened_and_jitter_is_bounded():
    now = datetime(2026, 11, 8, 0, 0, tzinfo=UTC)
    assert 2025 <= backoff_ms("2", ATTEMPT) <= 2100
    assert 2025 <= backoff_ms("  2\t", ATTEMPT) <= 2100
    assert 2025 <= backoff_ms("0" * 100 + "2", ATTEMPT) <= 2100
    assert backoff_ms("1000000000000", ATTEMPT) > 30_000
    assert 2025 <= backoff_ms("Sun, 08 Nov 2026 00:00:02 GMT", ATTEMPT, now=now) <= 2100
    assert 25 <= backoff_ms("bad header", ATTEMPT) <= 100


def test_health_window_prunes_scoped_samples_and_serializes_half_open_probe():
    policy = FailoverPolicy(
        account_scope="fixture",
        min_samples=2,
        max_samples=2,
        cooldown_seconds=2,
        window_seconds=10,
        max_in_flight=2,
        probe_calls=1,
        probe_tokens=200,
    )
    state = {"samples": [], "probes": [], "leases": {}, "open_until": 0, "reason": None}
    window = HealthWindow(policy, state, 0)
    assert window.claim("one", 100, 100) == (True, False)
    window.finish("one", "rate_limited", 3, None)
    assert window.phase == "closed"
    assert window.claim("two", 100, 100) == (True, False)
    window.finish("two", "timeout", 8, None)
    assert window.phase == "open"
    assert window.snapshot()["p95_ms"] == 8
    assert window.snapshot()["rate_limited_count"] == 1
    assert window.snapshot()["timeout_count"] == 1
    assert window.snapshot()["failure_rate"] == 1
    assert window.snapshot()["rate_limited_rate"] == window.snapshot()["timeout_rate"] == 0.5
    assert window.claim("bypass", 100, 100) == (False, "open")
    window = HealthWindow(policy, state, 2001)
    assert window.claim("probe", 100, 100) == (True, True)
    assert window.claim("racing-probe", 100, 100) == (False, "half_open")
    window = HealthWindow(policy, state, 7200)
    assert window.phase == "open"  # expired lease is conservative and its tokens remain held
    assert window.snapshot()["probe_tokens"] == 100
    window = HealthWindow(policy, state, 9300)
    assert window.claim("over-budget", 100, 100) == (False, "probe_budget")
    window = HealthWindow(policy, state, 15000)
    assert window.snapshot()["sample_count"] == window.snapshot()["probe_calls"] == 0
    assert window.claim("fresh-probe", 100, 100) == (True, True)
    window.finish("fresh-probe", "success", 2, 20)
    assert window.phase == "closed" and window.snapshot()["probe_tokens"] == 20
