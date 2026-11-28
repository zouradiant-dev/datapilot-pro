"""Explicit activation of a fresh single-tenant PostgreSQL cell."""

from hashlib import sha256
from uuid import UUID

import sqlalchemy as sa
from psycopg import sql
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

_TABLES = {
    "saas": (
        "customers",
        "subscriptions",
        "invoices",
        "usage_events",
        "customer_feedback",
        "seed_runs",
    ),
    "catalog": (
        "datasets",
        "versions",
        "tables",
        "columns",
        "semantic_versions",
        "metric_versions",
        "evidence",
        "verification_runs",
    ),
    "rag": ("document_chunks", "corpora", "sources", "indexes", "chunks", "chunks_1024"),
    "execution": (
        "runs",
        "ledger",
        "calls",
        "artifacts",
        "events",
        "web_sessions",
        "web_uploads",
        "web_datasets",
        "web_corpora",
        "web_runs",
        "web_requests",
        "retention_holds",
        "retention_audit",
        "web_conversations",
        "web_messages",
        "web_smoke_admissions",
        "provider_health",
        "web_metric_cache",
        "p10a_memberships",
        "p10a_session_authority",
        "p10a_conversation_authority",
        "p10a_run_authority",
        "p10a_command_authority",
    ),
}
_PROTECTED = tuple((schema, table) for schema, tables in _TABLES.items() for table in tables)
_EXEMPT = {("saas", "alembic_version"), ("execution", "p10a_cell")}
_CELL_SCOPED_TABLES = {
    ("execution", "web_conversation_profiles"),
    ("execution", "dataset_publications"),
    ("execution", "web_revenue_revisions"),
    ("execution", "web_billing_templates"),
}
_LOCAL_EXECUTION_TABLES = {
    ("execution", table)
    for table in (
        "p13_signal_events",
        "p14_investigations",
        "p15_action_proposals",
        "p15_approval_records",
        "p15_delivery_audit",
        "p15_delivery_control",
        "p15_inbox",
        "p15_outbox",
        "p15_preferences",
    )
}
_DELIVERY_CONTROL = ("execution", "p15_delivery_control")
_ROLES = (
    "datapilot_seed",
    "datapilot_reader",
    "datapilot_ingest",
    "datapilot_upload_reader",
    "datapilot_registry",
    "datapilot_runtime",
    "datapilot_rag_ingest",
    "datapilot_rag_reader",
    "datapilot_web",
    "datapilot_maintenance",
)


def _tenant_id(value):
    try:
        tenant = UUID(value)
    except (AttributeError, TypeError, ValueError):
        raise ValueError("Use a canonical nonzero tenant UUID") from None
    if str(tenant) != value or not tenant.int:
        raise ValueError("Use a canonical nonzero tenant UUID")
    return tenant


def _layout(conn, *, activated):
    rows = conn.exec_driver_sql("""
        SELECT n.nspname AS schema, c.relname AS name, c.relrowsecurity AS enabled,
               c.relforcerowsecurity AS forced, count(p.oid) AS policies,
               bool_or(p.polname='p10a_cell_boundary' AND p.polcmd='*'
                    AND p.polqual IS NOT NULL AND p.polwithcheck IS NOT NULL) AS boundary,
               bool_or(p.polname=(CASE c.relname
                    WHEN 'web_conversation_profiles' THEN 'web_profile_cell'
                    WHEN 'dataset_publications' THEN 'dataset_publication_cell'
                    WHEN 'web_revenue_revisions' THEN 'web_revenue_revision_cell'
                    WHEN 'web_billing_templates' THEN 'web_billing_templates_cell'
                    END) AND p.polcmd='*'
                    AND p.polqual IS NOT NULL AND p.polwithcheck IS NOT NULL) AS own_boundary,
               bool_or(p.polname='p10a_local_execution_only' AND p.polcmd='*'
                    AND replace(pg_get_expr(p.polqual,p.polrelid),'execution.','')
                        = '(p10a_current_tenant() IS NULL)'
                    AND replace(pg_get_expr(p.polwithcheck,p.polrelid),'execution.','')
                        = '(p10a_current_tenant() IS NULL)') AS local_boundary
        FROM pg_catalog.pg_class c
        JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
        LEFT JOIN pg_catalog.pg_policy p ON p.polrelid=c.oid
        WHERE n.nspname IN ('saas','catalog','rag','execution')
            AND c.relkind IN ('r','p')
        GROUP BY c.oid,n.nspname,c.relname,c.relrowsecurity,c.relforcerowsecurity
    """).mappings()
    actual = {(row["schema"], row["name"]): row for row in rows}
    guarded_tables = tuple(sorted(actual.keys() & (_CELL_SCOPED_TABLES | _LOCAL_EXECUTION_TABLES)))
    for key in guarded_tables:
        row = actual.pop(key)
        boundary = "local_boundary" if key in _LOCAL_EXECUTION_TABLES else "own_boundary"
        if not (row["enabled"] and row["forced"] and row[boundary] and row["policies"] == 1):
            raise ValueError("Application row policy is missing or changed")
    if actual.keys() - _EXEMPT != set(_PROTECTED):
        raise ValueError("Review unexpected tenant-cell tables before activation")
    if activated and any(
        not (actual[key]["enabled"] and actual[key]["forced"] and actual[key]["boundary"])
        or actual[key]["policies"] != 1
        for key in _PROTECTED
    ):
        raise ValueError("Tenant-cell row policy is missing or changed")
    return guarded_tables


