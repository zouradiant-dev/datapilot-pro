"""Record snapshot publications and bind reviewed pairs of revenue Runs."""

from alembic import op

revision = "0021"
down_revision = "0020"


def upgrade():
    op.execute("""
        CREATE TABLE execution.dataset_publications (
            event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            tenant_id uuid,
            dataset_id varchar(36) NOT NULL,
            version integer NOT NULL CHECK (version BETWEEN 1 AND 1000000),
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX dataset_publication_cutoff ON execution.dataset_publications
            (dataset_id, recorded_at DESC, event_id DESC);
        ALTER TABLE execution.dataset_publications ENABLE ROW LEVEL SECURITY;
        ALTER TABLE execution.dataset_publications FORCE ROW LEVEL SECURITY;
        CREATE POLICY dataset_publication_cell ON execution.dataset_publications
            TO datapilot_owner USING (
                tenant_id IS NOT DISTINCT FROM execution.p10a_current_tenant()
            ) WITH CHECK (
                tenant_id IS NOT DISTINCT FROM execution.p10a_current_tenant()
            );

        CREATE FUNCTION execution.record_dataset_publication() RETURNS trigger
        LANGUAGE plpgsql SECURITY DEFINER SET search_path TO pg_catalog
        AS $$
        BEGIN
            IF NEW.current_version IS NOT NULL THEN
                INSERT INTO execution.dataset_publications (tenant_id,dataset_id,version)
                VALUES (execution.p10a_current_tenant(),NEW.dataset_id,NEW.current_version);
            END IF;
            RETURN NEW;
        END;
        $$;
        REVOKE ALL ON FUNCTION execution.record_dataset_publication() FROM PUBLIC;
        CREATE TRIGGER record_dataset_publication AFTER UPDATE OF current_version
            ON catalog.datasets FOR EACH ROW EXECUTE FUNCTION
            execution.record_dataset_publication();

        CREATE FUNCTION execution.revenue_snapshot(
            target text, host_owner text, known_at timestamptz
        ) RETURNS TABLE (event_id bigint, version integer, recorded_at timestamptz)
        LANGUAGE sql STABLE SECURITY DEFINER SET search_path TO pg_catalog
        AS $$
            SELECT latest.event_id, latest.version, latest.recorded_at
            FROM (
                SELECT p.event_id, p.version, p.recorded_at
                FROM execution.dataset_publications p
                WHERE p.dataset_id=target AND p.recorded_at<=known_at
                ORDER BY p.recorded_at DESC, p.event_id DESC LIMIT 1
            ) latest
            WHERE session_user='datapilot_web' AND EXISTS (
                SELECT 1 FROM execution.web_datasets g
                WHERE g.owner=host_owner AND g.dataset_id=target
                    AND g.version=latest.version AND g.enabled
            )
        $$;
        REVOKE ALL ON FUNCTION execution.revenue_snapshot(text,text,timestamptz) FROM PUBLIC;
        GRANT EXECUTE ON FUNCTION execution.revenue_snapshot(text,text,timestamptz)
            TO datapilot_web;

        CREATE TABLE execution.web_revenue_revisions (
            id uuid PRIMARY KEY,
            tenant_id uuid,
            owner varchar(64) NOT NULL,
            request_key varchar(128) NOT NULL,
            request_hash varchar(64) NOT NULL,
            before_run text NOT NULL REFERENCES execution.web_runs(run_id) ON DELETE CASCADE,
            after_run text NOT NULL REFERENCES execution.web_runs(run_id) ON DELETE CASCADE,
            binding jsonb NOT NULL CHECK (octet_length(binding::text) <= 16384),
            binding_hash varchar(64) NOT NULL,
            UNIQUE (owner,request_key),
            CHECK (before_run <> after_run)
        );
        CREATE INDEX web_revenue_revision_before ON execution.web_revenue_revisions(before_run);
        CREATE INDEX web_revenue_revision_after ON execution.web_revenue_revisions(after_run);
        ALTER TABLE execution.web_revenue_revisions ENABLE ROW LEVEL SECURITY;
        ALTER TABLE execution.web_revenue_revisions FORCE ROW LEVEL SECURITY;
        CREATE POLICY web_revenue_revision_cell ON execution.web_revenue_revisions
            TO datapilot_owner, datapilot_web USING (
                tenant_id IS NOT DISTINCT FROM execution.p10a_current_tenant()
            ) WITH CHECK (
                tenant_id IS NOT DISTINCT FROM execution.p10a_current_tenant()
            );
        GRANT SELECT, INSERT ON execution.web_revenue_revisions TO datapilot_web;
    """)


def downgrade():
    raise RuntimeError("Publication and revision history require an explicit retention decision")
