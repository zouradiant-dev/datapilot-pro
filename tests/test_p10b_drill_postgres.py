"""Native PostgreSQL 17 disaster rehearsal with real MCP and local HTTP Mock."""

import hashlib
import json
import os
import select
import shutil
import socket
import socketserver
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from secrets import token_bytes, token_urlsafe
from threading import Thread
from time import monotonic

import pytest
import sqlalchemy as sa
from fastapi.testclient import TestClient
from p10a_fixtures import Cell
from p10a_host_probe import make_invoice
from p10b_fixtures import p10b_cells as p10b_cells
from psycopg import sql
from reporting_fixtures import ROLES as DATABASE_ROLES
from sqlalchemy.engine import make_url
from test_model_routing_postgres import mock_endpoint
from test_p10a_tenant_postgres import fact, membership, model_state
from test_p11d_capacity_postgres import MODEL, planner, settings_for
from test_web_goal_confirmation_postgres import QUESTION, TEXT

from datapilot.datasets.contracts import DatasetBinding, DatasetScope
from datapilot.db.tenant_cell import assert_cell
from datapilot.operations.backup import BackupError, create_backup, plan_restore, restore_backup
from datapilot.operations.deployment import probe_pg_transport
from datapilot.persistence.session import run_async
from datapilot.rag.contracts import CorpusPin, RagScope
from datapilot.rag.mcp import rag_session
from datapilot.web.app import create_app
from datapilot.web.config import HostPolicy
from datapilot.web.store import token_hash
from datapilot.web.tenant_access import ROLES, TenantPolicy, sign_test_token
from datapilot.web.worker import execute_one

pytestmark = [pytest.mark.integration, pytest.mark.p10b]
OWNER = "p10b-rehearsal-owner"
SUBJECT = "recovery-reviewer"
ARCHIVE_KEY_ID = "rehearsal-key-01"
TABLES = (
    ("saas", "customers"),
    ("catalog", "versions"),
    ("catalog", "metric_versions"),
    ("catalog", "evidence"),
    ("catalog", "verification_runs"),
    ("rag", "sources"),
    ("rag", "indexes"),
    ("rag", "chunks"),
    ("execution", "p10a_memberships"),
    ("execution", "web_sessions"),
    ("execution", "p10a_session_authority"),
    ("execution", "p10a_run_authority"),
    ("execution", "p10a_command_authority"),
    ("execution", "web_runs"),
    ("execution", "web_requests"),
    ("execution", "runs"),
    ("execution", "calls"),
    ("execution", "ledger"),
    ("execution", "artifacts"),
    ("checkpoints", "checkpoints"),
    ("checkpoints", "checkpoint_blobs"),
    ("checkpoints", "checkpoint_writes"),
)


class RelayHandler(socketserver.BaseRequestHandler):
    def handle(self):
        try:
            with socket.create_connection(self.server.destination, timeout=5) as peer:
                self.request.settimeout(10)
                peer.settimeout(10)
                sockets = {self.request: peer, peer: self.request}
                while sockets:
                    readable, _, _ = select.select(list(sockets), [], [], 60)
                    if not readable:
                        return
                    for source in readable:
                        target = sockets[source]
                        data = source.recv(65536)
                        if data:
                            target.sendall(data)
                        else:
                            target.shutdown(socket.SHUT_WR)
                            del sockets[source]
        except OSError:
            return


class Relay(socketserver.ThreadingTCPServer):
    daemon_threads = True

    def select_cell(self, cell):
        """Change the trusted route while both product hosts are stopped."""
        physical = make_url(cell.url("web"))
        self.destination = physical.host, physical.port or 5432

    def service_cell(self, cell):
        """A stable product endpoint, with TLS passed through to the actual PostgreSQL."""
        env = dict(cell.env)
        for role in ROLES:
            url = make_url(cell.url(role)).set(host="127.0.0.1", port=self.server_address[1])
            env[f"DATAPILOT_{role.upper()}_DATABASE_URL"] = url.render_as_string(
                hide_password=False
            )
        return Cell(cell.name, cell.tenant_id, env, cell.settings)


@contextmanager
def product_route(cell):
    with Relay(("127.0.0.1", 0), RelayHandler) as relay:
        relay.select_cell(cell)
        listener = Thread(target=relay.serve_forever, daemon=True)
        listener.start()
        try:
            yield relay
        finally:
            relay.shutdown()
            listener.join(timeout=5)


