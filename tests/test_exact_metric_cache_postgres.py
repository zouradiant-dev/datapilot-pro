"""Native PG/MCP, review and report controls for the exact cache slice."""

import io
import json
from decimal import Decimal
from pathlib import Path
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from openpyxl import Workbook
from test_model_routing import routing_input
from test_model_routing_postgres import mock_endpoint

from datapilot.config import Settings
from datapilot.db.management import management_url
from datapilot.ingestion.common import digest
from datapilot.persistence.backend import execute, json_value
from datapilot.persistence.session import run_async
from datapilot.web.app import create_app
from datapilot.web.config import HostPolicy
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration


def post(client, path, body):
    response = client.post("/api/v1" + path, json=body, headers={"Idempotency-Key": uuid4().hex})
    assert response.status_code in (200, 201, 202), response.text
    return response.json()


@pytest.fixture
def host(portable_pg, tmp_path, request):
    mode = getattr(request, "param", False)
    if not mode:
        yield from provision_host(portable_pg, tmp_path, None)
        return

    def response(body, _headers):
        assert body["messages"][0]["content"].startswith("REPORT_PLAN_JSON:")
        plan = {
            "tasks": [
                {"task_id": "invoice_revenue", "worker": "sql", "instruction": "Compute revenue"},
                {
                    "task_id": "report",
                    "worker": "report",
                    "instruction": "Project verified fact",
                    "dependencies": ["invoice_revenue"],
                },
            ]
        }
        return (
            200,
            {
                "id": "cache-plan",
                "object": "chat.completion",
                "created": 1,
                "model": "compatible-fixture",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(plan)},
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
            {},
        )

    with mock_endpoint("compatible-fixture", response) as (url, wire):
        routing = routing_input(compatible=url)
        routing["profiles"] = routing["profiles"][1:]
        routing["allowed_profiles"] = ["compatible-local"]
        values = {**portable_pg.model_dump(), "llm_mode": "live", "model_routing": routing}
        yield from provision_host(
            Settings.model_validate(values), tmp_path, wire, exact=mode != "off-http"
        )


def provision_host(
    portable_pg, tmp_path, wire, *, exact=True, fallback=False, structural=False, fixture=None
):
    policy = HostPolicy(
        secret="public-exact-cache-test-secret",
        owner="exact-test-" + uuid4().hex[:12],
        data_dir=tmp_path,
        api_host="testserver",
        ui_origin="http://localhost:8519",
        exact_metric_cache=exact,
        structural_metric_cache=structural,
        deterministic_metric_fallback=fallback,
    )
    app = create_app(policy=policy, settings=portable_pg, dispatch=False)
    if fixture is None:
        matrix = Path(__file__).parents[1] / "docs/research/p11c-zero-paid-admission-matrix.json"
        fixture = json.loads(matrix.read_bytes())["fixture"]
    coverage = fixture.get("coverage", ["2026-01-01", "2026-03-01"])
    window = fixture.get("primary_window", ["2026-01-01", "2026-02-01"])
    workbook = Workbook()
    workbook.active.title = "invoices"
    workbook.active.append(fixture["columns"])
    for id_, day, amount, status, currency in fixture["rows"]:
        workbook.active.append([id_, day, amount, status, currency])
    buffer = io.BytesIO()
    workbook.save(buffer)
    workbook.close()
    with TestClient(app) as client:
        client.headers["Origin"] = policy.ui_origin
        session = client.post(
            "/api/v1/session", headers={"X-DataPilot-Host-Key": policy.secret.get_secret_value()}
        )
        assert session.status_code == 200, session.text
        client.headers["X-CSRF-Token"] = session.json()["csrf_token"]
        upload = client.post(
            "/api/v1/uploads", files={"file": ("invoices.xlsx", buffer.getvalue())}
        )
        assert upload.status_code == 200, upload.text
        up = upload.json()
        prefix = f"/uploads/{up['upload_id']}"
        confirmed = post(
            client,
            prefix + "/confirm",
            {"proposal_sha256": up["proposal_sha256"], "reviewed": True},
        )
        dataset = post(
            client,
            prefix + "/import",
            {
                "confirmation_sha256": confirmed["confirmation"]["confirmation_sha256"],
                "name": "exact-invoices-" + uuid4().hex[:12],
            },
        )
        id_, version = dataset["dataset_id"], dataset["version"]
        store = app.state.store
        table = store.dataset(id_, version)["schema"]["tables"][0]
        columns = dict(
            zip(fixture["columns"], [c["normalized_name"] for c in table["columns"]], strict=True)
        )
        semantic = post(
            client,
            "/semantics/confirm",
            {
                "reviewed": True,
                "draft": {
                    "dataset_id": id_,
                    "dataset_version": version,
                    "entities": [
                        {
                            "entity": "invoices",
                            "table_id": table["table_id"],
                            "fields": {
                                "record_id": columns["record_id"],
                                "amount": columns[fixture.get("amount_column", "amount_minor")],
                                "invoice_date": columns["invoice_date"],
                                "payment_status": columns["payment_status"],
                                "currency": columns["currency"],
                            },
                            "grain": [columns["record_id"]],
                            "amount_storage": fixture.get("amount_storage", "minor"),
                            "coverage_start": coverage[0],
                            "coverage_end_exclusive": coverage[1],
                        }
                    ],
                },
            },
        )
        definition = {
            "dataset_id": id_,
            "dataset_version": version,
            "semantic_version": semantic["semantic_version"],
            "metric_id": fixture["metric"],
        }
        draft = {**definition, "paid_values": fixture.get("paid_values", ["paid"])}
        metric = post(client, "/metrics/confirm", {"reviewed": True, "draft": draft})
        request = {
            "question": fixture["host_reviewed_aliases_for_january"][0],
            "require_review": True,
            "metrics": [
                {
                    **definition,
                    "goal_id": fixture["goal_id"],
                    "metric_version": metric["metric_version"],
                    "window": {"start": window[0], "end_exclusive": window[1]},
                }
            ],
        }
        yield client, store, portable_pg, request, table, columns, wire


