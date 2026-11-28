"""原始三表复用两种原币的 P3 月结和逐笔核对。"""

import json
import os
from contextlib import closing
from hashlib import sha256

import pytest
from test_billing_reconciliation_postgres import revoke_billing_grant
from test_billing_refund_postgres import LEDGERS, MAY
from test_billing_templates_postgres import reviewed_report, submit_month
from test_chat_postgres import conversation, message
from test_subscription_cash_chat_postgres import upload_cash
from test_web_postgres import api as api
from test_web_postgres import post

from datapilot.datasets.contracts import DatasetBinding, DatasetScope
from datapilot.persistence.session import run_async
from datapilot.runtime.mcp_client import metric_session
from datapilot.semantics.contracts import BILLING_NATIVE_POLICY, MetricRequest
from datapilot.semantics.registry import RegistryStore
from datapilot.web.billing_templates import PATH

pytestmark = pytest.mark.integration
GROUPS = {
    "invoices": b"INV-C-MAY,2025-05-03,paid,450.00,CNY\n",
    "payments": (
        b"PAY-MAY,INV-MAY,2025-05-12,succeeded,200.00,USD\n"
        b"PAY-C-MAY,INV-C-MAY,2025-05-04,succeeded,450.00,CNY\n"
        b"PAY-C-FAIL,INV-C-MAY,2025-05-03,failed,450.00,CNY\n"
    ),
    "refunds": (
        b"REF-C-MAY,PAY-C-MAY,2025-05-18,succeeded,40.00,CNY\n"
        b"REF-C-CROSS,PAY-APR,2025-05-21,succeeded,1.00,CNY\n"
    ),
}
EXPECTED = {
    "USD": {
        "billing_valid_invoiced": "200.00",
        "billing_collected": "200.00",
        "billing_refunded": "45.00",
    },
    "CNY": {
        "billing_valid_invoiced": "450.00",
        "billing_collected": "450.00",
        "billing_refunded": "41.00",
    },
}


def adopt_source(client, directory, ledger, extra):
    role, entity, fields, metric, usd_rows = ledger
    content = usd_rows + GROUPS[role] + extra
    file = directory / (role + ".csv")
    file.write_bytes(content)
    pin, table = upload_cash(client, file)
    source_hash = sha256(content).hexdigest()
    semantic = post(
        client,
        "/api/v1/semantics/confirm",
        {
            "reviewed": True,
            "draft": {
                **pin,
                "entities": [
                    {
                        "entity": entity,
                        "fields": {**fields, "currency": "currency"},
                        "table_id": table,
                        "grain": [fields["record_id"]],
                        "coverage_start": "2025-04-01",
                        "coverage_end_exclusive": "2025-07-01",
                        "amount_storage": "major",
                        "timezone": "SOURCE_LOCAL_DATE",
                        "history_complete": True,
                    }
                ],
            },
        },
    )
    assert semantic["source_sha256"] == source_hash
    pin["semantic_version"] = semantic["semantic_version"]
    versions = {}
    for currency in EXPECTED:
        definition = post(
            client,
            "/api/v1/metrics/confirm",
            {
                "reviewed": True,
                "draft": {
                    **pin,
                    "metric_id": metric,
                    "policy": BILLING_NATIVE_POLICY,
                    "currency": currency,
                },
            },
        )
        versions[currency] = definition["metric_version"]
    assert len(set(versions.values())) == 2
    return pin, source_hash, versions


