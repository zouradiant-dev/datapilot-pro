"""Persist scoped health windows and signed no-execution outcomes."""

from alembic import op

revision = "0011"
down_revision = "0010"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE execution.calls
        DROP CONSTRAINT calls_status_check,
        ADD CONSTRAINT calls_status_check CHECK (
            status IN ('issued','complete','uncertain') OR
            (status = 'rejected' AND kind = 'model' AND model_route IS NOT NULL)
        )
    """)
    op.execute("""
        CREATE TABLE execution.provider_health (
            health_key TEXT PRIMARY KEY CHECK (health_key ~ '^[a-f0-9]{64}$'),
            state JSONB NOT NULL CHECK (
                jsonb_typeof(state) = 'object' AND octet_length(state::text) <= 65536
            )
        )
    """)
    op.execute("GRANT SELECT,INSERT,UPDATE ON execution.provider_health TO datapilot_runtime")


def downgrade():
    raise RuntimeError(
        "Provider attempts and health history require an explicit retention decision"
    )
