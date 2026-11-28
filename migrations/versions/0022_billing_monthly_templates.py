"""Store immutable, owner-reviewed monthly billing source contracts."""

from alembic import op

revision = "0022"
down_revision = "0021"


def upgrade():
    op.execute("""
        CREATE TABLE execution.web_billing_templates (
            template_id uuid PRIMARY KEY,
            tenant_id uuid,
            owner text NOT NULL CHECK (length(owner) BETWEEN 1 AND 64),
            subject text NOT NULL CHECK (length(subject) <= 128),
            epoch bigint NOT NULL,
            request_key varchar(128) NOT NULL,
            request_hash varchar(64) NOT NULL,
            review jsonb NOT NULL CHECK (octet_length(review::text) <= 16384),
            review_hash varchar(64) NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            UNIQUE (owner, subject, epoch, request_key),
            CHECK (
                (tenant_id IS NULL AND subject = '' AND epoch = 0)
                OR (tenant_id IS NOT NULL AND subject <> '' AND epoch > 0)
            )
        );
        CREATE INDEX web_billing_templates_owner_recent ON execution.web_billing_templates
            (owner, subject, epoch, created_at DESC, template_id DESC);
        ALTER TABLE execution.web_billing_templates ENABLE ROW LEVEL SECURITY;
        ALTER TABLE execution.web_billing_templates FORCE ROW LEVEL SECURITY;
        CREATE POLICY web_billing_templates_cell ON execution.web_billing_templates
            TO datapilot_owner, datapilot_web USING (
                tenant_id IS NOT DISTINCT FROM execution.p10a_current_tenant()
            ) WITH CHECK (
                tenant_id IS NOT DISTINCT FROM execution.p10a_current_tenant()
            );
        GRANT SELECT, INSERT ON execution.web_billing_templates TO datapilot_web;
    """)


def downgrade():
    raise RuntimeError("Reviewed billing template history requires an explicit retention decision")
