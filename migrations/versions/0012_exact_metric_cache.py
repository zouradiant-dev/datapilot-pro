"""Opt-in cache references and durable Web publication guard."""

from alembic import op

revision = "0012"
down_revision = "0011"
branch_labels = None
depends_on = None


def upgrade():
    op.execute("""
        ALTER TABLE execution.web_datasets
            ADD COLUMN cache_generation UUID NOT NULL DEFAULT gen_random_uuid();
        CREATE FUNCTION execution.bump_cache_generation() RETURNS trigger
        LANGUAGE plpgsql AS $$
        BEGIN
            IF (NEW.enabled, NEW.source_sha256, NEW.payload_hash)
               IS DISTINCT FROM (OLD.enabled, OLD.source_sha256, OLD.payload_hash)
            THEN NEW.cache_generation := gen_random_uuid();
            ELSE NEW.cache_generation := OLD.cache_generation;
            END IF;
            RETURN NEW;
        END;
        $$;
        CREATE TRIGGER web_dataset_cache_generation BEFORE UPDATE ON execution.web_datasets
            FOR EACH ROW EXECUTE FUNCTION execution.bump_cache_generation();
        ALTER TABLE execution.web_runs
            ADD COLUMN cache_approval JSONB,
            ADD COLUMN cache_hit JSONB;
        CREATE TABLE execution.web_metric_cache (
            cache_key TEXT PRIMARY KEY CHECK (cache_key ~ '^[a-f0-9]{64}$'),
            scope_key TEXT NOT NULL CHECK (scope_key ~ '^[a-f0-9]{64}$'),
            entry JSONB NOT NULL CHECK (
                jsonb_typeof(entry) = 'object' AND octet_length(entry::text) <= 8192
            ),
            entry_hash TEXT NOT NULL CHECK (entry_hash ~ '^[a-f0-9]{64}$'),
            expires_at TIMESTAMPTZ NOT NULL
        );
        GRANT SELECT,INSERT,UPDATE ON execution.web_metric_cache TO datapilot_web;
        GRANT SELECT,DELETE ON execution.web_metric_cache TO datapilot_maintenance;
    """)


def downgrade():
    raise RuntimeError("Cache references require an explicit retention decision")
