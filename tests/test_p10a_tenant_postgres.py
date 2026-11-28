"""Real PG/MCP acceptance using synthetic identities and loopback HTTP Mock."""

import csv
import json
import os
import subprocess
import sys
from concurrent.futures import ThreadPoolExecutor
from contextlib import ExitStack
from decimal import Decimal
from pathlib import Path
from queue import Queue
from secrets import token_urlsafe
from threading import Thread
from uuid import UUID, uuid4

import pytest
from p10a_fixtures import p10a_cells as p10a_cells
from sqlalchemy import create_engine, text
from sqlalchemy.engine import make_url
from test_model_routing_postgres import mock_endpoint
from test_p11d_capacity_postgres import MODEL, planner
from test_web_goal_confirmation_postgres import QUESTION, TEXT, decision

from datapilot.contracts import AgentFailure
from datapilot.db.tenant_cell import assert_cell, bind_cell
from datapilot.persistence.retention import Retainer
from datapilot.persistence.session import run_async, run_durable
from datapilot.web.config import HostPolicy
from datapilot.web.tenant_access import ROLES, TenantPolicy

pytestmark = [pytest.mark.integration, pytest.mark.p10a]
OWNER = "p10a-shared-owner"
SUBJECTS = {
    "reviewer": "reviewer",
    "analyst": "analyst",
    "shared": "reviewer",
    "withdrawn": "reviewer",
    "read-race-status": "reviewer",
    "read-race-trace": "reviewer",
    **{f"revoked-{mode}": "reviewer" for mode in ("off", "exact", "structure")},
}


class Probe:
    def __init__(self, cell, path, endpoint, *, mode="exact", owner=OWNER):
        self.cell, self.path, self.endpoint = cell, path, endpoint
        self.mode, self.owner = mode, owner
        self.key = token_urlsafe(48)
        self._start()

    def _start(self):
        env = {key: value for key, value in os.environ.items() if key != "DATAPILOT_P10A_CELLS"}
        env.update(self.cell.env)
        env["DATAPILOT_P10A_TEST_TOKEN_KEY"] = self.key
        env["DATAPILOT_P10A_PROBE_CELL"] = json.dumps(
            {
                "tenant_id": self.cell.tenant_id,
                "database": make_url(self.cell.url("reader")).database,
                "env": self.cell.env,
            }
        )
        self.process = subprocess.Popen(
            [
                sys.executable,
                "-B",
                str(Path(__file__).with_name("p10a_host_probe.py")),
                self.cell.name,
                str(self.path),
                self.owner,
                self.mode,
                self.endpoint,
            ],
            env=env,
            encoding="utf-8",
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
        )
        self.output = Queue()
        Thread(
            target=self._read_output, args=(self.process.stdout, self.output), daemon=True
        ).start()
        try:
            assert self.output.get(timeout=120) == {"ready": True}
        except BaseException:
            self.close()
            raise

    @staticmethod
    def _read_output(stdout, queue):
        with stdout:
            for raw in stdout:
                try:
                    value = json.loads(raw)
                except ValueError:
                    continue
                if isinstance(value, dict) and {"ready", "value", "denied", "error"} & value.keys():
                    queue.put(value)
        queue.put({"error": "Web fixture process exited"})

    def close(self):
        if self.process.poll() is None:
            try:
                self.process.stdin.write('{"operation":"close"}\n')
                self.process.stdin.flush()
                self.process.wait(timeout=15)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                self.process.kill()
                self.process.wait(timeout=10)
        self.process.stdin.close()

    def restart(self):
        self.close()
        self._start()

    def result(self, operation, **args):
        self.process.stdin.write(json.dumps({"operation": operation, "args": args}) + "\n")
        self.process.stdin.flush()
        return self.output.get(timeout=260)

    def call(self, operation, **args):
        result = self.result(operation, **args)
        assert "value" in result, (operation, result)
        return result["value"]

    def login(self, subject, *, slot="default", **args):
        return self.call("login", slot=slot, subject=subject, **args)

    def http(self, method, path, *, slot="default", **args):
        return self.call("request", method=method, path="/api/v1" + path, slot=slot, **args)

    def ok(self, method, path, *, slot="default", **args):
        result = self.http(method, path, slot=slot, **args)
        assert result["status"] == 200, (path, result)
        return result["body"]

    def approve(self, run, *, slot="default"):
        return self.ok("POST", f"/tasks/{run}/approve", slot=slot, json={"confirmed": True})

    def start(self, body, *, slot="default", approved=True):
        run = self.ok("POST", "/tasks", slot=slot, json=body)["run_id"]
        assert self.call("dispatch", run_id=run)
        assert self.ok("GET", f"/tasks/{run}", slot=slot)["status"] == "awaiting_review"
        if approved:
            if self.mode == "structure":
                assert self.call("review", run_id=run)["status"] == "reviewed"
            self.approve(run)
        return run

    def complete(self, body):
        run = self.start(body)
        assert self.call("dispatch", run_id=run)
        return run, self.ok("GET", f"/tasks/{run}/report")