def policy_for(cell, directory):
    return HostPolicy(
        owner=OWNER,
        secret="unused-synthetic-local-key",
        data_dir=directory,
        api_host="testserver",
        ui_origin="http://localhost:8519",
        tenant=TenantPolicy(
            tenant_id=cell.tenant_id,
            issuer="p10b-synthetic-issuer",
            audience="p10b-synthetic-rehearsal",
            token_key=token_urlsafe(48),
            urls={role: cell.url(role) for role in ROLES},
        ),
    )


@contextmanager
def web_host(cell, policy, endpoint):
    app = create_app(policy=policy, settings=settings_for(cell.settings, endpoint), dispatch=False)
    with TestClient(app) as client:
        client.headers["Origin"] = policy.ui_origin
        yield app, client


def sign_in(client, policy):
    token = sign_test_token(policy.tenant, SUBJECT, datetime.now(UTC) + timedelta(minutes=10))
    response = client.post("/api/v1/session", headers={"Authorization": "Bearer " + token})
    assert response.status_code == 200
    client.headers["X-CSRF-Token"] = response.json()["csrf_token"]
    return token


def post(client, path, body):
    response = client.post(
        f"/api/v1{path}", json=body, headers={"Idempotency-Key": token_urlsafe(24)}
    )
    assert response.status_code == 200, (path, response.status_code, response.json())
    return response.json()


def dispatch(app, run, fault=None):
    return run_async(execute_one(app.state.service.settings, app.state.store, run, fault=fault))


def approved_run(app, client, body):
    run = post(client, "/tasks", body)["run_id"]
    assert dispatch(app, run)
    post(client, f"/tasks/{run}/approve", {"confirmed": True})
    return run


def get_report(client, run):
    response = client.get(f"/api/v1/tasks/{run}/report")
    assert response.status_code == 200, (response.status_code, response.json())
    return response.json()


def register_rag(client, dataset):
    response = client.post(
        f"/api/v1/datasets/{dataset['dataset_id']}/versions/{dataset['version']}/documents",
        files={"file": ("billing.md", TEXT.encode(), "text/markdown")},
        data={"reviewed": "true"},
    )
    assert response.status_code == 200, response.json()
    payload = response.json()
    assert payload["embedding_fixture"] is False
    assert payload["source_sha256"] == hashlib.sha256(TEXT.encode()).hexdigest()
    return payload


async def verify_rag(app, dataset, document):
    store = app.state.store
    corpora = store.corpora(corpus_id=document["corpus_id"])
    assert len(corpora) == 1
    pin = CorpusPin.model_validate(corpora[0]["payload"])
    scope = RagScope(
        owner=OWNER,
        corpora=[pin],
        datasets=DatasetScope(
            bindings=[DatasetBinding(dataset_id=dataset["dataset_id"], version=dataset["version"])]
        ),
    )
    async with rag_session(app.state.service.settings, scope, goal=QUESTION) as tools:
        retrieved = await tools.search(QUESTION, 1)
    assert not retrieved.fixture and retrieved.documents
    citation = retrieved.documents[0].citation
    assert citation is not None
    assert citation.source_sha256 == document["source_sha256"]
    assert citation.index_version == document["index_version"]


def preserve_state(cell):
    with cell.engine("admin") as engine, engine.connect() as conn:
        conn.exec_driver_sql("SET TRANSACTION READ ONLY")
        raw = conn.connection.driver_connection
        state = {}
        for schema, name in TABLES:
            rows = raw.execute(
                sql.SQL(
                    "SELECT count(*), coalesce(string_agg(d, '' ORDER BY d), '') "
                    "FROM (SELECT md5(to_jsonb(t)::text) d FROM {} t) hashed"
                ).format(sql.Identifier(schema, name))
            ).fetchone()
            state[f"{schema}.{name}"] = (rows[0], hashlib.sha256(rows[1].encode()).hexdigest())
        return state


def file_identities(root):
    return {
        path.relative_to(root).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in root.rglob("*")
        if path.is_file()
    }


def offline_source(cell):
    with cell.engine("admin") as engine, engine.connect() as conn:
        raw = conn.execution_options(isolation_level="AUTOCOMMIT").connection.driver_connection
        raw.execute(
            sql.SQL("ALTER DATABASE {} SET default_transaction_read_only=on").format(
                sql.Identifier(engine.url.database)
            )
        )
        return raw.execute("SELECT clock_timestamp()").fetchone()[0]


