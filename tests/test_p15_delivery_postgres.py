"""P15 real PostgreSQL, scoped P14 evidence, P6C sessions and process-loss controls."""

import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from datetime import timedelta
from pathlib import Path
from threading import Barrier
from uuid import UUID

import pytest
from fastapi.testclient import TestClient
from test_p14_investigation_postgres import cell as cell
from test_p14_investigation_postgres import materialize, policy

from datapilot.contracts import AgentFailure
from datapilot.db.management import management_url
from datapilot.operations.delivery import Delivery, PreferencesUpdate
from datapilot.operations.investigation import InvestigationHost
from datapilot.persistence.backend import execute
from datapilot.persistence.management import runtime_init
from datapilot.persistence.session import run_async
from datapilot.web.app import create_app
from datapilot.web.store import WebStore, token_hash

pytestmark = pytest.mark.integration

CRASH = """
import os, sys
from pathlib import Path
from datapilot.config import Settings
from datapilot.db.management import management_url
from datapilot.operations.delivery import Delivery
from datapilot.web.config import load_policy
from datapilot.web.store import WebStore
store = WebStore(management_url("web"), load_policy(Path(sys.argv[1])))
def cut(point):
    if point == sys.argv[2]:
        os._exit(91)
Delivery(store, Settings(llm_mode="fake", api_key=None)).work_once(cut)
raise SystemExit(92)
"""


@pytest.fixture
def prepared(cell, tmp_path, monkeypatch):
    runtime_init()
    signal, signal_id = run_async(materialize(cell, tmp_path / "source", monkeypatch))
    host_policy = cell.web.policy.model_copy(update={"proactive_delivery": True})
    store = WebStore(management_url("web"), host_policy)
    try:
        host = InvestigationHost(cell.settings, store, policy(signal, "template"))
        delivery = Delivery(store, cell.settings)
        yield cell, host, delivery, signal, signal_id
    finally:
        store.close()


def counts(cell):
    with cell.owner.begin() as conn:
        tables = {
            "outbox": "execution.p15_outbox",
            "inbox": "execution.p15_inbox",
            "proposals": "execution.p15_action_proposals",
            "approvals": "execution.p15_approval_records",
            "runs": "execution.runs",
            "customers": "saas.customers",
        }
        return {
            key: conn.exec_driver_sql("SELECT count(*) FROM " + name).scalar_one()
            for key, name in tables.items()
        }


def expire_lease(cell, id_):
    with cell.owner.begin() as conn:
        execute(
            conn,
            "UPDATE execution.p15_outbox SET lease_until=clock_timestamp() WHERE id=:id",
            id=id_,
        )


def bootstrap(client, policy):
    client.headers["Origin"] = policy.ui_origin
    session = client.post(
        "/api/v1/session", headers={"X-DataPilot-Host-Key": policy.secret.get_secret_value()}
    )
    assert session.status_code == 200, session.json()
    client.headers["X-CSRF-Token"] = session.json()["csrf_token"]


def save(folder, name, result):
    path = Path(os.getenv("DATAPILOT_P15_OUTPUT", str(folder))) / (name + ".json")
    path.write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")


