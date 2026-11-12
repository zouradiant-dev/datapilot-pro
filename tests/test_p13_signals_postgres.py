"""P13 statistical and quality controls on the original P3 over isolated PG17/MCP."""

import asyncio
import json
import os
import subprocess
import sys
from datetime import date, timedelta
from decimal import Decimal
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from psycopg import sql
from reporting_fixtures import ROLES, validate_environment
from sqlalchemy.engine import make_url

from datapilot.data import semantic_demo
from datapilot.datasets.contracts import DatasetBinding, DatasetScope, ImportRequest
from datapilot.db.management import grant_business_access, initialize, management_url, migrate
from datapilot.db.semantic_schema import evidence
from datapilot.ingestion.common import digest
from datapilot.ingestion.confirmation import confirm_schema
from datapilot.ingestion.contracts import ParseOptions
from datapilot.ingestion.parser import parse_file
from datapilot.ingestion.profiling import propose_schema
from datapilot.ingestion.service import IngestionService
from datapilot.operations import signal_host
from datapilot.operations.signals import EvidenceLink, SignalPolicy
from datapilot.runtime.mcp_client import dataset_session
from datapilot.semantics.contracts import MetricDraft, SemanticDraft
from datapilot.semantics.registry import RegistryStore
from datapilot.semantics.service import analyze
from datapilot.web.config import HostPolicy
from datapilot.web.store import WebStore

pytestmark = pytest.mark.integration
MANIFEST = Path(__file__).parents[1] / "docs/research/p13-signal-evaluation.json"


@pytest.fixture
def cell(portable_pg, tmp_path, monkeypatch):
    assert portable_pg.llm_mode == "fake"
    admin = make_url(os.environ["DATAPILOT_ADMIN_DATABASE_URL"])
    name = f"datapilot_test_p13_{uuid4().hex[:12]}"
    engine = sa.create_engine(admin, isolation_level="AUTOCOMMIT", hide_parameters=True)
    try:
        with engine.connect() as conn:
            conn.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name))
            )
    finally:
        engine.dispose()
    for role in ROLES:
        key = f"DATAPILOT_{role.upper()}_DATABASE_URL"
        monkeypatch.setenv(
            key, make_url(os.environ[key]).set(database=name).render_as_string(False)
        )
    initialize()
    migrate()
    grant_business_access()
    settings = validate_environment(os.environ)
    web = WebStore(
        management_url("web"),
        HostPolicy(
            secret="p13-local-test-only-not-a-production-secret",
            owner="p13-synthetic-operator",
            data_dir=tmp_path,
            api_host="localhost",
            ui_origin="http://localhost:8519",
        ),
    )
    registry = RegistryStore(management_url("registry"))
    owner = sa.create_engine(management_url("owner"), hide_parameters=True)
    ingest = IngestionService(management_url("ingest"), storage_dir=tmp_path / "uploads")
    try:
        yield SimpleNamespace(
            web=web, registry=registry, owner=owner, ingest=ingest, settings=settings
        )
    finally:
        for service in (web, registry, ingest):
            service.close()
        owner.dispose()


def fixture_tables(spec, revenue):
    original = semantic_demo.demo_tables()
    invoices, subscriptions = [original["invoices"][0]], [original["subscriptions"][0]]
    start = date.fromisoformat(spec["fixture_start"])
    size = spec["starting_contracts_per_window"]
    for index, (income, lost) in enumerate(
        zip(revenue, spec["churned_contracts_by_window"], strict=True)
    ):
        day = start + timedelta(days=index * 28)
        invoices.append([f"i{index}", f"c{index}", 100 * income, str(day), "paid", "CNY"])
        for j in range(size):
            key = f"{index}-{j}"
            churn = j < lost
            # Non-churned contracts end on the last day as scheduled expirations.
            end = day + timedelta(days=7 if churn else 27)
            subscriptions.append(
                [
                    f"s{key}",
                    f"c{key}",
                    str(day - timedelta(days=1)),
                    str(end),
                    "churned" if churn else "expired",
                ]
            )
    return {"invoices": invoices, "subscriptions": subscriptions}


