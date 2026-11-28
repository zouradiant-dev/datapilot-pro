"""Local P15 outbox, inbox, preferences and inert approval receipts."""

from alembic import op

revision = "0019"
down_revision = "0018"


def upgrade():
    op.execute("""
        CREATE TABLE execution.p15_delivery_control (
            singleton boolean PRIMARY KEY CHECK (singleton),
            enabled boolean NOT NULL,
            generation bigint NOT NULL CHECK (generation > 0)
        );
        INSERT INTO execution.p15_delivery_control VALUES (true,false,1);

        CREATE TABLE execution.p15_preferences (
            owner varchar(64) PRIMARY KEY,
            version bigint NOT NULL CHECK (version > 0),
            subscribed boolean NOT NULL,
            muted_until timestamptz,
            expires_at timestamptz NOT NULL,
            actor_sha256 varchar(64) NOT NULL
        );

        CREATE TABLE execution.p15_outbox (
            owner varchar(64) NOT NULL,
            id uuid NOT NULL,
            group_key varchar(64) NOT NULL,
            family_key varchar(64) NOT NULL,
            window_end date NOT NULL,
            severity text NOT NULL CHECK (severity IN ('warning','critical')),
            receipt jsonb NOT NULL,
            receipt_sha256 varchar(64) NOT NULL,
            generation bigint NOT NULL,
            preference_version bigint NOT NULL,
            status text NOT NULL CHECK (status IN
                ('queued','claimed','sent','suppressed','needs_reconciliation')),
            reason varchar(48),
            lease_token uuid,
            lease_until timestamptz,
            attempts integer NOT NULL DEFAULT 0 CHECK (attempts BETWEEN 0 AND 3),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            expires_at timestamptz NOT NULL,
            sent_at timestamptz,
            PRIMARY KEY (owner,id),
            UNIQUE (owner,group_key),
            CHECK ((status='claimed')=(lease_token IS NOT NULL AND lease_until IS NOT NULL)),
            CHECK ((status='sent')=(sent_at IS NOT NULL))
        );
        CREATE INDEX p15_outbox_family
            ON execution.p15_outbox(owner,family_key,window_end DESC,created_at DESC);
        CREATE INDEX p15_outbox_pending ON execution.p15_outbox(owner,created_at)
            WHERE status IN ('queued','claimed');

        CREATE TABLE execution.p15_inbox (
            owner varchar(64) NOT NULL,
            id uuid NOT NULL,
            state text NOT NULL DEFAULT 'unread' CHECK
                (state IN ('unread','acknowledged','ignored')),
            delivered_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (owner,id),
            FOREIGN KEY (owner,id) REFERENCES execution.p15_outbox(owner,id)
        );
        CREATE INDEX p15_inbox_recent ON execution.p15_inbox(owner,delivered_at DESC,id);

        CREATE TABLE execution.p15_action_proposals (
            owner varchar(64) NOT NULL,
            id uuid NOT NULL,
            kind text NOT NULL CHECK (kind='review_signal'),
            expires_at timestamptz NOT NULL,
            PRIMARY KEY (owner,id),
            FOREIGN KEY (owner,id) REFERENCES execution.p15_inbox(owner,id)
        );
        CREATE TABLE execution.p15_approval_records (
            owner varchar(64) NOT NULL,
            id uuid NOT NULL,
            decision text NOT NULL CHECK (decision IN ('approved','rejected')),
            actor_sha256 varchar(64) NOT NULL,
            decided_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (owner,id),
            FOREIGN KEY (owner,id) REFERENCES execution.p15_action_proposals(owner,id)
        );
        CREATE TABLE execution.p15_delivery_audit (
            event_id bigint GENERATED ALWAYS AS IDENTITY PRIMARY KEY,
            owner varchar(64) NOT NULL,
            delivery_id uuid,
            event varchar(48) NOT NULL,
            version bigint,
            actor_sha256 varchar(64),
            observed_at timestamptz NOT NULL DEFAULT clock_timestamp()
        );

        REVOKE ALL ON execution.p15_delivery_control,execution.p15_preferences,
            execution.p15_outbox,execution.p15_inbox,execution.p15_action_proposals,
            execution.p15_approval_records,execution.p15_delivery_audit FROM PUBLIC;
        GRANT SELECT ON execution.p15_delivery_control TO datapilot_web;
        GRANT UPDATE (enabled,generation) ON execution.p15_delivery_control TO datapilot_web;
        GRANT SELECT,INSERT,UPDATE ON execution.p15_preferences TO datapilot_web;
        GRANT SELECT,INSERT ON execution.p15_outbox,execution.p15_inbox,
            execution.p15_action_proposals,execution.p15_approval_records,
            execution.p15_delivery_audit TO datapilot_web;
        GRANT UPDATE (status,reason,lease_token,lease_until,attempts,sent_at)
            ON execution.p15_outbox TO datapilot_web;
        GRANT UPDATE (state) ON execution.p15_inbox TO datapilot_web;
        GRANT USAGE ON SEQUENCE execution.p15_delivery_audit_event_id_seq TO datapilot_web;
    """)


def downgrade():
    raise RuntimeError("Preserve inbox, approval and delivery reconciliation history")
