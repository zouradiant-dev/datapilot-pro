"""Local capacity comparison through the original Web outbox, Runtime and P3."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack, contextmanager
from datetime import UTC, datetime
from pathlib import Path
from threading import Event, Lock
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from psycopg import sql
from reporting_fixtures import ROLES, validate_environment
from sqlalchemy.engine import make_url
from test_exact_metric_cache_postgres import metric, post
from test_model_routing import routing_input
from test_model_routing_postgres import mock_endpoint
from test_provider_health import KEY, receipt_http

from datapilot.config import Settings
from datapilot.db.management import grant_business_access, initialize, management_url, migrate
from datapilot.llm.failover import RejectionContract
from datapilot.persistence.backend import Backend, execute
from datapilot.persistence.management import runtime_init
from datapilot.persistence.session import run_async
from datapilot.web.app import create_app
from datapilot.web.config import HostPolicy
from datapilot.web.service_policy import ServicePolicy
from datapilot.web.slo import render_stream, summarize
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration
ORACLE = "90.00"
GOAL = "capacity_revenue"
MODEL = "compatible-fixture"
FIXTURE = b"""record_id,invoice_date,amount_minor,payment_status,currency
f-01,2026-03-01,5750,settled,CNY
f-02,2026-03-31,3250,settled,CNY
f-03,2026-03-02,1000,pending,CNY
f-04,2026-04-01,2100,settled,CNY
"""


@pytest.fixture(scope="module")
def capacity_pg(portable_pg):
    # Publishing a service policy deliberately fences legacy Web hosts for the whole database.
    # Keep that persistent test state out of the default PG fixture used by other modules.
    original = make_url(management_url("admin"))
    assert original.database and original.database.startswith("datapilot_test_")
    database = "datapilot_test_p11d_capacity_" + uuid4().hex[:12]
    admin = sa.create_engine(original, hide_parameters=True, isolation_level="AUTOCOMMIT")
    try:
        with admin.connect() as conn, conn.connection.driver_connection.cursor() as cursor:
            cursor.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(database))
            )
    finally:
        admin.dispose()
    with pytest.MonkeyPatch.context() as patch:
        for role in ROLES:
            key = f"DATAPILOT_{role.upper()}_DATABASE_URL"
            value = make_url(os.environ[key]).set(database=database)
            patch.setenv(key, value.render_as_string(hide_password=False))
        settings = validate_environment(os.environ)
        initialize()
        migrate()
        grant_business_access()
        runtime_init()
        yield settings


def planner(model):
    content = {
        "tasks": [
            {"task_id": GOAL, "worker": "sql", "instruction": "Compute confirmed revenue"},
            {
                "task_id": "report",
                "worker": "report",
                "instruction": "Publish verified report",
                "dependencies": [GOAL],
            },
        ]
    }
    return (
        200,
        {
            "id": "p11d-planner-fixture",
            "object": "chat.completion",
            "created": 1,
            "model": model,
            "choices": [
                {
                    "index": 0,
                    "finish_reason": "stop",
                    "message": {"role": "assistant", "content": json.dumps(content)},
                }
            ],
            "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
        },
        {},
    )


def host_login(client, host_policy):
    client.headers["Origin"] = host_policy.ui_origin
    session = client.post(
        "/api/v1/session", headers={"X-DataPilot-Host-Key": host_policy.secret.get_secret_value()}
    )
    assert session.status_code == 200
    client.headers["X-CSRF-Token"] = session.json()["csrf_token"]


def provision_invoice(client, store):
    upload = client.post(
        "/api/v1/uploads", files={"file": ("capacity-invoices.csv", FIXTURE, "text/csv")}
    )
    assert upload.status_code == 200, upload.text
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
        {
            "confirmation_sha256": reviewed["confirmation"]["confirmation_sha256"],
            "name": "capacity-" + uuid4().hex[:12],
        },
    )
    dataset_id, version = dataset["dataset_id"], dataset["version"]
    table = store.dataset(dataset_id, version)["schema"]["tables"][0]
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
        {"reviewed": True, "draft": {**identity, "paid_values": ["settled"]}},
    )
    return {
        "question": "按开票日计算 2026 年 3 月已结清发票的 CNY 金额合计。",
        "require_review": False,
        "metrics": [
            {
                **identity,
                "goal_id": GOAL,
                "metric_version": definition["metric_version"],
                "window": {"start": "2026-03-01", "end_exclusive": "2026-04-01"},
            }
        ],
    }


@contextmanager
def hosts(
    settings,
    path,
    *,
    ranked,
    aging=120,
    max_pending=4,
    global_pending=6,
    register_consumers=True,
    **overrides,
):
    suffix = uuid4().hex[:10]
    owners = {tier: f"capacity-{tier}-{suffix}" for tier in ("basic", "pro")}
    tiers = {
        tier: {
            "priority": 2 if ranked and tier == "pro" else 0,
            "max_active": 1,
            "max_pending": max_pending,
            "queue_timeout_seconds": 180,
            **overrides.get(tier, {}),
        }
        for tier in owners
    }
    version = f"capacity-{'ranked' if ranked else 'flat'}-v1"
    policy = ServicePolicy(
        version=version,
        default_tier="basic",
        tiers=tiers,
        owner_tiers={owner: tier for tier, owner in owners.items()},
        global_active=1,
        global_pending=global_pending,
        aging_seconds=aging,
    )
    active_hosts = {}
    with ExitStack() as stack:
        for tier, owner in owners.items():
            local = HostPolicy(
                owner=owner,
                secret="p11d-synthetic-local-secret",
                data_dir=path / tier,
                api_host="testserver",
                ui_origin="http://localhost:8519",
                service_policy=policy,
                service_observation_context="local_mock",
                exact_metric_cache=tiers[tier].get("cache_mode") == "wording_exact",
            )
            app = create_app(policy=local, settings=settings, dispatch=False)
            client = stack.enter_context(TestClient(app))
            host_login(client, local)
            store = app.state.store
            if register_consumers:
                stack.enter_context(
                    store.quota.consumer_lease(
                        store.engine, store.host_settings_hash(store.settings_provider())
                    )
                )
            active_hosts[tier] = SimpleNamespace(
                client=client,
                store=store,
                settings=settings,
                policy=local,
                tier=tier,
                version=version,
                body=provision_invoice(client, store),
            )
        yield active_hosts


def settings_for(portable, primary, secondary=None, *, rejection=None):
    routing = routing_input(compatible=primary, **({"deepseek": secondary} if secondary else {}))
    if not secondary:
        routing["profiles"] = routing["profiles"][1:]
        routing["allowed_profiles"] = ["compatible-local"]
    for profile in routing["profiles"]:
        profile["timeout_ms"] = 60000
    routing["max_latency_ms"] = 60000
    if rejection is not None:
        routing["profiles"][-1]["rejection"] = rejection
        routing["failover"] = {
            "account_scope": "p11d-capacity-" + uuid4().hex[:12],
            "min_samples": 8,
        }
    return Settings.model_validate(
        {
            **portable.model_dump(),
            "llm_mode": "live",
            "model_timeout_seconds": 60,
            "model_routing": routing,
        }
    )


def submit(host, name, *, key=None, body=None, headers=None, outcome="accepted", denial=False):
    created_at = datetime.now(UTC)
    start = time.perf_counter()
    response = host.client.post(
        "/api/v1/tasks",
        json=host.body if body is None else body,
        headers={"Idempotency-Key": key or uuid4().hex, **(headers or {})},
    )
    sample = {
        "sample_id": name,
        "tier": host.tier,
        "policy_version": host.version,
        "timestamp": created_at.isoformat(),
        "latency_ms": (time.perf_counter() - start) * 1000,
        "outcome": outcome,
        "expected_denial": denial,
    }
    if outcome == "accepted":
        assert response.status_code in (200, 201, 202), response.text
        return sample, response.json()["run_id"]
    if outcome == "queue_full":
        assert response.status_code == 429
        assert response.json()["error"]["code"] == "WEB_QUEUE_FULL"
    else:
        assert response.status_code in (403, 422), response.text
    return sample, None


def dispatch(host, run_id):
    return run_async(execute_one(host.settings, host.store, run_id))


def fixture_usage(host, run_id, started):
    attempts = model_attempts(host, run_id) if started else []
    prices = {profile.profile_id: profile for profile in host.settings.model_routing.profiles}
    total = cost = 0
    for attempt in attempts:
        usage = attempt["usage"]
        if attempt["status"] == "rejected":
            continue  # The signed receipt proves no execution and no charge.
        if attempt["status"] != "complete" or not usage:
            return {"usage_source": "mock"}
        profile = prices[attempt["model_route"]["profile_id"]]
        total += usage["total_tokens"]
        cost += (
            usage["input_tokens"] * profile.input_microusd_per_million
            + usage["output_tokens"] * profile.output_microusd_per_million
        )
    return {
        "usage_source": "mock",
        "tokens": total,
        "estimated_cost_microusd": (cost + 999_999) // 1_000_000,
        "estimate_price_ref": "fixture-rate",
    }


def measured_task(host, run_id, sample, *, outcome="completed", **observations):
    response = host.client.get(f"/api/v1/tasks/{run_id}")
    assert response.status_code == 200, response.text
    view = response.json()
    row = host.store.run(run_id)
    expected_status = {"uncertain": "blocked", "queue_timeout": "failed"}.get(outcome, outcome)
    assert view["status"] == expected_status, view
    if outcome == "queue_timeout":
        assert view["error"]["code"] == "WEB_QUEUE_TIMEOUT"
    verified = False
    if outcome == "completed":
        report = host.client.get(f"/api/v1/tasks/{run_id}/report")
        evidence_id = metric(report, ORACLE)
        proof = report.json()["facts"][0]
        assert report.json()["business_completion"]["status"] == "completed"
        assert proof["verification_id"] and len(proof["verification_sha256"]) == 64
        verified = True
    else:
        evidence_id = None
        assert host.client.get(f"/api/v1/tasks/{run_id}/report").status_code == 403
    enqueued, started = row["service_enqueued_at"], row["service_started_at"]
    terminal_at = row["updated_at"]
    stamp = datetime.fromisoformat(sample["timestamp"])
    usage = fixture_usage(host, run_id, started)
    if "tokens" in usage and view["usage"] is not None:
        assert view["usage"]["reported_tokens"] == usage["tokens"]
    task = {
        **{key: sample[key] for key in ("sample_id", "timestamp", "tier", "policy_version")},
        "outcome": outcome,
        "verified": verified,
        "end_to_end_ms": max(0.0, (terminal_at - stamp).total_seconds() * 1000),
        "queue_ms": (started - enqueued).total_seconds() * 1000 if started else None,
        "processing_ms": (terminal_at - started).total_seconds() * 1000 if started else None,
        "cache_hit": bool(row.get("cache_hit")),
        **usage,
        **observations,
    }
    return task, evidence_id


def write_observations(path, name, start, admissions, tasks, **details):
    end = datetime.now(UTC)
    identities = sorted({(row["tier"], row["policy_version"]) for row in admissions})
    objectives = [
        {
            "tier": tier,
            "policy_version": version,
            "metric": "verified_business_completion",
            "target_ratio": 1.0,
        }
        for tier, version in identities
    ]
    payload = {
        "workload": name,
        "environment": "isolated-pg17-scoped-mcp-loopback-http",
        "external_provider_calls": 0,
        "admissions": admissions,
        "tasks": tasks,
        "details": details,
        "sli": summarize(start, end, admissions=admissions, tasks=tasks, objectives=objectives),
    }
    output = Path(os.getenv("DATAPILOT_P11D_EVAL_OUTPUT", str(path)))
    output.mkdir(parents=True, exist_ok=True)
    with (output / f"p11d-{name}.json").open("x", encoding="utf-8") as file:
        json.dump(payload, file, ensure_ascii=False, indent=2, sort_keys=True)
        file.write("\n")


def assert_native_observations(host, run_ids, start):
    path = host.policy.data_dir / "service-observations.jsonl"
    serialized = path.read_text(encoding="utf-8")
    assert host.body["question"] not in serialized
    assert host.policy.secret.get_secret_value() not in serialized
    assert "http://127.0.0.1:" not in serialized and "SELECT " not in serialized
    samples = [json.loads(line) for line in serialized.splitlines()]
    for run_id in run_ids:
        revisions = [
            item["sample"]
            for item in samples
            if item["kind"] == "task" and item["sample"]["sample_id"] == run_id
        ]
        assert [revision["outcome"] for revision in revisions] == ["pending", "completed"]
        pending, terminal = revisions
        assert pending["revision"] < terminal["revision"]
        assert terminal["tier"] == host.tier and terminal["policy_version"] == host.version
        assert terminal["usage_source"] == "mock" and terminal["tokens"] == 30
        assert terminal["verified"] is True and terminal["queue_deadline"]
        assert terminal["route_versions"] == [host.settings.model_routing.version]
        assert terminal["provider_attempts"] == [
            call["model_route"]["attempt_id"] for call in model_attempts(host, run_id)
        ]
    admissions = [item["sample"] for item in samples if item["kind"] == "admission"]
    assert len(admissions) == len(run_ids)
    assert all(
        row["outcome"] == "accepted"
        and row["tier"] == host.tier
        and row["policy_version"] == host.version
        and row["latency_ms"] >= 0
        for row in admissions
    )
    report = render_stream(path, start, datetime.now(UTC), context="local_mock")
    assert report["invalid_stream_rows"] == 0 and report["conflicting_task_revisions"] == 0
    group = report["groups"][0]
    assert group["task_outcomes"] == {"completed": len(run_ids)}
    assert group["rates"]["verified_business_completion"]["positive"] == len(run_ids)
    assert group["usage"]["mock"]["total_observed_tokens"] == 30 * len(run_ids)
    assert group["runtime_audit"]["distinct_provider_attempts"] == len(run_ids)
    return report


@pytest.mark.parametrize("ranked", [False, True], ids=["flat", "ranked"])
@pytest.mark.parametrize("workload", ["burst", "aging"])
def test_contended_workload(capacity_pg, tmp_path, workload, ranked):
    entered, release = Event(), Event()
    observed_active, max_active = 0, 0

    def reply(body, _headers):
        nonlocal observed_active, max_active
        assert body["messages"][0]["content"].startswith("REPORT_PLAN_JSON:")
        observed_active += 1
        max_active = max(max_active, observed_active)
        try:
            if not entered.is_set():
                entered.set()
                assert release.wait(45)
            return planner(MODEL)
        finally:
            observed_active -= 1

    start = datetime.now(UTC)
    with mock_endpoint(MODEL, reply) as (url, wire):
        settings = settings_for(capacity_pg, url)
        with hosts(settings, tmp_path, ranked=ranked, aging=1 if workload == "aging" else 120) as h:
            basic, pro = h["basic"], h["pro"]
            first, first_id = submit(pro, "blocking-run")
            with ThreadPoolExecutor(max_workers=3) as pool:
                running = pool.submit(dispatch, pro, first_id)
                try:
                    assert entered.wait(60)
                    older, older_id = submit(basic, "older-basic")
                    if workload == "aging":
                        time.sleep(3.1)
                    recent, recent_id = submit(pro, "newer-pro")
                    more = []
                    if workload == "aging":
                        later, later_id = submit(pro, "another-pro")
                        more.append((pro, later_id, later))
                    alternatives = [
                        pool.submit(dispatch, pro, first_id),
                        pool.submit(dispatch, basic, older_id),
                        pool.submit(dispatch, pro, recent_id),
                    ]
                    assert not any(item.result(timeout=10) for item in alternatives)
                    assert len(wire) == 1
                finally:
                    release.set()
                assert running.result(timeout=70)

            ordered = [(basic, older_id, older), (pro, recent_id, recent), *more]
            if workload == "burst" and ranked:
                ordered.reverse()
            for index, (selected_host, selected_id, _) in enumerate(ordered):
                assert selected_id in selected_host.store.pending()
                if index + 1 < len(ordered):
                    waiting_host, waiting_id, _ = ordered[index + 1]
                    assert waiting_id not in waiting_host.store.pending()
                    assert not dispatch(waiting_host, waiting_id)
                assert dispatch(selected_host, selected_id)
            assert len(wire) == len(ordered) + 1 and max_active == 1
            rows = [
                measured_task(host, run_id, admission)[0]
                for host, run_id, admission in [(pro, first_id, first), *ordered]
            ]
            assert all(row["verified"] and row["queue_ms"] is not None for row in rows)
            native = {
                tier: assert_native_observations(
                    host,
                    [
                        run_id
                        for actual, run_id, _ in [(pro, first_id, first), *ordered]
                        if actual.tier == tier
                    ],
                    start,
                )
                for tier, host in h.items()
            }
            write_observations(
                tmp_path,
                workload + ("-ranked" if ranked else "-flat"),
                start,
                [first, older, recent, *(item[2] for item in more)],
                rows,
                dispatch_order=["blocking-run", *(item[2]["sample_id"] for item in ordered)],
                observed_max_concurrent_model_requests=max_active,
                slot_denials=2,
                duplicate_run_denials=1,
                unserved_basic=0,
                native_observation_sli=native,
            )


def test_sustained_arrivals_preserve_low_tier_progress(capacity_pg, tmp_path):
    entered = [Event(), Event()]
    release = [Event(), Event()]
    guard = Lock()
    requests = active = peak = 0

    def reply(_body, _headers):
        nonlocal requests, active, peak
        with guard:
            index = requests
            requests += 1
            active += 1
            peak = max(peak, active)
        try:
            if index < len(entered):
                entered[index].set()
                assert release[index].wait(45)
            return planner(MODEL)
        finally:
            with guard:
                active -= 1

    start = datetime.now(UTC)
    with mock_endpoint(MODEL, reply) as (url, wire):
        settings = settings_for(capacity_pg, url)
        with hosts(settings, tmp_path, ranked=True, aging=1) as h:
            basic, pro = h["basic"], h["pro"]
            initial, initial_id = submit(pro, "pro-initial")
            with ThreadPoolExecutor(max_workers=2) as pool:
                running = pool.submit(dispatch, pro, initial_id)
                try:
                    assert entered[0].wait(60)
                    first, first_id = submit(pro, "pro-existing-backlog")
                    low, low_id = submit(basic, "basic-waiter")
                    time.sleep(2.1)
                    next_wave, next_id = submit(pro, "pro-during-initial")
                    assert not dispatch(basic, low_id)
                finally:
                    release[0].set()
                assert running.result(timeout=70)
                assert first_id in pro.store.pending() and low_id not in basic.store.pending()
                running = pool.submit(dispatch, pro, first_id)
                try:
                    assert entered[1].wait(60)
                    late, late_id = submit(pro, "pro-during-backlog")
                    assert not dispatch(basic, low_id)
                finally:
                    release[1].set()
                assert running.result(timeout=70)

            assert low_id in basic.store.pending()
            assert not {next_id, late_id}.intersection(pro.store.pending())
            assert dispatch(basic, low_id)
            for run_id in (next_id, late_id):
                assert run_id in pro.store.pending()
                assert dispatch(pro, run_id)
            assert len(wire) == requests == 5 and peak == 1
            order = [
                (pro, initial_id, initial),
                (pro, first_id, first),
                (basic, low_id, low),
                (pro, next_id, next_wave),
                (pro, late_id, late),
            ]
            rows = [measured_task(host, run_id, admission)[0] for host, run_id, admission in order]
            native = {
                tier: assert_native_observations(
                    host, [run_id for actual, run_id, _ in order if actual.tier == tier], start
                )
                for tier, host in h.items()
            }
            write_observations(
                tmp_path,
                "sustained-arrivals",
                start,
                [row for _, _, row in order],
                rows,
                dispatch_order=[row["sample_id"] for _, _, row in order],
                high_tier_backlog_when_basic_selected=2,
                basic_slot_denials_while_busy=2,
                observed_max_concurrent_model_requests=peak,
                native_observation_sli=native,
            )


def test_native_slo_records_nonzero_burn_after_queue_timeout(capacity_pg, tmp_path):
    start = datetime.now(UTC)
    with mock_endpoint(MODEL, lambda *_: planner(MODEL)) as (url, wire):
        settings = settings_for(capacity_pg, url)
        with hosts(settings, tmp_path, ranked=True) as h:
            basic = h["basic"]
            good, good_id = submit(basic, "verified")
            bad, bad_id = submit(basic, "expired")
            assert dispatch(basic, good_id)
            with basic.store.transaction() as conn:
                # Only the fixture's deadline is accelerated. The normal queue expires it.
                execute(
                    conn,
                    "UPDATE execution.web_runs SET service_queue_deadline=clock_timestamp() "
                    "WHERE run_id=:run",
                    run=bad_id,
                )
            assert bad_id not in basic.store.pending() and not dispatch(basic, bad_id)
            assert basic.store.run(bad_id)["service_started_at"] is None
            assert len(wire) == 1
            tasks = [
                measured_task(basic, good_id, good)[0],
                measured_task(basic, bad_id, bad, outcome="queue_timeout")[0],
            ]
            native = render_stream(
                basic.policy.private_data_dir / "service-observations.jsonl",
                start,
                datetime.now(UTC),
                objectives=[
                    {
                        "tier": basic.tier,
                        "policy_version": basic.version,
                        "metric": "verified_business_completion",
                        "target_ratio": 0.75,
                    }
                ],
            )
            assert not native["observation_loss_recorded"] and native["invalid_stream_rows"] == 0
            group = native["groups"][0]
            assert group["task_outcomes"] == {"completed": 1, "queue_timeout": 1}
            budget = group["internal_error_budgets"]["verified_business_completion"]
            assert budget["observed"] == 2 and budget["missing_or_unknown_eligibility"] == 0
            assert budget["observed_bad"] == 1 and budget["allowed_bad_on_observed"] == 0.5
            assert budget["observed_burn"] == 2 and budget["status"] == "breached"
            write_observations(
                tmp_path,
                "native-nonzero-burn",
                start,
                [good, bad],
                tasks,
                timeout_clock_accelerated=True,
                timed_out_run_model_calls=0,
                native_observation_sli=native,
            )


def test_queue_and_identity_controls(capacity_pg, tmp_path):
    start = datetime.now(UTC)
    with mock_endpoint(MODEL, lambda *_: planner(MODEL)) as (url, wire):
        settings = settings_for(capacity_pg, url)
        with hosts(
            settings,
            tmp_path,
            ranked=True,
            global_pending=2,
            basic={"max_pending": 1},
            pro={"max_pending": 2},
        ) as h:
            basic, pro = h["basic"], h["pro"]
            accepted, basic_id = submit(
                basic, "header-ignored", headers={"X-Service-Tier": "enterprise"}, key="replay-key"
            )
            assert basic.store.run(basic_id)["payload"]["service_policy"]["service_tier"] == "basic"
            host_login(basic.client, basic.policy)
            replay, same_id = submit(basic, "replayed-ack", key="replay-key")
            assert same_id == basic_id
            owner_limit, _ = submit(basic, "same-owner-limit", outcome="queue_full")

            prior = basic.client.get("/api/v1/tasks").json()
            denied = basic.client.post(
                "/api/v1/tasks",
                json=basic.body,
                headers={"Idempotency-Key": "bad-csrf-key", "X-CSRF-Token": "invalid"},
            )
            assert denied.status_code == 403 and denied.json()["error"]["code"] == "WEB_FORBIDDEN"
            assert basic.client.get("/api/v1/tasks").json() == prior
            forged, _ = submit(
                basic,
                "body-forgery",
                body={**basic.body, "service_tier": "enterprise"},
                outcome="forbidden",
                denial=True,
            )
            assert basic.client.get("/api/v1/tasks").json() == prior
            forged["denied_without_side_effects"] = True

            cid = post(basic.client, "/conversations", {})["conversation_id"]
            message = post(
                basic.client,
                f"/conversations/{cid}/messages",
                {"text": "2026年3月收入", "selection": {}},
            )
            assert message["draft"]["request"]
            launch = basic.client.post(
                f"/api/v1/conversations/{cid}/messages/{message['message_id']}/launch",
                json={"confirmed": True},
                headers={"Idempotency-Key": "alternate-path-key"},
            )
            assert launch.status_code == 429 and launch.json()["error"]["code"] == "WEB_QUEUE_FULL"
            assert basic.client.get("/api/v1/tasks").json() == prior

            pro_admit, pro_id = submit(pro, "other-owner")
            assert basic.client.get(f"/api/v1/tasks/{pro_id}").status_code == 403
            assert pro.client.get(f"/api/v1/tasks/{basic_id}").status_code == 403
            global_limit, _ = submit(pro, "global-limit", outcome="queue_full")
            assert post(basic.client, f"/tasks/{basic_id}/cancel", {})["accepted"]
            assert dispatch(basic, basic_id)
            cancelled = measured_task(basic, basic_id, accepted, outcome="cancelled")[0]

            # Advance only the synthetic pending command's persisted deadline.
            with pro.store.transaction() as conn:
                execute(
                    conn,
                    "UPDATE execution.web_runs SET service_queue_deadline=clock_timestamp() "
                    "WHERE run_id=:run",
                    run=pro_id,
                )
            assert pro_id not in pro.store.pending()
            timed_out = measured_task(pro, pro_id, pro_admit, outcome="queue_timeout")[0]
            assert timed_out["queue_ms"] is None and not wire
            native = render_stream(
                basic.policy.private_data_dir / "service-observations.jsonl",
                start,
                datetime.now(UTC),
            )
            assert not native["observation_loss_recorded"]
            rates = native["groups"][0]["rates"]
            availability = rates["admission_available"]
            security = rates["correct_security_denial"]
            assert (availability["positive"], availability["observed"]) == (2, 4)
            assert (security["positive"], security["observed"]) == (1, 1)
            write_observations(
                tmp_path,
                "queue-identity",
                start,
                [accepted, replay, owner_limit, forged, pro_admit, global_limit],
                [cancelled, timed_out],
                alternate_path_quota_denied=True,
                cross_owner_reads_denied=2,
                refreshed_session_preserved_quota=True,
                timeout_clock_accelerated=True,
                denied_and_cancelled_model_calls=0,
                native_admission_sli=native,
            )


def model_attempts(host, run_id):
    backend = Backend(
        host.settings.runtime_database_url.get_secret_value(), run_id, host.policy.owner
    )
    try:
        with backend.transaction() as conn:
            return (
                execute(
                    conn,
                    "SELECT status, usage, payload_hash, ticket, model_route, model_route_sha256 "
                    "FROM execution.calls "
                    "WHERE run_id=:run AND kind='model' "
                    "ORDER BY (model_route->>'attempt_number')::integer",
                    run=run_id,
                )
                .mappings()
                .all()
            )
    finally:
        backend.close()


def test_tier_failover_and_unknown_restore(capacity_pg, tmp_path):
    rejection = RejectionContract(key_id="p11d-capacity-fixture", key=KEY)
    primary_mode = "signed"

    def primary(_body, headers):
        if primary_mode == "disconnect":
            return "disconnect"
        return receipt_http(rejection, headers["X-DataPilot-Attempt"])

    start = datetime.now(UTC)
    with (
        mock_endpoint(MODEL, primary) as (primary_url, primary_wire),
        mock_endpoint("deepseek-fixture", lambda *_: planner("deepseek-fixture")) as (
            backup_url,
            backup_wire,
        ),
    ):
        settings = settings_for(
            capacity_pg,
            primary_url,
            backup_url,
            rejection={"key_id": rejection.key_id, "key": KEY},
        )
        with hosts(
            settings,
            tmp_path,
            ranked=True,
            basic={"allowed_profiles": ["compatible-local"]},
            pro={"allow_failover": True},
        ) as h:
            basic, pro = h["basic"], h["pro"]
            eligible, run_id = submit(pro, "signed-eligible")
            assert dispatch(pro, run_id)
            switched = measured_task(
                pro,
                run_id,
                eligible,
                failover_eligible=True,
                failover_succeeded=True,
            )[0]
            attempts = model_attempts(pro, run_id)
            assert [item["status"] for item in attempts] == ["rejected", "complete"]
            assert [item["model_route"]["profile_id"] for item in attempts] == [
                "compatible-local",
                "deepseek-local",
            ]
            limited, limited_id = submit(basic, "signed-single-profile")
            assert dispatch(basic, limited_id)
            limited_task = measured_task(
                basic,
                limited_id,
                limited,
                outcome="failed",
                failover_eligible=False,
            )[0]
            assert [item["status"] for item in model_attempts(basic, limited_id)] == ["rejected"]

            primary_mode = "disconnect"
            unknown, unknown_id = submit(pro, "issued-unknown")
            assert dispatch(pro, unknown_id)
            attempt_before = model_attempts(pro, unknown_id)
            assert [item["status"] for item in attempt_before] == ["uncertain"]
            calls = (len(primary_wire), len(backup_wire))
            restarted = create_app(policy=pro.policy, settings=settings, dispatch=False)
            with TestClient(restarted) as client:
                host_login(client, pro.policy)
                response = client.post(
                    f"/api/v1/tasks/{unknown_id}/resume",
                    json={},
                    headers={"Idempotency-Key": "uncertain-resume-key"},
                )
                assert response.status_code == 403
            assert calls == (3, 1) == (len(primary_wire), len(backup_wire))
            assert model_attempts(pro, unknown_id) == attempt_before
            unknown_task = measured_task(
                pro,
                unknown_id,
                unknown,
                outcome="uncertain",
                failover_eligible=False,
                manual_intervention=True,
                recovery_attempted=True,
                recovery_proven=False,
            )[0]
            write_observations(
                tmp_path,
                "failover",
                start,
                [eligible, limited, unknown],
                [switched, limited_task, unknown_task],
                primary_mock_calls=3,
                backup_mock_calls=1,
                unknown_redispatched=False,
                tier_profile_controls={
                    "basic": ["compatible-local"],
                    "pro": ["compatible-local", "deepseek-local"],
                },
            )


def test_tier_cache_and_policy_change_preserve_old_run_identity(capacity_pg, tmp_path):
    start = datetime.now(UTC)
    with mock_endpoint(MODEL, lambda *_: planner(MODEL)) as (url, wire):
        settings = settings_for(capacity_pg, url)
        with hosts(
            settings,
            tmp_path,
            ranked=True,
            basic={"cache_mode": "wording_exact"},
            pro={"cache_mode": "wording_exact"},
        ) as h:
            basic, pro = h["basic"], h["pro"]
            admissions, tasks, evidence = [], [], []

            def reviewed(host, name, *, hit=False):
                sample, run_id = submit(
                    host,
                    name,
                    body={**host.body, "require_review": True},
                )
                assert dispatch(host, run_id)
                assert post(host.client, f"/tasks/{run_id}/approve", {"confirmed": True})[
                    "accepted"
                ]
                assert dispatch(host, run_id)
                task, proof = measured_task(
                    host,
                    run_id,
                    sample,
                    **({"cache_false_hit": False, "cache_fresh": True} if hit else {}),
                )
                assert task["cache_hit"] is hit
                admissions.append(sample)
                tasks.append(task)
                evidence.append(proof)
                return run_id

            reviewed(basic, "basic-cold")
            old = reviewed(pro, "pro-cold")
            reviewed(basic, "basic-warm", hit=True)
            reviewed(pro, "pro-warm", hit=True)
            assert evidence[0] == evidence[2] and evidence[1] == evidence[3]
            assert evidence[0] != evidence[1] and len(wire) == 2
            native = {
                host.tier: render_stream(
                    host.policy.private_data_dir / "service-observations.jsonl",
                    start,
                    datetime.now(UTC),
                )
                for host in (basic, pro)
            }
            for report in native.values():
                assert not report["observation_loss_recorded"]
                group = report["groups"][0]
                assert group["runtime_audit"]["cache_proofs_observed"] == 1
                assert group["rates"]["cache_false_hit"]["observed"] == 1
                assert group["rates"]["cache_false_hit"]["positive"] == 0
                assert group["rates"]["cache_freshness"]["positive"] == 1
            assert basic.client.get(f"/api/v1/tasks/{old}/report").status_code == 403
            old_identity = model_attempts(pro, old)

            changed_service = pro.policy.service_policy.model_copy(
                update={
                    "version": "capacity-downgrade-v2",
                    "owner_tiers": {
                        **pro.policy.service_policy.owner_tiers,
                        pro.policy.owner: "basic",
                    },
                }
            )
            changed_policy = pro.policy.model_copy(update={"service_policy": changed_service})
            app = create_app(policy=changed_policy, settings=settings, dispatch=False)
            with TestClient(app) as client:
                host_login(client, changed_policy)
                response = client.post(
                    f"/api/v1/tasks/{old}/resume",
                    json={},
                    headers={"Idempotency-Key": "downgraded-resume-key"},
                )
                assert response.status_code == 403
                assert response.json()["error"]["code"] == "RECOVERY_VERSION"
                assert model_attempts(pro, old) == old_identity and len(wire) == 2
                changed = SimpleNamespace(
                    client=client,
                    store=app.state.store,
                    settings=settings,
                    policy=changed_policy,
                    tier="basic",
                    version=changed_service.version,
                    body=pro.body,
                )
                reviewed(changed, "new-tier-cold")
                assert evidence[-1] not in evidence[:-1] and len(wire) == 3
            write_observations(
                tmp_path,
                "cache-policy-change",
                start,
                admissions,
                tasks,
                cross_owner_report_denied=True,
                old_run_resume_denied=True,
                old_attempt_preserved=True,
                new_tier_old_cache_hits=0,
                loopback_calls=len(wire),
                native_cache_sli=native,
            )


_COLD_WORKER = """
import json
import os
import sys
import time
from pathlib import Path