def gate(number, **checks):
    output = Path(os.environ["DATAPILOT_P10A_OUTPUT"])
    payload = {"gate": f"TEN-{number:02d}", "status": "passed", **checks}
    (output / f"TEN-{number:02d}.json").write_text(json.dumps(payload, indent=2), encoding="utf-8")


def membership(cell, subjects):
    with cell.engine("owner") as engine, engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO execution.p10a_memberships(subject,role,epoch,active) "
                "VALUES (:subject,:role,1,true)"
            ),
            [{"subject": subject, "role": role} for subject, role in subjects.items()],
        )


def revoke(cell, subject):
    with cell.engine("owner") as engine, engine.begin() as conn:
        updated = conn.execute(
            text(
                "UPDATE execution.p10a_memberships SET active=false,epoch=epoch+1 "
                "WHERE subject=:subject"
            ),
            {"subject": subject},
        )
        assert updated.rowcount == 1


@pytest.fixture(scope="module")
def tenants(p10a_cells, tmp_path_factory):
    with ExitStack() as stack:
        cells = {}
        for name in ("alpha", "beta"):
            cell = p10a_cells[name]
            membership(cell, SUBJECTS | {f"{name}-exclusive": "reviewer"})
            outcome = {"disconnect": False}
            endpoint, wire = stack.enter_context(
                mock_endpoint(
                    MODEL,
                    lambda _body, _headers, state=outcome: (
                        "disconnect" if state["disconnect"] else planner(MODEL)
                    ),
                )
            )
            host = Probe(cell, tmp_path_factory.mktemp(f"p10a-{name}"), endpoint)
            stack.callback(host.close)
            assert host.login("reviewer")["body"]["deployment"] == "isolated-tenant-pilot"
            cells[name] = (host, wire, outcome)
        yield cells


@pytest.fixture
def reviewers(tenants):
    for host, _, _ in tenants.values():
        assert host.login("reviewer")["status"] == 200
    return tenants


@pytest.fixture(scope="module")
def invoices(tenants):
    return {
        name: host.call("invoice", name="shared-ledger", settled=5750)
        for name, (host, _, _) in tenants.items()
    }


def private(response):
    assert response["status"] == 403, response
    return response["body"]


def fact(report, expected):
    item = report["facts"][0]
    assert Decimal(item["value"]["value"]) == Decimal(expected)
    assert item["value"]["unit"] == "CNY"
    return item


