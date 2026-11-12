"""TEN-07 controls for the existing local capacity domain, not global tenant QoS."""

import os
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from threading import Event
from types import SimpleNamespace
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from p10a_fixtures import p10a_cells as p10a_cells
from sqlalchemy import create_engine, text
from sqlalchemy.pool import NullPool
from test_model_routing_postgres import mock_endpoint
from test_p10a_tenant_postgres import Probe, fact, gate, membership, model_state, private, revoke
from test_p11d_capacity_postgres import (
    MODEL,
    dispatch,
    host_login,
    hosts,
    measured_task,
    planner,
    provision_invoice,
    settings_for,
    submit,
)
from test_web_goal_confirmation_postgres import decision

from datapilot.contracts import AgentFailure
from datapilot.db.management import management_url
from datapilot.persistence.backend import execute
from datapilot.web.app import create_app
from datapilot.web.config import HostPolicy
from datapilot.web.service_policy import ServicePolicy
from datapilot.web.service_quota import CONSUMER_SEED, ServiceQuota
from datapilot.web.store import WebStore

pytestmark = [pytest.mark.integration, pytest.mark.p10a]


@pytest.fixture
def capacity_pg(request, p10a_cells):
    if any(os.environ.get(key) != value for key, value in p10a_cells["capacity"].env.items()):
        pytest.fail(
            "P10A capacity test must use its dedicated synthetic role profile", pytrace=False
        )
    return request.getfixturevalue("portable_pg")


def test_ungoverned_dispatch_is_fenced_after_activation(capacity_pg, tmp_path):
    entered, release = Event(), Event()

    def reply(body, headers):
        entered.set()
        assert release.wait(45)
        return planner(MODEL)

    with mock_endpoint(MODEL, reply) as (url, wire):
        settings = settings_for(capacity_pg, url)
        local = HostPolicy(
            owner="capacity-legacy-" + uuid4().hex[:12],
            secret="p10a-synthetic-control-secret",
            data_dir=tmp_path / "legacy",
            api_host="testserver",
            ui_origin="http://localhost:8519",
        )
        app = create_app(policy=local, settings=settings, dispatch=False)
        with TestClient(app) as client:
            host_login(client, local)
            store = app.state.store
            legacy = SimpleNamespace(
                client=client,
                store=store,
                settings=settings,
                policy=local,
                tier="legacy",
                version="unmarked-v1",
                body=provision_invoice(client, store),
            )
            _, active = submit(legacy, "legacy-before-activation")
            _, waiting = submit(legacy, "legacy-pending-before-activation")
            with ThreadPoolExecutor(max_workers=1) as pool:
                worker = pool.submit(dispatch, legacy, active)
                try:
                    assert entered.wait(60)
                    policy = ServicePolicy(
                        version="capacity-cutover-probe-v1",
                        default_tier="basic",
                        tiers={
                            "basic": {
                                "max_active": 1,
                                "max_pending": 2,
                                "queue_timeout_seconds": 180,
                            }
                        },
                        global_active=1,
                        global_pending=2,
                        aging_seconds=120,
                    )
                    probe = WebStore(
                        management_url("web"),
                        local.model_copy(
                            update={
                                "owner": "capacity-cutover-" + uuid4().hex[:12],
                                "service_policy": policy,
                            }
                        ),
                    )
                    try:
                        with pytest.raises(AgentFailure) as rejected:
                            probe.publish_host_settings(probe.effective_settings(settings))
                        assert rejected.value.error.code == "SERVICE_POLICY_BUSY"
                        with store.transaction() as conn:
                            assert ServiceQuota.domain_policy(conn) is None
                    finally:
                        probe.close()
                finally:
                    release.set()
                assert worker.result(timeout=90)
            assert client.get(f"/api/v1/tasks/{active}/report").status_code == 200

            with hosts(settings, tmp_path / "governed", ranked=True) as governed:
                with pytest.raises(AgentFailure) as rejected:
                    store.publish_host_settings(settings)
                assert rejected.value.error.code == "SERVICE_POLICY_REQUIRED"
                for dispatch_step in (store.pending, lambda: store.dispatch_start(waiting)):
                    with pytest.raises(AgentFailure) as rejected:
                        dispatch_step()
                    assert rejected.value.error.code == "SERVICE_POLICY_REQUIRED"
                denied = client.post(
                    "/api/v1/tasks", json=legacy.body, headers={"Idempotency-Key": uuid4().hex}
                )
                assert denied.status_code == 403
                assert denied.json()["error"]["code"] == "SERVICE_POLICY_REQUIRED"
                assert not dispatch(legacy, waiting)
                stale = store.run(waiting)
                assert stale["processed_seq"] < stale["command_seq"] and len(wire) == 1
                sample, run_id = submit(governed["pro"], "governed-after-cutover")
                assert dispatch(governed["pro"], run_id)
                assert measured_task(governed["pro"], run_id, sample)[0]["verified"]
                assert len(wire) == 2