from fastapi.testclient import TestClient

from datapilot.config import Settings
from datapilot.persistence.session import run_async
from datapilot.web.app import create_app
from datapilot.web.config import HostPolicy
from datapilot.web.worker import execute_one

fixture = json.load(sys.stdin)
settings = Settings.model_validate(fixture["settings"])
policy = HostPolicy.model_validate(fixture["policy"])
app = create_app(policy=policy, settings=settings, dispatch=False)
race = Path(fixture["race_dir"]) if fixture["race_dir"] else None
worker = fixture["worker"]

def wait_until(condition):
    deadline = time.monotonic() + 40
    while not condition():
        assert time.monotonic() < deadline, "Synthetic race barrier timed out"
        time.sleep(0.02)

def hold_before_publish(point):
    if point == "metric_cache_before_publish":
        (race / f"{worker}.publishing").touch(exist_ok=False)
        wait_until(lambda: any(race.glob("*.busy")))

with TestClient(app):
    if race:
        (race / f"{worker}.ready").touch(exist_ok=False)
        wait_until(lambda: len(list(race.glob("*.ready"))) == 2)
    acknowledged = run_async(execute_one(
        settings, app.state.store, fixture["run_id"],
        fault=hold_before_publish if race else None,
    ))
    if race and not acknowledged:
        (race / f"{worker}.busy").touch(exist_ok=False)
