"""P17 extension: data_quality_policy and retrieval_strategy evolution kinds."""

from alembic import op

revision = "0026"
down_revision = "0025"

_NEW_KINDS = (
    "('signal_policy', 'investigation_playbook', 'delivery_policy', "
    "'metric_alias_ranking', 'data_quality_policy', 'retrieval_strategy')"
)
_OLD_KINDS = (
    "('signal_policy', 'investigation_playbook', 'delivery_policy', 'metric_alias_ranking')"
)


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
    """)


def downgrade():
    op.execute(f"""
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