def test_offline_high_tier_head_yields_free_slot(capacity_pg, tmp_path):
    with mock_endpoint(MODEL, lambda *_: planner(MODEL)) as (url, wire):
        settings = settings_for(capacity_pg, url)
        with hosts(settings, tmp_path, ranked=True, register_consumers=False) as h:
            basic, pro = h["basic"], h["pro"]
            pro_pin = pro.store.host_settings_hash(pro.store.settings_provider())
            high, high_id = submit(pro, "older-higher-priority")
            low, low_id = submit(basic, "newer-lower-priority")
            with basic.store.quota.consumer_lease(
                basic.store.engine, basic.store.host_settings_hash(basic.store.settings_provider())
            ):
                with pro.store.quota.consumer_lease(pro.store.engine, pro_pin):
                    assert high_id in pro.store.pending()
                    assert low_id not in basic.store.pending()
                # The Pro API and queued command still exist, but its consumer disconnected.
                reader = create_engine(
                    settings.reader_database_url.get_secret_value(), poolclass=NullPool
                )
                with reader.connect() as unrelated:
                    execute(
                        unrelated,
                        "SELECT pg_advisory_lock_shared(hashtextextended(:consumer,:seed))",
                        consumer=f"{pro.policy.owner}:{pro_pin}",
                        seed=CONSUMER_SEED,
                    )
                    assert low_id in basic.store.pending()
                assert dispatch(basic, low_id)
                waiting = pro.store.run(high_id)
                assert waiting["processed_seq"] < waiting["command_seq"]
                assert waiting["service_started_at"] is None and len(wire) == 1
                assert measured_task(basic, low_id, low)[0]["verified"]
            with pro.store.quota.consumer_lease(pro.store.engine, pro_pin):
                assert high_id in pro.store.pending()
                assert dispatch(pro, high_id)
                assert measured_task(pro, high_id, high)[0]["verified"]
                assert len(wire) == 2


