"""Run the frozen public SaaS sample through an isolated PostgreSQL/MCP installation.

Usage: python scripts/verify_billing_sample.py SAMPLE_DIRECTORY OUTPUT_DIRECTORY
The two source files, original public sample, and independent monthly oracle must
be present with the exact hashes below. No provider credentials are used.
"""

import argparse
import asyncio
import csv
import json
import os
import sys
from collections import Counter, defaultdict
from contextlib import closing
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from uuid import uuid4

from fastapi.testclient import TestClient

from datapilot.agents.sql import SQLAgent
from datapilot.datasets.contracts import DatasetBinding, DatasetScope
from datapilot.harness.metric_verification import make_evidence, verify_execution
from datapilot.runtime.mcp_client import metric_session
from datapilot.semantics.contracts import MetricRequest, MetricWindow
from datapilot.semantics.registry import RegistryStore
from datapilot.web.app import create_app
from datapilot.web.config import HostPolicy

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "tests"))
from reporting_fixtures import validate_environment  # noqa: E402
from test_billing_reconciliation_postgres import METRICS, billing_pair, monthly_report  # noqa: E402

PINS = {
    "public-sample.json": "b65f7de5443131102735ed7eac2f67bca5fa186fac9f001e8164d1cb5f30b3fb",
    "oracle_months.json": "777d2fa43b2a45d213916f18244635456384fbf36a314aa93708479578b9afb8",
    "source/invoices.csv": "5b7ca762921e440f08ab10c16053a680a15fbdd9d18531d0c6ae7c0b0ed89842",
    "source/payments.csv": "adf83914969db3b5ebc155335483f4a970dda0dbad5225ecba5da3f1b9983f0e",
}


def save(path, value):
    path.write_text(json.dumps(value, indent=2, ensure_ascii=False), encoding="utf-8")


def independent_expected(folder):
    for name, expected_hash in PINS.items():
        if sha256((folder / name).read_bytes()).hexdigest() != expected_hash:
            raise ValueError(f"Frozen input does not match {name}")
    oracle = json.loads((folder / "oracle_months.json").read_bytes())
    # The frozen monetary oracle predates the second-attempt-by-month metric.
    # Derive the two event counts independently from distinct CSV payment IDs.
    grouped = defaultdict(dict)
    with (folder / "source/payments.csv").open(encoding="utf-8", newline="") as stream:
        for row in csv.DictReader(stream):
            key = row["payment_id"]
            attempts = grouped[row["invoice_id"]]
            if key in attempts and attempts[key] != row:
                raise ValueError(f"Conflicting source rows for {key}")
            attempts[key] = row
    retries, repeated_successes = Counter(), Counter()
    for attempts in grouped.values():
        ordered = sorted(attempts.values(), key=lambda r: (r["attempted_at"], r["payment_id"]))
        successes = [r for r in ordered if r["payment_status"] == "succeeded"]
        for bucket, rows in ((retries, ordered), (repeated_successes, successes)):
            if len(rows) >= 2:
                bucket[rows[1]["attempted_at"][:7]] += 1
    assert sum(retries.values()) == oracle["summary"]["retry_invoices"] == 259
    assert sum(repeated_successes.values()) == oracle["summary"]["multiple_success_invoices"] == 0
    expected = {}
    for row in oracle["monthly"]:
        month = row["month"]
        expected[month] = {
            "billing_valid_invoiced": Decimal(row["billed_cents"] - row["void_cents"]) / 100,
            "billing_void_invoiced": Decimal(row["void_cents"]) / 100,
            "billing_collected": Decimal(row["collected_cents"]) / 100,
            "billing_retry_invoices": Decimal(retries[month]),
            "billing_multiple_success_invoices": Decimal(repeated_successes[month]),
        }
    assert len(expected) == 36 and min(expected) == "2023-01" and max(expected) == "2025-12"
    return expected


