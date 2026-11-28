"""Structural review, key isolation and recovery through the local Web product."""

import json
import sys
from pathlib import Path
from uuid import uuid4

import pytest
from test_exact_metric_cache_postgres import metric, post, provision_host, run

from datapilot.persistence.backend import Backend, execute, json_value
from datapilot.persistence.session import run_async
from datapilot.web.cli import main
from datapilot.web.metric_cache import ReviewedMetric, review_structure
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration
PLAN = Path(__file__).parents[1] / "docs/research/p11c-structural-cache-admission-v2.json"


@pytest.fixture
def structure_host(portable_pg, tmp_path):
    data = json.loads(PLAN.read_bytes())["fixtures"]
    definition = data["definitions"]["A"]
    fixture = {
        **definition,
        "columns": data["schema"],
        "amount_column": "amount",
        "metric": definition["metric_id"],
        "host_reviewed_aliases_for_january": list(definition["host_reviewed_questions"].values()),
    }
    yield from provision_host(
        portable_pg, tmp_path, None, exact=False, structural=True, fixture=fixture
    )


def pending(host, **changes):
    client, store, settings, default, *_ = host
    id_ = post(client, "/tasks", {**default, **changes})["run_id"]
    assert run_async(execute_one(settings, store, id_))
    return id_


def confirm(host, id_):
    post(host[0], f"/tasks/{id_}/approve", {"confirmed": True})


def stage(store, id_):
    plan = review_structure(store, id_)
    assert (
        review_structure(store, id_, reviewed=True, confirm_hash=plan["review_sha256"])["status"]
        == "reviewed"
    )
    return plan["review_sha256"]


def ready(host, **changes):
    id_ = pending(host, **changes)
    stage(host[1], id_)
    confirm(host, id_)
    return id_


def alias():
    return json.loads(PLAN.read_bytes())["fixtures"]["definitions"]["A"]["host_reviewed_questions"][
        "alias_1"
    ]


def test_local_cli_review_binds_run_and_different_words_reuse_original_evidence(
    structure_host, tmp_path, monkeypatch, capsys
):
    client, store, _, default, *_ = structure_host
    seed = pending(structure_host)
    host_path = tmp_path / "synthetic-policy.json"
    body = store.policy.model_dump(mode="json")
    body["secret"] = store.policy.secret.get_secret_value()
    host_path.write_text(json.dumps(body), encoding="utf-8")
    cli = ["datapilot-web", "--host-file", str(host_path), "metric-cache-review", seed]
    monkeypatch.setattr(sys, "argv", cli)
    assert main() == 0
    plan = json.loads(capsys.readouterr().out)
    assert plan["report_scope"]["question"] == default["question"]
    monkeypatch.setattr(sys, "argv", [*cli, "--reviewed", "--confirm-hash", plan["review_sha256"]])
    assert main() == 0
    assert json.loads(capsys.readouterr().out)["status"] == "reviewed"
    assert store.run(seed)["cache_approval"] is None
    confirm(structure_host, seed)
    evidence = metric(run(structure_host, seed), "247.99")
    second = ready(structure_host, question=alias())
    a, b = (store.run(id_) for id_ in (seed, second))
    assert a["cache_approval"]["structure_sha256"] != b["cache_approval"]["structure_sha256"]
    assert a["payload"]["question"] != b["payload"]["question"]
    assert ReviewedMetric(store, a).key == ReviewedMetric(store, b).key
    assert metric(run(structure_host, second), "247.99") == evidence
    assert client.get(f"/api/v1/tasks/{second}").json()["usage"]["calls"] == 0
    assert store.run(second)["cache_hit"]["evidence"] == evidence


def test_ordinary_approval_and_forged_client_receipt_do_not_enable_structure(structure_host):
    client, store, _, _, *_ = structure_host
    seed = ready(structure_host)
    evidence = metric(run(structure_host, seed), "247.99")
    second = pending(structure_host, question=alias())
    response = client.post(
        f"/api/v1/tasks/{second}/approve",
        json={"confirmed": True, "structure_sha256": "0" * 64},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert response.status_code == 422
    confirm(structure_host, second)
    assert store.run(second)["cache_approval"] is None
    assert metric(run(structure_host, second), "247.99") != evidence
    assert store.run(second)["cache_hit"] is None


def test_shifted_window_has_separate_structure_key(structure_host):
    _, store, _, default, *_ = structure_host
    seed = ready(structure_host)
    evidence = metric(run(structure_host, seed), "247.99")
    shifted = ready(
        structure_host,
        metrics=[
            {
                **default["metrics"][0],
                "window": {"start": "2026-04-02", "end_exclusive": "2026-05-01"},
            }
        ],
    )
    assert (
        ReviewedMetric(store, store.run(seed)).key != ReviewedMetric(store, store.run(shifted)).key
    )
    assert metric(run(structure_host, shifted), "94.74") != evidence


def test_review_cannot_be_transplanted_to_another_run(structure_host):
    client, store, *_ = structure_host
    seed, second = pending(structure_host), pending(structure_host, question=alias())
    stage(store, seed)
    with store.transaction() as conn:
        execute(
            conn,
            "UPDATE execution.web_runs SET structural_review=CAST(:p AS jsonb) WHERE run_id=:r",
            r=second,
            p=json_value(store.run(seed, conn)["structural_review"]),
        )
    response = client.post(
        f"/api/v1/tasks/{second}/approve",
        json={"confirmed": True},
        headers={"Idempotency-Key": uuid4().hex},
    )
    assert response.status_code == 403 and "METRIC_REVIEW_STALE" in response.text
    assert store.run(second)["cache_approval"] is None


def test_review_revoked_after_proof_prevents_publication(structure_host):
    client, store, *_ = structure_host
    seed = ready(structure_host)
    evidence = metric(run(structure_host, seed), "247.99")
    second = ready(structure_host, question=alias())
    observed = []

    def fault(point):
        if point == "metric_cache_before_publish":
            observed.append(store.run(second)["cache_hit"])
            assert review_structure(store, second, revoke=True)["status"] == "revoked"

    assert run(structure_host, second, fault=fault).status_code == 403
    assert observed and observed[0]["evidence"] == evidence
    assert store.run(second)["last_error"]["code"] == "METRIC_REVIEW_STALE"
    assert metric(client.get(f"/api/v1/tasks/{seed}/report"), "247.99") == evidence


def test_committed_model_response_precedes_newly_warmed_structure(structure_host):
    _, store, settings, *_ = structure_host
    original = ready(structure_host)

    def fault(point):
        if point == "model_committed":
            raise RuntimeError("Synthetic interruption after response commit")

    assert run(structure_host, original, fault=fault).status_code == 403
    seed = ready(structure_host, question=alias())
    warm_evidence = metric(run(structure_host, seed), "247.99")
    backend = Backend(
        settings.runtime_database_url.get_secret_value(), original, store.policy.owner
    )
    try:

        def recorded_model():
            with backend.transaction() as conn:
                return execute(
                    conn,
                    "SELECT call_key,status,payload_hash FROM execution.calls "
                    "WHERE run_id=:r AND kind='model'",
                    r=original,
                ).one()

        before = recorded_model()
        assert before.status == "complete"
        store.command(uuid4().hex, "resume", {}, run_id=original)
        assert metric(run(structure_host, original), "247.99") != warm_evidence
        assert recorded_model() == before and store.run(original)["cache_hit"] is None
    finally:
        backend.close()