print(json.dumps({"pid": os.getpid(), "worker": worker, "acknowledged": acknowledged}))
"""


def cold_worker(host, run_id, *, race_dir=None, worker=None):
    config = host.settings.model_dump(mode="json")
    for name in (
        "reader_database_url",
        "upload_reader_database_url",
        "runtime_database_url",
        "rag_reader_database_url",
    ):
        if secret := getattr(host.settings, name):
            config[name] = secret.get_secret_value()
    routing = host.settings.model_routing.model_dump(mode="json")
    for entry, profile in zip(
        routing["profiles"], host.settings.model_routing.profiles, strict=True
    ):
        entry["endpoint"] = profile.endpoint.get_secret_value()
        entry["api_key"] = profile.api_key.get_secret_value()
    config["model_routing"] = routing
    policy = host.policy.model_dump(mode="json")
    policy["secret"] = host.policy.secret.get_secret_value()
    result = subprocess.run(
        [sys.executable, "-B", "-c", _COLD_WORKER],
        input=json.dumps(
            {
                "settings": config,
                "policy": policy,
                "run_id": run_id,
                "race_dir": str(race_dir) if race_dir else None,
                "worker": worker,
            }
        ),
        encoding="utf-8",
        capture_output=True,
        timeout=180 if race_dir else 150,
    )
    assert result.returncode == 0, "Isolated recovery subprocess failed"
    control = json.loads(result.stdout)
    assert control["pid"] != os.getpid()
    return control


def settlement(host, run_id, ticket):
    backend = Backend(
        host.settings.runtime_database_url.get_secret_value(), run_id, host.policy.owner
    )
    try:
        with backend.transaction() as conn:
            payload = execute(
                conn, "SELECT payload FROM execution.ledger WHERE run_id=:run", run=run_id
            ).scalar_one()
            return payload["state"]["receipts"][ticket]
    finally:
        backend.close()


def _verify_committed_recovery(capacity_pg, tmp_path, *, racing):
    start = datetime.now(UTC)
    with mock_endpoint(MODEL, lambda *_: planner(MODEL)) as (url, wire):
        settings = settings_for(capacity_pg, url)
        with hosts(settings, tmp_path, ranked=True) as h:
            pro = h["pro"]
            admission, run_id = submit(pro, "committed-then-recovered")

            def cut(point):
                if point == "model_committed":
                    raise RuntimeError("Synthetic stop after committed Planner response")

            assert run_async(execute_one(settings, pro.store, run_id, fault=cut))
            assert pro.client.get(f"/api/v1/tasks/{run_id}/report").status_code == 403
            attempt = model_attempts(pro, run_id)
            assert len(attempt) == len(wire) == 1 and attempt[0]["status"] == "complete"
            assert attempt[0]["payload_hash"] and attempt[0]["model_route_sha256"]
            assert attempt[0]["usage"]["total_tokens"] == 30
            ticket = attempt[0]["ticket"]
            before = settlement(pro, run_id, ticket)
            assert before[:2] == ["settled", 30]
            path = pro.policy.private_data_dir / "service-observations.jsonl"
            initial = render_stream(path, start, datetime.now(UTC))
            assert not initial["observation_loss_recorded"]
            group = initial["groups"][0]
            assert group["task_outcomes"] == {"blocked": 1}
            assert group["usage"]["mock"]["tokens_per_task"]["missing"] == 1
            assert post(pro.client, f"/tasks/{run_id}/resume", {})["accepted"]
            pending = pro.store.run(run_id)
            assert pending["command_seq"] == pending["processed_seq"] + 1
            if racing:
                race_dir = tmp_path / "recovery-race"
                race_dir.mkdir()
                with ThreadPoolExecutor(max_workers=2) as pool:
                    a = pool.submit(cold_worker, pro, run_id, race_dir=race_dir, worker="worker-a")
                    b = pool.submit(cold_worker, pro, run_id, race_dir=race_dir, worker="worker-b")
                    controls = [a.result(), b.result()]
                assert len({control["pid"] for control in controls}) == 2
                winner, loser = sorted(controls, key=lambda row: not row["acknowledged"])
                assert winner["acknowledged"] is True and loser["acknowledged"] is False
                assert [p.stem for p in race_dir.glob("*.publishing")] == [winner["worker"]]
                assert [p.stem for p in race_dir.glob("*.busy")] == [loser["worker"]]
            else:
                controls = [cold_worker(pro, run_id)]
                assert controls[0]["acknowledged"] is True
            after = pro.store.run(run_id)
            assert after["command_seq"] == after["processed_seq"] == pending["command_seq"]
            task, _ = measured_task(
                pro,
                run_id,
                admission,
                recovery_attempted=True,
                recovery_proven=True,
            )
            assert len(wire) == 1 and model_attempts(pro, run_id) == attempt
            assert settlement(pro, run_id, ticket) == before
            native = render_stream(path, start, datetime.now(UTC))
            assert not native["observation_loss_recorded"]
            assert native["invalid_stream_rows"] == native["conflicting_task_revisions"] == 0
            group = native["groups"][0]
            assert group["runtime_audit"]["recovery_proofs_observed"] == 1
            assert group["rates"]["recovery_proven"]["observed"] == 1
            assert group["rates"]["recovery_proven"]["positive"] == 1
            write_observations(
                tmp_path,
                "concurrent-recovery" if racing else "cold-recovery",
                start,
                [admission],
                [task],
                new_worker_process=True,
                original_route_and_usage_preserved=True,
                total_mock_requests=1,
                recovery_mock_requests=0,
                worker_processes=len(controls),
                dispatch_acknowledgments=1,
                competing_worker_declines=len(controls) - 1,
                native_recovery_sli=native,
            )


def test_committed_attempt_restores_in_fresh_policy_worker(capacity_pg, tmp_path):
    _verify_committed_recovery(capacity_pg, tmp_path, racing=False)


def test_same_policy_workers_compete_for_one_recovery(capacity_pg, tmp_path):
    _verify_committed_recovery(capacity_pg, tmp_path, racing=True)
