"""P12 Gate on a disposable PG17 cell with empty business tables."""

import json
import os
import subprocess
import sys
import time
from concurrent.futures import ThreadPoolExecutor
from secrets import token_urlsafe
from threading import Barrier
from types import SimpleNamespace
from uuid import uuid4

import pytest
import sqlalchemy as sa
from alembic import command
from psycopg import sql
from reporting_fixtures import ROLES
from sqlalchemy.engine import make_url

from datapilot.db.management import initialize, management_url, migration_config
from datapilot.operations.monitoring import OPERATOR, WORKER, call, engine_for, provision

pytestmark = pytest.mark.integration
APP = "datapilot.operations.monitoring"


@pytest.fixture(scope="module")
def cell(portable_pg):
    admin = make_url(os.environ["DATAPILOT_ADMIN_DATABASE_URL"])
    name = f"datapilot_test_p12_{uuid4().hex[:12]}"
    with engine_for(admin) as engine:
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            conn.connection.driver_connection.execute(
                sql.SQL("CREATE DATABASE {} TEMPLATE template0").format(sql.Identifier(name))
            )
    with pytest.MonkeyPatch.context() as patch:
        for role in ROLES:
            key = f"DATAPILOT_{role.upper()}_DATABASE_URL"
            patch.setenv(key, make_url(os.environ[key]).set(database=name).render_as_string(False))
        initialize()
        command.upgrade(migration_config(), "0015")
        with engine_for(management_url("owner")) as owner:
            assert call(owner, "SELECT count(*) FROM saas.customers") == 0
            assert call(owner, "SELECT to_regclass('monitoring.runs')") is None
            command.upgrade(migration_config(), "0016")
            assert call(owner, "SELECT version_num FROM saas.alembic_version") == "0016"
        urls = {}
        for role in (OPERATOR, WORKER):
            password = token_urlsafe(32)
            key = role.upper()
            patch.setenv(f"{key}_PASSWORD", password)
            url = admin.set(database=name, username=role, password=password)
            urls[role] = url
            patch.setenv(f"{key}_DATABASE_URL", url.render_as_string(False))
        assert provision() == provision() == {"status": "provisioned"}
        with (
            engine_for(management_url("owner")) as owner,
            engine_for(urls[OPERATOR]) as operator,
            engine_for(urls[WORKER]) as worker,
        ):
            assert call(operator, "SELECT monitoring.policies_view()") == {
                "stopped": True,
                "policies": [],
            }
            yield SimpleNamespace(owner=owner, op=operator, worker=worker)
            assert call(owner, "SELECT count(*) FROM saas.customers") == 0
            assert call(owner, "SELECT count(*) FROM catalog.evidence") == 0
            assert call(owner, "SELECT count(*) FROM execution.runs") == 0
            assert call(owner, "SELECT count(*) FROM execution.calls") == 0
            assert call(owner, "SELECT count(*) FROM execution.ledger") == 0
            assert call(owner, "SELECT count(*) FROM execution.web_runs") == 0
            assert (
                call(
                    owner,
                    "SELECT count(*) FROM pg_catalog.pg_class c "
                    "JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace "
                    "WHERE n.nspname='checkpoints' AND c.relkind IN ('r','p')",
                )
                == 0
            )


@pytest.fixture
def monitor(cell):
    call(cell.op, "SELECT monitoring.set_stopped(true)")
    call(cell.op, "SELECT monitoring.set_stopped(false)")
    return cell


def set_policy(cell, name, expect=0, *, enabled=True, period=None, catch_up=1):
    return call(
        cell.op,
        "SELECT monitoring.set_policy(:name,:expect,:enabled,:period,:catch_up)",
        name=name,
        expect=expect,
        enabled=enabled,
        period=period,
        catch_up=catch_up,
    )


def event(cell, name, key, version=1):
    return call(
        cell.op,
        "SELECT monitoring.event(:name,:version,:key)",
        name=name,
        version=version,
        key=key,
    )


def claim(cell):
    return call(cell.worker, "SELECT monitoring.claim()")


