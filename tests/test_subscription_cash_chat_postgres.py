"""Public invoice CSV through web upload, reviewed policy, Chat, Durable and P3."""

from decimal import Decimal
from hashlib import sha256
from uuid import uuid4

import pytest
from test_chat_postgres import conversation, launch, message, request
from test_subscription_cash_postgres import FULL_REFUND, SOURCE, SOURCE_SHA256, STANDARD
from test_web_postgres import api as api
from test_web_postgres import post

from datapilot.persistence.session import run_async
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration


def upload_cash(client, source):
    response = client.post(
        "/api/v1/uploads", files={"file": (source.name, source.read_bytes(), "text/csv")}
    )
    assert response.status_code == 200, response.text
    proposal = response.json()
    upload = "/api/v1/uploads/" + proposal["upload_id"]
    confirmed = post(
        client,
        upload + "/confirm",
        {"proposal_sha256": proposal["proposal_sha256"], "reviewed": True},
    )["confirmation"]
    imported = post(
        client,
        upload + "/import",
        {"confirmation_sha256": confirmed["confirmation_sha256"], "name": "cash-" + uuid4().hex},
    )
    binding = {"dataset_id": imported["dataset_id"], "dataset_version": imported["version"]}
    return binding, confirmed["tables"][0]["table_id"]


def run_reviewed_chat(client, app, settings, cid, draft):
    run_id = launch(client, cid, draft["message_id"])["run_id"]
    assert run_async(execute_one(settings, app.state.store, run_id))
    path = f"/api/v1/tasks/{run_id}"
    assert client.get(path).json()["status"] == "awaiting_review"
    request(client, f"/tasks/{run_id}/approve", {"confirmed": True})
    assert run_async(execute_one(settings, app.state.store, run_id))
    result = client.get(path + "/report")
    assert result.status_code == 200, result.text
    report = result.json()
    assert report["business_completion"]["status"] == "completed", report
    return report


def test_chat_upload_and_verify_october_usd_cash(portable_pg, api):
    client, app, settings = api
    binding, table_id = upload_cash(client, SOURCE)
    mapping_response = client.get(
        f"/api/v1/datasets/{binding['dataset_id']}/versions/{binding['dataset_version']}/sample-mapping"
    )
    assert mapping_response.status_code == 200, mapping_response.text
    mapping = mapping_response.json()
    (entity,) = mapping["entities"]
    assert entity["table_id"] == table_id
    assert entity["grain"] == ["id"] and entity["fields"] == {
        "record_id": "id",
        "amount": "amount",
        "payment_status": "payment_status",
        "paid_at": "paid_at",
        "refunded_at": "refunded_at",
    }
    assert (entity["currency_constant"], entity["amount_storage"], entity["timezone"]) == (
        "USD",
        "major",
        "SOURCE_LOCAL_DATE",
    )
    assert (entity["coverage_start"], entity["coverage_end_exclusive"]) == (
        "2024-10-01",
        "2025-03-01",
    )
    entity["coverage_end_exclusive"] = "2024-11-01"
    semantic = post(
        client,
        "/api/v1/semantics/confirm",
        {"draft": mapping, "reviewed": True},
    )
    for metric, policy in [("usd_collections", STANDARD), ("usd_refunds", FULL_REFUND)]:
        post(
            client,
            "/api/v1/metrics/confirm",
            {
                "reviewed": True,
                "draft": {
                    **binding,
                    "semantic_version": semantic["semantic_version"],
                    "metric_id": metric,
                    "currency": "USD",
                    "policy": policy,
                },
            },
        )
    cid = conversation(client)
    question = "2024年10月收款和退款分别是多少美元？"
    draft = message(client, cid, question, binding)
    task = draft["draft"]["request"]
    assert task is not None, draft["draft"]
    assert task["question"] == question
    assert {m["metric_id"] for m in task["metrics"]} == {"usd_collections", "usd_refunds"}
    report = run_reviewed_chat(client, app, settings, cid, draft)
    facts = {fact["request"]["metric_id"]: fact for fact in report["facts"]}
    assert {k: Decimal(v["value"]["value"]) for k, v in facts.items()} == {
        "usd_collections": Decimal("1121.54"),
        "usd_refunds": Decimal("97.07"),
    }
    for fact in facts.values():
        assert fact["value"]["unit"] == "USD" and fact["source_sha256"] == SOURCE_SHA256
        assert fact["evidence_id"] in report["markdown"]
        assert fact["verification_id"] in report["markdown"]
    assert facts["usd_collections"]["filters"]["event_date"] == "paid_at"
    assert facts["usd_refunds"]["filters"]["event_date"] == "refunded_at"
    basis = facts["usd_refunds"]["filters"]["refund_basis"]
    assert "整笔退款" in basis and basis in report["markdown"]