def test_ten01_identity_and_role(tenants, invoices):
    alpha, beta = (tenants[name][0] for name in ("alpha", "beta"))
    assert alpha.login("shared", slot="shared")["status"] == 200
    assert beta.login("shared", slot="shared")["status"] == 200
    assert beta.login("beta-exclusive", slot="exclusive")["status"] == 200
    private(beta.login("alpha-exclusive", slot="nonmember"))
    foreign = beta.call("token", subject="shared")
    private(alpha.login("shared", slot="foreign", headers={"Authorization": "Bearer " + foreign}))
    expired = alpha.call("token", subject="reviewer", seconds=-30)
    private(alpha.login("reviewer", slot="expired", headers={"Authorization": "Bearer " + expired}))
    for key in ("issuer", "audience", "tenant_id"):
        modified = alpha.call("token", subject="reviewer", config_updates={key: str(uuid4())})
        private(alpha.login("reviewer", slot=key, headers={"Authorization": "Bearer " + modified}))
    private(alpha.call("login", slot="legacy", headers={"X-DataPilot-Host-Key": "legacy"}))
    cookie = beta.call("cookie", slot="shared")
    private(alpha.http("GET", "/datasets", slot="legacy", headers={"Cookie": cookie}))
    forged = alpha.ok(
        "GET",
        "/datasets",
        slot="shared",
        headers={"X-Tenant-ID": beta.cell.tenant_id, "X-Owner": "other", "X-Role": "reviewer"},
    )
    assert [entry["schema"]["dataset_id"] for entry in forged["datasets"]] == [
        invoices["alpha"]["dataset_id"]
    ]
    assert alpha.login("withdrawn", slot="withdrawn")["status"] == 200
    assert alpha.ok("GET", "/datasets", slot="withdrawn")["datasets"]
    revoke(alpha.cell, "withdrawn")
    private(alpha.http("GET", "/datasets", slot="withdrawn"))
    private(alpha.login("withdrawn", slot="revoked-new"))
    assert alpha.login("analyst", slot="analyst")["status"] == 200
    denied = alpha.http(
        "POST", "/tasks", slot="analyst", json=invoices["alpha"]["body"] | {"require_review": False}
    )
    private(denied)
    run = alpha.start(invoices["alpha"]["body"], slot="analyst", approved=False)
    private(alpha.http("POST", f"/tasks/{run}/approve", slot="analyst", json={"confirmed": True}))
    assert alpha.ok("GET", f"/tasks/{run}")["status"] == "awaiting_review"
    alpha.approve(run)
    assert alpha.call("dispatch", run_id=run)
    fact(alpha.ok("GET", f"/tasks/{run}/report"), "90.00")
    for resource in ("status", "trace"):
        subject = f"read-race-{resource}"
        assert alpha.login(subject, slot=subject)["status"] == 200
        run = alpha.start(invoices["alpha"]["body"], slot=subject, approved=False)
        result = alpha.call("read_race", resource=resource, run_id=run, subject=subject)
        assert result["revoke_count"] == 1
        private(result["response"])
    gate(
        1,
        members_both_cells=True,
        forged_identity_cases=7,
        revoked_replay_denied=True,
        late_revoked_reads_denied=["status", "trace"],
    )


def test_browser_identity_sessions_and_revocation(tenants, invoices, p10a_cells):
    alpha, beta = (tenants[name][0] for name in ("alpha", "beta"))
    for name, cell in p10a_cells.items():
        engine = create_engine(cell.url("web"), hide_parameters=True)
        try:
            with engine.connect() as conn:
                visible = conn.exec_driver_sql(
                    "SELECT count(*) FROM execution.p15_delivery_control"
                ).scalar_one()
            assert visible == int(name == "capacity")
        finally:
            engine.dispose()
    roles = {
        "browser-analyst": "analyst",
        "browser-peer": "analyst",
        "browser-reviewer": "reviewer",
    }
    membership(alpha.cell, roles)
    membership(beta.cell, {"browser-reviewer": "reviewer"})
    for subject, role in roles.items():
        assert alpha.login(subject, slot=subject)["status"] == 200
        assert alpha.ok("GET", "/session/current", slot=subject) == {
            "subject": subject,
            "role": role,
        }
    assert beta.login("browser-reviewer", slot="browser-reviewer")["status"] == 200
    assert beta.ok("GET", "/session/current", slot="browser-reviewer")["role"] == "reviewer"

    run = alpha.start(invoices["alpha"]["body"], slot="browser-analyst", approved=False)
    report, download = f"/tasks/{run}/report", f"/tasks/{run}/report.csv"
    private(
        alpha.http(
            "POST", f"/tasks/{run}/approve", slot="browser-analyst", json={"confirmed": True}
        )
    )
    assert run not in alpha.ok("GET", "/tasks", slot="browser-peer")["run_ids"]
    alpha.approve(run, slot="browser-reviewer")
    assert alpha.call("dispatch", run_id=run)
    fact(alpha.ok("GET", report, slot="browser-analyst"), "90.00")
    exported = alpha.http("GET", download, slot="browser-reviewer")
    assert exported["status"] == 200 and exported["cache_control"] == "no-store"
    rows = list(csv.DictReader(exported["body"].splitlines()))
    assert any(row["unit"] == "CNY" and Decimal(row["value"]) == Decimal("90") for row in rows)
    for path in (report, download):
        private(alpha.http("GET", path, slot="browser-peer"))
        private(beta.http("GET", path, slot="browser-reviewer"))

    peer_cookie = alpha.call("cookie", slot="browser-peer")
    assert alpha.http("POST", "/session/logout", slot="browser-peer")["status"] == 204
    private(
        alpha.http("GET", "/session/current", slot="browser-peer", headers={"Cookie": peer_cookie})
    )

    pending = alpha.start(invoices["alpha"]["body"], slot="browser-reviewer", approved=False)
    revoke(alpha.cell, "browser-reviewer")
    for path in ("/session/current", f"/tasks/{pending}", report, download):
        private(alpha.http("GET", path, slot="browser-reviewer"))
    private(
        alpha.http(
            "POST", f"/tasks/{pending}/approve", slot="browser-reviewer", json={"confirmed": True}
        )
    )
    private(alpha.login("browser-reviewer", slot="browser-replay"))
    assert (
        beta.ok("GET", "/session/current", slot="browser-reviewer")["subject"] == "browser-reviewer"
    )


