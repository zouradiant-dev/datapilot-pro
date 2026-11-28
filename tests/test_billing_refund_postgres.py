"""Event-dated refunds and a two-evidence net amount through the normal Web product."""

import csv
import json
import os
from contextlib import closing
from decimal import Decimal
from hashlib import sha256
from pathlib import Path

import pytest
from test_billing_reconciliation_postgres import FIELDS, POLICY, revoke_billing_grant
from test_chat_postgres import conversation, launch, message, request
from test_subscription_cash_chat_postgres import upload_cash
from test_web_postgres import api as api
from test_web_postgres import post

from datapilot.persistence.session import run_async
from datapilot.semantics.registry import RegistryStore
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration
MAY = {"start": "2025-05-01", "end_exclusive": "2025-06-01"}
INVOICES = (
    b"invoice_id,invoice_date,invoice_status,amount_due,currency\n"
    b"INV-APR,2025-04-29,paid,100.00,USD\n"
    b"INV-MAY,2025-05-10,paid,200.00,USD\n"
)
PAYMENTS = (
    b"payment_id,invoice_id,attempted_at,payment_status,amount,currency\n"
    b"PAY-APR,INV-APR,2025-04-30,succeeded,100.00,USD\n"
    b"PAY-MAY,INV-MAY,2025-05-12,succeeded,200.00,USD\n"
    b"PAY-FAILED,INV-MAY,2025-05-11,failed,200.00,USD\n"
)
REFUNDS = (
    b"refund_id,payment_id,refund_date,refund_status,amount,currency\n"
    b"REF-APR,PAY-APR,2025-04-30,succeeded,10.00,USD\n"
    b"REF-MAY1,PAY-APR,2025-05-01,succeeded,30.00,USD\n"
    b"REF-MAY1,PAY-APR,2025-05-01,succeeded,30.00,USD\n"
    b"REF-MAY2,PAY-APR,2025-05-07,succeeded,15.00,USD\n"
    b"REF-FAIL,PAY-APR,2025-05-08,failed,20.00,USD\n"
    b"REF-PENDING,PAY-MAY,2025-05-13,pending,9.00,USD\n"
    b"REF-JUN,PAY-MAY,2025-06-01,succeeded,60.00,USD\n"
)
REFUND_FIELDS = {
    "record_id": "refund_id",
    "payment_id": "payment_id",
    "refund_date": "refund_date",
    "refund_status": "refund_status",
    "amount": "amount",
}
LEDGERS = (
    ("invoices", "invoices", FIELDS["invoices"], "billing_valid_invoiced", INVOICES),
    ("payments", "payment_attempts", FIELDS["payments"], "billing_collected", PAYMENTS),
    ("refunds", "refund_events", REFUND_FIELDS, "billing_refunded", REFUNDS),
)


def adopt_ledgers(
    client, folder, refund_currency, *, ledgers=LEDGERS, payment_history_complete=True
):
    pair = {"reviewed_same_ledger": True}
    hashes = {}
    for role, entity, fields, metric, content in ledgers:
        currency = refund_currency if role == "refunds" else "USD"
        content = content.replace(b",USD\n", b"," + currency.encode() + b"\n")
        source = folder / (role + ".csv")
        source.write_bytes(content)
        pin, table = upload_cash(client, source)
        mapping = {
            "entity": entity,
            "fields": {**fields, "currency": "currency"},
            "table_id": table,
            "grain": [fields["record_id"]],
            "coverage_start": "2025-04-01",
            "coverage_end_exclusive": "2025-07-01",
            "amount_storage": "major",
            "timezone": "SOURCE_LOCAL_DATE",
            "history_complete": payment_history_complete if role == "payments" else True,
        }
        semantic = post(
            client,
            "/api/v1/semantics/confirm",
            {"reviewed": True, "draft": {**pin, "entities": [mapping]}},
        )
        pin["semantic_version"] = semantic["semantic_version"]
        hashes[role] = sha256(content).hexdigest()
        assert semantic["source_sha256"] == hashes[role]
        post(
            client,
            "/api/v1/metrics/confirm",
            {
                "reviewed": True,
                "draft": {**pin, "metric_id": metric, "policy": POLICY, "currency": currency},
            },
        )
        pair[role] = pin
    return pair, hashes


