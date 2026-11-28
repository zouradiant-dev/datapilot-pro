"""Saved ledger review and month-specific P3 Runs through the Web API."""

import os
from decimal import Decimal

import pytest
import sqlalchemy as sa
from test_billing_reconciliation_postgres import FIELDS, POLICY, billing_pair
from test_chat_postgres import request
from test_web_postgres import api as api
from test_web_postgres import post

from datapilot.persistence.session import run_async
from datapilot.web.billing_templates import PATH
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration
METRICS = ["billing_valid_invoiced", "billing_collected"]
JUNE_INVOICES = b"invoice_id,invoice_date,invoice_status,amount_due\nJ-1,2025-06-01,paid,210.00\n"
JUNE_PAYMENTS = (
    b"payment_id,invoice_id,attempted_at,payment_status,amount\n"
    b"JP-1,J-1,2025-06-02,failed,210.00\nJP-2,J-1,2025-06-03,succeeded,210.00\n"
)


def revised_source(client, role, base, content, metric):
    old = client.get(
        f"/api/v1/datasets/{base['dataset_id']}/versions/{base['dataset_version']}"
    ).json()
    schema = old["schema"]
    old_mapping = old["semantics"][0]["definition"]["entities"][0]
    uploaded = client.post(
        "/api/v1/uploads", files={"file": (role + "-june.csv", content, "text/csv")}
    )
    assert uploaded.status_code == 200, uploaded.text
    proposal = uploaded.json()
    upload = "/api/v1/uploads/" + proposal["upload_id"]
    table_id = proposal["tables"][0]["table_id"]
    types = {
        column: "DATE"
        if field in {"invoice_date", "attempted_at"}
        else "NUMERIC"
        if field == "amount"
        else "TEXT"
        for field, column in FIELDS[role].items()
    }
    confirmed = post(
        client,
        upload + "/confirm",
        {
            "proposal_sha256": proposal["proposal_sha256"],
            "reviewed": True,
            "overrides": {
                "columns": [
                    {"table_id": table_id, "column": column, "logical_type": typ}
                    for column, typ in types.items()
                ]
            },
        },
    )["confirmation"]
    imported = post(
        client,
        upload + "/import",
        {
            "name": schema["name"],
            "dataset_id": base["dataset_id"],
            "confirmation_sha256": confirmed["confirmation_sha256"],
        },
    )
    pin = {"dataset_id": base["dataset_id"], "dataset_version": imported["version"]}
    semantic = post(
        client,
        "/api/v1/semantics/confirm",
        {
            "reviewed": True,
            "draft": {
                **pin,
                "entities": [
                    {
                        **old_mapping,
                        "table_id": table_id,
                        "coverage_start": "2025-06-01",
                        "coverage_end_exclusive": "2025-07-01",
                    }
                ],
            },
        },
    )
    pin["semantic_version"] = semantic["semantic_version"]
    post(
        client,
        "/api/v1/metrics/confirm",
        {
            "reviewed": True,
            "draft": {**pin, "metric_id": metric, "policy": POLICY, "currency": "XXX"},
        },
    )
    return pin


def submit_month(client, id_, pair, month, key):
    body = {"month": month, "billing_pair": pair}
    path = f"{PATH}/{id_}"
    preview = post(client, path + "/preview", body)
    body.update(reviewed=True, preview_sha256=preview["preview_sha256"])
    response = client.post(path + "/runs", headers={"Idempotency-Key": key}, json=body)
    assert response.status_code == 200, response.text
    again = client.post(path + "/runs", headers={"Idempotency-Key": key}, json=body)
    assert again.status_code == 200 and again.json() == response.json(), again.text
    return response.json()["run_id"], body


def reviewed_report(client, app, settings, run):
    assert run_async(execute_one(settings, app.state.store, run))
    path = f"/api/v1/tasks/{run}"
    waiting = client.get(path)
    assert waiting.status_code == 200 and waiting.json()["status"] == "awaiting_review", (
        waiting.text
    )
    assert client.get(path + "/report").status_code == 403
    request(client, f"/tasks/{run}/approve", {"confirmed": True})
    assert run_async(execute_one(settings, app.state.store, run))
    response = client.get(path + "/report")
    assert response.status_code == 200, response.text
    report = response.json()
    assert report["business_completion"]["status"] == "completed", report
    return {row["request"]["metric_id"]: row for row in report["facts"]}


def test_saved_monthly_template_binds_two_months_and_rechecks_revocation(portable_pg, api):
    client, app, settings = api
    pair, _ = billing_pair(client)
    save = {
        "name": "账套月结",
        "month": "2025-05",
        "billing_pair": pair,
        "metrics": METRICS,
        "reviewed": True,
    }
    header = {"Idempotency-Key": "monthly-template-test-1"}
    first = client.post(PATH, headers=header, json=save)
    assert first.status_code == 200, first.text
    template = first.json()
    assert client.post(PATH, headers=header, json=save).json() == template
    conflict = client.post(PATH, headers=header, json={**save, "name": "另一份审阅"})
    assert conflict.status_code == 409, conflict.text
    assert client.get(PATH).json()["templates"] == [template]
    id_ = template["template_id"]
    v1, _ = submit_month(client, id_, pair, "2025-05", "monthly-template-may")
    may = reviewed_report(client, app, settings, v1)
    assert {mid: Decimal(f["value"]["value"]) for mid, f in may.items()} == {
        "billing_valid_invoiced": Decimal(150),
        "billing_collected": Decimal(1073),
    }
    denied = client.post(f"{PATH}/{id_}/preview", json={"month": "2025-06", "billing_pair": pair})
    assert (
        denied.status_code == 403 and denied.json()["error"]["code"] == "BILLING_TEMPLATE_COVERAGE"
    )

    v2_pair = {
        **pair,
        "invoices": revised_source(client, "invoices", pair["invoices"], JUNE_INVOICES, METRICS[0]),
        "payments": revised_source(client, "payments", pair["payments"], JUNE_PAYMENTS, METRICS[1]),
    }
    v2, submit = submit_month(client, id_, v2_pair, "2025-06", "monthly-template-june")
    assert v1 != v2
    row = app.state.store.run(v2)
    assert row["payload"]["report_scope"]["billing_pair"] == v2_pair
    june = reviewed_report(client, app, settings, v2)
    assert all(Decimal(f["value"]["value"]) == 210 for f in june.values())
    assert all(f["request"]["dataset_version"] == 2 for f in june.values())
    assert {f["verification_id"] for f in may.values()}.isdisjoint(
        f["verification_id"] for f in june.values()
    )

    engine = sa.create_engine(os.environ["DATAPILOT_OWNER_DATABASE_URL"], hide_parameters=True)
    try:
        with engine.begin() as connection:
            pin = v2_pair["payments"]
            result = connection.execute(
                sa.text(
                    "UPDATE execution.web_datasets SET enabled=false WHERE owner=:o "
                    "AND dataset_id=:id AND version=:v"
                ),
                {
                    "o": app.state.store.policy.owner,
                    "id": pin["dataset_id"],
                    "v": pin["dataset_version"],
                },
            )
            assert result.rowcount == 1
    finally:
        engine.dispose()
    denied = client.post(
        f"{PATH}/{id_}/runs", json=submit, headers={"Idempotency-Key": "monthly-template-june"}
    )
    assert denied.status_code == 403, denied.text
    assert client.get(f"/api/v1/tasks/{v2}/report").status_code == 403
    earlier = client.get(f"/api/v1/tasks/{v1}/report")
    assert earlier.status_code == 200 and earlier.json()["facts"] == list(may.values())