def test_ten03_upload_sql_registry(reviewers, invoices):
    tenants = reviewers
    alpha, beta = (tenants[name][0] for name in ("alpha", "beta"))
    a_seed, b_seed = (invoices[name] for name in ("alpha", "beta"))
    assert a_seed["source_sha256"] == b_seed["source_sha256"]
    unique = beta.call("invoice", name="beta-only-ledger", settled=7750)
    with ThreadPoolExecutor(max_workers=2) as workers:
        af = workers.submit(alpha.complete, a_seed["body"])
        bf = workers.submit(beta.complete, unique["body"])
        a_run, a_report = af.result()
        b_run, b_report = bf.result()
    a_fact, b_fact = fact(a_report, "90.00"), fact(b_report, "110.00")
    assert a_fact["evidence_id"] != b_fact["evidence_id"]
    assert alpha.ok("GET", f"/tasks/{a_run}/evidence/{a_fact['evidence_id']}") == a_fact
    denied = private(
        alpha.http("GET", f"/datasets/{unique['dataset_id']}/versions/{unique['version']}")
    )
    assert denied == private(alpha.http("GET", f"/datasets/{uuid4()}/versions/1"))
    private(alpha.http("POST", "/tasks", json=unique["body"]))
    private(alpha.http("GET", f"/tasks/{a_run}/evidence/{b_fact['evidence_id']}"))
    private(alpha.http("GET", f"/tasks/{b_run}/evidence/{b_fact['evidence_id']}"))
    schemas = alpha.ok("GET", "/datasets")["datasets"]
    assert all(item["schema"]["dataset_id"] != unique["dataset_id"] for item in schemas)
    fixed = alpha.call("mcp", fixed=True, statement="SELECT COUNT(*) AS n FROM customers")
    assert fixed["rows"]
    assert "denied" in alpha.result("mcp", fixed=True, statement="SELECT * FROM uploads.untrusted")
    binding = {"dataset_id": a_seed["dataset_id"], "version": a_seed["version"]}
    local = alpha.call("mcp", binding=binding, dataset_id=a_seed["dataset_id"])
    assert local["source_sha256"] == a_seed["source_sha256"]
    for proof_key in ("evidence_id", "verification_id"):
        assert (
            alpha.call(
                "mcp",
                binding=binding,
                dataset_id=a_seed["dataset_id"],
                **{proof_key: a_fact[proof_key]},
            )[proof_key]
            == a_fact[proof_key]
        )
        assert "denied" in alpha.result(
            "mcp",
            binding=binding,
            dataset_id=a_seed["dataset_id"],
            **{proof_key: b_fact[proof_key]},
        )
    gate(
        3,
        equal_source_sha=True,
        verified_oracles_cny=["90.00", "110.00"],
        foreign_oracle_denied=True,
    )


def corpus(host, invoice):
    result = host.ok(
        "POST",
        f"/datasets/{invoice['dataset_id']}/versions/{invoice['version']}/documents",
        files={"file": ["billing.md", TEXT, "text/markdown"]},
        data={"reviewed": "true"},
    )
    assert not result["embedding_fixture"]
    return result


def rag_candidate(host, corpus_id):
    cid = host.ok("POST", "/conversations", json={})["conversation_id"]
    path = f"/conversations/{cid}/messages"
    return path, host.http(
        "POST",
        path,
        json={
            "text": QUESTION,
            "selection": {"corpus_ids": [corpus_id], "document_purpose": "summary"},
        },
    )


