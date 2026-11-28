"""Two reviewed sources through normal HTTP admission, Durable and scoped P3."""

import os
from contextlib import closing
from datetime import date
from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest
import sqlalchemy as sa
from test_chat_postgres import conversation, launch, message, request
from test_web_postgres import api as api
from test_web_postgres import post

from datapilot.agents.sql import SQLAgent
from datapilot.datasets.contracts import DatasetBinding, DatasetScope
from datapilot.harness.metric_verification import make_evidence, verify_execution
from datapilot.persistence.session import run_async
from datapilot.runtime.mcp_client import metric_session
from datapilot.semantics.contracts import MetricRequest, MetricWindow
from datapilot.semantics.registry import RegistryStore
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration
POLICY = "billing_reconciliation_v1"
METRICS = {
    "invoices": ("billing_valid_invoiced", "billing_void_invoiced"),
    "payments": (
        "billing_collected",
        "billing_retry_invoices",
        "billing_multiple_success_invoices",
    ),
}
FIELDS = {
    "invoices": {
        "record_id": "invoice_id",
        "invoice_date": "invoice_date",
        "invoice_status": "invoice_status",
        "amount": "amount_due",
    },
    "payments": {
        "record_id": "payment_id",
        "invoice_id": "invoice_id",
        "attempted_at": "attempted_at",
        "payment_status": "payment_status",
        "amount": "amount",
    },
}
INVOICES = (
    b"invoice_id,invoice_date,invoice_status,amount_due\n"
    b"INV0014684,2025-04-28,paid,973.00\n"
    b"INV002,2025-05-01,open,50.00\n"
    b"INV003,2025-05-02,void,49.00\n"
    b"INV004,2025-05-10,paid,100.00\n"
)
PAYMENTS = (
    b"payment_id,invoice_id,attempted_at,payment_status,amount\n"
    b"SPAY0015067,INV0014684,2025-04-29,failed,973.00\n"
    b"SPAY0015068,INV0014684,2025-05-01,succeeded,973.00\n"
    b"SPAY0015068,INV0014684,2025-05-01,succeeded,973.00\n"
    b"SPAY004A,INV004,2025-05-11,succeeded,60.00\n"
    b"SPAY004B,INV004,2025-05-12,succeeded,40.00\n"
)
MAY_QUESTION = "2025年5月有效开票金额和实际收款分别是多少？"


def reviewed_source(client, role, content, *, coverage=("2025-04-01", "2025-06-01")):
    response = client.post("/api/v1/uploads", files={"file": (role + ".csv", content, "text/csv")})
    assert response.status_code == 200, response.text
    proposal = response.json()
    (table,) = proposal["tables"]
    table_id = table["table_id"]
    upload = "/api/v1/uploads/" + proposal["upload_id"]
    fields = FIELDS[role]
    types = {
        column: (
            "DATE"
            if key in {"invoice_date", "attempted_at"}
            else "NUMERIC"
            if key == "amount"
            else "TEXT"
        )
        for key, column in fields.items()
    }
    columns = [{"table_id": table_id, "column": k, "logical_type": v} for k, v in types.items()]
    confirmation = post(
        client,
        upload + "/confirm",
        {
            "proposal_sha256": proposal["proposal_sha256"],
            "reviewed": True,
            "overrides": {"columns": columns},
        },
    )["confirmation"]
    imported = post(
        client,
        upload + "/import",
        {
            "name": "billing-" + role + "-" + uuid4().hex,
            "confirmation_sha256": confirmation["confirmation_sha256"],
        },
    )
    binding = {"dataset_id": imported["dataset_id"], "dataset_version": imported["version"]}
    mapping = {
        "entity": "invoices" if role == "invoices" else "payment_attempts",
        "table_id": table_id,
        "fields": fields,
        "grain": [fields["record_id"]],
        "currency_constant": "XXX",
        "amount_storage": "major",
        "timezone": "SOURCE_LOCAL_DATE",
        "coverage_start": coverage[0],
        "coverage_end_exclusive": coverage[1],
        "history_complete": True,
    }
    semantic = post(
        client,
        "/api/v1/semantics/confirm",
        {"reviewed": True, "draft": {**binding, "entities": [mapping]}},
    )
    binding["semantic_version"] = semantic["semantic_version"]
    assert semantic["source_sha256"] == sha256(content).hexdigest()
    versions = {}
    for metric in METRICS[role]:
        definition = post(
            client,
            "/api/v1/metrics/confirm",
            {
                "reviewed": True,
                "draft": {**binding, "metric_id": metric, "policy": POLICY, "currency": "XXX"},
            },
        )
        versions[metric] = definition["metric_version"]
    return binding, versions