def test_verified_publication_crash_and_inbox_api(prepared, tmp_path):
    cell, host, delivery, signal, signal_id = prepared
    with pytest.raises(AgentFailure, match="No prior dispatch"):
        run_async(host.publish_existing(signal_id, delivery.admit))
    assert counts(cell)["runs"] == counts(cell)["outbox"] == 0
    confirmed = run_async(host.dispatch(signal_id))
    assert confirmed["status"] == "completed" and confirmed["usage"]["calls"] == 0
    app = create_app(policy=delivery.store.policy, settings=cell.settings, dispatch=False)
    prefix = "/api/v1/proactive"
    with TestClient(app, base_url="http://localhost") as client:
        assert client.get(prefix + "/inbox").status_code == 403
        bootstrap(client, delivery.store.policy)
        assert client.get(prefix + "/preferences").json()["subscribed"] is False
        pref = {"expected_version": 0, "subscribed": True}
        assert (
            client.post(
                prefix + "/preferences", json=pref, headers={"X-CSRF-Token": "bad"}
            ).status_code
            == 403
        )
        assert client.post(prefix + "/preferences", json=pref).json()["version"] == 1
        assert client.post(prefix + "/preferences", json=pref).status_code == 409
        assert delivery.switch(True)["enabled"]
        queued = run_async(host.publish_existing(signal_id, delivery.admit))
        assert queued["status"] == "queued", queued
        replay = run_async(host.publish_existing(signal_id, delivery.admit))
        assert replay["status"] == "duplicate" and replay["delivery_id"] == queued["delivery_id"]
        id_ = UUID(queued["delivery_id"])
        assert client.get(prefix + "/inbox").json() == {"items": []}
        cfg = delivery.store.policy.model_dump(mode="json")
        cfg["secret"] = delivery.store.policy.secret.get_secret_value()
        host_file = tmp_path / "host.json"
        host_file.write_text(json.dumps(cfg), encoding="utf-8")
        for point in ("after_claim", "after_inbox_insert", "after_commit"):
            result = subprocess.run(
                [sys.executable, "-c", CRASH, str(host_file), point],
                timeout=35,
                capture_output=True,
                text=True,
            )
            assert result.returncode == 91, result.stderr
            if point != "after_commit":
                assert delivery.status(id_)["status"] == "claimed"
                assert counts(cell)["inbox"] == counts(cell)["proposals"] == 0
                expire_lease(cell, id_)
        assert delivery.status(id_) == {"status": "sent", "reason": None, "attempts": 3}
        assert delivery.work_once() == {"status": "idle"}
        item = client.get(prefix + "/inbox").json()["items"][0]
        assert item["state"] == "unread" and item["decision"] is None
        assert item["verified_goals"] == 2 and item["run_id"] == confirmed["run_id"]
        assert "receipt" not in item and "report" not in item and "actor_sha256" not in item
        approval = prefix + f"/proposals/{id_}/decision"
        assert (
            client.post(approval, json={"decision": "approved", "kind": "other"}).status_code == 422
        )
        assert (
            client.post(
                approval, json={"decision": "approved"}, headers={"X-CSRF-Token": ""}
            ).status_code
            == 403
        )
        other = create_app(
            policy=delivery.store.policy.model_copy(update={"owner": "second-local-owner"}),
            settings=cell.settings,
            dispatch=False,
        )
        with TestClient(other, base_url="http://localhost") as wrong:
            bootstrap(wrong, other.state.store.policy)
            assert wrong.post(approval, json={"decision": "approved"}).status_code == 403
            assert wrong.get(prefix + "/inbox").json() == {"items": []}
        assert client.post(approval, json={"decision": "approved"}).json() == {
            "decision": "approved"
        }
        assert client.post(approval, json={"decision": "approved"}).status_code == 200
        assert client.post(approval, json={"decision": "rejected"}).status_code == 409
        assert client.get(prefix + "/inbox").json()["items"][0]["state"] == "unread"
        feedback = prefix + f"/inbox/{id_}/feedback"
        assert client.post(feedback, json={"state": "acknowledged"}).json() == {
            "state": "acknowledged"
        }
        assert client.post(feedback, json={"state": "ignored"}).json() == {"state": "ignored"}
        assert counts(cell) == {
            "outbox": 1,
            "inbox": 1,
            "proposals": 1,
            "approvals": 1,
            "runs": 1,
            "customers": 0,
        }
        with delivery.store.transaction() as conn:
            execute(
                conn,
                "UPDATE execution.web_datasets SET enabled=false "
                "WHERE owner=:owner AND dataset_id=:id AND version=:version",
                owner=delivery.owner,
                id=signal.dataset_id,
                version=signal.dataset_version,
            )
        assert client.get(prefix + "/inbox").json() == {"items": []}
        assert client.post(approval, json={"decision": "approved"}).status_code == 403
    with cell.owner.begin() as conn:
        audit = (
            conn.exec_driver_sql("SELECT event FROM execution.p15_delivery_audit ORDER BY event_id")
            .scalars()
            .all()
        )
        assert audit.count("sent") == audit.count("approved") == 1 and audit.count("claimed") == 3
        # Append-only receipt is a fixed projection, not a copy of reports or call arguments.
        body = conn.exec_driver_sql("SELECT receipt FROM execution.p15_outbox").scalar_one()
        assert not ({"report", "claims", "markdown", "question", "evidence", "actor"} & body.keys())
    save(
        tmp_path,
        "verified-inbox",
        {
            "run_id": confirmed["run_id"],
            "delivery_id": str(id_),
            "audit": audit,
            "counts": counts(cell),
            "external_calls": 0,
        },
    )