def _fields(columns):
    return sql.SQL(", ").join(map(sql.Identifier, ("tenant_id", *columns)))


def _constraint_name(kind, *identity):
    key = sha256(repr(identity).encode()).hexdigest()[:20]
    return sql.Identifier(f"p10a_{kind}_{key}")


def _add_tenant_references(conn, cursor):
    inspector = sa.inspect(conn)
    unique_targets = set()
    for schema, table in _PROTECTED:
        for key in inspector.get_foreign_keys(
            table, schema=schema, postgresql_ignore_search_path=True
        ):
            referenced = (key["referred_schema"], key["referred_table"])
            if referenced not in _PROTECTED:
                raise ValueError(
                    "Tenant-cell foreign key points outside protected application tables"
                )
            fields = tuple(key["referred_columns"])
            target_key = (*referenced, *fields)
            if target_key not in unique_targets:
                cursor.execute(
                    sql.SQL("ALTER TABLE {} ADD CONSTRAINT {} UNIQUE ({})").format(
                        sql.Identifier(*referenced),
                        _constraint_name("unique", target_key),
                        _fields(fields),
                    )
                )
                unique_targets.add(target_key)
            options = key["options"]
            # Current migrations use simple references, cascades, and one deferred version pin.
            if options.keys() - {"ondelete", "deferrable", "initially"}:
                raise ValueError("Review foreign key options before tenant activation")
            if options.get("ondelete") not in (None, "CASCADE") or options.get("initially") not in (
                None,
                "DEFERRED",
                "IMMEDIATE",
            ):
                raise ValueError("Review foreign key options before tenant activation")
            cascade = sql.SQL(" ON DELETE CASCADE") if options.get("ondelete") else sql.SQL("")
            defer = sql.SQL(" DEFERRABLE") if options.get("deferrable") else sql.SQL("")
            if options.get("initially") == "DEFERRED":
                defer += sql.SQL(" INITIALLY DEFERRED")
            cursor.execute(
                sql.SQL(
                    "ALTER TABLE {} ADD CONSTRAINT {} FOREIGN KEY ({}) REFERENCES {} ({}){}{}"
                ).format(
                    sql.Identifier(schema, table),
                    _constraint_name("reference", schema, table, key["name"]),
                    _fields(key["constrained_columns"]),
                    sql.Identifier(*referenced),
                    _fields(fields),
                    cascade,
                    defer,
                )
            )