def billing_pair(client, invoice_bytes=INVOICES, payment_bytes=PAYMENTS, **kwargs):
    invoice, invoice_metrics = reviewed_source(client, "invoices", invoice_bytes, **kwargs)
    payment, payment_metrics = reviewed_source(client, "payments", payment_bytes, **kwargs)
    return {
        "invoices": invoice,
        "payments": payment,
        "reviewed_same_ledger": True,
    }, invoice_metrics | payment_metrics


def monthly_report(api, pair, question=MAY_QUESTION):
    client, app, settings = api
    cid = conversation(client)
    candidate = message(client, cid, question, {"billing_pair": pair})
    task = candidate["draft"]["request"]
    assert task, candidate["draft"]
    assert task["billing_pair"] == pair
    run_id = launch(client, cid, candidate["message_id"])["run_id"]
    assert run_async(execute_one(settings, app.state.store, run_id))
    path = f"/api/v1/tasks/{run_id}"
    assert client.get(path).json()["status"] == "awaiting_review"
    request(client, f"/tasks/{run_id}/approve", {"confirmed": True})
    assert run_async(execute_one(settings, app.state.store, run_id))
    response = client.get(path + "/report")
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["business_completion"]["status"] == "completed", result
    trace = client.get(path + "/trace")
    assert trace.status_code == 200, trace.text
    calls = trace.json()["calls"]
    assert all(not item["model_call"] for item in calls)
    assert {item["p3_verification_id"] for item in calls if item["p3_verification_id"]} == {
        fact["verification_id"] for fact in result["facts"]
    }
    return run_id, result


def revoke_billing_grant(app, dataset_id):
    # Only the disposable test instance can change a host grant.
    engine = sa.create_engine(os.environ["DATAPILOT_OWNER_DATABASE_URL"], hide_parameters=True)
    try:
        with engine.begin() as conn:
            count = conn.execute(
                sa.text(
                    "UPDATE execution.web_datasets SET enabled=false "
                    "WHERE owner=:owner AND dataset_id=:id"
                ),
                {"owner": app.state.store.policy.owner, "id": dataset_id},
            ).rowcount
            assert count == 1
    finally:
        engine.dispose()


def test_new_billing_draft_rechecks_revocation_before_return(api, monkeypatch):
    client, app, _ = api
    pair, _ = billing_pair(client)
    cid = conversation(client)
    view = app.state.chat._view

    async def revoke_before_return(row, **kwargs):
        if kwargs.get("verified_billing_grants") is not None:
            revoke_billing_grant(app, pair["payments"]["dataset_id"])
        return await view(row, **kwargs)

    monkeypatch.setattr(app.state.chat, "_view", revoke_before_return)
    key = uuid4().hex
    candidate = message(client, cid, MAY_QUESTION, {"billing_pair": pair}, key=key)
    assert candidate["unavailable"] and candidate["draft"] is None and candidate["run_id"] is None
    # Reading the same candidate in a new request still uses current authorization.
    replay = message(client, cid, MAY_QUESTION, {"billing_pair": pair}, key=key)
    assert replay["unavailable"] and replay["draft"] is None
    launch_response = client.post(
        f"/api/v1/conversations/{cid}/messages/{candidate['message_id']}/launch",
        json={"confirmed": True},
    )
    assert launch_response.status_code == 403


def test_billing_models_a_complete_question_and_clarifies_only_missing_scope(api, monkeypatch):
    from datapilot.web import chat

    client, _, _ = api
    pair, _ = billing_pair(client)
    cid = conversation(client)
    invoked = []

    async def model(_product, features, **kwargs):
        kwargs["authorize"]()
        invoked.append(features.metrics)
        return None

    monkeypatch.setattr(chat, "interpret", model)
    selection = {"billing_pair": pair, "billing_intent_assist": True}
    clarified = message(client, cid, "2025年5月我们到底开了多少票？", selection)
    assert clarified["draft"]["request"] is None and clarified["run_id"] is None
    assert clarified["draft"]["billing_clarification"]["kind"] == "invoice_basis"
    assert not invoked
    oral = "帮我对一下 2025 年 5 月的账：那个月有效的发票一共开了多少钱，实际收款又是多少？"
    assisted = message(client, cid, oral, selection)
    assert assisted["draft"]["billing_intent_assisted"] is True
    assert invoked == [("billing_valid_invoiced", "billing_collected")]
    local = message(client, cid, oral, {"billing_pair": pair})
    assert local["text"] == oral and local["draft"]["billing_intent_normalized"] is True
    assert local["draft"]["request"] == assisted["draft"]["request"]
    assert len(invoked) == 1
    assert launch(client, cid, local["message_id"])["accepted"]


