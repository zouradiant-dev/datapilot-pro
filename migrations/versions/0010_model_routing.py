"""Attach the optional P11A route to the existing atomic Journal attempt."""

from alembic import op

revision = "0010"
down_revision = "0009"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE execution.calls
        ADD COLUMN model_route JSONB,
        ADD COLUMN model_route_sha256 TEXT,
        ADD CONSTRAINT model_route_shape CHECK (
            (model_route IS NULL AND model_route_sha256 IS NULL)
            OR (kind = 'model'
                AND model_route IS NOT NULL AND jsonb_typeof(model_route) = 'object'
                AND octet_length(model_route::text) <= 8192
                AND model_route_sha256 IS NOT NULL
                AND model_route_sha256 ~ '^[a-f0-9]{64}$')
        )
    """)


def downgrade():
    raise RuntimeError("Routing history requires an explicit retention decision")
