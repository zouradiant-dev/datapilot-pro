"""TEN-02 against distinct PostgreSQL cells and actual application credentials."""

from uuid import uuid4

import pytest
import sqlalchemy as sa
from p10a_fixtures import p10a_cells as p10a_cells
from sqlalchemy.engine import make_url
from sqlalchemy.exc import DBAPIError, OperationalError

from datapilot.db.tenant_cell import assert_cell, assert_cell_connection, bind_cell

pytestmark = [pytest.mark.integration, pytest.mark.p10a]


def _sql_error(engine, query, parameters, expected):
    with pytest.raises(DBAPIError) as failure, engine.begin() as conn:
        conn.execute(sa.text(query), parameters)
    assert failure.value.orig.sqlstate == expected


def _new_run(engine, run_id):
    with engine.begin() as conn:
        conn.execute(
            sa.text("""
            INSERT INTO execution.web_runs
                (run_id, owner, payload, payload_hash, action, expires_at)
            VALUES (:run,'local-owner','{}','fixture','create',now()+interval '1 hour')
        """),
            {"run": run_id},
        )


def test_ten02_pg_cell_rls_and_pool(p10a_cells):
    alpha, beta = p10a_cells["alpha"], p10a_cells["beta"]
    subject, session, beta_run, alpha_run = (str(uuid4()) for _ in range(4))
    for cell, role in ((alpha, "analyst"), (beta, "reviewer")):
        assert_cell(cell.url("web"), cell.tenant_id)
        bind_cell(cell.url("owner"), cell.tenant_id)
        with cell.engine("owner") as engine, engine.begin() as conn:
            conn.execute(
                sa.text("INSERT INTO execution.p10a_memberships(subject,role) VALUES (:s,:r)"),
                {"s": subject, "r": role},
            )
    with pytest.raises(ValueError, match="cannot be rebound"):
        bind_cell(alpha.url("owner"), beta.tenant_id)
    with pytest.raises(ValueError, match="not bound"):
        assert_cell(alpha.url("web"), beta.tenant_id)
    for source, target in ((alpha, beta), (beta, alpha)):
        target_url = make_url(target.url("web"))
        crossed = make_url(source.url("web")).set(
            host=target_url.host, port=target_url.port, database=target_url.database
        )
        engine = sa.create_engine(
            crossed, hide_parameters=True, connect_args={"connect_timeout": 5}
        )
        try:
            with pytest.raises(OperationalError), engine.connect():
                pytest.fail("Other-cell credentials were accepted")
        finally:
            engine.dispose()

    with beta.engine("web") as engine:
        _new_run(engine, beta_run)
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sa.text("SELECT role FROM execution.p10a_memberships WHERE subject=:s"),
                    {"s": subject},
                ).scalar_one()
                == "reviewer"
            )
    engine = sa.create_engine(alpha.url("web"), hide_parameters=True, pool_size=1, max_overflow=0)
    try:
        with engine.begin() as conn:
            pid = conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one()
            assert (
                conn.exec_driver_sql("""
                SELECT NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb
                    OR rolreplication OR rolinherit)
                FROM pg_roles WHERE rolname=session_user
            """).scalar_one()
                is True
            )
            assert (
                conn.exec_driver_sql("""
                SELECT NOT EXISTS(
                    SELECT 1 FROM pg_auth_members WHERE member=(
                        SELECT oid FROM pg_roles WHERE rolname=session_user
                    )
                )
            """).scalar_one()
                is True
            )
            assert (
                conn.exec_driver_sql("""
                SELECT relrowsecurity AND relforcerowsecurity
                    AND relowner<>(SELECT oid FROM pg_roles WHERE rolname=session_user)
                FROM pg_class WHERE oid='execution.web_sessions'::regclass
            """).scalar_one()
                is True
            )
            assert (
                conn.exec_driver_sql("""
                SELECT EXISTS(SELECT 1 FROM pg_constraint
                    WHERE conrelid='execution.p10a_run_authority'::regclass
                    AND confrelid='execution.web_runs'::regclass AND contype='f'
                    AND cardinality(conkey)=2)
            """).scalar_one()
                is True
            )
            conn.execute(
                sa.text("SELECT set_config('p10a.tenant_id', :forged, true)"),
                {"forged": beta.tenant_id},
            )
            assert_cell_connection(conn, alpha.tenant_id)
            assert (
                conn.execute(
                    sa.text("SELECT role FROM execution.p10a_memberships WHERE subject=:s"),
                    {"s": subject},
                ).scalar_one()
                == "analyst"
            )
            conn.execute(
                sa.text("""
                INSERT INTO execution.web_sessions(session_hash,owner,csrf_hash,expires_at)
                VALUES (:id,'local-owner','fixture',now()+interval '1 hour')
            """),
                {"id": session},
            )

        with engine.connect() as conn:
            assert conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one() == pid
            assert conn.exec_driver_sql(
                "SELECT current_setting('p10a.tenant_id',true)"
            ).scalar_one() in (None, "")
            conn.exec_driver_sql("SET LOCAL p10a.tenant_id='rolled-back'")
            conn.rollback()
        with engine.begin() as conn:
            assert conn.exec_driver_sql("SELECT pg_backend_pid()").scalar_one() == pid
            assert conn.exec_driver_sql(
                "SELECT current_setting('p10a.tenant_id',true)"
            ).scalar_one() in (None, "")
            assert (
                conn.execute(
                    sa.text(
                        "SELECT tenant_id::text FROM execution.web_sessions WHERE session_hash=:id"
                    ),
                    {"id": session},
                ).scalar_one()
                == alpha.tenant_id
            )

        _sql_error(engine, "SET ROLE datapilot_owner", {}, "42501")
        _sql_error(
            engine,
            "UPDATE execution.p10a_memberships SET active=false,epoch=epoch+1 WHERE subject=:s",
            {"s": subject},
            "42501",
        )
        _sql_error(
            engine,
            "UPDATE execution.web_sessions SET tenant_id=CAST(:tenant AS uuid) "
            "WHERE session_hash=:id",
            {"tenant": beta.tenant_id, "id": session},
            "42501",
        )
        _sql_error(
            engine,
            "INSERT INTO execution.web_sessions(session_hash,owner,csrf_hash,expires_at,tenant_id) "
            "VALUES (:id,'local-owner','fixture',now()+interval '1 hour',CAST(:tenant AS uuid))",
            {"tenant": beta.tenant_id, "id": str(uuid4())},
            "42501",
        )
        _sql_error(
            engine,
            "DELETE FROM execution.web_sessions WHERE session_hash=:id",
            {"id": session},
            "42501",
        )
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sa.text("SELECT count(*) FROM execution.web_runs WHERE run_id=:run"),
                    {"run": beta_run},
                ).scalar_one()
                == 0
            )
        _sql_error(
            engine,
            "INSERT INTO execution.p10a_run_authority(run_id,subject,epoch) VALUES (:run,:s,1)",
            {"run": beta_run, "s": subject},
            "23503",
        )
        _new_run(engine, alpha_run)
        with engine.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO execution.p10a_run_authority(run_id,subject,epoch) "
                    "VALUES (:run,:s,1)"
                ),
                {"run": alpha_run, "s": subject},
            )
        with alpha.engine("maintenance") as maintenance, maintenance.begin() as conn:
            assert (
                conn.execute(
                    sa.text("DELETE FROM execution.web_runs WHERE run_id=:run"), {"run": beta_run}
                ).rowcount
                == 0
            )
            assert (
                conn.execute(
                    sa.text("DELETE FROM execution.web_runs WHERE run_id=:run"), {"run": alpha_run}
                ).rowcount
                == 1
            )
        with engine.begin() as conn:
            assert (
                conn.execute(
                    sa.text("SELECT count(*) FROM execution.p10a_run_authority WHERE run_id=:run"),
                    {"run": alpha_run},
                ).scalar_one()
                == 0
            )
    finally:
        engine.dispose()