def admit_rehearsal_apps(cell):
    with cell.engine("admin") as engine, engine.begin() as conn:
        raw = conn.connection.driver_connection
        raw.execute(
            sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                sql.Identifier(engine.url.database),
                sql.SQL(",").join(
                    sql.Identifier("datapilot_" + role)
                    for role in DATABASE_ROLES
                    if role != "admin"
                ),
            )
        )


def expire_copied_sessions(cell, cookie, csrf):
    with cell.engine("admin") as engine, engine.begin() as conn:
        raw = conn.connection.driver_connection
        cutoff = raw.execute("SELECT transaction_timestamp()").fetchone()[0]
        row = raw.execute(
            "SELECT s.expires_at FROM execution.web_sessions s "
            "JOIN execution.p10a_session_authority a USING (session_hash) "
            "JOIN execution.p10a_memberships m USING (subject) "
            "WHERE s.session_hash=%s AND s.csrf_hash=%s AND s.owner=%s "
            "AND a.subject=%s AND m.active AND m.epoch=a.epoch AND m.role=a.role",
            (token_hash(cookie), token_hash(csrf), OWNER, SUBJECT),
        ).fetchone()
        assert row is not None
        original_expiry = row[0]
        assert original_expiry > cutoff
        expired = raw.execute(
            "UPDATE execution.web_sessions SET expires_at=%s WHERE expires_at>%s",
            (cutoff, cutoff),
        ).rowcount
        assert expired > 0
    with cell.engine("admin") as engine, engine.connect() as conn:
        raw = conn.connection.driver_connection
        assert raw.execute(
            "SELECT expires_at FROM execution.web_sessions WHERE session_hash=%s",
            (token_hash(cookie),),
        ).fetchone() == (cutoff,)
        assert (
            raw.execute(
                "SELECT count(*) FROM execution.web_sessions WHERE expires_at>clock_timestamp()"
            ).fetchone()[0]
            == 0
        )
    return cutoff, original_expiry, expired


def record(name, value):
    location = Path(os.environ["DATAPILOT_P10B_OUTPUT"]) / name
    with location.open("x", encoding="utf-8") as stream:
        json.dump(value, stream, indent=2, sort_keys=True)
        stream.write("\n")


def test_rehearsal_transport_tls(p10b_cells, tmp_path):
    source = p10b_cells["source"]
    dsn = make_url(source.url("reader"))
    valid = probe_pg_transport(dsn)
    assert valid["certificate"] == "verify-full" and valid["read_only"] is True
    wrong_ca = tmp_path / "wrong-root.pem"
    wrong_ca.write_text("not a configured certificate", encoding="ascii")
    for untrusted in (
        dsn.set(host=dsn.host + "-wrong-name"),
        dsn.update_query_dict({"sslrootcert": str(wrong_ca)}),
    ):
        with pytest.raises(ValueError, match="verification failed"):
            probe_pg_transport(untrusted)
    engine = sa.create_engine(dsn.set(query={"sslmode": "disable"}), hide_parameters=True)
    try:
        with pytest.raises(sa.exc.OperationalError):
            with engine.connect():
                pytest.fail("Synthetic PostgreSQL accepted an unencrypted role connection")
    finally:
        engine.dispose()
    record(
        "P10B-TLS.json",
        {
            "status": "passed",
            **valid,
            "wrong_name_denied": True,
            "wrong_ca_denied": True,
            "unencrypted_denied": True,
        },
    )