def finish(cell, lease):
    return call(
        cell.worker,
        "SELECT monitoring.finish(CAST(:run_id AS uuid),:fence,CAST(:lease_token AS uuid))",
        **{key: lease[key] for key in ("run_id", "fence", "lease_token")},
    )


def history(cell, name):
    return call(cell.op, "SELECT monitoring.history(:name)", name=name)


def expired_lease(cell, run_id):
    with cell.owner.begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE monitoring.runs SET lease_until=clock_timestamp()-interval '1 second' "
                "WHERE run_id=CAST(:run_id AS uuid)"
            ),
            {"run_id": run_id},
        )


def race(operation):
    barrier = Barrier(2, timeout=10)

    def run():
        barrier.wait()
        return operation()

    with ThreadPoolExecutor(max_workers=2) as pool:
        first = pool.submit(run)
        second = pool.submit(run)
        return [first.result(timeout=15), second.result(timeout=15)]


def test_duplicate_event_and_concurrent_claim(monitor):
    assert set_policy(monitor, "duplicate")["version"] == 1
    rows = race(lambda: event(monitor, "duplicate", "same-event"))
    assert {row["status"] for row in rows} == {"enqueued", "duplicate"}
    assert rows[0]["run_id"] == rows[1]["run_id"]
    leases = [row for row in race(lambda: claim(monitor)) if row is not None]
    assert len(leases) == 1 and leases[0]["run_id"] == rows[0]["run_id"]
    lease = leases[0]
    assert not finish(monitor, {**lease, "lease_token": str(uuid4())})
    assert finish(monitor, lease) and not finish(monitor, lease)
    rows = history(monitor, "duplicate")
    assert len(rows) == 1 and rows[0]["state"] == "completed" and rows[0]["fence"] == 1
    assert "lease_token" not in rows[0]


def test_database_clock_and_bounded_concurrent_catch_up(monitor, monkeypatch):
    set_policy(monitor, "clock", period=60, catch_up=2)
    second = call(monitor.owner, "SELECT extract(epoch FROM clock_timestamp()) % 60")
    if second > 55:
        time.sleep(60 - float(second) + 0.1)
    with monitor.owner.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE monitoring.policies SET next_slot=next_slot-interval '7 days' "
            "WHERE policy_id='clock'"
        )

    def wake():
        with monitor.op.begin() as conn:
            conn.exec_driver_sql("SET LOCAL TIME ZONE 'Pacific/Kiritimati'")
            return conn.exec_driver_sql("SELECT monitoring.tick()").scalar_one()

    with monkeypatch.context() as patch:
        patch.setattr("time.time", lambda: 0)
        results = race(wake)
    assert sorted(row["enqueued"] for row in results) == [0, 2]
    assert sum(row["skipped_slots"] for row in results) >= 10_000
    rows = history(monitor, "clock")
    assert len(rows) == 2 and all(row["kind"] == "schedule" for row in rows)
    assert abs(int(rows[0]["trigger_key"]) - int(rows[1]["trigger_key"])) == 60
    assert call(monitor.op, "SELECT monitoring.tick()")["enqueued"] == 0
    assert set_policy(monitor, "clock", 1, enabled=False)["version"] == 2


_CRASH = """
import json
import os
import sys
from datapilot.operations.monitoring import call, engine_for

mode = sys.argv[1]
with engine_for(os.environ['DATAPILOT_MONITOR_WORKER_DATABASE_URL']) as engine:
    if mode == 'before_claim':
        os._exit(17)
    if mode == 'uncommitted':
        with engine.begin() as conn:
            claim = conn.exec_driver_sql('SELECT monitoring.claim()').scalar_one()
            print(json.dumps(claim), flush=True)
            os._exit(17)
    claim = call(engine, 'SELECT monitoring.claim()')
    print(json.dumps(claim), flush=True)
    os._exit(17)
"""