def test_chat_mixed_currency_cash_groups_then_filters_same_month(portable_pg, api):
    client, app, settings = api
    source = SOURCE.with_name("mixed_invoices.csv")
    source_sha256 = sha256(source.read_bytes()).hexdigest()
    binding, table_id = upload_cash(client, source)
    entity = {
        "entity": "invoices",
        "table_id": table_id,
        "fields": {
            "record_id": "id",
            "amount": "amount",
            "currency": "currency",
            "payment_status": "payment_status",
            "paid_at": "paid_at",
            "refunded_at": "refunded_at",
            "refund_amount": "refund_amount",
        },
        "grain": ["id"],
        "amount_storage": "major",
        "timezone": "SOURCE_LOCAL_DATE",
        "coverage_start": "2024-09-01",
        "coverage_end_exclusive": "2024-12-01",
    }
    preview = client.get(
        f"/api/v1/datasets/{binding['dataset_id']}/versions/{binding['dataset_version']}/sample-mapping"
    )
    assert preview.status_code == 200, preview.text
    proposal = preview.json()
    (suggested,) = proposal["entities"]
    assert {key: suggested[key] for key in entity} == entity
    assert suggested["currency_constant"] is None
    semantic = post(
        client,
        "/api/v1/semantics/confirm",
        {"draft": proposal, "reviewed": True},
    )
    october = {
        "native_usd_collections": ("USD", "100.00"),
        "native_usd_refunds": ("USD", "20.00"),
        "native_cny_collections": ("CNY", "500.00"),
        "native_cny_refunds": ("CNY", "50.00"),
    }
    for metric_id, (currency, _) in october.items():
        post(
            client,
            "/api/v1/metrics/confirm",
            {
                "draft": {
                    **binding,
                    "semantic_version": semantic["semantic_version"],
                    "metric_id": metric_id,
                    "currency": currency,
                    "policy": "subscription_cash_by_currency_v1",
                },
                "reviewed": True,
            },
        )
    cny = {k: v for k, v in october.items() if v[0] == "CNY"}
    cid = conversation(client)
    for question, selection, expected in (
        ("2024年10月收款和退款分别是多少？", binding, october),
        ("只看人民币", None, cny),
    ):
        draft = message(client, cid, question, selection)
        task = draft["draft"]["request"]
        assert task is not None, draft["draft"]
        assert {m["metric_id"] for m in task["metrics"]} == set(expected)
        report = run_reviewed_chat(client, app, settings, cid, draft)
        facts = {fact["request"]["metric_id"]: fact for fact in report["facts"]}
        assert len(report["facts"]) == len(facts) == len(expected)
        chart_units = {
            point["evidence_id"]: chart["unit"]
            for chart in report["charts"]
            for point in chart["points"]
        }
        assert chart_units == {f["evidence_id"]: f["value"]["unit"] for f in facts.values()}
        for metric_id, (currency, amount) in expected.items():
            fact = facts[metric_id]
            assert Decimal(fact["value"]["value"]) == Decimal(amount)
            assert fact["value"]["unit"] == currency
            assert fact["source_sha256"] == source_sha256
            assert fact["request"]["window"] == {
                "start": "2024-10-01",
                "end_exclusive": "2024-11-01",
            }
            assert fact["filters"]["event_date"] == (
                "paid_at" if metric_id.endswith("collections") else "refunded_at"
            )
            assert fact["evidence_id"] in report["markdown"]
            assert fact["verification_id"] in report["markdown"]