async def import_source(cell, folder, monkeypatch, spec, revenue, *, previous=None):
    tables = fixture_tables(spec, revenue)
    with monkeypatch.context() as patch:
        patch.setattr(semantic_demo, "demo_tables", lambda: tables)
        semantic_demo.write_demo(folder)
    path = folder / "saas_metrics.xlsx"
    parsed = parse_file(path, options=ParseOptions(header="present"))
    reviewed = confirm_schema(parsed, propose_schema(parsed), reviewed=True)
    result = cell.ingest.import_file(
        path, reviewed, ImportRequest(name="P13 Signal Test", dataset_id=previous)
    )
    scope = DatasetScope(
        bindings=[DatasetBinding(dataset_id=result.dataset_id, version=result.version)]
    )
    async with dataset_session(cell.settings, scope) as tools:
        schema = await tools.schema(result.dataset_id)
    cell.web.grant(schema)
    return schema


def approve_mapping(cell, schema, amount_storage):
    draft = semantic_demo.mapping_draft(schema).model_dump(mode="json")
    for entity in draft["entities"]:
        entity["coverage_start"] = "2024-12-09"
        if entity["entity"] == "invoices":
            entity["amount_storage"] = amount_storage
    mapping = cell.registry.confirm_semantics(
        SemanticDraft.model_validate_json(json.dumps(draft)), reviewed=True
    )
    cell.web.definition(mapping, "semantics")
    return mapping


def register(cell, schema, *, amount_storage="minor", metrics=None):
    mapping = approve_mapping(cell, schema, amount_storage)
    policies = {}
    for metric in metrics or ("paid_invoice_revenue", "subscription_churn"):
        record = cell.registry.confirm_metric(
            MetricDraft(
                dataset_id=schema.dataset_id,
                dataset_version=schema.version,
                semantic_version=mapping.semantic_version,
                metric_id=metric,
                non_churn_end_values=["expired"] if metric == "subscription_churn" else [],
            ),
            reviewed=True,
        )
        cell.web.definition(record, "metrics")
        policies[metric] = SignalPolicy(
            schema_version="p13-signal-policy-v1",
            policy_id="local_synthetic_signals",
            dataset_id=schema.dataset_id,
            dataset_version=schema.version,
            source_sha256=schema.source_sha256,
            metric_id=metric,
            metric_version=record.metric_version,
            metric_sha256=record.definition_sha256,
            semantic_version=mapping.semantic_version,
            semantic_sha256=mapping.definition_sha256,
            amount_storage=amount_storage if metric == "paid_invoice_revenue" else None,
            complete_from=date(2024, 12, 9),
            watermark=date(2025, 5, 26),
            coverage_complete=True,
            calendar_comparable=True,
        )
    return policies


async def links_for(cell, resolver, policy, end):
    async with resolver.resolve(policy, end) as (snapshot, _, _):
        requests = list(snapshot.requests)
    outcome = await analyze(cell.settings, cell.registry, requests, client=None)
    assert outcome.execution_mode == "deterministic"
    return [
        EvidenceLink(
            evidence_id=item.evidence_id, verification_id=item.verification.verification_id
        )
        for item in outcome.outcomes
    ]


def write_evidence(cell, entry):
    with cell.owner.begin() as conn:
        conn.execute(
            evidence.update()
            .where(evidence.c.evidence_id == entry.evidence_id)
            .values(body=entry.model_dump(mode="json"), body_sha256=digest(entry))
        )


def cli_control(cell, folder, policy, end, links):
    host = cell.web.policy.model_dump(mode="json")
    host["secret"] = cell.web.policy.secret.get_secret_value()
    host_path, policy_path, refs_path = (
        folder / f"{name}.json" for name in ("host", "policy", "refs")
    )
    host_path.write_text(json.dumps(host), encoding="utf-8")
    policy_path.write_text(policy.model_dump_json(), encoding="utf-8")
    refs_path.write_text(json.dumps([link.model_dump() for link in links]), encoding="utf-8")
    expected = sha256(policy_path.read_bytes()).hexdigest()

    def call(checksum, *args):
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "datapilot.operations.signal_host",
                "--policy",
                str(policy_path),
                "--approved-sha256",
                checksum,
                "--host-file",
                str(host_path),
                *args,
            ],
            check=True,
            capture_output=True,
            text=True,
            timeout=45,
        )
        return json.loads(result.stdout)

    prepared = call(expected, "prepare", "--end", str(end))
    assert len(prepared) == 4 and prepared[-1]["window"]["end_exclusive"] == str(end)
    result = call(expected, "scan", "--end", str(end), "--references", str(refs_path))
    assert result["status"] == "duplicate" and set(result) == {"status", "signal_id"}
    assert call("0" * 64, "prepare", "--end", str(end))["status"] == "unavailable"


