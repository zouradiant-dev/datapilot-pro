"""Native maintenance and pre-dispatch P3 degradation controls."""

from uuid import uuid4

import pytest
from sqlalchemy import create_engine
from test_exact_metric_cache_postgres import metric, provision_host, run, start
from test_model_routing import routing_input
from test_model_routing_postgres import mock_endpoint
from test_provider_health import KEY, receipt_http

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.db.management import management_url
from datapilot.llm.failover import RejectionContract
from datapilot.persistence.backend import Backend, execute, json_value
from datapilot.persistence.provider_health import ProviderHealth
from datapilot.persistence.retention import Retainer

pytestmark = pytest.mark.integration


@pytest.fixture
def degraded_host(portable_pg, tmp_path, request):
    mode = request.param
    rejection = RejectionContract(key_id="fixture-v1", key=KEY)

    def respond(_body, headers):
        if mode == "signed":
            return receipt_http(rejection, headers["X-DataPilot-Attempt"])
        return (429 if mode == "unknown" else 401), {"error": "synthetic provider fault"}, {}

    with mock_endpoint("compatible-fixture", respond) as (url, wire):
        routing = routing_input(compatible=url)
        routing["profiles"] = routing["profiles"][1:]
        routing["allowed_profiles"] = ["compatible-local"]
        routing["failover"] = {"account_scope": "metric-fallback", "cooldown_seconds": 300}
        if mode == "signed":
            routing["profiles"][0]["rejection"] = {"key_id": rejection.key_id, "key": KEY}
        settings = Settings.model_validate(
            {**portable_pg.model_dump(), "llm_mode": "live", "model_routing": routing}
        )
        yield from provision_host(
            settings, tmp_path, wire, exact=mode == "open-exact", fallback=True
        )


@pytest.mark.parametrize("degraded_host", ["open-off", "open-exact"], indirect=True)
def test_open_provider_runs_original_verified_p3_without_model(degraded_host):
    client, store, settings, _, _, _, wire = degraded_host
    id_ = start(degraded_host)
    backend = Backend(settings.runtime_database_url.get_secret_value(), id_, store.policy.owner)
    try:
        config = settings.model_routing
        health = ProviderHealth(backend, config.failover)
        with health.window(health.key(config.profiles[0])) as window:
            window.open("health")
        evidence = metric(run(degraded_host, id_), "125.50")
        assert evidence and not wire
        state = client.get(f"/api/v1/tasks/{id_}").json()
        assert state["status"] == "completed"
        assert state["usage"]["calls"] == state["usage"]["reported_tokens"] == 0
        with backend.transaction() as conn:
            assert (
                execute(
                    conn,
                    "SELECT count(*) FROM execution.events WHERE run_id=:r "
                    "AND payload->>'node'='model_degradation' "
                    "AND payload->>'status'='verified_metric_preissue'",
                    r=id_,
                ).scalar_one()
                == 1
            )
            assert (
                execute(
                    conn,
                    "SELECT count(*) FROM execution.calls WHERE run_id=:r AND kind='model'",
                    r=id_,
                ).scalar_one()
                == 0
            )
    finally:
        backend.close()


@pytest.mark.parametrize("degraded_host", ["unknown", "auth", "signed"], indirect=True)
def test_issued_attempt_cannot_enter_deterministic_fallback(degraded_host):
    client, store, settings, _, _, _, wire = degraded_host
    id_ = start(degraded_host)
    assert run(degraded_host, id_).status_code == 403 and len(wire) == 1
    backend = Backend(settings.runtime_database_url.get_secret_value(), id_, store.policy.owner)
    try:
        with backend.transaction() as conn:
            rows = execute(
                conn, "SELECT kind,status FROM execution.calls WHERE run_id=:r", r=id_
            ).all()
            assert rows in [[("model", "uncertain")], [("model", "rejected")]]
            assert (
                execute(
                    conn,
                    "SELECT count(*) FROM execution.events WHERE run_id=:r "
                    "AND payload->>'node'='model_degradation'",
                    r=id_,
                ).scalar_one()
                == 0
            )
        state = client.get(f"/api/v1/tasks/{id_}").json()
        assert not state["report_available"] and state["usage"]["calls"] == 1
    finally:
        backend.close()


def test_cache_retention_dry_run_rechecks_plan_and_only_deletes_expired_entries(portable_pg):
    engine = Backend(portable_pg.runtime_database_url.get_secret_value(), str(uuid4()), "test")
    web = create_engine(management_url("web"), hide_parameters=True)
    retainer = Retainer(management_url("maintenance"))
    old, live = (uuid4().hex * 2 for _ in range(2))
    try:
        with web.begin() as conn:
            for key, age in ((old, -600), (live, 600)):
                execute(
                    conn,
                    "INSERT INTO execution.web_metric_cache VALUES "
                    "(:k,:k,'{}'::jsonb,:k,clock_timestamp()+make_interval(secs=>:age))",
                    k=key,
                    age=age,
                )
        with engine.engine.connect() as conn:
            runs_before = execute(conn, "SELECT count(*) FROM execution.runs").scalar_one()
        dry = retainer.cache_retention()
        assert dry["status"] == "dry_run"
        assert dry["counts"]["execution.web_metric_cache"] >= 1
        assert retainer.cache_retention() == dry
        with pytest.raises(AgentFailure, match="reviewed confirmation"):
            retainer.cache_retention(apply=True, confirm_hash=dry["plan_hash"])
        with web.begin() as conn:
            assert (
                execute(
                    conn,
                    "SELECT count(*) FROM execution.web_metric_cache WHERE cache_key=ANY(:keys)",
                    keys=[old, live],
                ).scalar_one()
                == 2
            )
            execute(
                conn,
                "UPDATE execution.web_metric_cache SET entry=CAST(:entry AS jsonb) "
                "WHERE cache_key=:k",
                k=old,
                entry=json_value({"changed": True}),
            )
        with pytest.raises(AgentFailure, match="plan changed"):
            retainer.cache_retention(apply=True, reviewed=True, confirm_hash=dry["plan_hash"])
        dry = retainer.cache_retention()
        purged = retainer.cache_retention(apply=True, reviewed=True, confirm_hash=dry["plan_hash"])
        assert purged["status"] == "purged"
        with web.connect() as conn:
            assert execute(
                conn,
                "SELECT cache_key FROM execution.web_metric_cache WHERE cache_key=ANY(:keys)",
                keys=[old, live],
            ).scalars().all() == [live]
        with engine.engine.connect() as conn:
            assert execute(conn, "SELECT count(*) FROM execution.runs").scalar_one() == runs_before
        with retainer.engine.connect() as conn:
            assert (
                execute(
                    conn,
                    "SELECT count(*) FROM execution.retention_audit WHERE plan_hash=:p",
                    p=dry["plan_hash"],
                ).scalar_one()
                == 1
            )
    finally:
        retainer.close()
        web.dispose()
        engine.close()
