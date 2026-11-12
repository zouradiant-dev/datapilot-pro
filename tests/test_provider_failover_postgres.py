"""P11B with isolated PG/MCP, cross-process restore and real loopback HTTP."""

import time
from concurrent.futures import ThreadPoolExecutor
from threading import Event
from uuid import uuid4

import pytest
from test_model_routing import routing_input
from test_model_routing_postgres import mock_endpoint, probe, records
from test_provider_health import KEY, receipt_http

from datapilot.llm.failover import RejectionContract
from datapilot.llm.routing import RoutingConfig
from datapilot.persistence.backend import Backend, execute
from datapilot.persistence.provider_health import ProviderHealth

pytestmark = pytest.mark.integration


@pytest.fixture
def endpoints(portable_pg):
    control = {"fault": None}
    contract = RejectionContract(key_id="fixture-v1", key=KEY)

    def intercept(body, headers):
        if body["messages"] == [{"role": "user", "content": "Reply with exactly OK."}]:
            assert not body.get("tools")
            return (
                200,
                {
                    "id": "health-local",
                    "object": "chat.completion",
                    "created": 1,
                    "model": "compatible-fixture",
                    "choices": [
                        {
                            "index": 0,
                            "message": {"role": "assistant", "content": "OK"},
                            "finish_reason": "stop",
                        }
                    ],
                    "usage": {"prompt_tokens": 4, "completion_tokens": 1, "total_tokens": 5},
                },
                {},
            )
        mode = control["fault"]
        if mode == "signed":
            return receipt_http(
                contract,
                headers["X-DataPilot-Attempt"],
                retry_after=control.get("retry_after", "0"),
            )
        if mode == "forged":
            return receipt_http(contract, "f" * 64)
        if mode == "disconnect":
            return "disconnect"
        if mode == "pause":
            control["received"].set()
            control["release"].wait(20)
            return 503, {"error": "response after cancel"}, {}
        if mode == "timeout":
            time.sleep(0.8)
            return 503, {"error": "late response"}, {}
        if isinstance(mode, int):
            return mode, {"error": "ordinary status without a receipt"}, {}
        return None

    with (
        mock_endpoint("deepseek-fixture") as backup,
        mock_endpoint("compatible-fixture", intercept) as primary,
    ):
        route = routing_input(backup[0], primary[0])
        route["profiles"][1]["rejection"] = {"key_id": contract.key_id, "key": KEY}
        route["failover"] = {
            "account_scope": "fixture-account",
            "min_samples": 1,
            "cooldown_seconds": 90,
            "probe_calls": 2,
            "probe_tokens": 2000,
            "max_in_flight": 2,
        }
        yield route, primary[1], backup[1], control, portable_pg


def with_health(settings, route, run):
    backend = Backend(settings.runtime_database_url.get_secret_value(), run, "local-user")
    config = RoutingConfig.model_validate(route)
    return backend, ProviderHealth(backend, config.failover), config.profiles[1]


def assert_unknown(settings, id_, routing, primary, backup, requests=1, *, options=None):
    before = (len(primary), len(backup))
    assert before == (requests, 0)
    assert probe("resume", id_, routing, expected=2, settings=options) == {
        "error": "RECOVERY_UNCERTAIN"
    }
    rows, ledger = records(settings, id_)
    assert len(rows) == 1 and rows[0]["status"] == "uncertain"
    assert rows[0]["model_route"]["attempt_number"] == 1
    receipt = ledger["state"]["receipts"][rows[0]["ticket"]]
    assert receipt[0] == "settled" and receipt[1] is None and receipt[2] > 0
    assert (len(primary), len(backup)) == before


@pytest.mark.parametrize("mode", [200, 401, 403, 429, 500, "forged", "disconnect", "timeout"])
def test_unproven_or_unauthorized_http_result_never_switches(endpoints, mode):
    route, primary, backup, control, settings = endpoints
    control["fault"] = mode
    if mode == "timeout":
        route["profiles"][1]["timeout_ms"] = 350
    id_ = str(uuid4())
    run = probe("start", id_, route)
    assert run["error"]["code"] == (
        "MODEL_ROUTE_AUTH" if mode in {401, 403} else "RECOVERY_UNCERTAIN"
    )
    assert_unknown(settings, id_, route, primary, backup)
    if mode in {401, 403}:
        new = probe("start", str(uuid4()), route)
        assert new["error"]["code"] == "MODEL_ROUTE_AUTH"
        assert (len(primary), len(backup)) == (1, 0)


@pytest.mark.parametrize("cut,count", [("model_issued", 0), ("model_response", 1)])
def test_crash_after_issue_does_not_switch_in_a_fresh_process(endpoints, cut, count):
    route, primary, backup, _, settings = endpoints
    id_ = str(uuid4())
    probe("start", id_, route, cut=cut, cut_count=1, expected=91)
    assert_unknown(settings, id_, route, primary, backup, count)


def test_inflight_cancel_preserves_uncertain_attempt(endpoints):
    route, primary, backup, control, settings = endpoints
    control.update(fault="pause", received=Event(), release=Event())
    id_ = str(uuid4())
    backend = Backend(settings.runtime_database_url.get_secret_value(), id_, "local-user")
    try:
        with ThreadPoolExecutor(max_workers=1) as pool:
            running = pool.submit(probe, "start", id_, route)
            try:
                assert control["received"].wait(35)
                backend.cancel()
                result = running.result(timeout=15)
                assert result["error"]["code"] == "CANCELLED"
            finally:
                control["release"].set()
        assert_unknown(settings, id_, route, primary, backup)
    finally:
        backend.close()


