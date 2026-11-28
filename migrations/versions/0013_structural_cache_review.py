"""Private finite-intent review bound to the existing Web approval transaction."""

from alembic import op

revision = "0013"
down_revision = "0012"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE execution.web_runs ADD COLUMN structural_review JSONB
            CHECK (structural_review IS NULL OR (
                jsonb_typeof(structural_review) = 'object'
                AND octet_length(structural_review::text) <= 2048
            ))
    """)


def downgrade():
    raise RuntimeError("Structural review history requires an explicit retention decision")