def start(host, request=None):
    client, store, settings, default, *_ = host
    run = post(client, "/tasks", request or default)["run_id"]
    assert run_async(execute_one(settings, store, run))
    post(client, f"/tasks/{run}/approve", {"confirmed": True})
    assert (store.run(run)["cache_approval"] is not None) == store.policy.reviewed_metric_policy
    return run


def run(host, id_, *, fault=None):
    client, store, settings, *_ = host
    assert run_async(execute_one(settings, store, id_, fault=fault))
    return client.get(f"/api/v1/tasks/{id_}/report")


def metric(response, expected):
    assert response.status_code == 200, response.text
    fact = response.json()["facts"][0]
    assert Decimal(fact["value"]["value"]) == Decimal(expected)
    assert fact["value"]["unit"] == "CNY"
    return fact["evidence_id"]


@pytest.mark.parametrize("host", [False, True], indirect=True, ids=["fake", "http-mock"])
def test_exact_hit_reuses_native_proof_and_avoids_model_attempt(host):
    client, store, _, _, _, _, wire = host
    first = start(host)
    original = metric(run(host, first), "125.50")
    second = start(host)
    assert metric(run(host, second), "125.50") == original
    view = client.get(f"/api/v1/tasks/{second}").json()
    assert view["status"] == "completed" and view["usage"]["calls"] == 0
    assert store.run(second)["cache_hit"]["evidence"] == original
    assert metric(client.get(f"/api/v1/tasks/{second}/report"), "125.50") == original
    if wire is not None:
        assert len(wire) == 1
        assert client.get(f"/api/v1/tasks/{first}").json()["usage"]["reported_tokens"] == 30


@pytest.mark.parametrize("host", ["off-http"], indirect=True)
def test_cache_off_repeats_native_evidence_and_http_baseline(host):
    client, store, _, _, _, _, wire = host
    first, second = start(host), start(host)
    original = metric(run(host, first), "125.50")
    assert metric(run(host, second), "125.50") != original
    assert len(wire) == 2 and store.run(second)["cache_hit"] is None
    assert client.get(f"/api/v1/tasks/{second}").json()["usage"]["reported_tokens"] == 30


def test_changed_window_and_forged_reference_do_not_hit(host):
    _, store, _, request, *_ = host
    original = metric(run(host, start(host)), "125.50")
    metric_request = request["metrics"][0]
    altered = {
        **request,
        "metrics": [
            {**metric_request, "window": {"start": "2026-01-01", "end_exclusive": "2026-01-31"}}
        ],
    }
    other = start(host, altered)
    assert metric(run(host, other), "100.00") != original
    assert store.run(other)["cache_hit"] is None
    with store.transaction() as conn:
        entry = execute(
            conn,
            "SELECT entry FROM execution.web_metric_cache WHERE entry->>'evidence'=:e",
            e=original,
        ).scalar_one()
        forged = {**entry, "evidence_hash": "0" * 64}
        execute(
            conn,
            "UPDATE execution.web_metric_cache SET entry=CAST(:p AS jsonb),entry_hash=:h "
            "WHERE entry->>'evidence'=:e",
            p=json_value(forged),
            h=digest(forged),
            e=original,
        )
    second = start(host)
    assert metric(run(host, second), "125.50") != original
    assert store.run(second)["cache_hit"] is None