def rag_report(host, doc):
    path, reply = rag_candidate(host, doc["corpus_id"])
    assert reply["status"] == 200, reply
    message = reply["body"]
    assert message["goal_contract"]["can_confirm"]
    launch = f"{path}/{message['message_id']}/launch"
    invalid = host.http("POST", launch, json=decision(message) | {"index_version": "0" * 64})
    assert invalid["status"] == 422, invalid
    run = host.ok("POST", launch, json=decision(message))["run_id"]
    assert host.call("dispatch", run_id=run, rag_question=QUESTION)
    host.approve(run)
    assert host.call("dispatch", run_id=run, rag_question=QUESTION)
    report = host.ok("GET", f"/tasks/{run}/report")
    assert report["citations"][0]["citation"]["source_sha256"] == doc["source_sha256"]
    return run


@pytest.fixture
def rag_tenants(tenants, tmp_path_factory):
    with ExitStack() as stack:
        hosts = {}
        for name, (baseline, _, _) in tenants.items():
            host = local_owner(
                baseline.cell, tmp_path_factory.mktemp(f"rag-{name}"), baseline.endpoint, "rag"
            )
            stack.callback(host.close)
            assert host.login("reviewer")["status"] == 200
            hosts[name] = host
        yield hosts


def test_ten04_rag_and_object(rag_tenants, tmp_path):
    alpha, beta = (rag_tenants[name] for name in ("alpha", "beta"))
    invoices = {
        name: host.call("invoice", name="shared-billing-ledger", settled=5750)
        for name, host in rag_tenants.items()
    }
    with ThreadPoolExecutor(max_workers=2) as workers:
        a = workers.submit(corpus, alpha, invoices["alpha"])
        b = workers.submit(corpus, beta, invoices["beta"])
        a_doc, b_doc = a.result(), b.result()
        a = workers.submit(rag_report, alpha, a_doc)
        b = workers.submit(rag_report, beta, b_doc)
        a_run, b_run = a.result(), b.result()
    assert a_doc["source_sha256"] == b_doc["source_sha256"]
    known = {item["corpus_id"] for item in alpha.ok("GET", "/corpora")["corpora"]}
    assert a_doc["corpus_id"] in known and b_doc["corpus_id"] not in known
    before = alpha.ok("GET", "/tasks")["run_ids"]
    for identifier in (b_doc["corpus_id"], str(uuid4())):
        path, foreign = rag_candidate(alpha, identifier)
        if foreign["status"] == 200:
            candidate = foreign["body"]
            assert not (candidate.get("goal_contract") or {}).get("can_confirm"), candidate
            if candidate.get("goal_contract"):
                result = alpha.http(
                    "POST", f"{path}/{candidate['message_id']}/launch", json=decision(candidate)
                )
                assert result["status"] in {403, 409, 422}, result
        else:
            private(foreign)
    assert alpha.ok("GET", "/tasks")["run_ids"] == before
    assert private(alpha.http("GET", f"/uploads/{invoices['beta']['upload_id']}")) == private(
        alpha.http("GET", f"/uploads/{uuid4()}")
    )
    private(alpha.http("GET", f"/tasks/{b_run}/report"))
    private(beta.http("GET", f"/tasks/{a_run}/report"))
    policy = HostPolicy(
        data_dir=tmp_path,
        secret="synthetic-local-only",
        tenant=TenantPolicy(
            tenant_id=alpha.cell.tenant_id,
            issuer="synthetic-issuer",
            audience="synthetic-web",
            token_key=token_urlsafe(48),
            urls={role: alpha.cell.url(role) for role in ROLES},
        ),
    )
    target = tmp_path / "tenants" / beta.cell.tenant_id
    target.mkdir(parents=True)
    policy.private_data_dir.symlink_to(target, target_is_directory=True)
    with pytest.raises(ValueError):
        policy.object_path(f"{invoices['beta']['upload_id']}/invoices.csv")
    gate(
        4,
        real_bge=True,
        equal_source_sha=True,
        reports_tenant_isolated=True,
        forged_pin_denied=True,
    )


