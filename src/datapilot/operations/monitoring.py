"""Local P12 operator and worker CLI. PostgreSQL owns every transition."""

import argparse
import json
import os
from contextlib import contextmanager

import sqlalchemy as sa
from psycopg import sql
from sqlalchemy.engine import make_url

from datapilot.db.management import management_url

OPERATOR = "datapilot_monitor_operator"
WORKER = "datapilot_monitor_worker"
ROUTINES = {
    OPERATOR: (
        "set_policy(text,integer,boolean,integer,integer)",
        "set_stopped(boolean)",
        "event(text,integer,text)",
        "tick()",
        "cancel(uuid)",
        "policies_view()",
        "history(text)",
    ),
    WORKER: ("claim()", "finish(uuid,integer,uuid)"),
}
PROTECTED_SCHEMAS = ("saas", "rag", "catalog", "uploads", "execution", "checkpoints")


@contextmanager
def engine_for(url):
    engine = sa.create_engine(
        url, hide_parameters=True, poolclass=sa.pool.NullPool, connect_args={"connect_timeout": 5}
    )
    try:
        yield engine
    finally:
        engine.dispose()


def provision():
    passwords = {role: os.environ.get(f"{role.upper()}_PASSWORD", "") for role in ROUTINES}
    if len(set(passwords.values())) != len(ROUTINES) or any(
        len(password) < 16 or password.startswith("CHANGE_ME") for password in passwords.values()
    ):
        raise ValueError("Supply separate monitoring role passwords")
    with engine_for(management_url("admin")) as engine, engine.begin() as conn:
        raw = conn.connection.driver_connection
        if not raw.execute("SELECT to_regprocedure('monitoring.claim()') IS NOT NULL").fetchone()[
            0
        ]:
            raise ValueError("Apply Alembic 0016 before provisioning")
        for role, routines in ROUTINES.items():
            identifier = sql.Identifier(role)
            flags = raw.execute(
                "SELECT rolcanlogin,rolsuper,rolcreatedb,rolcreaterole,rolreplication,"
                "rolbypassrls,rolinherit,EXISTS(SELECT 1 FROM pg_auth_members WHERE member=oid) "
                "FROM pg_roles WHERE rolname=%s",
                (role,),
            ).fetchone()
            if flags is None:
                raw.execute(
                    sql.SQL(
                        "CREATE ROLE {} LOGIN NOINHERIT NOSUPERUSER NOCREATEDB NOCREATEROLE "
                        "NOREPLICATION NOBYPASSRLS PASSWORD {}"
                    ).format(identifier, sql.Literal(passwords[role]))
                )
            elif flags != (True, False, False, False, False, False, False, False):
                raise ValueError("An existing monitoring role has incompatible privileges")
            if raw.execute(
                "SELECT EXISTS(SELECT 1 FROM unnest(%s::text[]) AS name "
                "WHERE has_schema_privilege(%s,name,'USAGE,CREATE')) "
                "OR has_database_privilege(%s,current_database(),'CREATE')",
                (list(PROTECTED_SCHEMAS), role, role),
            ).fetchone()[0]:
                raise ValueError("The monitoring role can access a protected schema")
            raw.execute(
                sql.SQL("REVOKE ALL ON ALL TABLES IN SCHEMA monitoring FROM {}").format(identifier)
            )
            raw.execute(
                sql.SQL("REVOKE ALL ON ALL FUNCTIONS IN SCHEMA monitoring FROM {}").format(
                    identifier
                )
            )
            raw.execute(sql.SQL("REVOKE ALL ON SCHEMA monitoring FROM {}").format(identifier))
            raw.execute(sql.SQL("ALTER ROLE {} SET search_path=pg_catalog").format(identifier))
            raw.execute(sql.SQL("ALTER ROLE {} SET statement_timeout='5s'").format(identifier))
            raw.execute(
                sql.SQL("GRANT CONNECT ON DATABASE {} TO {}").format(
                    sql.Identifier(engine.url.database), identifier
                )
            )
            raw.execute(sql.SQL("GRANT USAGE ON SCHEMA monitoring TO {}").format(identifier))
            raw.execute(
                sql.SQL("GRANT EXECUTE ON FUNCTION {} TO {}").format(
                    sql.SQL(", ").join(sql.SQL("monitoring." + routine) for routine in routines),
                    identifier,
                )
            )
    return {"status": "provisioned"}


def call(engine, statement, **values):
    with engine.begin() as conn:
        return conn.execute(sa.text(statement), values).scalar_one()


def work_once(engine):
    claim = call(engine, "SELECT monitoring.claim()")
    if claim is None:
        return {"status": "idle"}
    finished = call(
        engine,
        "SELECT monitoring.finish(CAST(:run_id AS uuid),:fence,CAST(:lease_token AS uuid))",
        run_id=claim["run_id"],
        fence=claim["fence"],
        lease_token=claim["lease_token"],
    )
    return {
        "status": "completed" if finished else "lease_lost",
        "run_id": claim["run_id"],
        "fence": claim["fence"],
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    sub = parser.add_subparsers(dest="action", required=True)
    for command in ("provision", "policies", "start", "stop", "tick", "worker-once"):
        sub.add_parser(command)
    policy = sub.add_parser("policy-set")
    policy.add_argument("policy_id")
    policy.add_argument("--expect", type=int, required=True)
    policy.add_argument("--enabled", action=argparse.BooleanOptionalAction, required=True)
    policy.add_argument("--period-seconds", type=int)
    policy.add_argument("--catch-up", type=int, default=1)
    event = sub.add_parser("event")
    event.add_argument("policy_id")
    event.add_argument("version", type=int)
    event.add_argument("event_id")
    sub.add_parser("history").add_argument("policy_id", nargs="?")
    sub.add_parser("cancel").add_argument("run_id")
    args = parser.parse_args()
    action = args.action
    try:
        if action == "provision":
            result = provision()
        else:
            role = WORKER if action == "worker-once" else OPERATOR
            url = make_url(os.environ.get(f"{role.upper()}_DATABASE_URL", ""))
            if url.username != role or url.drivername != "postgresql+psycopg":
                raise ValueError("Use the designated monitoring role")
            with engine_for(url) as engine:
                result = dispatch(engine, args)
    except (ValueError, sa.exc.SQLAlchemyError):
        parser.exit(2, "Monitoring request rejected or database unavailable. Check local setup.\n")
    print(json.dumps(result, ensure_ascii=False))


def dispatch(engine, args):
    match args.action:
        case "worker-once":
            return work_once(engine)
        case "policies":
            return call(engine, "SELECT monitoring.policies_view()")
        case "history":
            return call(engine, "SELECT monitoring.history(:policy)", policy=args.policy_id)
        case "start" | "stop":
            return call(engine, "SELECT monitoring.set_stopped(:stop)", stop=args.action == "stop")
        case "tick":
            return call(engine, "SELECT monitoring.tick()")
        case "policy-set":
            return call(
                engine,
                "SELECT monitoring.set_policy(:policy,:expected,:enabled,:period,:catch_up)",
                policy=args.policy_id,
                expected=args.expect,
                enabled=args.enabled,
                period=args.period_seconds,
                catch_up=args.catch_up,
            )
        case "event":
            return call(
                engine,
                "SELECT monitoring.event(:policy,:version,:event)",
                policy=args.policy_id,
                version=args.version,
                event=args.event_id,
            )
        case "cancel":
            return {
                "cancelled": call(
                    engine, "SELECT monitoring.cancel(CAST(:run AS uuid))", run=args.run_id
                )
            }
    raise ValueError("Unknown monitoring action")


if __name__ == "__main__":
    main()
