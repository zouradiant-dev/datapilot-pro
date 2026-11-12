"""Versioned local monitoring metadata and its transactional state transitions."""

from alembic import op

revision = "0016"
down_revision = "0015"


def upgrade():
    op.execute("""
        CREATE TABLE monitoring.control (
            singleton boolean PRIMARY KEY DEFAULT true CHECK (singleton),
            stopped boolean NOT NULL DEFAULT true
        );
        INSERT INTO monitoring.control DEFAULT VALUES;

        CREATE TABLE monitoring.policies (
            policy_id text PRIMARY KEY CHECK (policy_id ~ '^[a-z][a-z0-9_-]{0,63}$'),
            version integer NOT NULL CHECK (version > 0),
            next_slot timestamptz,
            skipped_slots bigint NOT NULL DEFAULT 0 CHECK (skipped_slots >= 0)
        );
        CREATE TABLE monitoring.policy_versions (
            policy_id text NOT NULL REFERENCES monitoring.policies,
            version integer NOT NULL CHECK (version > 0),
            enabled boolean NOT NULL,
            period_seconds integer CHECK (period_seconds BETWEEN 60 AND 86400),
            catch_up integer NOT NULL CHECK (catch_up BETWEEN 1 AND 8),
            created_at timestamptz NOT NULL DEFAULT clock_timestamp(),
            PRIMARY KEY (policy_id, version)
        );
        ALTER TABLE monitoring.policies ADD FOREIGN KEY (policy_id,version)
            REFERENCES monitoring.policy_versions DEFERRABLE INITIALLY DEFERRED;

        CREATE TABLE monitoring.triggers (
            run_id uuid PRIMARY KEY,
            policy_id text NOT NULL,
            policy_version integer NOT NULL,
            kind text NOT NULL CHECK (kind IN ('event','schedule')),
            trigger_key text NOT NULL,
            schedule_slot timestamptz,
            created_at timestamptz NOT NULL,
            FOREIGN KEY (policy_id,policy_version) REFERENCES monitoring.policy_versions,
            UNIQUE (policy_id,policy_version,kind,trigger_key),
            CHECK ((kind='schedule') = (schedule_slot IS NOT NULL))
        );
        CREATE TABLE monitoring.runs (
            run_id uuid PRIMARY KEY REFERENCES monitoring.triggers,
            state text NOT NULL DEFAULT 'queued'
                CHECK (state IN ('queued','leased','completed','cancelled','dead_letter')),
            fence integer NOT NULL DEFAULT 0 CHECK (fence BETWEEN 0 AND 3),
            lease_token uuid,
            lease_until timestamptz,
            deadline_at timestamptz NOT NULL,
            updated_at timestamptz NOT NULL,
            reason text,
            CHECK ((state='leased') = (lease_until IS NOT NULL)),
            CHECK ((state='leased') = (lease_token IS NOT NULL)),
            CHECK ((state IN ('cancelled','dead_letter')) = (reason IS NOT NULL))
        );
        CREATE INDEX monitor_active ON monitoring.runs (updated_at,run_id)
            WHERE state IN ('queued','leased');

        CREATE FUNCTION monitoring.lock_control() RETURNS boolean
        LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
        DECLARE v_stopped boolean;
        BEGIN
            SELECT stopped INTO STRICT v_stopped FROM monitoring.control
                WHERE singleton FOR UPDATE;
            RETURN v_stopped;
        END
        $$;

        CREATE FUNCTION monitoring.next_boundary(p_period integer,p_now timestamptz)
        RETURNS timestamptz LANGUAGE sql SET search_path=pg_catalog,pg_temp AS $$
            SELECT date_bin(make_interval(secs=>p_period),p_now,
                timestamptz '2000-01-01 00:00:00+00') + make_interval(secs=>p_period)
        $$;

        CREATE FUNCTION monitoring.reap(p_now timestamptz) RETURNS void
        LANGUAGE sql SET search_path=pg_catalog,pg_temp AS $$
            UPDATE monitoring.runs SET state='dead_letter',updated_at=p_now,
                reason=CASE WHEN deadline_at<=p_now THEN 'deadline' ELSE 'lease_exhausted' END,
                lease_token=NULL,lease_until=NULL
            WHERE state IN ('queued','leased') AND
                (deadline_at<=p_now OR (lease_until<=p_now AND fence>=3))
        $$;

        -- Callers own the control-row lock for the entire admission transaction.
        CREATE FUNCTION monitoring.enqueue(
            p_id text,p_version integer,p_kind text,p_key text,p_slot timestamptz,p_now timestamptz
        ) RETURNS jsonb LANGUAGE plpgsql SET search_path=pg_catalog,pg_temp AS $$
        DECLARE v_run uuid;
        BEGIN
            SELECT run_id INTO v_run FROM monitoring.triggers WHERE policy_id=p_id
                AND policy_version=p_version AND kind=p_kind AND trigger_key=p_key;
            IF FOUND THEN
                RETURN jsonb_build_object('status','duplicate','run_id',v_run);
            END IF;
            IF (SELECT count(*) FROM monitoring.runs WHERE state IN ('queued','leased'))>=16 THEN
                RETURN jsonb_build_object('status','backlog_full');
            END IF;
            v_run := gen_random_uuid();
            INSERT INTO monitoring.triggers VALUES (v_run,p_id,p_version,p_kind,p_key,p_slot,p_now);
            INSERT INTO monitoring.runs (run_id,deadline_at,updated_at)
                VALUES (v_run,p_now+interval '15 minutes',p_now);
            RETURN jsonb_build_object('status','enqueued','run_id',v_run);
        END
        $$;

        CREATE FUNCTION monitoring.set_policy(
            p_id text,p_expected integer,p_enabled boolean,p_period integer,p_catch_up integer
        ) RETURNS jsonb LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE v_current integer; v_now timestamptz;
        BEGIN
            PERFORM monitoring.lock_control();
            v_now := clock_timestamp();
            IF p_id IS NULL OR p_id !~ '^[a-z][a-z0-9_-]{0,63}$'
                OR p_expected IS NULL OR p_expected<0 OR p_enabled IS NULL
                OR p_catch_up IS NULL OR p_catch_up NOT BETWEEN 1 AND 8
                OR p_period NOT BETWEEN 60 AND 86400 THEN
                RAISE EXCEPTION 'Invalid monitor policy' USING ERRCODE='22023';
            END IF;
            SELECT version INTO v_current FROM monitoring.policies WHERE policy_id=p_id;
            v_current := coalesce(v_current,0);
            IF v_current<>p_expected THEN
                RETURN jsonb_build_object('status','stale_version','version',v_current);
            END IF;
            IF v_current=0 THEN
                IF (SELECT count(*) FROM monitoring.policies)>=32 THEN
                    RETURN jsonb_build_object('status','policy_limit');
                END IF;
                INSERT INTO monitoring.policies (policy_id,version) VALUES (p_id,1);
            END IF;
            INSERT INTO monitoring.policy_versions VALUES
                (p_id,v_current+1,p_enabled,p_period,p_catch_up,v_now);
            UPDATE monitoring.policies SET version=v_current+1,
                next_slot=CASE WHEN p_enabled THEN monitoring.next_boundary(p_period,v_now) END
                WHERE policy_id=p_id;
            UPDATE monitoring.runs r SET state='cancelled',updated_at=v_now,
                reason=CASE WHEN p_enabled THEN 'policy_replaced' ELSE 'policy_disabled' END,
                lease_token=NULL,lease_until=NULL
                FROM monitoring.triggers t WHERE t.run_id=r.run_id AND t.policy_id=p_id
                AND r.state IN ('queued','leased');
            RETURN jsonb_build_object('status','saved','policy_id',p_id,'version',v_current+1);
        END
        $$;

        CREATE FUNCTION monitoring.set_stopped(p_stop boolean) RETURNS jsonb
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE v_was_stopped boolean; v_now timestamptz;
        BEGIN
            v_was_stopped := monitoring.lock_control();
            IF p_stop IS NULL THEN
                RAISE EXCEPTION 'Stop state is required' USING ERRCODE='22023';
            END IF;
            IF v_was_stopped IS DISTINCT FROM p_stop THEN
                v_now := clock_timestamp();
                UPDATE monitoring.control SET stopped=p_stop WHERE singleton;
                IF p_stop THEN
                    UPDATE monitoring.runs SET state='cancelled',updated_at=v_now,
                        reason='global_stop',lease_token=NULL,lease_until=NULL
                        WHERE state IN ('queued','leased');
                ELSE
                    UPDATE monitoring.policies p SET
                        next_slot=monitoring.next_boundary(v.period_seconds,v_now)
                        FROM monitoring.policy_versions v WHERE p.policy_id=v.policy_id
                        AND p.version=v.version AND v.enabled;
                END IF;
            END IF;
            RETURN jsonb_build_object('stopped',p_stop);
        END
        $$;

        CREATE FUNCTION monitoring.event(p_id text,p_version integer,p_key text) RETURNS jsonb
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE v_now timestamptz;
        BEGIN
            IF monitoring.lock_control() THEN RETURN jsonb_build_object('status','stopped'); END IF;
            v_now := clock_timestamp();
            IF p_key IS NULL OR p_key !~ '^[A-Za-z0-9][A-Za-z0-9._-]{0,79}$' THEN
                RAISE EXCEPTION 'Invalid synthetic event identifier' USING ERRCODE='22023';
            END IF;
            IF NOT EXISTS (SELECT 1 FROM monitoring.policies p JOIN monitoring.policy_versions v
                USING (policy_id,version) WHERE policy_id=p_id AND version=p_version AND v.enabled)
            THEN RETURN jsonb_build_object('status','inactive_version'); END IF;
            PERFORM monitoring.reap(v_now);
            RETURN monitoring.enqueue(p_id,p_version,'event',p_key,NULL,v_now);
        END
        $$;

        CREATE FUNCTION monitoring.tick() RETURNS jsonb
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE
            v_now timestamptz; v_policy record; v_period interval; v_slot timestamptz;
            v_first timestamptz; v_missed bigint; v_status text;
            v_enqueued integer := 0; v_skipped bigint := 0; v_full boolean := false;
        BEGIN
            IF monitoring.lock_control() THEN RETURN jsonb_build_object('status','stopped'); END IF;
            v_now := clock_timestamp();
            PERFORM monitoring.reap(v_now);
            FOR v_policy IN SELECT p.*,v.period_seconds,v.catch_up FROM monitoring.policies p
                JOIN monitoring.policy_versions v USING (policy_id,version)
                WHERE v.enabled AND p.next_slot<=v_now ORDER BY p.next_slot,p.policy_id
            LOOP
                v_period := make_interval(secs=>v_policy.period_seconds);
                v_first := greatest(v_policy.next_slot,
                    monitoring.next_boundary(v_policy.period_seconds,v_now)-v_policy.catch_up*v_period);
                v_missed := (extract(epoch FROM v_first-v_policy.next_slot)
                    / v_policy.period_seconds)::bigint;
                v_skipped := v_skipped+v_missed;
                v_slot := v_first;
                WHILE v_slot<=v_now LOOP
                    v_status := monitoring.enqueue(v_policy.policy_id,v_policy.version,'schedule',
                        extract(epoch FROM v_slot)::bigint::text,v_slot,v_now)->>'status';
                    IF v_status='backlog_full' THEN
                        v_full := true;
                        EXIT;
                    END IF;
                    IF v_status='enqueued' THEN v_enqueued := v_enqueued+1; END IF;
                    v_slot := v_slot+v_period;
                END LOOP;
                UPDATE monitoring.policies SET next_slot=v_slot,skipped_slots=skipped_slots+v_missed
                    WHERE policy_id=v_policy.policy_id;
            END LOOP;
            RETURN jsonb_build_object('status','ready','enqueued',v_enqueued,
                'skipped_slots',v_skipped,'backlog_full',v_full);
        END
        $$;

        CREATE FUNCTION monitoring.cancel(p_run uuid) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        BEGIN
            PERFORM monitoring.lock_control();
            UPDATE monitoring.runs SET state='cancelled',updated_at=clock_timestamp(),
                reason='operator_cancelled',lease_token=NULL,lease_until=NULL
                WHERE run_id=p_run AND state IN ('queued','leased');
            RETURN FOUND;
        END
        $$;

        CREATE FUNCTION monitoring.claim() RETURNS jsonb
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE v_now timestamptz; v_run uuid; v_fence integer; v_token uuid; v_expiry timestamptz;
        BEGIN
            IF monitoring.lock_control() THEN RETURN NULL; END IF;
            v_now := clock_timestamp();
            PERFORM monitoring.reap(v_now);
            IF (SELECT count(*) FROM monitoring.runs WHERE state='leased' AND lease_until>v_now)>=2
            THEN RETURN NULL; END IF;
            SELECT r.run_id INTO v_run FROM monitoring.runs r
                JOIN monitoring.triggers t USING (run_id)
                JOIN monitoring.policies p ON p.policy_id=t.policy_id AND p.version=t.policy_version
                JOIN monitoring.policy_versions v ON v.policy_id=p.policy_id AND v.version=p.version
                WHERE v.enabled AND
                    (r.state='queued' OR (r.state='leased' AND r.lease_until<=v_now))
                ORDER BY t.created_at,r.run_id LIMIT 1;
            IF NOT FOUND THEN RETURN NULL; END IF;
            UPDATE monitoring.runs SET state='leased',fence=fence+1,lease_token=gen_random_uuid(),
                lease_until=least(deadline_at,v_now+interval '15 seconds'),updated_at=v_now
                WHERE run_id=v_run
                RETURNING fence,lease_token,lease_until INTO v_fence,v_token,v_expiry;
            RETURN jsonb_build_object('run_id',v_run,'fence',v_fence,'lease_token',v_token,
                'lease_until',v_expiry);
        END
        $$;

        CREATE FUNCTION monitoring.finish(p_run uuid,p_fence integer,p_token uuid) RETURNS boolean
        LANGUAGE plpgsql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
        DECLARE v_now timestamptz;
        BEGIN
            IF monitoring.lock_control() THEN RETURN false; END IF;
            v_now := clock_timestamp();
            UPDATE monitoring.runs r SET state='completed',updated_at=v_now,
                lease_token=NULL,lease_until=NULL
                FROM monitoring.triggers t JOIN monitoring.policies p
                ON p.policy_id=t.policy_id AND p.version=t.policy_version
                JOIN monitoring.policy_versions v ON v.policy_id=p.policy_id AND v.version=p.version
                WHERE r.run_id=p_run AND t.run_id=r.run_id AND v.enabled AND r.state='leased'
                AND r.fence=p_fence AND r.lease_token=p_token AND r.lease_until>v_now
                AND r.deadline_at>v_now;
            RETURN FOUND;
        END
        $$;

        CREATE FUNCTION monitoring.policies_view() RETURNS jsonb
        LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
            SELECT jsonb_build_object('stopped',
                coalesce((SELECT stopped FROM monitoring.control WHERE singleton),true),
                'policies',coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.policy_id),'[]'::jsonb))
            FROM (SELECT p.*,v.enabled,v.period_seconds,v.catch_up
                FROM monitoring.policies p
                JOIN monitoring.policy_versions v USING (policy_id,version)) x
        $$;

        CREATE FUNCTION monitoring.history(p_id text) RETURNS jsonb
        LANGUAGE sql SECURITY DEFINER SET search_path=pg_catalog,pg_temp AS $$
            SELECT coalesce(jsonb_agg(to_jsonb(x) ORDER BY x.created_at DESC,x.run_id DESC),
                '[]'::jsonb)
            FROM (SELECT t.*,r.state,r.fence,r.updated_at,r.deadline_at,r.reason
                FROM monitoring.triggers t JOIN monitoring.runs r USING (run_id)
                WHERE p_id IS NULL OR t.policy_id=p_id
                ORDER BY t.created_at DESC,t.run_id DESC LIMIT 50) x
        $$;

        REVOKE ALL ON ALL TABLES IN SCHEMA monitoring FROM PUBLIC;
        REVOKE ALL ON ALL FUNCTIONS IN SCHEMA monitoring FROM PUBLIC;
    """)


def downgrade():
    raise RuntimeError("Preserve monitoring history and disable its local CLI before rollback")