def model_state(cell, run):
    with cell.engine("runtime") as engine, engine.connect() as conn:
        params = {"run": run}
        calls = (
            conn.execute(
                text(
                    "SELECT status,payload_hash,payload FROM execution.calls "
                    "WHERE run_id=:run AND kind='model' ORDER BY call_key"
                ),
                params,
            )
            .mappings()
            .all()
        )
        ledger = conn.execute(
            text("SELECT payload FROM execution.ledger WHERE run_id=:run"), params
        ).scalar_one_or_none()
        checkpoints = [
            conn.execute(
                text(f"SELECT count(*) FROM checkpoints.{table} WHERE thread_id=:run"), params
            ).scalar_one()
            for table in ("checkpoints", "checkpoint_blobs", "checkpoint_writes")
        ]
        return calls, ledger, checkpoints


def local_owner(cell, path, endpoint, mode):
    return Probe(cell, path, endpoint, mode=mode, owner=f"p10a-{cell.name}-{mode}-owner")


def denied_retention(action, *args, **kwargs):
    with pytest.raises(AgentFailure) as denied:
        action(*args, **kwargs)
    assert denied.value.error.code == "RETENTION_BLOCKED"


def retention(cell, run, foreign_cell):
    local = Retainer(cell.url("maintenance"))
    foreign = Retainer(foreign_cell.url("maintenance"))
    try:
        denied_retention(foreign.plan, run)
        denied_retention(foreign.hold, run, active=True, reason="synthetic foreign ID")
        denied_retention(foreign.purge, run, reviewed=True, confirm_hash="0" * 64)
        with cell.engine("owner") as engine, engine.begin() as conn:
            for table in ("runs", "web_runs"):
                conn.execute(
                    text(
                        f"UPDATE execution.{table} SET expires_at=now()-interval '1 hour' "
                        "WHERE run_id=:id"
                    ),
                    {"id": run},
                )
        local.hold(run, active=True, reason="synthetic legal hold")
        denied_retention(local.plan, run)
        local.hold(run, active=False, reason="synthetic hold lifted")
        plan = local.plan(run)
        original = model_state(cell, run)

        def stop(point):
            assert point == "after_checkpoints"
            raise RuntimeError("synthetic purge rollback")

        with pytest.raises(RuntimeError, match="synthetic purge rollback"):
            local.purge(run, reviewed=True, confirm_hash=plan["plan_hash"], fault=stop)
        assert model_state(cell, run) == original
        assert local.purge(run, reviewed=True, confirm_hash=plan["plan_hash"])["status"] == "purged"
        assert model_state(cell, run) == ([], None, [0, 0, 0])
    finally:
        local.close()
        foreign.close()


def test_ten05_durable_recovery_and_retention(reviewers, tmp_path):
    tenants = reviewers
    baseline, wire, outcome = tenants["alpha"]
    foreign = tenants["beta"][0]
    with ExitStack() as stack:
        host = local_owner(baseline.cell, tmp_path, baseline.endpoint, "off")
        stack.callback(host.close)
        assert host.login("reviewer")["status"] == 200
        request = host.call("invoice", name="durable-ledger", settled=5750)["body"]
        run = host.start(request)
        wire_before = len(wire)
        assert host.call("dispatch", run_id=run, stop_at="model_committed")
        before, ledger, checkpoint_counts = model_state(host.cell, run)
        assert len(wire) == wire_before + 1
        assert len(before) == 1 and before[0]["status"] == "complete"
        assert before[0]["payload_hash"] and ledger and sum(checkpoint_counts) > 0
        assert model_state(foreign.cell, run) == ([], None, [0, 0, 0])
        for suffix in ("", "/report", "/trace"):
            assert private(foreign.http("GET", f"/tasks/{run}{suffix}")) == private(
                foreign.http("GET", f"/tasks/{uuid4()}{suffix}")
            )
        for action in ("resume", "approve", "cancel"):
            private(foreign.http("POST", f"/tasks/{run}/{action}", json={"confirmed": True}))
        host.ok("POST", f"/tasks/{run}/resume", json={})
        pid = host.process.pid
        host.restart()
        assert host.process.pid != pid and host.login("reviewer")["status"] == 200
        concurrent = local_owner(host.cell, tmp_path, host.endpoint, "off")
        stack.callback(concurrent.close)
        with ThreadPoolExecutor(max_workers=2) as workers:
            workers_started = [
                workers.submit(candidate.call, "dispatch", run_id=run)
                for candidate in (host, concurrent)
            ]
            assert sum(f.result() for f in workers_started) == 1
        assert not host.call("dispatch", run_id=run)
        assert len(wire) == wire_before + 1
        after, new_ledger, _ = model_state(host.cell, run)
        assert before == after
        assert all(
            new_ledger["state"]["receipts"][key] == value
            for key, value in ledger["state"]["receipts"].items()
        )
        fact(host.ok("GET", f"/tasks/{run}/report"), "90.00")
        retention(host.cell, run, foreign.cell)
        blocked = host.start(request)
        wire_before = len(wire)
        outcome["disconnect"] = True
        try:
            assert host.call("dispatch", run_id=blocked)
        finally:
            outcome["disconnect"] = False
        assert len(wire) == wire_before + 1
        journal = model_state(host.cell, blocked)[0]
        assert len(journal) == 1 and journal[0]["status"] in {"issued", "uncertain"}
        private(host.http("POST", f"/tasks/{blocked}/resume", json={}))
        assert not host.call("dispatch", run_id=blocked)
        assert len(wire) == wire_before + 1
    gate(5, cold_recovery=True, concurrent_dispatch_count=1, unknown_reissued=0, purge_atomic=True)


