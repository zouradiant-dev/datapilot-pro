"""Real PG/MCP pilot with two imported versions and independently verified amounts."""

from decimal import Decimal
from io import BytesIO
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi.testclient import TestClient
from openpyxl import load_workbook
from test_web_postgres import api as api
from test_web_postgres import import_sample, post

from datapilot.persistence.backend import execute
from datapilot.persistence.session import run_async
from datapilot.web.app import create_app
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration
PATH = "/api/v1/tasks/revenue-revisions"


def cutoff(store):
    with store.transaction() as conn:
        return conn.exec_driver_sql("SELECT clock_timestamp()").scalar_one().isoformat()


def import_late_invoice(client, store, first):
    dataset_id, version = first["dataset_id"], first["dataset_version"]
    original = store.dataset(dataset_id, version)
    display_name = original["schema"]["name"].split(" ", 1)[1]
    source = Path(__file__).parents[1] / "tests/fixtures/semantics/saas_metrics.xlsx"
    book = load_workbook(source)
    book["invoices"].append(["i-late", "c1", 5000, "2025-10-31", "paid", "CNY"])
    modified = BytesIO()
    book.save(modified)
    result = client.post(
        "/api/v1/uploads",
        files={
            "file": (
                "late.xlsx",
                modified.getvalue(),
                "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
            )
        },
    )
    assert result.status_code == 200, result.text
    proposal = result.json()
    upload = "/api/v1/uploads/" + proposal["upload_id"]
    reviewed = post(
        client,
        upload + "/confirm",
        {"proposal_sha256": proposal["proposal_sha256"], "reviewed": True},
    )
    imported = post(
        client,
        upload + "/import",
        {
            "name": display_name,
            "dataset_id": dataset_id,
            "confirmation_sha256": reviewed["confirmation"]["confirmation_sha256"],
        },
    )
    semantic = post(
        client,
        "/api/v1/semantics/confirm",
        {
            "reviewed": True,
            "draft": {
                **original["semantics"][0]["definition"],
                "dataset_version": imported["version"],
            },
        },
    )
    post(
        client,
        "/api/v1/metrics/confirm",
        {
            "reviewed": True,
            "draft": {
                "dataset_id": dataset_id,
                "dataset_version": imported["version"],
                "semantic_version": semantic["semantic_version"],
                "metric_id": "paid_invoice_revenue",
            },
        },
    )
    return imported["version"]


def test_late_invoice_reconciliation_uses_original_approval_and_recovery(portable_pg, api):
    client, app, settings = api
    store = app.state.store
    first = import_sample(client)["metrics"][0]
    before = cutoff(store)
    later_version = import_late_invoice(client, store, first)
    body = {
        "dataset_id": first["dataset_id"],
        "month": "2025-10",
        "before_known_at": before,
        "after_known_at": cutoff(store),
    }
    missing = client.post(
        PATH + "/preview", json={**body, "before_known_at": "2020-01-01T00:00:00Z"}
    )
    assert missing.status_code == 403
    assert missing.json()["error"]["code"] == "REVISION_SNAPSHOT_UNAVAILABLE"
    preview = post(client, PATH + "/preview", body)
    assert [preview[s]["version"] for s in ("before", "after")] == [
        first["dataset_version"],
        later_version,
    ]
    key = {"Idempotency-Key": uuid4().hex}
    request = {**body, "reviewed": True, "preview_sha256": preview["preview_sha256"]}
    response = client.post(PATH, json=request, headers=key)
    assert response.status_code == 200, response.text
    accepted = response.json()
    assert client.post(PATH, json=request, headers=key).json() == accepted
    runs = [accepted["before_run_id"], accepted["after_run_id"]]
    for run_id in runs:
        run_async(execute_one(settings, store, run_id))
        assert client.get(f"/api/v1/tasks/{run_id}").json()["status"] == "awaiting_review"
    assert client.get(PATH + "/" + accepted["revision_id"]).json()["delta_cny"] is None
    policy = store.policy
    restarted = create_app(policy=policy, settings=settings, dispatch=False)
    with TestClient(restarted) as fresh:
        fresh.headers["Origin"] = policy.ui_origin
        session = fresh.post(
            "/api/v1/session", headers={"X-DataPilot-Host-Key": policy.secret.get_secret_value()}
        )
        fresh.headers["X-CSRF-Token"] = session.json()["csrf_token"]
        for run_id in runs:
            approval = fresh.post(
                f"/api/v1/tasks/{run_id}/approve",
                json={"confirmed": True},
                headers={"Idempotency-Key": uuid4().hex},
            )
            assert approval.status_code == 200, approval.text
            run_async(execute_one(settings, restarted.state.store, run_id))
        result = fresh.get(PATH + "/" + accepted["revision_id"])
        assert result.status_code == 200, result.text
        report = result.json()
        assert report["status"] == "completed"
        assert Decimal(report["delta_cny"]) == 50
        assert Decimal(report["before"]["fact"]["value"]["value"]) == 300
        assert Decimal(report["after"]["fact"]["value"]["value"]) == 350
        assert report["before"]["fact"]["evidence_id"] != report["after"]["fact"]["evidence_id"]
        for enabled in (False, True):
            with restarted.state.store.transaction() as conn:
                changed = execute(
                    conn,
                    "UPDATE execution.web_datasets SET enabled=:enabled "
                    "WHERE owner=:owner AND dataset_id=:id AND version=:version",
                    enabled=enabled,
                    owner=policy.owner,
                    id=first["dataset_id"],
                    version=first["dataset_version"],
                )
                assert changed.rowcount == 1
            assert fresh.get(PATH + "/" + accepted["revision_id"]).status_code == 403
