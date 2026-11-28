"""Synthetic P10A Web/MCP host subprocess used only by the isolated acceptance harness."""

import json
import os
import sys
import traceback
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import sqlalchemy as sa
from fastapi.testclient import TestClient
from p10a_fixtures import load_cell
from test_cross_source_postgres import ReportDecisions
from test_exact_metric_cache_postgres import post
from test_p11d_capacity_postgres import GOAL, settings_for

from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import DatasetScope
from datapilot.persistence.session import run_async
from datapilot.runtime.mcp_client import database_session, metric_session
from datapilot.web import service as web_service
from datapilot.web import telemetry
from datapilot.web.app import create_app
from datapilot.web.config import HostPolicy
from datapilot.web.metric_cache import review_structure
from datapilot.web.service_policy import ServicePolicy
from datapilot.web.tenant_access import TenantPolicy, sign_test_token
from datapilot.web.worker import execute_one

ISSUER = "synthetic-issuer"
AUDIENCE = "synthetic-web"
MANAGED = (
    "web",
    "runtime",
    "reader",
    "upload_reader",
    "rag_reader",
    "ingest",
    "registry",
    "rag_ingest",
    "maintenance",
)


def response(result):
    if result.status_code == 204:
        return {"status": 204, "body": None}
    if result.headers.get("content-type", "").startswith("text/csv"):
        return {
            "status": result.status_code,
            "body": result.content.decode("utf-8-sig"),
            "cache_control": result.headers.get("cache-control"),
        }
    return {"status": result.status_code, "body": result.json()}


def make_invoice(client, name, settled):
    raw = (
        "record_id,invoice_date,amount_minor,payment_status,currency\n"
        f"f-01,2026-03-01,{settled},settled,CNY\n"
        "f-02,2026-03-31,3250,settled,CNY\n"
        "f-03,2026-03-02,1000,pending,CNY\n"
        "f-04,2026-04-01,2100,settled,CNY\n"
    )
    upload = client.post(
        "/api/v1/uploads", files={"file": ("invoices.csv", raw.encode(), "text/csv")}
    )
    assert upload.status_code == 200
    item = upload.json()
    path = f"/uploads/{item['upload_id']}"
    reviewed = post(
        client,
        path + "/confirm",
        {"proposal_sha256": item["proposal_sha256"], "reviewed": True},
    )
    dataset = post(
        client,
        path + "/import",
        {"confirmation_sha256": reviewed["confirmation"]["confirmation_sha256"], "name": name},
    )
    dataset_id, version = dataset["dataset_id"], dataset["version"]
    schema = client.get(f"/api/v1/datasets/{dataset_id}/versions/{version}")
    assert schema.status_code == 200
    table = schema.json()["schema"]["tables"][0]
    columns = [row["normalized_name"] for row in table["columns"]]
    semantic = post(
        client,
        "/semantics/confirm",
        {
            "reviewed": True,
            "draft": {
                "dataset_id": dataset_id,
                "dataset_version": version,
                "entities": [
                    {
                        "entity": "invoices",
                        "table_id": table["table_id"],
                        "fields": dict(
                            zip(
                                (
                                    "record_id",
                                    "invoice_date",
                                    "amount",
                                    "payment_status",
                                    "currency",
                                ),
                                columns,
                                strict=True,
                            )
                        ),
                        "grain": [columns[0]],
                        "amount_storage": "minor",
                        "coverage_start": "2026-03-01",
                        "coverage_end_exclusive": "2026-05-01",
                    }
                ],
            },
        },
    )
    identity = {
        "dataset_id": dataset_id,
        "dataset_version": version,
        "semantic_version": semantic["semantic_version"],
        "metric_id": "paid_invoice_revenue",
    }
    definition = post(
        client,
        "/metrics/confirm",
        {
            "reviewed": True,
            "draft": {**identity, "paid_values": ["settled"]},
        },
    )
    return {
        "upload_id": item["upload_id"],
        "dataset_id": dataset_id,
        "version": version,
        "source_sha256": dataset["source_sha256"],
        "body": {
            "question": "按开票日计算 2026 年 3 月已结清发票的 CNY 金额合计。",
            "require_review": True,
            "metrics": [
                {
                    **identity,
                    "goal_id": GOAL,
                    "metric_version": definition["metric_version"],
                    "window": {"start": "2026-03-01", "end_exclusive": "2026-04-01"},
                }
            ],
        },
    }


