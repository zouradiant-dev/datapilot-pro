"""P17 extension: delivery_policy and metric_alias_ranking evolution kinds + selection feedback."""

from alembic import op

revision = "0025"
down_revision = "0024"

_NEW_KINDS = (
    "('signal_policy', 'investigation_playbook', 'delivery_policy', 'metric_alias_ranking')"
)
_OLD_KINDS = "('signal_policy', 'investigation_playbook')"


def upgrade():
    op.execute(f"""
        ALTER TABLE execution.p17_policy_versions
            DROP CONSTRAINT IF EXISTS p17_policy_versions_kind_check;
        ALTER TABLE execution.p17_policy_versions
            ADD CONSTRAINT p17_policy_versions_kind_check CHECK (kind IN {_NEW_KINDS});

        ALTER TABLE execution.p17_evolution_proposals
            DROP CONSTRAINT IF EXISTS p17_evolution_proposals_kind_check;
        ALTER TABLE execution.p17_evolution_proposals
            ADD CONSTRAINT p17_evolution_proposals_kind_check CHECK (kind IN {_NEW_KINDS});

        ALTER TABLE execution.p17_promotion_audit
            DROP CONSTRAINT IF EXISTS p17_promotion_audit_kind_check;
        ALTER TABLE execution.p17_promotion_audit
            ADD CONSTRAINT p17_promotion_audit_kind_check CHECK (kind IN {_NEW_KINDS});

        CREATE TABLE execution.p17_metric_selection_feedback (
            event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            owner varchar(64) NOT NULL,
            term varchar(64) NOT NULL,
            selected_metric_id varchar(64) NOT NULL,
            candidate_metrics jsonb NOT NULL,
            actor_sha256 varchar(64) NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );
        CREATE INDEX p17_metric_selection_recent
            ON execution.p17_metric_selection_feedback(owner, recorded_at DESC);

        ALTER TABLE execution.p17_metric_selection_feedback ENABLE ROW LEVEL SECURITY;
        ALTER TABLE execution.p17_metric_selection_feedback FORCE ROW LEVEL SECURITY;
        CREATE POLICY p17_local_only ON execution.p17_metric_selection_feedback
            USING (current_setting('datapilot.tenant_id', true) IS NULL
                OR current_setting('datapilot.tenant_id', true) = '')
            WITH CHECK (current_setting('datapilot.tenant_id', true) IS NULL
                OR current_setting('datapilot.tenant_id', true) = '');

        REVOKE ALL ON TABLE execution.p17_metric_selection_feedback FROM PUBLIC;
        GRANT SELECT, INSERT ON TABLE execution.p17_metric_selection_feedback TO datapilot_web;
        GRANT USAGE, SELECT ON SEQUENCE execution.p17_metric_selection_feedback_event_id_seq
            TO datapilot_web;
        GRANT SELECT, DELETE ON TABLE execution.p17_metric_selection_feedback
            TO datapilot_maintenance;
    """)


def downgrade():
    op.execute(f"""
        DROP TABLE IF EXISTS execution.p17_metric_selection_feedback;

        DELETE FROM execution.p17_promotion_audit WHERE kind NOT IN {_OLD_KINDS};
        DELETE FROM execution.p17_evolution_proposals WHERE kind NOT IN {_OLD_KINDS};
        DELETE FROM execution.p17_policy_versions WHERE kind NOT IN {_OLD_KINDS};

        ALTER TABLE execution.p17_promotion_audit
            DROP CONSTRAINT IF EXISTS p17_promotion_audit_kind_check;
        ALTER TABLE execution.p17_promotion_audit
            ADD CONSTRAINT p17_promotion_audit_kind_check CHECK (kind IN {_OLD_KINDS});

        ALTER TABLE execution.p17_evolution_proposals
            DROP CONSTRAINT IF EXISTS p17_evolution_proposals_kind_check;
        ALTER TABLE execution.p17_evolution_proposals
            ADD CONSTRAINT p17_evolution_proposals_kind_check CHECK (kind IN {_OLD_KINDS});

        ALTER TABLE execution.p17_policy_versions
            DROP CONSTRAINT IF EXISTS p17_policy_versions_kind_check;
        ALTER TABLE execution.p17_policy_versions
            ADD CONSTRAINT p17_policy_versions_kind_check CHECK (kind IN {_OLD_KINDS});
    """)