@pytest.mark.parametrize("same_sum", [False, True])
def test_same_version_physical_data_changes_force_fresh_p3(host, same_sum):
    _, store, _, _, table, columns, _ = host
    original = metric(run(host, start(host)), "125.50")
    engine = sa.create_engine(management_url("admin"), hide_parameters=True)
    try:
        quote = engine.dialect.identifier_preparer.quote_identifier
        with engine.begin() as conn:
            for key, value in [("inv-1", 10100), *([("inv-2", 2450)] if same_sum else [])]:
                execute(
                    conn,
                    f"UPDATE uploads.{quote(table['physical_name'])} "
                    f"SET {quote(columns['amount_minor'])}=:v "
                    f"WHERE {quote(columns['record_id'])}=:k",
                    v=value,
                    k=key,
                )
    finally:
        engine.dispose()
    second = start(host)
    assert metric(run(host, second), "125.50" if same_sum else "126.50") != original
    assert store.run(second)["cache_hit"] is None


@pytest.mark.parametrize("change", ["grant", "ttl"])
def test_change_between_proof_and_publication_blocks_cache(host, change):
    client, store, _, request, *_ = host
    first = start(host)
    metric(run(host, first), "125.50")
    second = start(host)
    observed = []

    def fault(point):
        if point != "metric_cache_before_publish":
            return
        observed.append(store.run(second)["cache_hit"])
        with store.transaction() as conn:
            if change == "grant":
                execute(
                    conn,
                    "UPDATE execution.web_datasets SET enabled=false "
                    "WHERE owner=:o AND dataset_id=:d",
                    o=store.policy.owner,
                    d=request["metrics"][0]["dataset_id"],
                )
            else:
                execute(
                    conn,
                    "UPDATE execution.web_metric_cache SET expires_at=clock_timestamp() "
                    "WHERE entry_hash=:h",
                    h=observed[-1]["entry_hash"],
                )

    assert run(host, second, fault=fault).status_code == 403
    assert observed and observed[0]
    assert store.run(second)["last_error"]["code"] == (
        "WEB_FORBIDDEN" if change == "grant" else "CACHE_STALE"
    )
    if change == "grant":
        assert client.get(f"/api/v1/tasks/{first}/report").status_code == 403
        with store.transaction() as conn:
            execute(
                conn,
                "UPDATE execution.web_datasets SET enabled=true WHERE owner=:o",
                o=store.policy.owner,
            )
        assert client.get(f"/api/v1/tasks/{first}/report").status_code == 403
        new = start(host)
        metric(run(host, new), "125.50")
        assert store.run(new)["cache_hit"] is None


def test_unknown_model_result_blocks_resume_even_with_warm_cache(host):
    client, store, settings, *_ = host
    unknown = start(host)

    def fault(point):
        if point == "model_response":
            raise RuntimeError("Synthetic interruption before response commit")

    assert run(host, unknown, fault=fault).status_code == 403
    metric(run(host, start(host)), "125.50")
    url = settings.runtime_database_url.get_secret_value()
    engine = sa.create_engine(url, hide_parameters=True)
    try:
        with engine.connect() as conn:
            before = execute(
                conn, "SELECT call_key,status FROM execution.calls WHERE run_id=:r", r=unknown
            ).all()
        assert len(before) == 1 and before[0][1] == "uncertain"
        store.command(uuid4().hex, "resume", {}, run_id=unknown)
        assert run(host, unknown).status_code == 403
        assert store.run(unknown)["last_error"]["code"] == "RECOVERY_UNCERTAIN"
        assert client.get(f"/api/v1/tasks/{unknown}").json()["usage"]["calls"] == 1
        with engine.connect() as conn:
            assert (
                execute(
                    conn, "SELECT call_key,status FROM execution.calls WHERE run_id=:r", r=unknown
                ).all()
                == before
            )
    finally:
        engine.dispose()
