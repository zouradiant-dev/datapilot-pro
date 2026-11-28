"""Persistent user preferences for conversation context."""

from alembic import op

revision = "0020"
down_revision = "0019"


def upgrade():
    op.execute("""
        CREATE TABLE execution.web_conversation_profiles (
            owner text NOT NULL CHECK (length(owner) BETWEEN 1 AND 64),
            tenant_id uuid,
            subject text NOT NULL CHECK (length(subject) <= 128),
            epoch bigint NOT NULL,
            revision bigint NOT NULL CHECK (revision > 0),
            profile jsonb CHECK (octet_length(profile::text) <= 1024),
            updated_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (owner, subject, epoch),
            CHECK (
                (tenant_id IS NULL AND subject = '' AND epoch = 0)
                OR (tenant_id IS NOT NULL AND subject <> '' AND epoch > 0)
            )
        );
        ALTER TABLE execution.web_conversation_profiles ENABLE ROW LEVEL SECURITY;
        ALTER TABLE execution.web_conversation_profiles FORCE ROW LEVEL SECURITY;
        CREATE POLICY web_profile_cell ON execution.web_conversation_profiles
            TO datapilot_web, datapilot_owner USING (
                tenant_id IS NOT DISTINCT FROM execution.p10a_current_tenant()
            ) WITH CHECK (
                tenant_id IS NOT DISTINCT FROM execution.p10a_current_tenant()
            );
        GRANT SELECT, INSERT, UPDATE (profile, revision, updated_at)
            ON execution.web_conversation_profiles TO datapilot_web;
    """)


def downgrade():
    raise RuntimeError("Profile data requires an explicit retention decision")
