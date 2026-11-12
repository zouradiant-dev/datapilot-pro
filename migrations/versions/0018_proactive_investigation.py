"""Permanent dispatch identity; investigation state stays in P5B."""

from alembic import op

revision = "0018"
down_revision = "0017"


def upgrade():
    op.execute("""
        CREATE TABLE execution.p14_investigations (
            owner varchar(64) NOT NULL,
            signal_id varchar(64) NOT NULL,
            run_id uuid NOT NULL UNIQUE,
            binding_sha256 varchar(64) NOT NULL CHECK (binding_sha256 ~ '^[a-f0-9]{64}$'),
            runtime_sha256 varchar(64) NOT NULL CHECK (runtime_sha256 ~ '^[a-f0-9]{64}$'),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (owner, signal_id),
            FOREIGN KEY (owner, signal_id)
                REFERENCES execution.p13_signal_events(owner, signal_id)
        );
        REVOKE ALL ON execution.p14_investigations FROM PUBLIC;
        GRANT SELECT,INSERT ON execution.p14_investigations TO datapilot_web;
    """)


def downgrade():
    raise RuntimeError("Keep permanent dispatch bindings to prevent duplicate model calls")