def post_proof_case(cell, path, mode, change):
    # Each case has a private HTTP request log and owner/grant. Run independent cases concurrently
    # without sharing in-flight fault hooks or counters between host processes.
    with ExitStack() as stack:
        endpoint, wire = stack.enter_context(mock_endpoint(MODEL, lambda *_: planner(MODEL)))
        host = Probe(cell, path, endpoint, mode=mode, owner=f"p10a-alpha-{mode}-{change}")
        stack.callback(host.close)
        assert host.login("reviewer")["status"] == 200
        invoice = host.call("invoice", name=f"{mode}-{change}-ledger", settled=5750)
        _, first = host.complete(invoice["body"])
        original = fact(first, "90.00")["evidence_id"]
        run = host.start(invoice["body"])
        observation = host.call(
            "dispatch",
            run_id=run,
            stop_at="metric_cache_before_publish",
            change=change,
            dataset_id=invoice["dataset_id"],
            inspect=True,
        )
        assert observation["dispatched"] and len(observation["checks"]) == 1
        assert "facts" not in private(observation["checks"][0])
        row = host.call("row", run_id=run)
        assert row["status_hint"] == "blocked" and row["processed_seq"] == row["command_seq"]
        assert (
            row["last_error"]["code"]
            == {
                "dataset": "WEB_FORBIDDEN",
                "generation": "WEB_SOURCE_CHANGED",
                "receipt": "METRIC_REVIEW_STALE",
            }[change]
        )
        if mode != "off":
            assert row["cache_hit"]["evidence"] == original
        assert len(wire) == (2 if mode == "off" else 1)
        private(host.http("GET", f"/tasks/{run}/report"))