def bind_cell(owner_url, tenant_id):
    """Bind empty migrated storage without adopting any preexisting application rows."""
    tenant = _tenant_id(tenant_id)
    url = make_url(owner_url)
    if url.drivername != "postgresql+psycopg" or url.username != "datapilot_owner":
        raise ValueError("Use the designated PostgreSQL owner to bind a fresh cell")
    engine = sa.create_engine(url, hide_parameters=True, connect_args={"connect_timeout": 5})
    try:
        with engine.begin() as conn:
            if (
                conn.exec_driver_sql(
                    "SELECT session_user = 'datapilot_owner' AND current_user = session_user"
                ).scalar_one()
                is not True
            ):
                raise ValueError("Use the designated PostgreSQL owner to bind a fresh cell")
            conn.exec_driver_sql("LOCK TABLE execution.p10a_cell IN ACCESS EXCLUSIVE MODE")
            existing = conn.exec_driver_sql(
                "SELECT tenant_id FROM execution.p10a_cell"
            ).scalar_one_or_none()
            if existing is not None:
                if existing != tenant:
                    raise ValueError("A tenant cell cannot be rebound")
                _layout(conn, activated=True)
                return
            initial_tables = (*_PROTECTED, *_layout(conn, activated=False))
            raw = conn.connection.driver_connection
            with raw.cursor() as cursor:
                cursor.execute(
                    sql.SQL("LOCK TABLE {} IN ACCESS EXCLUSIVE MODE").format(
                        sql.SQL(", ").join(sql.Identifier(*item) for item in initial_tables)
                    )
                )
                cursor.execute("""
                    SELECT 1 FROM pg_catalog.pg_class c
                    JOIN pg_catalog.pg_namespace n ON n.oid=c.relnamespace
                    WHERE n.nspname IN ('uploads','checkpoints') AND c.relkind IN ('r','p')
                    LIMIT 1
                """)
                if cursor.fetchone():
                    raise ValueError("Bind a fresh cell before uploads or Saver initialization")
                for item in initial_tables:
                    if item == _DELIVERY_CONTROL:
                        cursor.execute(
                            "SELECT singleton,enabled,generation "
                            "FROM execution.p15_delivery_control"
                        )
                        if cursor.fetchall() not in ([], [(True, False, 1)]):
                            raise ValueError("Bind a fresh cell before configuring local delivery")
                        continue
                    cursor.execute(
                        sql.SQL("SELECT 1 FROM {} LIMIT 1").format(sql.Identifier(*item))
                    )
                    if cursor.fetchone():
                        raise ValueError("Bind a fresh cell without existing application rows")
                cursor.execute("INSERT INTO execution.p10a_cell (tenant_id) VALUES (%s)", (tenant,))
                cursor.execute(
                    sql.SQL("GRANT USAGE ON SCHEMA execution TO {}").format(
                        sql.SQL(", ").join(map(sql.Identifier, _ROLES))
                    )
                )
                for item in _PROTECTED:
                    table = sql.Identifier(*item)
                    cursor.execute(
                        sql.SQL(
                            "ALTER TABLE {} ADD COLUMN tenant_id UUID NOT NULL "
                            "DEFAULT execution.p10a_current_tenant(), "
                            "ADD CONSTRAINT p10a_bound_tenant CHECK (tenant_id = {})"
                        ).format(table, sql.Literal(tenant))
                    )
                _add_tenant_references(conn, cursor)
                for item in _PROTECTED:
                    table = sql.Identifier(*item)
                    cursor.execute(
                        sql.SQL("ALTER TABLE {} ENABLE ROW LEVEL SECURITY").format(table)
                    )
                    cursor.execute(sql.SQL("ALTER TABLE {} FORCE ROW LEVEL SECURITY").format(table))
                    cursor.execute(
                        sql.SQL(
                            "CREATE POLICY p10a_cell_boundary ON {} "
                            "USING (tenant_id = (SELECT execution.p10a_current_tenant())) "
                            "WITH CHECK (tenant_id = (SELECT execution.p10a_current_tenant()))"
                        ).format(table)
                    )
            _layout(conn, activated=True)
    finally:
        engine.dispose()


def assert_cell_connection(conn, tenant_id):
    """Check the tenant on the actual database session, independent of request input."""
    tenant = _tenant_id(tenant_id)
    actual = conn.exec_driver_sql("SELECT execution.p10a_current_tenant()").scalar_one_or_none()
    if actual != tenant:
        raise ValueError("Database session is not bound to this tenant cell")


def assert_cell(role_url, tenant_id):
    """Verify a configured application role against the cell and its RLS layout."""
    engine = sa.create_engine(role_url, hide_parameters=True, connect_args={"connect_timeout": 5})
    try:
        with engine.connect() as conn:
            assert_cell_connection(conn, tenant_id)
            _layout(conn, activated=True)
    except SQLAlchemyError:
        raise ValueError("Could not verify the tenant cell") from None
    finally:
        engine.dispose()