def test_process_exit_before_claim_before_commit_and_after_commit(monitor):
    def crash(mode):
        result = subprocess.run(
            [sys.executable, "-B", "-c", _CRASH, mode],
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert result.returncode == 17
        return json.loads(result.stdout) if result.stdout else None

    set_policy(monitor, "crash")
    run_id = event(monitor, "crash", "exit")["run_id"]
    assert crash("before_claim") is None
    rolled_back = crash("uncommitted")
    assert rolled_back["run_id"] == run_id
    assert history(monitor, "crash")[0]["state"] == "queued"
    old = crash("committed")
    assert old["run_id"] == run_id and old["fence"] == rolled_back["fence"] == 1
    assert old["lease_token"] != rolled_back["lease_token"]
    assert claim(monitor) is None and not finish(monitor, rolled_back)
    remaining = call(
        monitor.owner,
        "SELECT extract(epoch FROM CAST(:expiry AS timestamptz)-clock_timestamp())",
        expiry=old["lease_until"],
    )
    assert 0 < remaining <= 15
    time.sleep(float(remaining) + 0.05)
    assert not finish(monitor, old)
    new = claim(monitor)
    assert new["run_id"] == run_id and new["fence"] == 2
    assert new["lease_token"] != old["lease_token"] and not finish(monitor, old)
    assert finish(monitor, new)
    assert history(monitor, "crash")[0]["state"] == "completed"


def test_active_and_backlog_budget(monitor):
    set_policy(monitor, "budget", period=86400)
    submitted = [event(monitor, "budget", f"limit-{i}") for i in range(16)]
    assert {row["status"] for row in submitted} == {"enqueued"}
    assert event(monitor, "budget", "one-more") == {"status": "backlog_full"}
    assert event(monitor, "budget", "limit-0") == {
        "status": "duplicate",
        "run_id": submitted[0]["run_id"],
    }
    with monitor.owner.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE monitoring.policies SET next_slot="
            "monitoring.next_boundary(86400,clock_timestamp())-interval '24 hours' "
            "WHERE policy_id='budget'"
        )
    full = call(monitor.op, "SELECT monitoring.tick()")
    assert full["backlog_full"] and full["enqueued"] == 0
    active = race(lambda: claim(monitor))
    assert len({row["run_id"] for row in active}) == 2 and claim(monitor) is None
    assert finish(monitor, active[0])
    assert call(monitor.op, "SELECT monitoring.tick()")["enqueued"] == 1
    assert event(monitor, "budget", "one-more")["status"] == "backlog_full"
    assert finish(monitor, active[1])
    assert event(monitor, "budget", "one-more")["status"] == "enqueued"
    assert claim(monitor)["run_id"] not in {row["run_id"] for row in active}
    set_policy(monitor, "budget", 1, enabled=False)


def test_dead_letter_on_lease_exhaustion_and_run_deadline(monitor):
    set_policy(monitor, "dead")
    run_id = event(monitor, "dead", "three-tries")["run_id"]
    for i in (1, 2, 3):
        lease = claim(monitor)
        assert lease["run_id"] == run_id and lease["fence"] == i
        expired_lease(monitor, run_id)
        assert not finish(monitor, lease)
    assert claim(monitor) is None
    assert history(monitor, "dead")[0]["reason"] == "lease_exhausted"
    pending = event(monitor, "dead", "time-limit")["run_id"]
    with monitor.owner.begin() as conn:
        conn.execute(
            sa.text(
                "UPDATE monitoring.runs SET deadline_at=clock_timestamp()-interval '1 second' "
                "WHERE run_id=CAST(:run_id AS uuid)"
            ),
            {"run_id": pending},
        )
    assert claim(monitor) is None
    assert history(monitor, "dead")[0]["reason"] == "deadline"


