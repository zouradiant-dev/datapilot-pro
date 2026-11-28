"""Explicit administrative operations; never exposed as MCP tools."""

import os
from contextlib import contextmanager
from contextvars import ContextVar
from pathlib import Path

import sqlalchemy as sa
from alembic import command
from alembic.config import Config
from alembic.script import ScriptDirectory
from dotenv import load_dotenv
from psycopg import sql
from sqlalchemy.engine import make_url

from datapilot.db.schema import BUSINESS_TABLES

_role_urls = ContextVar("datapilot_role_urls", default=None)


@contextmanager
def bind_role_urls(urls):
    token = _role_urls.set(urls)
    try:
        yield
    finally:
        _role_urls.reset(token)


def management_url(role: str) -> str:
    bound = _role_urls.get()
    if bound is None:
        load_dotenv()
        value = os.environ.get(f"DATAPILOT_{role.upper()}_DATABASE_URL", "")
    else:
        if role not in bound:
            raise ValueError("The tenant cell does not grant this management role")
        value = bound[role]
    url = make_url(value)
    expected = {
        "owner": "datapilot_owner",
        "seed": "datapilot_seed",
        "ingest": "datapilot_ingest",
        "registry": "datapilot_registry",
        "runtime": "datapilot_runtime",
        "checkpoint_owner": "datapilot_checkpoint_owner",
        "rag_ingest": "datapilot_rag_ingest",
        "rag_reader": "datapilot_rag_reader",
        "web": "datapilot_web",
        "maintenance": "datapilot_maintenance",
    }.get(role)
    if url.drivername != "postgresql+psycopg" or (expected and url.username != expected):
        raise ValueError("Use the designated PostgreSQL role")
    return value