async def verify_source(settings, role, binding, versions, expected, output):
    rows = 3367 if role == "invoices" else 3429
    receipts = []
    scope = DatasetScope(
        bindings=[
            DatasetBinding(dataset_id=binding["dataset_id"], version=binding["dataset_version"])
        ]
    )
    source_hash = PINS["source/" + role + ".csv"]
    with closing(RegistryStore(os.environ["DATAPILOT_REGISTRY_DATABASE_URL"])) as registry:
        async with metric_session(settings, scope) as tools:
            worker = SQLAgent(None, tools, max_attempts=1)
            for month, amounts in expected.items():
                start = date.fromisoformat(month + "-01")
                window = MetricWindow(
                    start=start, end_exclusive=(start + timedelta(days=32)).replace(day=1)
                )
                for metric in METRICS[role]:
                    request = MetricRequest(
                        **binding,
                        metric_id=metric,
                        metric_version=versions[metric],
                        goal_id=metric + "_" + start.strftime("%Y%m"),
                        window=window,
                    )
                    execution = await worker.run_metric(request)
                    evidence = make_evidence(execution)
                    registry.append_evidence(evidence)
                    referenced = await tools.evidence(request.dataset_id, evidence.evidence_id)
                    verdict = verify_execution(execution, evidence, referenced)
                    registry.append_verification(verdict)
                    assert verdict == await tools.verification(
                        request.dataset_id, verdict.verification_id
                    )
                    assert verdict.verdict == "verified", (month, metric, verdict, evidence.missing)
                    assert len(verdict.checks) == 6 and all(
                        c.status == "passed" for c in verdict.checks
                    )
                    assert (
                        evidence.source_sha256 == source_hash and evidence.proof.source_rows == rows
                    )
                    assert (
                        evidence.query_sha256
                        and evidence.result_sha256
                        and evidence.proof.page_hashes
                    )
                    assert Decimal(evidence.value.value) == amounts[metric], (
                        month,
                        metric,
                        evidence.value,
                        amounts[metric],
                    )
                    receipts.append(
                        {
                            "month": month,
                            "metric": metric,
                            "value": evidence.value.value,
                            "unit": evidence.value.unit,
                            "expected": str(amounts[metric]),
                            "six_checks": [c.model_dump() for c in verdict.checks],
                            "source_sha256": source_hash,
                            "source_rows": rows,
                            "proof_pages": len(evidence.proof.page_hashes),
                            "dataset_id": binding["dataset_id"],
                            "dataset_version": binding["dataset_version"],
                            "semantic_version": binding["semantic_version"],
                            "metric_version": versions[metric],
                            "query_sha256": evidence.query_sha256,
                            "result_sha256": evidence.result_sha256,
                            "evidence_id": evidence.evidence_id,
                            "verification_id": verdict.verification_id,
                        }
                    )
                if len(receipts) % (6 * len(METRICS[role])) == 0:
                    print(role, month, "verified", len(receipts), flush=True)
                save(output / (role + "-checks.json"), receipts)
    return receipts


async def matrix(settings, pair, versions, expected, out):
    # Scopes remain independent. Each worker uses one version-pinned MCP session.
    return await asyncio.gather(
        *(verify_source(settings, role, pair[role], versions, expected, out) for role in METRICS)
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("sample", type=Path)
    parser.add_argument("output", type=Path)
    parser.add_argument("--phase", choices=("all", "matrix", "web"), default="all")
    args = parser.parse_args()
    expected = independent_expected(args.sample)
    settings = validate_environment(os.environ)
    args.output.mkdir(exist_ok=True, parents=True)
    policy = HostPolicy(
        secret=uuid4().hex,
        owner="sample-" + uuid4().hex[:12],
        data_dir=args.output / "web",
        api_host="testserver",
        ui_origin="http://localhost:8501",
    )
    app = create_app(policy=policy, settings=settings, dispatch=False)
    with TestClient(app) as client:
        client.headers["Origin"] = policy.ui_origin
        response = client.post(
            "/api/v1/session", headers={"X-DataPilot-Host-Key": policy.secret.get_secret_value()}
        )
        assert response.status_code == 200, response.text
        client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
        pair, versions = billing_pair(
            client,
            (args.sample / "source/invoices.csv").read_bytes(),
            (args.sample / "source/payments.csv").read_bytes(),
            coverage=("2023-01-01", "2026-01-01"),
        )
        summary = {
            "source_pins": PINS,
            "pair": pair,
            "metric_versions": versions,
            "months": 36,
            "provider_calls": 0,
            "mode": "fake",
            "phase": args.phase,
        }
        if args.phase in {"all", "matrix"}:
            results = asyncio.run(matrix(settings, pair, versions, expected, args.output))
            assert [len(items) for items in results] == [72, 108]
            summary["p3_verified"] = 180
            summary["totals"] = {
                metric: str(sum(x[metric] for x in expected.values()))
                for kinds in METRICS.values()
                for metric in kinds
            }
        if args.phase in {"all", "web"}:
            run_id, report = monthly_report((client, app, settings), pair)
            for fact in report["facts"]:
                metric = fact["request"]["metric_id"]
                assert Decimal(fact["value"]["value"]) == expected["2025-05"][metric]
            assert {f["request"]["metric_id"] for f in report["facts"]} == {
                "billing_valid_invoiced",
                "billing_collected",
            }
            summary["web_run"] = run_id
            save(args.output / "web-report.json", report)
            trace_response = client.post(
                "/api/v1/billing/invoice-trace",
                json={"billing_pair": pair, "question": "INV0014684 的 973 算在哪个月？"},
            )
            assert trace_response.status_code == 200, trace_response.text
            trace = trace_response.json()
            assert trace["invoice_id"] == "INV0014684" and trace["invoice"]["month"] == "2025-04"
            assert Decimal(trace["invoice"]["amount"]) == 973 and trace["multiple_success"] is False
            assert [(a["status"], a["month"], Decimal(a["amount"])) for a in trace["attempts"]] == [
                ("failed", "2025-04", Decimal(973)),
                ("succeeded", "2025-05", Decimal(973)),
            ]
            assert {s["source_sha256"] for s in trace["sources"]} == {
                PINS["source/invoices.csv"],
                PINS["source/payments.csv"],
            }
            save(args.output / "invoice-trace.json", trace)
        save(args.output / "summary.json", summary)
        print("Finished", args.phase, args.output, flush=True)


if __name__ == "__main__":
    main()