def test_policy_cancellation_version_revocation_and_global_stop(monitor):
    assert set_policy(monitor, "revoked", period=60)["version"] == 1
    run_id = event(monitor, "revoked", "cancel-active")["run_id"]
    lease = claim(monitor)
    assert lease["run_id"] == run_id
    assert call(monitor.op, "SELECT monitoring.cancel(CAST(:id AS uuid))", id=run_id)
    assert not finish(monitor, lease)
    assert not call(monitor.op, "SELECT monitoring.cancel(CAST(:id AS uuid))", id=run_id)
    event(monitor, "revoked", "before-disable")
    lease = claim(monitor)
    event(monitor, "revoked", "pending-disable")
    assert set_policy(monitor, "revoked", 1, enabled=False)["version"] == 2
    assert event(monitor, "revoked", "blocked", 2)["status"] == "inactive_version"
    assert not finish(monitor, lease) and claim(monitor) is None
    assert sum(row["reason"] == "policy_disabled" for row in history(monitor, "revoked")) == 2
    assert set_policy(monitor, "revoked", 1)["status"] == "stale_version"
    assert set_policy(monitor, "revoked", 2, period=60)["version"] == 3
    assert event(monitor, "revoked", "pending-disable", 1)["status"] == "inactive_version"
    event(monitor, "revoked", "before-stop", 3)
    lease = claim(monitor)
    event(monitor, "revoked", "pending-stop", 3)
    assert call(monitor.op, "SELECT monitoring.set_stopped(true)") == {"stopped": True}
    assert event(monitor, "revoked", "new-stopped", 3)["status"] == "stopped"
    assert call(monitor.op, "SELECT monitoring.tick()") == {"status": "stopped"}
    assert claim(monitor) is None and not finish(monitor, lease)
    assert call(monitor.op, "SELECT monitoring.set_stopped(false)") == {"stopped": False}
    assert claim(monitor) is None
    assert sum(row["reason"] == "global_stop" for row in history(monitor, "revoked")) == 2


def test_monitoring_permissions_and_validation(monitor):
    for engine in (monitor.op, monitor.worker):
        for statement in (
            "SELECT count(*) FROM saas.customers",
            "SELECT count(*) FROM execution.runs",
            "SELECT lease_token FROM monitoring.runs",
            "UPDATE monitoring.runs SET state='completed'",
            "SELECT monitoring.lock_control()",
        ):
            with pytest.raises(sa.exc.ProgrammingError) as exc:
                call(engine, statement)
            assert exc.value.orig.sqlstate == "42501"
        assert not call(engine, "SELECT has_schema_privilege(current_user,'checkpoints','USAGE')")
        assert not call(
            engine, "SELECT has_database_privilege(current_user,current_database(),'CREATE')"
        )
    with pytest.raises(sa.exc.ProgrammingError):
        claim(SimpleNamespace(worker=monitor.op))
    with pytest.raises(sa.exc.ProgrammingError):
        call(monitor.worker, "SELECT monitoring.set_stopped(false)")
    with engine_for(management_url("reader")) as reader, pytest.raises(sa.exc.ProgrammingError):
        call(reader, "SELECT monitoring.policies_view()")
    with pytest.raises(sa.exc.DataError):
        set_policy(monitor, "too-fast", period=1)
    set_policy(monitor, "safe-input")
    with pytest.raises(sa.exc.DataError):
        event(monitor, "safe-input", "unsupported whitespace")


def test_missing_control_record_fails_closed(monitor):
    set_policy(monitor, "missing-control")
    with monitor.owner.begin() as conn:
        conn.exec_driver_sql("DELETE FROM monitoring.control")
    try:
        assert call(monitor.op, "SELECT monitoring.policies_view()")["stopped"] is True
        for operation in (
            lambda: claim(monitor),
            lambda: event(monitor, "missing-control", "rejected"),
            lambda: call(monitor.op, "SELECT monitoring.set_stopped(false)"),
        ):
            with pytest.raises(sa.exc.DBAPIError) as error:
                operation()
            assert error.value.orig.sqlstate == "P0002"
        assert history(monitor, "missing-control") == []
    finally:
        with monitor.owner.begin() as conn:
            conn.exec_driver_sql("INSERT INTO monitoring.control DEFAULT VALUES")


def test_cli_control_and_worker(monitor):
    def cli(*args):
        process = subprocess.run(
            [sys.executable, "-B", "-m", APP, *args],
            capture_output=True,
            text=True,
            timeout=20,
        )
        assert process.returncode == 0, process.stderr
        assert "lease_token" not in process.stdout
        return json.loads(process.stdout)

    assert cli("policy-set", "cli-example", "--expect", "0", "--enabled")["status"] == "saved"
    run_id = cli("event", "cli-example", "1", "demo")["run_id"]
    assert cli("worker-once") == {"status": "completed", "run_id": run_id, "fence": 1}
    assert cli("worker-once") == {"status": "idle"}
    assert cli("history", "cli-example")[0]["state"] == "completed"