@pytest.mark.parametrize("refund_currency", ["USD", "CNY"], ids=["same-unit", "different-units"])
def test_net_collections_preserves_successful_partial_refunds(
    portable_pg, api, tmp_path, refund_currency
):
    client, app, settings = api
    pair, hashes = adopt_ledgers(client, tmp_path, refund_currency)
    cid = conversation(client)
    if refund_currency == "USD":
        # A pre-refunds selection retains its original pins and can still draft an ordinary metric.
        old_pair = {k: v for k, v in pair.items() if k != "refunds"}
        selected = message(client, cid, "2025年5月实际收款是多少？", {"billing_pair": old_pair})
        old_request = selected["draft"]["request"]
        assert old_request["billing_pair"] == old_pair
        assert [m["metric_id"] for m in old_request["metrics"]] == ["billing_collected"]
    candidate = message(client, cid, "2025年5月净收款是多少？", {"billing_pair": pair})
    task = candidate["draft"]["request"]
    assert task, candidate["draft"]
    assert task["require_review"] and task["billing_pair"] == pair
    assert {metric["metric_id"] for metric in task["metrics"]} == {
        "billing_collected",
        "billing_refunded",
    }
    run = launch(client, cid, candidate["message_id"])["run_id"]
    assert run_async(execute_one(settings, app.state.store, run))
    path = f"/api/v1/tasks/{run}"
    assert client.get(path).json()["status"] == "awaiting_review"
    request(client, f"/tasks/{run}/approve", {"confirmed": True})
    assert run_async(execute_one(settings, app.state.store, run))
    response = client.get(path + "/report")
    assert response.status_code == 200, response.text
    report = response.json()
    facts = {f["request"]["metric_id"]: f for f in report["facts"]}
    assert len(report["facts"]) == len(facts) == 2
    export = client.get(path + "/report.csv")
    assert export.status_code == 200 and export.headers["Cache-Control"] == "no-store"
    assert export.headers["Content-Type"].startswith("text/csv")
    assert export.headers["Content-Disposition"].endswith(f'datapilot-{run}.csv"')
    csv_rows = list(csv.DictReader(export.content.decode("utf-8-sig").splitlines()))
    assert csv_rows[0]["business_status"] == report["business_completion"]["status"]
    assert "markdown" not in csv_rows[0] and "question" not in csv_rows[0]
    metric_rows = [row for row in csv_rows if row["record_type"] == "metric"]
    assert len(metric_rows) == len(facts)
    for row in metric_rows:
        fact = facts[row["metric_id"]]
        assert row["value"] == fact["value"]["value"] and row["unit"] == fact["value"]["unit"]
        assert row["evidence_id"] == fact["evidence_id"]
        assert row["verification_id"] == fact["verification_id"]
        assert row["window_start"] == MAY["start"]
        assert row["dataset_version"] == str(fact["request"]["dataset_version"])
    with closing(RegistryStore(os.environ["DATAPILOT_REGISTRY_DATABASE_URL"])) as registry:
        for role, metric, expected, unit, nrows in (
            ("payments", "billing_collected", Decimal("200"), "USD", 3),
            ("refunds", "billing_refunded", Decimal("45"), refund_currency, 7),
        ):
            fact = facts[metric]
            assert (
                fact["request"]["window"] == MAY
                and fact["request"]["dataset_id"] == pair[role]["dataset_id"]
            )
            assert fact["value"]["unit"] == unit and Decimal(fact["value"]["value"]) == expected
            proof = registry.get_evidence(fact["evidence_id"])
            verdict = registry.get_verification(fact["verification_id"])
            assert verdict.verdict == "verified" and verdict.evidence_id == proof.evidence_id
            assert len(verdict.checks) == 6 and all(
                item.status == "passed" for item in verdict.checks
            )
            assert proof.source_sha256 == fact["source_sha256"] == hashes[role]
            assert proof.proof.source_rows == nrows and proof.proof.page_hashes
    completion = report["business_completion"]
    if refund_currency == "USD":
        net = report["billing_net"]
        assert completion["status"] == "completed"
        assert net["currency"] == "USD" and net["window"] == MAY
        assert Decimal(net["value"]) == Decimal("155.00")
        assert "billing_net_collected" in completion["verified_goals"]
        assert "155.00 USD" in report["markdown"]
        for prefix, metric in (("collection", "billing_collected"), ("refund", "billing_refunded")):
            assert net[prefix + "_evidence_id"] == facts[metric]["evidence_id"]
            assert net[prefix + "_verification_id"] == facts[metric]["verification_id"]
        (derived,) = [row for row in csv_rows if row["record_type"] == "derived"]
        assert derived["value"] == "155.00" and derived["unit"] == "USD"
        assert derived["evidence_id"] == net["collection_evidence_id"]
        assert derived["related_evidence_id"] == net["refund_evidence_id"]
        revoke_billing_grant(app, pair["refunds"]["dataset_id"])
        assert client.get(path + "/report").status_code == 403
        assert client.get(path + "/report.csv").status_code == 403
    else:
        assert completion["status"] == "partial" and report.get("billing_net") is None
        assert "billing_net_collected" in completion["required_goals"]
        assert completion["missing_evidence"]["billing_net_collected"] == [
            "billing_net_currency_mismatch"
        ]
        assert not any(row["record_type"] == "derived" for row in csv_rows)
        assert any(row["missing_code"] == "billing_net_currency_mismatch" for row in csv_rows)
    if output := os.getenv("DATAPILOT_TEST_REFUND_RECEIPT"):
        name = Path(output).with_name(f"refund-report-{refund_currency}.json")
        name.write_text(json.dumps(report, indent=2, ensure_ascii=False), encoding="utf8")