def initialize() -> None:
    """Idempotently establish database roles, schemas and pgvector with admin credentials."""
    url = management_url("admin")
    engine = sa.create_engine(url, hide_parameters=True, connect_args={"connect_timeout": 5})
    try:
        with engine.begin() as conn:
            version = int(conn.exec_driver_sql("SHOW server_version_num").scalar_one())
            if version // 10000 != 17:
                raise ValueError("PostgreSQL 17 is required")
            raw = conn.connection.driver_connection
            with raw.cursor() as cursor:
                suffixes = (
                    "owner",
                    "seed",
                    "reader",
                    "ingest",
                    "upload_reader",
                    "registry",
                    "runtime",
                    "checkpoint_owner",
                    "rag_ingest",
                    "rag_reader",
                    "web",
                    "maintenance",
                )
                passwords = [
                    os.environ.get(f"DATAPILOT_{s.upper()}_PASSWORD", "") for s in suffixes
                ]
                if len(set(passwords)) != len(suffixes):
                    raise ValueError("Database identities require distinct passwords")
                for suffix in suffixes:
                    role = "datapilot_" + suffix
                    password = os.environ.get(f"DATAPILOT_{suffix.upper()}_PASSWORD", "")
                    if not password or password.startswith("CHANGE_ME"):
                        raise ValueError("Set distinct non-placeholder role passwords")
                    cursor.execute("SELECT 1 FROM pg_roles WHERE rolname=%s", (role,))
                    if not cursor.fetchone():
                        cursor.execute(sql.SQL("CREATE ROLE {} LOGIN").format(sql.Identifier(role)))
                    cursor.execute(
                        sql.SQL(
                            "ALTER ROLE {} PASSWORD {} NOSUPERUSER NOCREATEDB NOCREATEROLE "
                            "NOREPLICATION NOBYPASSRLS NOINHERIT"
                        ).format(sql.Identifier(role), sql.Literal(password))
                    )
                db = make_url(url).database
                cursor.execute(
                    sql.SQL("REVOKE ALL ON DATABASE {} FROM PUBLIC").format(sql.Identifier(db))
                )
                cursor.execute(
                    sql.SQL(
                        "GRANT CONNECT ON DATABASE {} "
                        "TO datapilot_owner,datapilot_seed,datapilot_reader,"
                        "datapilot_ingest,datapilot_upload_reader,datapilot_registry,"
                        "datapilot_runtime,datapilot_checkpoint_owner,"
                        "datapilot_rag_ingest,datapilot_rag_reader,"
                        "datapilot_web,datapilot_maintenance"
                    ).format(sql.Identifier(db))
                )
            conn.exec_driver_sql("REVOKE CREATE ON SCHEMA public FROM PUBLIC")
            conn.exec_driver_sql("CREATE EXTENSION IF NOT EXISTS vector WITH SCHEMA public")
            conn.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS saas AUTHORIZATION datapilot_owner")
            conn.exec_driver_sql("CREATE SCHEMA IF NOT EXISTS rag AUTHORIZATION datapilot_owner")
            conn.exec_driver_sql("REVOKE ALL ON SCHEMA rag FROM PUBLIC")
            conn.exec_driver_sql(
                "ALTER ROLE datapilot_rag_reader SET default_transaction_read_only=on"
            )
            conn.exec_driver_sql("ALTER ROLE datapilot_rag_reader SET statement_timeout='2s'")
            conn.exec_driver_sql("ALTER ROLE datapilot_rag_reader SET lock_timeout='500ms'")
            conn.exec_driver_sql(
                "ALTER ROLE datapilot_rag_reader SET search_path=pg_catalog,public"
            )
            conn.exec_driver_sql(
                "CREATE SCHEMA IF NOT EXISTS catalog AUTHORIZATION datapilot_owner"
            )
            conn.exec_driver_sql(
                "CREATE SCHEMA IF NOT EXISTS uploads AUTHORIZATION datapilot_ingest"
            )
            conn.exec_driver_sql("REVOKE ALL ON SCHEMA catalog,uploads FROM PUBLIC")
            conn.exec_driver_sql(
                "CREATE SCHEMA IF NOT EXISTS execution AUTHORIZATION datapilot_owner"
            )
            conn.exec_driver_sql(
                "CREATE SCHEMA IF NOT EXISTS monitoring AUTHORIZATION datapilot_owner"
            )
            conn.exec_driver_sql("REVOKE ALL ON SCHEMA monitoring FROM PUBLIC")
            conn.exec_driver_sql(
                "CREATE SCHEMA IF NOT EXISTS checkpoints AUTHORIZATION datapilot_checkpoint_owner"
            )
            conn.exec_driver_sql("REVOKE ALL ON SCHEMA execution,checkpoints FROM PUBLIC")
            conn.exec_driver_sql("GRANT USAGE ON SCHEMA execution,checkpoints TO datapilot_runtime")
            conn.exec_driver_sql("GRANT USAGE ON SCHEMA execution TO datapilot_web")
            conn.exec_driver_sql(
                "GRANT USAGE ON SCHEMA execution,checkpoints TO datapilot_maintenance"
            )
            for role in ("datapilot_web", "datapilot_maintenance"):
                conn.exec_driver_sql(f"ALTER ROLE {role} SET search_path=pg_catalog")
                conn.exec_driver_sql(f"ALTER ROLE {role} SET statement_timeout='10s'")
                conn.exec_driver_sql(f"ALTER ROLE {role} SET lock_timeout='2s'")
            conn.exec_driver_sql(
                "ALTER ROLE datapilot_checkpoint_owner SET search_path=checkpoints,pg_catalog"
            )
            conn.exec_driver_sql(
                "ALTER ROLE datapilot_runtime SET search_path=checkpoints,pg_catalog"
            )
            conn.exec_driver_sql("ALTER ROLE datapilot_runtime SET statement_timeout='10s'")
            conn.exec_driver_sql("ALTER ROLE datapilot_runtime SET lock_timeout='3s'")
            conn.exec_driver_sql("GRANT USAGE ON SCHEMA catalog TO datapilot_registry")
            conn.exec_driver_sql("ALTER ROLE datapilot_registry SET search_path=pg_catalog")
            conn.exec_driver_sql("ALTER ROLE datapilot_registry SET statement_timeout='5s'")
            conn.exec_driver_sql("ALTER ROLE datapilot_registry SET lock_timeout='2s'")
            conn.exec_driver_sql("ALTER ROLE datapilot_reader SET default_transaction_read_only=on")
            conn.exec_driver_sql("ALTER ROLE datapilot_reader SET statement_timeout='2s'")
            conn.exec_driver_sql("ALTER ROLE datapilot_reader SET lock_timeout='1s'")
            conn.exec_driver_sql("ALTER ROLE datapilot_reader SET search_path=pg_catalog,saas")
            conn.exec_driver_sql("GRANT USAGE ON SCHEMA saas TO datapilot_reader,datapilot_seed")
            conn.exec_driver_sql(
                "GRANT USAGE ON SCHEMA catalog TO datapilot_ingest,datapilot_upload_reader"
            )
            conn.exec_driver_sql("GRANT USAGE ON SCHEMA uploads TO datapilot_upload_reader")
            conn.exec_driver_sql(
                "ALTER ROLE datapilot_ingest SET default_transaction_read_only=off"
            )
            conn.exec_driver_sql("ALTER ROLE datapilot_ingest SET statement_timeout='30s'")
            conn.exec_driver_sql("ALTER ROLE datapilot_ingest SET lock_timeout='5s'")
            conn.exec_driver_sql("ALTER ROLE datapilot_ingest SET search_path=pg_catalog,uploads")
            conn.exec_driver_sql(
                "ALTER ROLE datapilot_upload_reader SET default_transaction_read_only=on"
            )
            conn.exec_driver_sql("ALTER ROLE datapilot_upload_reader SET statement_timeout='2s'")
            conn.exec_driver_sql("ALTER ROLE datapilot_upload_reader SET lock_timeout='1s'")
            conn.exec_driver_sql(
                "ALTER ROLE datapilot_upload_reader SET search_path=pg_catalog,uploads"
            )
    finally:
        engine.dispose()