def test_ten06_cache_and_revocation(reviewers, invoices, tmp_path_factory):
    tenants = reviewers
    warm = {}
    for name, (host, wire, _) in tenants.items():
        request = invoices[name]["body"] | {"question": "核对本组织三月已结清发票人民币金额。"}
        count = len(wire)
        cold, first = host.complete(request)
        hit, second = host.complete(request)
        native = fact(first, "90.00")["evidence_id"]
        assert cold != hit and fact(second, "90.00")["evidence_id"] == native
        assert host.call("row", run_id=hit)["cache_hit"]["evidence"] == native
        assert len(wire) == count + 1
        warm[name] = (hit, native)
    alpha = tenants["alpha"][0]
    beta = tenants["beta"][0]
    assert warm["alpha"][1] != warm["beta"][1]
    private(alpha.http("GET", f"/tasks/{warm['alpha'][0]}/evidence/{warm['beta'][1]}"))
    private(beta.http("GET", f"/tasks/{warm['beta'][0]}/evidence/{warm['alpha'][1]}"))

    for mode in ("off", "exact", "structure"):
        # Give each tested mode its own synthetic host and grant so policy hash stays stable.
        # The exact case reuses the already-approved exact host.
        with ExitStack() as stack:
            host = (
                alpha
                if mode == "exact"
                else local_owner(
                    alpha.cell, tmp_path_factory.mktemp(f"revocation-{mode}"), alpha.endpoint, mode
                )
            )
            if host is not alpha:
                stack.callback(host.close)
            assert host.login("reviewer")["status"] == 200
            subject = f"revoked-{mode}"
            assert host.login(subject, slot=subject)["status"] == 200
            invoice = (
                invoices["alpha"]
                if mode == "exact"
                else host.call("invoice", name=f"revocation-{mode}-ledger", settled=5750)
            )
            request = invoice["body"] | {"question": f"三月已结清发票收入复核 {mode}"}
            run = host.start(request, slot=subject)
            observation = host.call(
                "dispatch",
                run_id=run,
                stop_at="metric_cache_before_publish",
                revoke_subject=subject,
                inspect=True,
            )
            assert observation["dispatched"] and len(observation["checks"]) == 1
            assert "facts" not in private(observation["checks"][0])
            row = host.call("row", run_id=run)
            assert row["status_hint"] == "blocked" and row["processed_seq"] == row["command_seq"]
            private(host.http("GET", f"/tasks/{run}/report", slot=subject))
            private(host.http("GET", f"/tasks/{run}/report"))
    cases = [
        (mode, change)
        for mode in ("off", "exact", "structure")
        for change in ("dataset", "generation")
    ] + [("structure", "receipt")]
    with ThreadPoolExecutor(max_workers=3) as workers:
        futures = [
            workers.submit(
                post_proof_case,
                alpha.cell,
                tmp_path_factory.mktemp(f"{mode}-{change}"),
                mode,
                change,
            )
            for mode, change in cases
        ]
        for result in futures:
            result.result()
    gate(
        6,
        same_source_warm_isolated=True,
        foreign_proof_denied=True,
        post_proof_revoke_modes=["off", "exact", "structure"],
        dataset_and_generation_each_mode=True,
        structural_v2_receipt_revocation=True,
    )


def legacy_state(cell):
    with cell.engine("owner") as engine, engine.connect() as conn:
        return {
            "seed": conn.exec_driver_sql(
                "SELECT count(*), md5(string_agg(to_jsonb(c)::text, '' ORDER BY c.customer_id)) "
                "FROM saas.customers c"
            ).one(),
            "binding": conn.exec_driver_sql("SELECT * FROM execution.p10a_cell").all(),
            "saver": conn.exec_driver_sql(
                "SELECT tablename FROM pg_tables WHERE schemaname='checkpoints' ORDER BY tablename"
            )
            .scalars()
            .all(),
        }


def test_ten08_legacy_activation_and_rollback(p10a_cells):
    alpha, beta, legacy = (p10a_cells[name] for name in ("alpha", "beta", "capacity"))
    before = legacy_state(legacy)
    assert before["seed"][0] > 0 and before["saver"] and not before["binding"]
    with pytest.raises(ValueError, match="fresh cell"):
        bind_cell(legacy.url("owner"), alpha.tenant_id)
    assert legacy_state(legacy) == before
    bind_cell(alpha.url("owner"), alpha.tenant_id)
    with pytest.raises(ValueError, match="cannot be rebound"):
        bind_cell(alpha.url("owner"), beta.tenant_id)
    assert_cell(alpha.url("web"), alpha.tenant_id)
    assert_cell(beta.url("web"), beta.tenant_id)
    with pytest.raises(ValueError, match="not bound"):
        assert_cell(beta.url("runtime"), alpha.tenant_id)
    assert legacy_state(legacy) == before
    for trusted_id in (None, UUID(beta.tenant_id), UUID(alpha.tenant_id)):
        settings = alpha.settings.model_copy(update={"tenant_cell_id": trusted_id})
        run = str(uuid4())
        with pytest.raises(AgentFailure) as denied:
            run_async(run_durable(settings, run, "P10A synthetic wrong-runtime-cell control"))
        assert denied.value.error.code == "RECOVERY_FORBIDDEN"
        assert model_state(alpha, run) == ([], None, [0, 0, 0])
    gate(
        8,
        legacy_activation_denied=True,
        legacy_rows_and_checksum_equal=True,
        legacy_saver_unchanged=True,
        fresh_rebind_denied=True,
        missing_wrong_and_unmanaged_runtime_denied=True,
        legacy_import_or_adoption="not_run",
    )