def test_billing_monthly_report_and_invoice_trace(portable_pg, api):
    client, app, _ = api
    pair, _ = billing_pair(client)
    question = "2025年5月有效开票金额、实际收款、重试发票数和多次成功付款发票数是多少？"
    run_id, report = monthly_report(api, pair, question)
    facts = {f["request"]["metric_id"]: f for f in report["facts"]}
    expected = {
        "billing_valid_invoiced": ("invoices", INVOICES, Decimal("150.00")),
        "billing_collected": ("payments", PAYMENTS, Decimal("1073.00")),
        "billing_retry_invoices": ("payments", PAYMENTS, Decimal(2)),
        "billing_multiple_success_invoices": ("payments", PAYMENTS, Decimal(1)),
    }
    assert set(facts) == set(expected)
    for metric_id, (role, raw, value) in expected.items():
        fact = facts[metric_id]
        assert fact["request"]["dataset_id"] == pair[role]["dataset_id"]
        assert fact["source_sha256"] == sha256(raw).hexdigest()
        assert Decimal(fact["value"]["value"]) == value
        assert fact["value"]["unit"] == (
            "invoices" if metric_id.endswith("_invoices") else "来源单位"
        )
        assert (
            fact["evidence_id"] in report["markdown"]
            and fact["verification_id"] in report["markdown"]
        )
    endpoint = "/api/v1/billing/invoice-trace"
    trace = post(
        client, endpoint, {"billing_pair": pair, "question": "INV0014684 的 973 算在哪个月？"}
    )
    assert trace["invoice_id"] == "INV0014684"
    assert trace["invoice"]["month"] == "2025-04" and Decimal(trace["invoice"]["amount"]) == 973
    assert [
        (p["payment_id"], p["month"], p["status"], Decimal(p["amount"])) for p in trace["attempts"]
    ] == [
        ("SPAY0015067", "2025-04", "failed", Decimal(973)),
        ("SPAY0015068", "2025-05", "succeeded", Decimal(973)),
    ]
    assert trace["multiple_success"] is False
    assert {s["source_sha256"] for s in trace["sources"]} == {
        sha256(raw).hexdigest() for raw in (INVOICES, PAYMENTS)
    }
    assert all(s["query_sha256"] and s["result_sha256"] for s in trace["sources"])
    double = post(client, endpoint, {"billing_pair": pair, "invoice_id": "INV004"})
    assert double["multiple_success"] is True
    assert {p["payment_id"] for p in double["attempts"]} == {"SPAY004A", "SPAY004B"}
    revoke_billing_grant(app, pair["payments"]["dataset_id"])
    assert client.get(f"/api/v1/tasks/{run_id}/report").status_code == 403
    denied = client.post(endpoint, json={"billing_pair": pair, "invoice_id": "INV004"})
    assert denied.status_code == 403 and "SPAY004" not in denied.text


