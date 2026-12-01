"""Local P17 controlled proactive evolution: feedback, versioned policies, proposals and audit."""

from alembic import op

revision = "0024"
down_revision = "0023"

_P17_TABLES = (
    "p17_signal_feedback",
    "p17_policy_versions",
    "p17_evolution_proposals",
    "p17_promotion_audit",
)


def upgrade():
    op.execute("""
        CREATE TABLE execution.p17_signal_feedback (
            owner varchar(64) NOT NULL,
            delivery_id uuid NOT NULL,
            label text NOT NULL CHECK (label IN (
                'useful_incident',
                'false_positive_threshold',
                'false_positive_calendar',
                'missed_drift',
                'insufficient_context'
            )),
            note varchar(256) NOT NULL DEFAULT '',
            actor_sha256 varchar(64) NOT NULL,
            recorded_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (owner, delivery_id),
            FOREIGN KEY (owner, delivery_id) REFERENCES execution.p15_inbox(owner, id)
        );
        CREATE INDEX p17_signal_feedback_recent
            ON execution.p17_signal_feedback(owner, recorded_at DESC);

        CREATE TABLE execution.p17_policy_versions (
            owner varchar(64) NOT NULL,
            kind text NOT NULL CHECK (kind IN ('signal_policy', 'investigation_playbook')),
            version integer NOT NULL CHECK (version > 0),
            parent_version integer CHECK (parent_version IS NULL OR parent_version < version),
            status text NOT NULL CHECK (status IN ('active', 'superseded', 'rolled_back')),
            spec jsonb NOT NULL,
            spec_sha256 varchar(64) NOT NULL,
            actor_sha256 varchar(64) NOT NULL,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            activated_at timestamptz,
            PRIMARY KEY (owner, kind, version)
        );
        CREATE UNIQUE INDEX p17_policy_one_active
            ON execution.p17_policy_versions(owner, kind)
            WHERE status = 'active';

        CREATE TABLE execution.p17_evolution_proposals (
            owner varchar(64) NOT NULL,
            proposal_id uuid NOT NULL,
            request_key varchar(128) NOT NULL,
            request_hash varchar(64) NOT NULL,
            kind text NOT NULL CHECK (kind IN ('signal_policy', 'investigation_playbook')),
            base_version integer NOT NULL CHECK (base_version >= 0),
            proposal jsonb NOT NULL,
            proposal_sha256 varchar(64) NOT NULL,
            replay_report jsonb NOT NULL,
            replay_sha256 varchar(64) NOT NULL,
            gate_passed boolean NOT NULL,
            status text NOT NULL CHECK (status IN (
                'pending_review',
                'rejected_by_gate',
                'promoted',
                'rejected'
            )),
            promoted_version integer,
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            decided_at timestamptz,
            PRIMARY KEY (owner, proposal_id),
            UNIQUE (owner, request_key),
            CHECK (gate_passed OR status = 'rejected_by_gate'),
            CHECK ((status = 'promoted') = (promoted_version IS NOT NULL))
        );
        CREATE INDEX p17_proposals_recent
            ON execution.p17_evolution_proposals(owner, created_at DESC, proposal_id);

        CREATE TABLE execution.p17_promotion_audit (
            event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            owner varchar(64) NOT NULL,
            proposal_id uuid,
            kind text NOT NULL CHECK (kind IN ('signal_policy', 'investigation_playbook')),
            action text NOT NULL CHECK (action IN (
                'propose',
                'gate_reject',
                'promote',
                'reject',
                'rollback'
            )),
            from_version integer,
            to_version integer,
            actor_sha256 varchar(64) NOT NULL,
            observed_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );

        REVOKE ALL ON execution.p17_signal_feedback,
            execution.p17_policy_versions,
            execution.p17_evolution_proposals,
            execution.p17_promotion_audit FROM PUBLIC;
        GRANT SELECT, INSERT ON execution.p17_signal_feedback,
            execution.p17_policy_versions,
            execution.p17_evolution_proposals,
            execution.p17_promotion_audit TO datapilot_web;
        GRANT UPDATE (label, note, actor_sha256, recorded_at)
            ON execution.p17_signal_feedback TO datapilot_web;
        GRANT UPDATE (status, activated_at)
            ON execution.p17_policy_versions TO datapilot_web;
        GRANT UPDATE (status, promoted_version, decided_at)
            ON execution.p17_evolution_proposals TO datapilot_web;
        GRANT USAGE ON SEQUENCE execution.p17_promotion_audit_event_id_seq TO datapilot_web;
    """)
    for table in _P17_TABLES:
        op.execute(f"""
            ALTER TABLE execution.{table} ENABLE ROW LEVEL SECURITY;
            ALTER TABLE execution.{table} FORCE ROW LEVEL SECURITY;
            CREATE POLICY p10a_local_execution_only ON execution.{table}
                TO datapilot_owner, datapilot_web
                USING (execution.p10a_current_tenant() IS NULL)
                WITH CHECK (execution.p10a_current_tenant() IS NULL);
        """)


def downgrade():
    raise RuntimeError("Preserve proactive evolution proposals, replay proofs and promotion audit")