def test_preregistered_signal_evaluation(cell, tmp_path, monkeypatch):
    spec = json.loads(MANIFEST.read_bytes())
    output = asyncio.run(evaluate(cell, tmp_path, monkeypatch, spec))
    destination = Path(os.getenv("DATAPILOT_P13_EVAL_OUTPUT", str(tmp_path)))
    (destination / "P13-EVALUATION.json").write_text(
        json.dumps(output, indent=2, sort_keys=True) + "\n", encoding="utf-8"
    )


async def evaluate(cell, tmp_path, monkeypatch, spec):
    resolver = signal_host.SnapshotResolver(cell.settings, cell.web)
    detect = signal_host.detect
    rev, churn = "paid_invoice_revenue", "subscription_churn"
    schema = await import_source(
        cell, tmp_path / "v1", monkeypatch, spec, spec["revenue_cny_by_window"]
    )
    policies = register(cell, schema)
    labeled, quality, counts = [], {}, dict.fromkeys(("TP", "TN", "FP", "FN"), 0)
    expected_current = {
        (rev, "2025-04-28"): Decimal("108"),
        (rev, "2025-05-26"): Decimal("210"),
        (churn, "2025-04-28"): Decimal("0.075"),
        (churn, "2025-05-26"): Decimal("0.25"),
    }

    async def check(case, policy, end, links, reason=None):
        result = await detect(resolver, policy, end, links)
        assert result.status == spec["quality_cases"][case], result
        if reason is not None:
            assert result.reason == reason, result
        assert result.event is None and result.comparison is None
        quality[case] = result.model_dump(mode="json", exclude_none=True)

    for trial in spec["evaluation"]:
        metric, end = trial["metric"], date.fromisoformat(trial["end"])
        links = await links_for(cell, resolver, policies[metric], end)
        outcome = await detect(resolver, policies[metric], end, links)
        assert outcome.status in {"signal", "normal"}, outcome
        counts[
            ("T" if outcome.status == trial["label"] else "F") + ("P" if outcome.event else "N")
        ] += 1
        comparison = outcome.event.comparison if outcome.event else outcome.comparison
        assert Decimal(comparison.current) == expected_current[metric, trial["end"]]
        if outcome.event:
            assert len(outcome.event.references) == 4
            assert outcome.event.detector == spec["detector"]
            assert outcome.event.parameters == spec["parameters"]
        labeled.append({**trial, "actual": outcome.status, "comparison": comparison.model_dump()})
    assert counts == {"TP": 2, "TN": 2, "FP": 0, "FN": 0}

    end = date(2025, 5, 26)
    original = policies[rev]
    original_links = await links_for(cell, resolver, original, end)
    await check("repeat_window", original, end, original_links)
    await check(
        "short_coverage",
        original.model_copy(update={"coverage_complete": False}),
        end,
        [],
        "incomplete_coverage",
    )
    await check(
        "late_watermark",
        original.model_copy(update={"watermark": end - timedelta(days=1)}),
        end,
        [],
        "watermark_not_ready",
    )
    await check(
        "calendar_exclusion",
        original.model_copy(update={"excluded_days": [end - timedelta(days=1)]}),
        end,
        [],
        "calendar_exclusion",
    )
    await check("missing_window", original, end, original_links[:3], "missing_window")
    zero_end = date(2025, 3, 31)
    zero_links = await links_for(cell, resolver, policies[churn], zero_end)
    await check("zero_denominator", policies[churn], zero_end, zero_links, "zero_denominator")
    fake = EvidenceLink(evidence_id=str(uuid4()), verification_id=str(uuid4()))
    await check("fake_reference", original, end, [fake, *original_links[1:]], "reference_not_found")
    last_evidence = cell.registry.get_evidence(original_links[-1].evidence_id)
    tampered = last_evidence.model_copy(
        update={"value": last_evidence.value.model_copy(update={"value": "999999"})}
    )
    write_evidence(cell, tampered)
    try:
        await check(
            "forged_evidence_body", original, end, original_links, "evidence_recheck_failed"
        )
    finally:
        write_evidence(cell, last_evidence)

    revised_values = [*spec["revenue_cny_by_window"][:-1], spec["revised_current_revenue_cny"]]
    updated = await import_source(
        cell, tmp_path / "v2", monkeypatch, spec, revised_values, previous=schema.dataset_id
    )
    assert updated.version == schema.version + 1
    await check("stale_revision", original, end, original_links, "source_version_changed")
    new = register(cell, updated, metrics=[rev])[rev]
    unconfirmed = new.model_copy(update={"metric_id": churn, "amount_storage": None})
    await check("unconfirmed_metric", unconfirmed, end, [], "metric_unconfirmed")
    await check("cross_scope", new, end, original_links)
    new_links = await links_for(cell, resolver, new, end)

    original_check = signal_host._verified_window

    async def revoke_at_boundary(tools, context, request, link):
        pair = await original_check(tools, context, request, link)
        if request.window.end_exclusive == end:
            with cell.web.transaction() as conn:
                conn.exec_driver_sql(
                    "UPDATE execution.web_datasets SET enabled=false WHERE version=%s "
                    "AND dataset_id=%s AND owner=%s",
                    (new.dataset_version, new.dataset_id, cell.web.policy.owner),
                )
        return pair

    with monkeypatch.context() as patch:
        patch.setattr(signal_host, "_verified_window", revoke_at_boundary)
        await check("revoked_before_publish", new, end, new_links, "authorization_changed")
    with cell.web.transaction() as conn:
        assert (
            conn.exec_driver_sql("SELECT count(*) FROM execution.p13_signal_events").scalar_one()
            == 2
        )
        conn.exec_driver_sql(
            "UPDATE execution.web_datasets SET enabled=true WHERE version=%s AND dataset_id=%s "
            "AND owner=%s",
            (new.dataset_version, new.dataset_id, cell.web.policy.owner),
        )

    second = await detect(resolver, new, end, new_links)
    assert second.status == "signal"
    assert Decimal(second.event.comparison.current) == spec["revised_current_revenue_cny"]
    cli_control(cell, tmp_path, new, end, new_links)
    approve_mapping(cell, updated, "major")
    await check("definition_change", new, end, new_links, "definition_changed")
    changed = register(cell, updated, amount_storage="major", metrics=[rev])[rev]
    assert changed.metric_version > new.metric_version
    await check("definition_change", new, end, new_links, "definition_changed")
    await check(
        "amount_storage_change",
        changed.model_copy(update={"amount_storage": "minor"}),
        end,
        [],
        "unit_mismatch",
    )

    with cell.owner.begin() as conn:
        rows = conn.exec_driver_sql(
            "SELECT body,body_sha256 FROM execution.p13_signal_events"
        ).all()
        assert conn.exec_driver_sql("SELECT count(*) FROM execution.web_runs").scalar_one() == 0
        assert conn.exec_driver_sql("SELECT count(*) FROM execution.calls").scalar_one() == 0
        assert (
            conn.exec_driver_sql(
                "SELECT has_table_privilege('datapilot_web','execution.p13_signal_events',"
                "'UPDATE,DELETE,TRUNCATE,TRIGGER')"
            ).scalar_one()
            is False
        )
    assert len(rows) == 3 and all(digest(body) == checksum for body, checksum in rows)
    assert set(quality) == set(spec["quality_cases"]) - {"small_denominator"}
    return {
        "confusion": counts,
        "labeled": labeled,
        "quality": quality,
        "revised_current": second.event.comparison.current,
        "persisted_signals": len(rows),
        "provider_calls": 0,
        "additional_controls": ["trusted_cli", "append_only_web_role", "semantic_only_update"],
    }