def migrate() -> None:
    command.upgrade(migration_config(), "head")


def migration_config() -> Config:
    return Config(str(Path(__file__).resolve().parents[3] / "alembic.ini"))


def migration_head() -> str:
    return ScriptDirectory.from_config(migration_config()).get_current_head()


def grant_business_access() -> None:
    engine = sa.create_engine(management_url("owner"), hide_parameters=True)
    try:
        with engine.begin() as conn:
            for table in BUSINESS_TABLES:
                conn.exec_driver_sql(f"GRANT SELECT ON saas.{table} TO datapilot_reader")
                conn.exec_driver_sql(f"GRANT SELECT,INSERT ON saas.{table} TO datapilot_seed")
            conn.exec_driver_sql("GRANT SELECT,INSERT ON saas.seed_runs TO datapilot_seed")
            # Metadata-only health checks; never exposed by the SQL table whitelist.
            conn.exec_driver_sql("GRANT SELECT ON saas.alembic_version TO datapilot_reader")
            for table in ("datasets", "versions", "tables", "columns"):
                conn.exec_driver_sql(f"GRANT SELECT ON catalog.{table} TO datapilot_upload_reader")
                conn.exec_driver_sql(f"GRANT SELECT,INSERT ON catalog.{table} TO datapilot_ingest")
                conn.exec_driver_sql(f"GRANT SELECT ON catalog.{table} TO datapilot_registry")
            conn.exec_driver_sql(
                "GRANT UPDATE ON catalog.datasets,catalog.versions TO datapilot_ingest"
            )
            for table in ("semantic_versions", "metric_versions", "evidence", "verification_runs"):
                conn.exec_driver_sql(
                    f"GRANT SELECT,INSERT ON catalog.{table} TO datapilot_registry"
                )
                conn.exec_driver_sql(f"GRANT SELECT ON catalog.{table} TO datapilot_upload_reader")
    finally:
        engine.dispose()