def main():
    name, data_dir, owner, mode, endpoint = sys.argv[1:]
    profile = json.loads(os.environ["DATAPILOT_P10A_PROBE_CELL"])
    cell = load_cell(name, profile)
    config = TenantPolicy(
        tenant_id=cell.tenant_id,
        issuer=ISSUER,
        audience=AUDIENCE,
        token_key=os.environ["DATAPILOT_P10A_TEST_TOKEN_KEY"],
        urls={role: cell.url(role) for role in MANAGED},
    )
    capacity = None
    if mode == "capacity":
        capacity = ServicePolicy(
            version="p10a-cell-capacity-v1",
            default_tier="basic",
            tiers={"basic": {"max_pending": 1, "max_active": 1, "queue_timeout_seconds": 180}},
            global_active=1,
            global_pending=1,
            aging_seconds=120,
        )
    policy = HostPolicy(
        owner=owner,
        secret="unused-p10a-synthetic-legacy-secret",
        data_dir=Path(data_dir),
        api_host="testserver",
        ui_origin="http://localhost:8519",
        tenant=config,
        service_policy=capacity,
        service_observation_context="local_mock" if capacity else None,
        exact_metric_cache=mode == "exact",
        structural_metric_cache=mode == "structure",
    )
    settings = cell.settings if mode == "rag" else settings_for(cell.settings, endpoint)
    app = create_app(policy=policy, settings=settings, dispatch=False)
    store = app.state.store

    def token(subject, seconds=600, config_updates=None):
        trusted = config.model_copy(update=config_updates) if config_updates else config
        return sign_test_token(trusted, subject, datetime.now(UTC) + timedelta(seconds=seconds))

    with ExitStack() as stack:
        first = stack.enter_context(TestClient(app, raise_server_exceptions=False))
        first.headers["Origin"] = policy.ui_origin
        clients = {"default": first}

        def call(operation, args):
            slot = args.pop("slot", "default")
            if operation == "token":
                return token(**args)
            if operation == "login":
                # Use a fresh cookie jar for every synthetic browser session.
                client = clients[slot] = TestClient(app, raise_server_exceptions=False)
                client.headers["Origin"] = policy.ui_origin
                headers = args.get("headers", {})
                if "subject" in args:
                    headers = {"Authorization": "Bearer " + token(args["subject"]), **headers}
                result = client.post("/api/v1/session", headers=headers)
                if result.status_code == 200:
                    client.headers["X-CSRF-Token"] = result.json()["csrf_token"]
                return response(result)
            if operation == "cookie":
                return "datapilot_session=" + clients[slot].cookies["datapilot_session"]
            if operation == "request":
                client = clients[slot]
                method, path = args.pop("method"), args.pop("path")
                assert path.startswith("/api/v1/") and "://" not in path
                if method == "POST" and path != "/api/v1/session":
                    args["headers"] = {"Idempotency-Key": uuid4().hex, **args.get("headers", {})}
                if files := args.get("files"):
                    args["files"] = {
                        key: (value[0], value[1].encode(), value[2]) for key, value in files.items()
                    }
                return response(client.request(method, path, **args))
            if operation == "invoice":
                return make_invoice(clients[slot], **args)
            if operation == "row":
                # Read actual Web role data. This is an out-of-band test probe.
                with cell.engine("web") as engine, engine.connect() as conn:
                    row = (
                        conn.execute(
                            sa.text("SELECT * FROM execution.web_runs WHERE run_id=:id"),
                            {"id": args["run_id"]},
                        )
                        .mappings()
                        .one_or_none()
                    )
                    return dict(row) if row else None
            if operation == "review":
                run_id = args["run_id"]
                prepared = review_structure(store, run_id)
                return review_structure(
                    store, run_id, reviewed=True, confirm_hash=prepared["review_sha256"]
                )
            if operation == "mcp":

                async def native():
                    settings = config.settings(cell.settings)
                    if args.get("fixed"):
                        async with database_session(settings) as tools:
                            if args.get("statement") is None:
                                return await tools.schema()
                            return (await tools.execute(args["statement"])).model_dump(mode="json")
                    scope = DatasetScope.model_validate({"bindings": [args["binding"]]})
                    async with metric_session(settings, scope) as tools:
                        dataset_id = args["dataset_id"]
                        if args.get("verification_id"):
                            record = await tools.verification(dataset_id, args["verification_id"])
                        elif args.get("evidence_id"):
                            record = await tools.evidence(dataset_id, args["evidence_id"])
                        else:
                            record = await tools.schema(dataset_id)
                        return record.model_dump(mode="json")

                return run_async(native())
            if operation == "read_race":
                resource = args["resource"]
                run_id = args["run_id"]
                subject = args["subject"]
                seen = []

                def withdraw():
                    with cell.engine("owner") as engine, engine.begin() as conn:
                        assert (
                            conn.execute(
                                sa.text(
                                    "UPDATE execution.p10a_memberships "
                                    "SET active=false,epoch=epoch+1 WHERE subject=:subject"
                                ),
                                {"subject": subject},
                            ).rowcount
                            == 1
                        )
                    seen.append(True)

                if resource == "status":
                    original = web_service.inspect_run

                    async def after_status(*params, **kwargs):
                        observed = await original(*params, **kwargs)
                        assert observed["report"] is None
                        withdraw()
                        return observed

                    source, attribute, hook = web_service, "inspect_run", after_status
                    suffix = ""
                elif resource == "trace":
                    original = telemetry.public_trace

                    def after_trace(*params, **kwargs):
                        observed = original(*params, **kwargs)
                        withdraw()
                        return observed

                    source, attribute, hook = telemetry, "public_trace", after_trace
                    suffix = "/trace"
                else:
                    raise ValueError("Unknown synthetic read race")
                setattr(source, attribute, hook)
                try:
                    checked = response(clients[slot].get(f"/api/v1/tasks/{run_id}{suffix}"))
                finally:
                    setattr(source, attribute, original)
                return {"response": checked, "revoke_count": len(seen)}
            if operation == "dispatch":
                point = args.get("stop_at")
                subject = args.get("revoke_subject")
                change = args.get("change")
                run_id = args["run_id"]
                responses = []

                def withdraw():
                    if subject is not None:
                        with cell.engine("owner") as engine, engine.begin() as conn:
                            result = conn.execute(
                                sa.text(
                                    "UPDATE execution.p10a_memberships "
                                    "SET active=false,epoch=epoch+1 WHERE subject=:subject"
                                ),
                                {"subject": subject},
                            )
                            assert result.rowcount == 1
                        return
                    if change == "receipt":
                        assert review_structure(store, run_id, revoke=True)["status"] == "revoked"
                        return
                    with store.transaction() as conn:
                        enabled_values = (False, True) if change == "generation" else (False,)
                        for enabled in enabled_values:
                            assert (
                                conn.execute(
                                    sa.text(
                                        "UPDATE execution.web_datasets SET enabled=:enabled "
                                        "WHERE owner=:owner AND dataset_id=:id"
                                    ),
                                    {"owner": owner, "id": args["dataset_id"], "enabled": enabled},
                                ).rowcount
                                == 1
                            )

                def fault(actual):
                    if actual != point:
                        return
                    if subject is None and change is None:
                        raise RuntimeError("P10A synthetic lifecycle stop")
                    if not args.get("inspect"):
                        withdraw()
                        return
                    original_inspect = web_service.inspect_run

                    async def withdraw_after_proof(*values, **kwargs):
                        observed = await original_inspect(*values, **kwargs)
                        assert observed["report"].business_completion.status == "completed"
                        withdraw()
                        return observed

                    web_service.inspect_run = withdraw_after_proof
                    try:
                        results = clients[slot].get(f"/api/v1/tasks/{run_id}/report")
                        responses.append(response(results))
                    finally:
                        web_service.inspect_run = original_inspect

                transport = (
                    ReportDecisions(args["rag_question"]) if args.get("rag_question") else None
                )
                dispatched = run_async(
                    execute_one(
                        settings, store, run_id, transport=transport, fault=fault if point else None
                    )
                )
                return (
                    {"dispatched": dispatched, "checks": responses}
                    if args.get("inspect")
                    else dispatched
                )
            raise ValueError("Unknown P10A fixture operation")

        print(json.dumps({"ready": True}), flush=True)
        for line in sys.stdin:
            try:
                frame = json.loads(line)
                if frame["operation"] == "close":
                    break
                value = call(frame["operation"], frame["args"])
                answer = {"value": value}
            except AgentFailure as exc:
                answer = {"denied": exc.error.code}
            except Exception as exc:
                # Fixture transport exposes traceback locations, never DSNs or credentials.
                answer = {
                    "error": type(exc).__name__,
                    "trace": [
                        f"{Path(item.filename).name}:{item.lineno}"
                        for item in traceback.extract_tb(exc.__traceback__)[-14:]
                    ],
                }
            print(json.dumps(answer, default=str), flush=True)


if __name__ == "__main__":
    main()
