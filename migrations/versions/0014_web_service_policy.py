"""Local capacity timestamps on the existing Web outbox."""

from alembic import op

revision = "0014"
down_revision = "0013"


def upgrade():
    op.execute("""
        ALTER TABLE execution.web_runs
          ADD COLUMN service_enqueued_at TIMESTAMPTZ,
          ADD COLUMN service_queue_deadline TIMESTAMPTZ,
          ADD COLUMN service_started_at TIMESTAMPTZ,
          ADD COLUMN service_queue_ms BIGINT NOT NULL DEFAULT 0,
          ADD COLUMN service_processing_ms BIGINT NOT NULL DEFAULT 0;
        CREATE INDEX web_runs_service_pending_idx
          ON execution.web_runs (owner, service_enqueued_at)
          WHERE command_seq > processed_seq AND service_enqueued_at IS NOT NULL;
    """)


def downgrade():
    raise RuntimeError("Preserve Web outbox policy history before reverting migration")