def test_ten02_membership_lock_and_epoch(p10a_cells):
    alpha = p10a_cells["alpha"]
    subject = str(uuid4())
    with alpha.engine("owner") as owner, alpha.engine("web") as web:
        with owner.begin() as conn:
            conn.execute(
                sa.text(
                    "INSERT INTO execution.p10a_memberships(subject,role) VALUES (:s,'reviewer')"
                ),
                {"s": subject},
            )
        update = sa.text(
            "UPDATE execution.p10a_memberships SET active=false,epoch=epoch+1 WHERE subject=:s"
        )
        with web.begin() as conn:
            assert conn.execute(
                sa.text("SELECT role,epoch FROM execution.p10a_member(:s,1)"), {"s": subject}
            ).one() == ("reviewer", 1)
            with pytest.raises(DBAPIError) as failure, owner.begin() as mutation:
                mutation.exec_driver_sql("SET LOCAL lock_timeout='100ms'")
                mutation.execute(update, {"s": subject})
            assert failure.value.orig.sqlstate == "55P03"
        _sql_error(
            owner,
            "UPDATE execution.p10a_memberships SET active=false WHERE subject=:s",
            {"s": subject},
            "23514",
        )
        with owner.begin() as conn:
            assert conn.execute(update, {"s": subject}).rowcount == 1
        with web.begin() as conn:
            assert (
                conn.execute(
                    sa.text("SELECT role,epoch FROM execution.p10a_member(:s,1)"), {"s": subject}
                ).one_or_none()
                is None
            )