def test_policy_order_capacity_two_consumers(prepared, tmp_path):
    cell, host, delivery, _, signal_id = prepared
    assert run_async(host.dispatch(signal_id))["status"] == "completed"
    # Reuse an actual verified receipt as input for synthetic timing and storm controls.
    captured = []

    def capture(_conn, *args):
        captured.extend(args)
        return {"status": "captured"}

    assert run_async(host.publish_existing(signal_id, capture)) == {"status": "captured"}
    projection, event, snapshot, rag, runtime = captured
    start = event.references[-1].window.end_exclusive

    def simulate(days, severity="warning", family=None):
        last = event.references[-1]
        offset = timedelta(days=days)
        window = last.window.model_copy(
            update={"start": last.window.start + offset, "end_exclusive": start + offset}
        )
        signal = event.model_copy(
            update={
                "severity": severity,
                "references": [*event.references[:-1], last.model_copy(update={"window": window})],
                "policy_id": family or event.policy_id,
            }
        )
        with delivery.store.transaction() as conn:
            return delivery.admit(conn, projection, signal, snapshot, rag, runtime)

    assert simulate(-224)["reason"] == "delivery_stopped"
    delivery.switch(True)
    token, _ = delivery.store.session()
    actor = token_hash(token)
    assert simulate(-196)["reason"] == "unsubscribed"
    delivery.preferences(
        actor, PreferencesUpdate(expected_version=0, subscribed=True, mute_seconds=60)
    )
    assert simulate(-168)["reason"] == "muted"
    delivery.preferences(actor, PreferencesUpdate(expected_version=1, subscribed=True))
    first = simulate(0)
    assert first["status"] == "queued"
    assert simulate(28)["reason"] == "cooldown"
    critical = simulate(56, "critical")
    assert critical["status"] == "queued"
    assert simulate(-28)["reason"] == "stale_window"
    barrier = Barrier(2, timeout=8)

    def claim():
        barrier.wait()
        return delivery.claim()

    with ThreadPoolExecutor(max_workers=2) as pool:
        left, right = pool.submit(claim), pool.submit(claim)
        claims = {str(row["id"]): row for row in (left.result(12), right.result(12))}
    assert set(claims) == {first["delivery_id"], critical["delivery_id"]}
    newer, older = claims[critical["delivery_id"]], claims[first["delivery_id"]]
    assert delivery.finish(newer["id"], newer["token"])["status"] == "sent"
    assert delivery.finish(older["id"], older["token"])["reason"] == "stale_window"
    assert delivery.finish(older["id"], older["token"])["status"] == "lease_lost"
    storm = [simulate(84, family=f"burst_{i}") for i in range(10)]
    assert [r["status"] for r in storm].count("queued") == 4
    assert [r["reason"] for r in storm].count("capacity") == 6
    active = delivery.claim()
    delivery.switch(False)
    delivery.switch(True)
    assert delivery.finish(active["id"], active["token"])["reason"] == "policy_changed"
    active = delivery.claim()
    delivery.preferences(actor, PreferencesUpdate(expected_version=2, subscribed=False))
    assert delivery.finish(active["id"], active["token"])["reason"] == "unsubscribed"
    active = delivery.claim()
    for _ in range(2):
        prior = active
        expire_lease(cell, active["id"])
        active = delivery.claim()
        assert active["id"] == prior["id"] and active["token"] != prior["token"]
        assert delivery.finish(prior["id"], prior["token"])["status"] == "lease_lost"
    expire_lease(cell, active["id"])
    assert delivery.claim()["status"] == "needs_reconciliation"
    assert delivery.status(active["id"])["reason"] == "lease_exhausted"
    assert delivery.inbox(actor) == []
    delivery.preferences(actor, PreferencesUpdate(expected_version=3, subscribed=True))
    assert len(delivery.inbox(actor)) == 1
    with cell.owner.begin() as conn:
        conn.exec_driver_sql("UPDATE execution.p15_preferences SET expires_at=clock_timestamp()")
    assert delivery.preferences(actor)["subscribed"] is False
    assert delivery.inbox(actor) == []
    assert counts(cell)["inbox"] == 1 and counts(cell)["approvals"] == 0
    save(
        tmp_path,
        "policy-controls",
        {
            "concurrent_claims": 2,
            "inbox": counts(cell)["inbox"],
            "storm_enqueued": 4,
            "storm_suppressed": 6,
            "lease_exhaustion": "needs_reconciliation",
            "external_calls": 0,
        },
    )


def test_revoke_after_claim(prepared, tmp_path):
    cell, host, delivery, signal, signal_id = prepared
    token, _ = delivery.store.session()
    actor = token_hash(token)
    delivery.preferences(actor, PreferencesUpdate(expected_version=0, subscribed=True))
    delivery.switch(True)
    assert run_async(host.dispatch(signal_id))["status"] == "completed"
    assert run_async(host.publish_existing(signal_id, delivery.admit))["status"] == "queued"
    claim = delivery.claim()
    with delivery.store.transaction() as conn:
        execute(
            conn,
            "UPDATE execution.web_datasets SET enabled=false "
            "WHERE owner=:owner AND dataset_id=:id AND version=:version",
            owner=delivery.owner,
            id=signal.dataset_id,
            version=signal.dataset_version,
        )
    result = delivery.finish(claim["id"], claim["token"])
    assert (result["status"], result["reason"]) == ("suppressed", "authorization_changed")
    assert counts(cell)["inbox"] == counts(cell)["proposals"] == 0
    save(tmp_path, "revocation-before-send", result)