def test_signed_rejection_switches_once_and_committed_backup_replays(endpoints):
    route, primary, backup, control, settings = endpoints
    id_ = str(uuid4())
    control["fault"] = "signed"
    probe("start", id_, route, cut="model_committed", cut_count=1, expected=91)
    assert (len(primary), len(backup)) == (1, 1)
    rows, ledger = records(settings, id_)
    rejection, retry = sorted(rows, key=lambda r: r["model_route"]["attempt_number"])
    assert rejection["status"] == "rejected" and retry["status"] == "complete"
    assert retry["model_route"]["prior_rejection"] == rejection["model_route"]["attempt_id"]
    assert retry["call_key"] == rejection["call_key"] + ":retry:2"
    assert ledger["state"]["receipts"][rejection["ticket"]][:2] == ["settled", 0]
    complete = probe("resume", id_, route)
    assert complete["status"] == "succeeded"
    assert complete["result"]["result"]["rows"] == [[240]]
    assert complete["usage"]["calls"] == 4 and complete["usage"]["reported_tokens"] == 90
    assert probe("resume", id_, route)["usage"] == complete["usage"]
    assert probe("inspect", id_, route)["unknown"] is False
    assert (len(primary), len(backup)) == (1, 3)


@pytest.mark.parametrize("limit", ["backoff", "budget"])
def test_signed_rejection_respects_backoff_and_original_call_budget(endpoints, limit):
    route, primary, backup, control, settings = endpoints
    control["fault"] = "signed"
    options = None
    if limit == "backoff":
        control["retry_after"] = "120"
    else:
        options = {"max_model_calls": 1}
    id_ = str(uuid4())
    result = probe("start", id_, route, settings=options)
    assert result["error"]["code"] == "MODEL_ROUTE_REJECTED"
    rows, _ = records(settings, id_)
    assert len(rows) == 1 and rows[0]["status"] == "rejected"
    assert (len(primary), len(backup)) == (1, 0)


def test_committed_rejection_does_not_reopen_retry_deadline_after_crash(endpoints):
    route, primary, backup, control, settings = endpoints
    control["fault"] = "signed"
    id_ = str(uuid4())
    probe("start", id_, route, cut="model_rejected_committed", cut_count=1, expected=91)
    result = probe("resume", id_, route)
    assert result["error"]["code"] == "MODEL_ROUTE_REJECTED"
    rows, _ = records(settings, id_)
    assert len(rows) == 1 and rows[0]["status"] == "rejected"
    assert (len(primary), len(backup)) == (1, 0)


def test_persisted_circuit_bypasses_pre_issue_then_recovers_with_separate_probe(endpoints):
    route, primary, backup, control, settings = endpoints
    control["fault"] = 503
    failing = str(uuid4())
    assert probe("start", failing, route)["error"]["code"] == "RECOVERY_UNCERTAIN"
    backend, health, profile = with_health(settings, route, failing)
    try:
        assert health.snapshot(profile)["state"] == "open"
        next_run = str(uuid4())
        result = probe("start", next_run, route)
        assert result["status"] == "succeeded" and (len(primary), len(backup)) == (1, 3)
        rows, _ = records(settings, next_run)
        planner = next(r for r in rows if r["kind"] == "model" and r["account"] == "root")
        assert planner["model_route"]["bypassed"] == {"compatible-local": "open"}
        assert planner["model_route"]["attempt_number"] == 1

        with backend.engine.begin() as conn:
            execute(
                conn,
                "UPDATE execution.provider_health SET "
                "state=jsonb_set(state,'{open_until}','1') WHERE health_key=:k",
                k=health.key(profile),
            )
        control["fault"] = None
        half_open = str(uuid4())
        result = probe("start", half_open, route)
        assert result["status"] == "succeeded"
        assert (len(primary), len(backup)) == (3, 5)
        assert primary[1][1]["messages"] == [{"role": "user", "content": "Reply with exactly OK."}]
        assert result["usage"]["calls"] == 3 and result["usage"]["reported_tokens"] == 90
        snapshot = health.snapshot(profile)
        assert snapshot["state"] == "closed"
        assert (snapshot["probe_calls"], snapshot["probe_tokens"]) == (1, 5)
        assert snapshot["probe_usage_complete"] and snapshot["p95_ms"] >= 0
    finally:
        backend.close()


def test_pg_health_claims_are_atomic_across_run_ids(endpoints):
    route, _, _, _, settings = endpoints
    backend, health, profile = with_health(settings, route, str(uuid4()))

    def claim(_):
        other, controller, same = with_health(settings, route, str(uuid4()))
        try:
            return controller.claim(same, 10000, 500)
        finally:
            other.close()

    try:
        with ThreadPoolExecutor(max_workers=6) as pool:
            claims = list(pool.map(claim, range(6)))
        winners = [permit for permit, _ in claims if permit]
        assert len(winners) == 2 and health.snapshot(profile)["in_flight"] == 2
        assert [reason for permit, reason in claims if not permit] == ["busy"] * 4
        for permit in winners:
            health.finish(permit)
        assert health.snapshot(profile)["in_flight"] == 0
    finally:
        backend.close()