def test_native_restore_rehearsal(p10b_cells, tmp_path):
    source, target, foreign = (p10b_cells[name] for name in ("source", "target", "foreign"))
    membership(source, {SUBJECT: "reviewer"})
    state = {"disconnect": False}

    def decide(_body, _headers):
        return "disconnect" if state["disconnect"] else planner(MODEL)

    def stop_at_commit(point):
        if point == "model_committed":
            raise RuntimeError("P10B synthetic stop after durable acknowledgement")

    with product_route(source) as route, mock_endpoint(MODEL, decide) as (endpoint, wire):
        routed_source = route.service_cell(source)
        source_policy = policy_for(routed_source, tmp_path / "original")
        with web_host(routed_source, source_policy, endpoint) as (app, client):
            old_token = sign_in(client, source_policy)
            old_cookie = client.cookies["datapilot_session"]
            old_csrf = client.headers["X-CSRF-Token"]
            assert probe_pg_transport(routed_source.url("reader"))["certificate"] == "verify-full"
            dataset = make_invoice(client, name="synthetic-disaster-ledger", settled=5750)
            document = register_rag(client, dataset)
            completed = approved_run(app, client, dataset["body"])
            assert dispatch(app, completed)
            original = fact(get_report(client, completed), "90.00")
            replay = approved_run(app, client, dataset["body"])
            assert dispatch(app, replay, fault=stop_at_commit)
            uncertain = approved_run(app, client, dataset["body"])
            state["disconnect"] = True
            try:
                assert dispatch(app, uncertain)
            finally:
                state["disconnect"] = False
            pending = post(client, "/tasks", dataset["body"])["run_id"]
            assert dispatch(app, pending)
            awaiting = client.get(f"/api/v1/tasks/{pending}")
            assert awaiting.status_code == 200
            assert awaiting.json()["status"] == "awaiting_review"
        assert len(wire) == 3
        closed_at = offline_source(source)
        with source.engine("admin") as engine, engine.connect() as conn:
            assert conn.exec_driver_sql("SHOW default_transaction_read_only").scalar_one() == "on"
        before = preserve_state(source)
        replay_before, ledger_before, checkpoint_before = model_state(source, replay)
        uncertain_before = model_state(source, uncertain)
        assert len(replay_before) == 1 and replay_before[0]["status"] == "complete"
        assert ledger_before and sum(checkpoint_before)
        assert len(uncertain_before[0]) == 1 and uncertain_before[0][0]["status"] in {
            "issued",
            "uncertain",
        }
        assert before["execution.artifacts"][0] and before["catalog.verification_runs"][0]
        files_before = file_identities(source_policy.private_data_dir)
        assert any(name.endswith("/billing.md") for name in files_before)
        assert any(name.startswith("sources/") for name in files_before)
        archive = tmp_path / "synthetic-cell.p10b"
        key = token_bytes(32)
        secret = {"key_id": ARCHIVE_KEY_ID, "key": key}
        archive_result = create_backup(
            source.url("admin"),
            source.tenant_id,
            source_policy.private_data_dir,
            archive,
            writers_stopped=True,
            **secret,
        )
        assert archive_result["objects"] == len(files_before)
        snapshot_at = datetime.fromisoformat(archive_result["snapshot_at"])
        assert snapshot_at >= closed_at
        assert before == preserve_state(source)
        assert files_before == file_identities(source_policy.private_data_dir)

        routed_target = route.service_cell(target)
        target_policy = policy_for(routed_target, tmp_path / "replacement")
        object_root = target_policy.private_data_dir
        object_root.parent.mkdir(parents=True, mode=0o700)
        inputs = (target.url("admin"), target.tenant_id, object_root, archive)
        with pytest.raises(BackupError):
            plan_restore(target.url("admin"), foreign.tenant_id, object_root, archive, **secret)
        with pytest.raises(BackupError):
            plan_restore(*inputs, key_id=ARCHIVE_KEY_ID, key=token_bytes(32))
        tampered = tmp_path / "tampered.p10b"
        damaged = bytearray(archive.read_bytes())
        damaged[-1] ^= 1
        tampered.write_bytes(damaged)
        with pytest.raises(BackupError):
            plan_restore(target.url("admin"), target.tenant_id, object_root, tampered, **secret)
        with pytest.raises(BackupError):
            plan_restore(source.url("admin"), source.tenant_id, object_root, archive, **secret)
        assert not object_root.exists()
        plan = plan_restore(*inputs, **secret)
        with pytest.raises(BackupError):
            restore_backup(*inputs, reviewed=True, confirm_hash="0" * 64, **secret)
        assert not object_root.exists()

        started = monotonic()
        restored = restore_backup(
            *inputs, reviewed=True, confirm_hash=plan["plan_sha256"], **secret
        )
        restored_seconds = round(monotonic() - started, 3)
        assert restored["status"] == "restored_offline"
        with pytest.raises(ValueError, match="verification failed"):
            probe_pg_transport(target.url("reader"))
        assert before == preserve_state(target)
        assert files_before == file_identities(object_root)
        with pytest.raises(BackupError):
            plan_restore(*inputs, **secret)
        expired_at, original_expiry, expired_sessions = expire_copied_sessions(
            target, old_cookie, old_csrf
        )
        after_expiry = preserve_state(target)
        assert before["execution.web_sessions"][0] == after_expiry["execution.web_sessions"][0]
        assert all(
            value == after_expiry[table]
            for table, value in before.items()
            if table != "execution.web_sessions"
        )
        admit_rehearsal_apps(target)
        assert_cell(target.url("web"), target.tenant_id)
        with pytest.raises(ValueError, match="not bound"):
            assert_cell(foreign.url("web"), target.tenant_id)

        route.select_cell(target)
        with pytest.raises(ValueError, match="verification failed"):
            probe_pg_transport(routed_source.url("reader"))
        with web_host(routed_target, target_policy, endpoint) as (app, client):
            assert not client.cookies
            cookie_header = {"Cookie": f"datapilot_session={old_cookie}"}
            old_report = client.get(f"/api/v1/tasks/{completed}/report", headers=cookie_header)
            old_approval = client.post(
                f"/api/v1/tasks/{pending}/approve",
                json={"confirmed": True},
                headers={
                    **cookie_header,
                    "X-CSRF-Token": old_csrf,
                    "Idempotency-Key": token_urlsafe(24),
                },
            )
            assert datetime.now(UTC) < original_expiry
            for denied in (old_report, old_approval):
                assert denied.status_code == 403
                assert denied.json()["error"]["code"] == "WEB_FORBIDDEN"
            assert preserve_state(target) == after_expiry
            old_identity = client.post(
                "/api/v1/session", headers={"Authorization": "Bearer " + old_token}
            )
            assert old_identity.status_code == 403
            assert "datapilot_session" not in old_identity.cookies
            sign_in(client, target_policy)
            assert fact(get_report(client, completed), "90.00") == original
            still_awaiting = client.get(f"/api/v1/tasks/{pending}")
            assert still_awaiting.status_code == 200
            assert still_awaiting.json()["status"] == "awaiting_review"
            post(client, f"/tasks/{pending}/approve", {"confirmed": True})
            run_async(verify_rag(app, dataset, document))
            post(client, f"/tasks/{replay}/resume", {})
            assert dispatch(app, replay)
            fact(get_report(client, replay), "90.00")
            withhold = client.post(
                f"/api/v1/tasks/{uncertain}/resume",
                json={},
                headers={"Idempotency-Key": token_urlsafe(24)},
            )
            assert withhold.status_code == 403
            assert not dispatch(app, uncertain)
        recovered_seconds = round(monotonic() - started, 3)
        assert len(wire) == 3
        replay_after, ledger_after, _ = model_state(target, replay)
        assert replay_before == replay_after
        assert all(
            ledger_after["state"]["receipts"][receipt] == value
            for receipt, value in ledger_before["state"]["receipts"].items()
        )
        assert model_state(target, uncertain) == uncertain_before
        assert before == preserve_state(source)
        assert files_before == file_identities(source_policy.private_data_dir)

    evidence_dir = Path(os.environ["DATAPILOT_P10B_OUTPUT"])
    shutil.copyfile(archive, evidence_dir / "synthetic-cell.p10b")
    record(
        "P10B-RESTORE.json",
        {
            "status": "passed",
            "snapshot_at": snapshot_at.isoformat(),
            "source_quiesced_at": closed_at.isoformat(),
            "quiesce_to_snapshot_seconds": round((snapshot_at - closed_at).total_seconds(), 3),
            "pre_freeze_verified_state_rows_lost": 0,
            "restore_offline_seconds": restored_seconds,
            "restore_to_verified_service_seconds": recovered_seconds,
            "data_loss_method": "All measured pre-freeze table and object identities matched",
            "recovery_clock": "Approved restore entry through API, P3, RAG and journal checks",
            "checksummed_tables": {table: value[0] for table, value in before.items()},
            "object_files": len(files_before),
            "archive_sha256": archive_result["archive_sha256"],
            "restore_plan_sha256": plan["plan_sha256"],
            "local_mock_calls_before_restore": 3,
            "model_calls_after_restore": 0,
            "wrong_tenant_key_tamper_stale_plan_occupied_denied": True,
            "postgres_client_tls_verify_full": True,
            "source_remained_read_only": True,
            "stable_service_endpoint": True,
            "old_database_credential_rejected_after_cutover": True,
            "old_signer_cannot_mint_new_session": True,
            "copied_session_cutover": {
                "expired_at": expired_at.isoformat(),
                "original_expiry": original_expiry.isoformat(),
                "expired_session_rows": expired_sessions,
                "restored_cookie_authority_matched_before_expiry": True,
                "expired_before_application_admission": True,
                "original_expiry_still_future_at_rejection": True,
                "old_cookie_report_http": old_report.status_code,
                "old_cookie_approval_http": old_approval.status_code,
                "denials_left_run_and_outbox_state_unchanged": True,
                "fresh_authorized_session_report_and_approval": "passed",
            },
        },
    )