@pytest.mark.parametrize("payment_history_complete", [True, False], ids=["complete", "uncovered"])
def test_monthly_line_reconciliation_and_refund_trace(
    portable_pg, api, tmp_path, payment_history_complete
):
    client, app, _ = api
    extras = {
        "invoices": b"INV-DOUBLE,2025-05-09,paid,75.00,USD\n",
        "payments": (
            b"PAY-MAY,INV-MAY,2025-05-12,succeeded,200.00,USD\n"
            b"PAY-DOUBLE1,INV-DOUBLE,2025-05-13,succeeded,75.00,USD\n"
            b"PAY-DOUBLE2,INV-DOUBLE,2025-05-14,succeeded,75.00,USD\n"
        ),
        "refunds": (
            b"REF-MISSING,PAY-MISSING,2025-05-20,succeeded,8.00,USD\n"
            b"REF-OVER,PAY-MAY,2025-05-21,succeeded,151.00,USD\n"
        ),
    }
    ledgers = [(*ledger[:-1], ledger[-1] + extras[ledger[0]]) for ledger in LEDGERS]
    pair, hashes = adopt_ledgers(
        client,
        tmp_path,
        "USD",
        ledgers=ledgers,
        payment_history_complete=payment_history_complete,
    )
    month_route = "/api/v1/billing/reconciliation-month"
    invoice_route = "/api/v1/billing/invoice-trace"
    may = post(client, month_route, {"billing_pair": pair, "month": "2025-05"})
    assert may["window"] == MAY
    assert may["uncovered_sources"] == []
    assert may["observed_invoice_ids"] == ["INV-APR", "INV-DOUBLE", "INV-MAY"]
    assert (may["successful_payments"], may["failed_payments"], may["successful_refunds"]) == (
        3,
        1,
        4,
    )
    missing_code = "payment_missing" if payment_history_complete else "payment_history_uncovered"
    issues = {(i["code"], i["invoice_id"], i["payment_id"], i["refund_id"]) for i in may["issues"]}
    assert issues == {
        ("multiple_success", "INV-DOUBLE", None, None),
        (missing_code, None, "PAY-MISSING", "REF-MISSING"),
        ("refund_exceeds_payment", "INV-MAY", "PAY-MAY", None),
    }
    assert [
        (x["refund_id"], x["payment_date"], x["invoice_id"], x["amount"], x["currency"])
        for x in may["refund_links"]
    ] == [
        ("REF-MAY1", "2025-04-30", "INV-APR", "30.00", "USD"),
        ("REF-MAY2", "2025-04-30", "INV-APR", "15.00", "USD"),
    ]
    assert {s["source_sha256"] for s in may["sources"]} == set(hashes.values())
    assert all(s["query_sha256"] and s["result_sha256"] for s in may["sources"])

    april = post(client, invoice_route, {"billing_pair": pair, "invoice_id": "INV-APR"})
    assert [(r["refund_id"], r["month"], r["status"]) for r in april["refunds"]] == [
        ("REF-APR", "2025-04", "succeeded"),
        ("REF-MAY1", "2025-05", "succeeded"),
        ("REF-MAY2", "2025-05", "succeeded"),
        ("REF-FAIL", "2025-05", "failed"),
    ]
    assert not april["issues"]
    assert len(april["sources"]) == 3
    retry = post(client, invoice_route, {"billing_pair": pair, "invoice_id": "INV-MAY"})
    assert [(p["payment_id"], p["status"]) for p in retry["attempts"]] == [
        ("PAY-FAILED", "failed"),
        ("PAY-MAY", "succeeded"),
    ]
    assert not retry["multiple_success"]

    march = post(client, month_route, {"billing_pair": pair, "month": "2025-03"})
    assert set(march["uncovered_sources"]) == {"invoices", "payment_attempts", "refund_events"}
    assert not (march["observed_invoice_ids"] or march["issues"] or march["refund_links"])

    revoke_billing_grant(app, pair["refunds"]["dataset_id"])
    for route, body in (
        (month_route, {"month": "2025-05"}),
        (invoice_route, {"invoice_id": "INV-APR"}),
    ):
        denied = client.post(route, json={"billing_pair": pair, **body})
        assert denied.status_code == 403
        assert "REF-MAY1" not in denied.text and "PAY-APR" not in denied.text
