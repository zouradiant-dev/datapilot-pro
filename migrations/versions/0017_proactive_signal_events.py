"""Append-only, local host-owned P13 signal candidates."""

from alembic import op

revision = "0017"
down_revision = "0016"


def upgrade():
    op.execute("""
        CREATE TABLE execution.p13_signal_events (
            owner varchar(64) NOT NULL,
            signal_id varchar(64) NOT NULL CHECK (signal_id ~ '^[a-f0-9]{64}$'),
            body jsonb NOT NULL,
            body_sha256 varchar(64) NOT NULL CHECK (body_sha256 ~ '^[a-f0-9]{64}$'),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (owner,signal_id)
        );
        REVOKE ALL ON execution.p13_signal_events FROM PUBLIC;
        GRANT SELECT,INSERT ON execution.p13_signal_events TO datapilot_web;
    """)


def downgrade():
    raise RuntimeError("Preserve existing signal evidence before rollback")