def test_reconciliation_month_counts_and_pages_large_cohort(portable_pg, api):
    client, app, _ = api
    invoices = "invoice_id,invoice_date,invoice_status,amount_due\n" + "".join(
        f"INV{i:04d},2025-05-02,open,10.00\n" for i in range(135)
    )
    payments = "payment_id,invoice_id,attempted_at,payment_status,amount\n" + "".join(
        f"PAY{i:04d},INV{i:04d},2025-05-03,succeeded,10.00\n" for i in range(120)
    )
    payments += "".join(
        f"FAIL{i:04d},INV{i:04d},2025-05-04,failed,10.00\n" for i in range(120, 135)
    )
    payments += "".join(f"LATER{i:04d},INV{i:04d},2025-06-02,succeeded,10.00\n" for i in range(60))
    payments += "PAY0000,INV0000,2025-05-03,succeeded,10.00\n"
    payments += "FAIL0000,INV0000,2025-05-01,failed,10.00\n"
    pair, _ = billing_pair(
        client, invoices.encode(), payments.encode(), coverage=("2025-04-01", "2025-07-01")
    )
    endpoint = "/api/v1/billing/reconciliation-month"
    body = {"month": "2025-05", "billing_pair": pair}
    first = post(client, endpoint, body)
    snapshot = first["snapshot_sha256"]
    pages = [first] + [
        post(client, endpoint, {**body, "page": number, "snapshot_sha256": snapshot})
        for number in (2, 3)
    ]
    assert [page["page"] for page in pages] == [1, 2, 3]
    assert [len(page["observed_invoice_ids"]) for page in pages] == [50, 50, 35]
    assert [len(page["issues"]) for page in pages] == [50, 10, 0]
    assert [iid for page in pages for iid in page["observed_invoice_ids"]] == [
        f"INV{i:04d}" for i in range(135)
    ]
    assert [issue["invoice_id"] for page in pages for issue in page["issues"]] == [
        f"INV{i:04d}" for i in range(60)
    ]
    for page in pages:
        assert set(issue["code"] for issue in page["issues"]) <= {"multiple_success"}
        assert page["snapshot_sha256"] == snapshot
        assert page["total_invoice_count"] == 135 and page["total_issue_count"] == 60
        assert page["total_pages"] == 3 and page["total_refund_link_count"] == 0
        assert page["successful_payments"] == 120 and page["failed_payments"] == 16
        assert page["successful_refunds"] is None and not page["uncovered_sources"]
        assert any(source["query_count"] > 1 for source in page["sources"])

    out_of_range = client.post(endpoint, json={**body, "page": 4})
    assert out_of_range.status_code >= 400
    assert out_of_range.json()["error"]["code"] == "BILLING_TRACE_PAGE_RANGE"
    stale = client.post(endpoint, json={**body, "page": 2, "snapshot_sha256": "0" * 64})
    assert stale.status_code >= 400
    assert stale.json()["error"]["code"] == "BILLING_TRACE_SNAPSHOT_CHANGED"
    revoke_billing_grant(app, pair["payments"]["dataset_id"])
    denied = client.post(endpoint, json={**body, "page": 2, "snapshot_sha256": snapshot})
    assert denied.status_code == 403 and "INV0050" not in denied.text


def test_reconciliation_month_rejects_conflicting_id_outside_window(portable_pg, api):
    client, _, _ = api
    conflict = PAYMENTS + b"SPAY0015068,INV0014684,2025-04-28,succeeded,974.00\n"
    pair, _ = billing_pair(client, payment_bytes=conflict)
    reply = client.post(
        "/api/v1/billing/reconciliation-month", json={"month": "2025-05", "billing_pair": pair}
    )
    assert reply.status_code >= 400
    assert reply.json()["error"]["code"] == "BILLING_TRACE_CONFLICT"
    assert "successful_payments" not in reply.json() and "SPAY0015068" not in reply.text


async def test_conflicting_payment_id_cannot_publish_a_scalar(portable_pg, api):
    client, _, _ = api
    conflict = PAYMENTS + b"SPAY0015068,INV0014684,2025-05-01,succeeded,974.00\n"
    pair, versions = billing_pair(client, payment_bytes=conflict)
    binding = pair["payments"]
    scope = DatasetScope(
        bindings=[
            DatasetBinding(dataset_id=binding["dataset_id"], version=binding["dataset_version"])
        ]
    )
    metric = "billing_collected"
    request = MetricRequest(
        **binding,
        goal_id="may_collected",
        metric_id=metric,
        metric_version=versions[metric],
        window=MetricWindow(start=date(2025, 5, 1), end_exclusive=date(2025, 6, 1)),
    )
    async with metric_session(portable_pg, scope) as tools:
        execution = await SQLAgent(None, tools).run_metric(request)
        assert execution.primary is None and execution.proof.status == "unavailable"
        evidence = make_evidence(execution)
        assert evidence.value is None and evidence.result_sha256 is None
        assert {item.code for item in evidence.missing} == {"billing_id_conflict"}
        with closing(RegistryStore(os.environ["DATAPILOT_REGISTRY_DATABASE_URL"])) as registry:
            registry.append_evidence(evidence)
            referenced = await tools.evidence(request.dataset_id, evidence.evidence_id)
            record = verify_execution(execution, evidence, referenced)
            registry.append_verification(record)
            assert record.verdict == "unavailable"
            assert await tools.verification(request.dataset_id, record.verification_id) == record
    endpoint = "/api/v1/billing/invoice-trace"
    rejected = client.post(endpoint, json={"billing_pair": pair, "invoice_id": "INV0014684"})
    assert rejected.status_code >= 400
    assert "invoice" not in rejected.json() and "attempts" not in rejected.json()
