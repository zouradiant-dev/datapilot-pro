"""Create tenant-cell metadata. Application table isolation is activated explicitly."""

from alembic import op

revision = "0015"
down_revision = "0014"


def upgrade():
    op.execute("""
        CREATE TABLE execution.p10a_cell (
            singleton BOOLEAN PRIMARY KEY DEFAULT true CHECK (singleton),
            tenant_id UUID NOT NULL
        );
        CREATE TABLE execution.p10a_memberships (
            subject TEXT PRIMARY KEY CHECK (length(subject) BETWEEN 1 AND 255),
            role TEXT NOT NULL CHECK (role IN ('analyst','reviewer')),
            epoch BIGINT NOT NULL DEFAULT 1 CHECK (epoch > 0),
            active BOOLEAN NOT NULL DEFAULT true
        );
        CREATE TABLE execution.p10a_session_authority (
            session_hash TEXT PRIMARY KEY
                REFERENCES execution.web_sessions(session_hash) ON DELETE CASCADE,
            subject TEXT NOT NULL REFERENCES execution.p10a_memberships(subject),
            epoch BIGINT NOT NULL CHECK (epoch > 0),
            role TEXT NOT NULL CHECK (role IN ('analyst','reviewer'))
        );
        CREATE TABLE execution.p10a_conversation_authority (
            conversation_id TEXT PRIMARY KEY
                REFERENCES execution.web_conversations(conversation_id) ON DELETE CASCADE,
            subject TEXT NOT NULL REFERENCES execution.p10a_memberships(subject),
            epoch BIGINT NOT NULL CHECK (epoch > 0)
        );
        CREATE TABLE execution.p10a_run_authority (
            run_id TEXT PRIMARY KEY
                REFERENCES execution.web_runs(run_id) ON DELETE CASCADE,
            subject TEXT NOT NULL REFERENCES execution.p10a_memberships(subject),
            epoch BIGINT NOT NULL CHECK (epoch > 0)
        );
        CREATE TABLE execution.p10a_command_authority (
            run_id TEXT NOT NULL REFERENCES execution.web_runs(run_id) ON DELETE CASCADE,
            command_seq BIGINT NOT NULL CHECK (command_seq > 0),
            subject TEXT NOT NULL REFERENCES execution.p10a_memberships(subject),
            epoch BIGINT NOT NULL CHECK (epoch > 0),
            role TEXT NOT NULL CHECK (role IN ('analyst','reviewer')),
            PRIMARY KEY (run_id, command_seq)
        );

        CREATE FUNCTION execution.p10a_membership_epoch() RETURNS TRIGGER
        LANGUAGE plpgsql SET search_path TO pg_catalog AS $$
        BEGIN
            IF NEW.subject IS DISTINCT FROM OLD.subject OR NEW.epoch < OLD.epoch
                OR (NEW.epoch = OLD.epoch AND
                    (NEW.role IS DISTINCT FROM OLD.role OR NEW.active IS DISTINCT FROM OLD.active))
            THEN
                RAISE EXCEPTION 'Membership changes require a new epoch'
                    USING ERRCODE = '23514';
            END IF;
            RETURN NEW;
        END
        $$;
        REVOKE ALL ON FUNCTION execution.p10a_membership_epoch() FROM PUBLIC;
        CREATE TRIGGER p10a_membership_epoch
            BEFORE UPDATE ON execution.p10a_memberships
            FOR EACH ROW EXECUTE FUNCTION execution.p10a_membership_epoch();

        CREATE FUNCTION execution.p10a_current_tenant() RETURNS UUID
        LANGUAGE SQL STABLE SECURITY DEFINER SET search_path TO pg_catalog
        AS $$
            SELECT c.tenant_id FROM execution.p10a_cell c
            WHERE c.singleton AND session_user IN (
                'datapilot_owner', 'datapilot_seed', 'datapilot_reader',
                'datapilot_ingest', 'datapilot_upload_reader', 'datapilot_registry',
                'datapilot_runtime', 'datapilot_rag_ingest', 'datapilot_rag_reader',
                'datapilot_web', 'datapilot_maintenance'
            )
        $$;
        REVOKE ALL ON FUNCTION execution.p10a_current_tenant() FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION execution.p10a_current_tenant() TO
            datapilot_seed, datapilot_reader, datapilot_ingest, datapilot_upload_reader,
            datapilot_registry, datapilot_runtime, datapilot_rag_ingest, datapilot_rag_reader,
            datapilot_web, datapilot_maintenance;

        CREATE FUNCTION execution.p10a_member(
            member_subject TEXT, expected_epoch BIGINT DEFAULT NULL
        ) RETURNS TABLE (role TEXT, epoch BIGINT)
        LANGUAGE SQL VOLATILE SECURITY DEFINER SET search_path TO pg_catalog
        AS $$
            SELECT m.role, m.epoch FROM execution.p10a_memberships m
            WHERE m.subject=member_subject AND m.active
                AND (expected_epoch IS NULL OR m.epoch=expected_epoch)
                AND session_user='datapilot_web'
                AND execution.p10a_current_tenant() IS NOT NULL
            FOR SHARE OF m
        $$;
        REVOKE ALL ON FUNCTION execution.p10a_member(TEXT, BIGINT) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION execution.p10a_member(TEXT, BIGINT) TO datapilot_web;
        GRANT SELECT ON execution.p10a_memberships TO datapilot_web;
        GRANT SELECT, INSERT ON
            execution.p10a_session_authority,
            execution.p10a_conversation_authority,
            execution.p10a_run_authority,
            execution.p10a_command_authority TO datapilot_web;
    """)


def downgrade():
    raise RuntimeError("P10A authority records require explicit retention review")