def test_ten07_same_owner_cells_have_independent_capacity(p10a_cells, tmp_path):
    # Run this test after the tenant controls that use default no-policy dispatch.
    # Capacity activation is sticky and deliberately has no automatic rollback.
    owner = "p10a-capacity-shared-owner"
    subject = "capacity-reviewer"
    entered = {name: Event() for name in ("alpha", "beta")}
    release = Event()
    with ExitStack() as stack:
        hosts_by_cell = {}
        for name, signal in entered.items():
            cell = p10a_cells[name]
            membership(cell, {subject: "reviewer"})

            def reply(_body, _headers, started=signal):
                started.set()
                assert release.wait(45)
                return planner(MODEL)

            endpoint, wire = stack.enter_context(mock_endpoint(MODEL, reply))
            host = Probe(cell, tmp_path / name, endpoint, mode="capacity", owner=owner)
            stack.callback(host.close)
            assert host.login(subject)["status"] == 200
            invoice = host.call("invoice", name="capacity-shared-ledger", settled=5750)
            hosts_by_cell[name] = (host, wire, invoice["body"] | {"require_review": False})

        runs = {}
        key = uuid4().hex
        for name, (host, wire, body) in hosts_by_cell.items():
            headers = {"Idempotency-Key": key}
            runs[name] = host.ok("POST", "/tasks", json=body, headers=headers)["run_id"]
            assert host.login(subject, slot="refreshed")["status"] == 200
            assert (
                host.ok("POST", "/tasks", slot="refreshed", json=body, headers=headers)["run_id"]
                == runs[name]
            )
            denied = host.http("POST", "/tasks", slot="refreshed", json=body)
            assert denied["status"] == 429 and denied["body"]["error"]["code"] == "WEB_QUEUE_FULL"

            metric = body["metrics"][0]
            cid = host.ok("POST", "/conversations", slot="refreshed", json={})["conversation_id"]
            message = host.ok(
                "POST",
                f"/conversations/{cid}/messages",
                slot="refreshed",
                json={
                    "text": body["question"],
                    "selection": {
                        k: metric[k]
                        for k in (
                            "dataset_id",
                            "dataset_version",
                            "metric_id",
                            "metric_version",
                            "window",
                        )
                    },
                },
            )
            denied = host.http(
                "POST",
                f"/conversations/{cid}/messages/{message['message_id']}/launch",
                slot="refreshed",
                json=decision(message) if message.get("goal_contract") else {"confirmed": True},
            )
            assert denied["status"] == 429 and denied["body"]["error"]["code"] == "WEB_QUEUE_FULL"
            assert not wire

        assert runs["alpha"] != runs["beta"]
        for name, foreign in (("alpha", "beta"), ("beta", "alpha")):
            private(hosts_by_cell[name][0].http("GET", f"/tasks/{runs[foreign]}"))

        with ThreadPoolExecutor(max_workers=2) as pool:
            active = [
                pool.submit(host.call, "dispatch", run_id=runs[name])
                for name, (host, _, _) in hosts_by_cell.items()
            ]
            try:
                assert all(signal.wait(45) for signal in entered.values())
            finally:
                release.set()
            assert all(job.result(timeout=120) for job in active)

        for name, (host, wire, _) in hosts_by_cell.items():
            fact(host.ok("GET", f"/tasks/{runs[name]}/report"), "90.00")
            assert len(wire) == 1

        for name, (host, wire, body) in hosts_by_cell.items():
            foreign = hosts_by_cell["beta" if name == "alpha" else "alpha"][0]
            cancelled = host.ok("POST", "/tasks", json=body)["run_id"]
            private(foreign.http("POST", f"/tasks/{cancelled}/cancel", json={}))
            assert host.ok("GET", f"/tasks/{cancelled}")["status"] == "pending"
            assert host.ok("POST", f"/tasks/{cancelled}/cancel", slot="refreshed", json={})[
                "accepted"
            ]
            assert host.call("dispatch", run_id=cancelled)
            assert not host.call("dispatch", run_id=cancelled)
            assert host.ok("GET", f"/tasks/{cancelled}")["status"] == "cancelled"
            row = host.call("row", run_id=cancelled)
            assert row["cancel_requested"] and row["processed_seq"] == row["command_seq"]

            expired = host.ok("POST", "/tasks", json=body)["run_id"]
            with host.cell.engine("owner") as engine, engine.begin() as conn:
                assert (
                    conn.execute(
                        text(
                            "UPDATE execution.web_runs "
                            "SET service_queue_deadline=clock_timestamp() "
                            "WHERE run_id=:run AND owner=:owner AND service_started_at IS NULL "
                            "AND processed_seq<command_seq"
                        ),
                        {"run": expired, "owner": owner},
                    ).rowcount
                    == 1
                )
            # Exercise the normal claim path with a deliberately elapsed synthetic deadline.
            assert not host.call("dispatch", run_id=expired)
            assert not host.call("dispatch", run_id=expired)
            task = host.ok("GET", f"/tasks/{expired}")
            assert task["status"] == "failed" and task["error"]["code"] == "WEB_QUEUE_TIMEOUT"
            row = host.call("row", run_id=expired)
            assert row["service_started_at"] is None and row["processed_seq"] == row["command_seq"]
            assert model_state(host.cell, cancelled) == ([], None, [0, 0, 0])
            assert model_state(host.cell, expired) == ([], None, [0, 0, 0])
            assert len(wire) == 1

        alpha, wire, body = hosts_by_cell["alpha"]
        approver = "capacity-stale-approver"
        membership(alpha.cell, {approver: "reviewer"})
        assert alpha.login(approver, slot="approver")["status"] == 200
        stale = alpha.start(body | {"require_review": True}, approved=False)
        alpha.approve(stale, slot="approver")
        prior = alpha.call("row", run_id=stale)
        assert prior["action"] == "approve" and prior["processed_seq"] < prior["command_seq"]
        revoke(alpha.cell, approver)
        assert alpha.call("dispatch", run_id=stale)
        blocked = alpha.call("row", run_id=stale)
        assert (
            blocked["status_hint"] == "blocked" and blocked["last_error"]["code"] == "WEB_FORBIDDEN"
        )
        assert blocked["processed_seq"] == blocked["command_seq"] == prior["command_seq"]
        private(alpha.http("GET", f"/tasks/{stale}/report"))
        assert not alpha.call("dispatch", run_id=stale)
        assert not model_state(alpha.cell, stale)[0] and len(wire) == 1
    gate(
        7,
        same_owner_subject_and_idempotency_key_isolated=True,
        simultaneous_independent_active_slots=2,
        refreshed_sessions_blocked=2,
        alternate_chat_launch_blocked=2,
        foreign_run_denials=2,
        verified_reports=2,
        foreign_cancel_denials=2,
        cancelled_before_runtime=2,
        expired_before_runtime=2,
        stale_approval_blocked_before_model=True,
        mock_requests=2,
    )
