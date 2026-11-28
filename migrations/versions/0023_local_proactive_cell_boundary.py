"""Fence local-only proactive application rows from tenant cells."""

from alembic import op

revision = "0023"
down_revision = "0022"

_LOCAL_TABLES = (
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


def upgrade():
    for table in _LOCAL_TABLES:
        op.execute(f"""
            ALTER TABLE execution.{table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE execution.{table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY p10a_local_execution_only ON execution.{table}
                TO datapilot_owner, datapilot_web
                USING (execution.p10a_current_tenant() IS NULL)
                WITH CHECK (execution.p10a_current_tenant() IS NULL);
        """)


def downgrade():
    raise RuntimeError("Preserve the tenant boundary on local-only application tables")
