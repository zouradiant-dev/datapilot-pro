"""The original Run's Journal takes priority over cross-request cache reuse."""

from uuid import uuid4

import pytest
from test_exact_metric_cache_postgres import metric, post, run
from test_p11c_publication_guard_postgres import approve, matrix_host
from test_provider_health import KEY, receipt_http

from datapilot.llm.failover import RejectionContract
from datapilot.persistence.backend import Backend, execute

pytestmark = pytest.mark.integration
ARMS = ("off", "wording_exact", "structure_exact")
CUTS = ("model_committed", "model_rejected_committed", "model_issued", "model_response")


@pytest.mark.parametrize("arm", ARMS)
@pytest.mark.parametrize("cut", CUTS)
def test_original_journal_precedes_newly_warmed_cache(
    portable_pg, tmp_path, arm, cut, *, recover=None
):
    contract = RejectionContract(key_id="matrix-rejection-v1", key=KEY)
    rejecting = cut == "model_rejected_committed"

    def intercept(headers):
        if rejecting:
            return receipt_http(contract, headers["X-DataPilot-Attempt"])

    with matrix_host(
        portable_pg,
        tmp_path,
        arm,
        intercept=intercept,
        rejection={"key_id": contract.key_id, "key": KEY},
    ) as host:
        client, store, settings, *_, wire = host
        target = approve(host)

        def fault(point):
            if point == cut:
                raise RuntimeError("Synthetic stop at the model Journal boundary")

        assert run(host, target, fault=fault).status_code == 403
        assert len(wire) == (0 if cut == "model_issued" else 1)
        backend = Backend(
            settings.runtime_database_url.get_secret_value(), target, store.policy.owner
        )
        try:

            def recorded():
                with backend.transaction() as conn:
                    return execute(
                        conn,
                        "SELECT call_key,status,payload_hash,usage,ticket,model_route_sha256 "
                        "FROM execution.calls WHERE run_id=:r AND kind='model'",
                        r=target,
                    ).one()

            def settlement(ticket):
                with backend.transaction() as conn:
                    state = execute(
                        conn, "SELECT payload FROM execution.ledger WHERE run_id=:r", r=target
                    ).scalar_one()["state"]
                    return state["receipts"].get(ticket)

            before = recorded()
            expected = {
                "model_committed": "complete",
                "model_rejected_committed": "rejected",
                "model_issued": "issued",
                "model_response": "uncertain",
            }[cut]
            assert before.status == expected
            if expected in {"complete", "rejected"}:
                assert before.payload_hash
                assert before.usage["total_tokens"] == (30 if expected == "complete" else 0)
            prior_settlement = settlement(before.ticket)
            rejecting = False
            warm = metric(run(host, approve(host)), "247.99")
            http_before_resume = len(wire)
            if expected in {"issued", "uncertain"}:
                denied = client.post(
                    f"/api/v1/tasks/{target}/resume",
                    json={},
                    headers={"Idempotency-Key": uuid4().hex},
                )
                assert denied.status_code == 403
                # Exercise recovery of an already queued command independently of the HTTP gate.
                store.command(uuid4().hex, "resume", {}, run_id=target)
            else:
                post(client, f"/tasks/{target}/resume", {})
            if recover is None:
                response = run(host, target)
            else:
                recover(host, target)
                response = client.get(f"/api/v1/tasks/{target}/report")
            row = store.run(target)
            after = recorded()
            assert row["processed_seq"] == row["command_seq"]
            assert row["cache_hit"] is None and len(wire) == http_before_resume
            settled = settlement(after.ticket)
            if expected != "issued":
                assert settled == prior_settlement
            if expected == "complete":
                assert metric(response, "247.99") != warm
                assert row["status_hint"] == "succeeded" and after == before
            else:
                view = client.get(f"/api/v1/tasks/{target}")
                assert view.status_code == 200
                assert response.status_code == 403 and "facts" not in response.json()
                assert row["status_hint"] != "succeeded"
                if expected == "rejected":
                    assert view.json()["error"]["code"] == "MODEL_ROUTE_REJECTED"
                    assert after == before
                else:
                    assert view.json()["error"]["code"] == "RECOVERY_UNCERTAIN"
                    assert after.status == "uncertain"
                    assert tuple(after)[2:] == tuple(before)[2:]
                    assert after.call_key == before.call_key
                    assert settled[:2] == ["settled", None] and settled[2] > 0
        finally:
            backend.close()


@pytest.mark.parametrize("arm", ARMS)
def test_fresh_run_uses_cache_only_in_enabled_modes(portable_pg, tmp_path, arm):
    with matrix_host(portable_pg, tmp_path, arm) as host:
        _, store, *_, wire = host
        seed = metric(run(host, approve(host)), "247.99")
        target = approve(host)
        result = metric(run(host, target), "247.99")
        hit = arm != "off"
        assert (result == seed) is hit
        assert bool(store.run(target)["cache_hit"]) is hit
        assert len(wire) == (1 if hit else 2)