def test_one_mixed_ledger_keeps_two_reviewed_monthly_currencies(portable_pg, api, tmp_path):
    client, app, settings = api
    pair, sources = {"reviewed_same_ledger": True}, {}
    for ledger in LEDGERS:
        role = ledger[0]
        pair[role], source_hash, versions = adopt_source(client, tmp_path, ledger, b"")
        sources[ledger[3]] = (source_hash, versions, role)
    prepared = []
    conversation_id = conversation(client)
    with closing(RegistryStore(os.environ["DATAPILOT_REGISTRY_DATABASE_URL"])) as registry:
        for currency, expected in EXPECTED.items():
            scoped = {**pair, "currency": currency}
            candidate = message(
                client,
                conversation_id,
                "2025年5月实际收款是多少？",
                {"billing_pair": scoped},
            )
            request = candidate["draft"]["request"]
            assert request["billing_pair"] == scoped
            assert (
                request["metrics"][0]["metric_version"] == sources["billing_collected"][1][currency]
            )
            template = client.post(
                PATH,
                headers={"Idempotency-Key": f"month-currency-{currency}"},
                json={
                    "name": "同一个账套",
                    "month": "2025-05",
                    "billing_pair": scoped,
                    "metrics": list(expected),
                    "reviewed": True,
                },
            )
            assert template.status_code == 200, template.text
            assert template.json()["billing_pair"] == scoped
            template_id = template.json()["template_id"]
            run_id, _ = submit_month(
                client, template_id, scoped, "2025-05", f"monthly-run-{currency}"
            )
            report = reviewed_report(client, app, settings, run_id)
            assert {key: row["value"]["value"] for key, row in report.items()} == expected
            for metric, claim in report.items():
                source_hash, versions, role = sources[metric]
                assert claim["value"]["unit"] == currency and claim["source_sha256"] == source_hash
                assert claim["request"]["metric_version"] == versions[currency]
                assert claim["request"]["dataset_id"] == pair[role]["dataset_id"]
                evidence = registry.get_evidence(claim["evidence_id"])
                verify = registry.get_verification(claim["verification_id"])
                assert (
                    evidence.computation_version
                    == evidence.proof.computation_version
                    == BILLING_NATIVE_POLICY
                )
                assert verify.verdict == "verified" and len(verify.checks) == 6
            prepared.append((currency, template_id, run_id))

            month = post(
                client,
                "/api/v1/billing/reconciliation-month",
                {"billing_pair": scoped, "month": "2025-05"},
            )
            assert month["currency"] == currency and month["successful_payments"] == 1
            assert all(link["currency"] == currency for link in month["refund_links"])
            if currency == "USD":
                assert {
                    (link["refund_id"], link["payment_date"], link["amount"])
                    for link in month["refund_links"]
                } == {("REF-MAY1", "2025-04-30", "30.00"), ("REF-MAY2", "2025-04-30", "15.00")}
            else:
                assert [link["refund_id"] for link in month["refund_links"]] == ["REF-C-MAY"]
                assert any(
                    issue["code"] == "refund_currency_mismatch"
                    and issue["refund_id"] == "REF-C-CROSS"
                    for issue in month["issues"]
                )
                trace = post(
                    client,
                    "/api/v1/billing/invoice-trace",
                    {"billing_pair": scoped, "invoice_id": "INV-C-MAY"},
                )
                assert trace["currency"] == "CNY" and trace["invoice"]["amount"] == "450.00"
                assert {a["payment_id"] for a in trace["attempts"]} == {"PAY-C-MAY", "PAY-C-FAIL"}

    conflicting, other, _ = prepared[0]
    wrong_currency = client.post(
        f"{PATH}/{other}/preview",
        json={"billing_pair": {**pair, "currency": "CNY"}, "month": "2025-05"},
    )
    assert conflicting == "USD" and wrong_currency.status_code == 409
    assert wrong_currency.json()["error"]["code"] == "BILLING_TEMPLATE_REVIEW_CHANGED"
    revoke_billing_grant(app, pair["refunds"]["dataset_id"])
    for currency, template_id, run_id in prepared:
        blocked = client.post(
            f"{PATH}/{template_id}/preview",
            json={"billing_pair": {**pair, "currency": currency}, "month": "2025-05"},
        )
        assert blocked.status_code == 403
        assert client.get(f"/api/v1/tasks/{run_id}/report.csv").status_code == 403


@pytest.mark.parametrize(
    ("extra", "code"),
    [
        (b"PAY-UNKNOWN,INV-MAY,2025-04-15,failed,17.00,EUR\n", "currency_unconfirmed"),
        (b"PAY-UNKNOWN,INV-MAY,2025-04-15,failed,17.00,\n", "currency_unconfirmed"),
        (b"PAY-MAY,INV-MAY,2025-04-15,failed,17.00,CNY\n", "billing_id_conflict"),
    ],
)
def test_native_billing_proof_does_not_filter_invalid_raw_rows(
    portable_pg, api, tmp_path, extra, code
):
    client, _, settings = api
    pin, _, versions = adopt_source(client, tmp_path, LEDGERS[1], extra)
    request = MetricRequest.model_validate_json(
        json.dumps(
            {
                **pin,
                "goal_id": "proof",
                "metric_id": "billing_collected",
                "metric_version": versions["USD"],
                "window": MAY,
            }
        )
    )

    async def recompute():
        scope = DatasetScope(
            bindings=[DatasetBinding(dataset_id=pin["dataset_id"], version=pin["dataset_version"])]
        )
        async with metric_session(settings, scope) as tools:
            return await tools.recompute(request)

    proof = run_async(recompute())
    assert proof.computation_version == BILLING_NATIVE_POLICY
    assert proof.status == "unavailable" and proof.missing[0].code == code
