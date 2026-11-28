"""Capacity checks on the existing outbox in one trusted local PostgreSQL domain."""

from contextlib import contextmanager

from sqlalchemy.exc import SQLAlchemyError

from datapilot.contracts import AgentFailure
from datapilot.persistence.backend import execute, json_value

DOMAIN = "__p11d_local_capacity__"
LEGACY_FENCE_SEED = 6161
CONSUMER_SEED = 6159


class ServiceQuota:
    def __init__(self, host):
        self.policy = host.service_policy
        self.owner = host.owner
        self.binding = self.policy.binding(self.owner)
        _, self.tier = self.policy.resolve(self.owner)
        self.pending_limit = min(host.max_pending, self.tier.max_pending)

    def lock(self, conn):
        execute(conn, "SELECT pg_advisory_xact_lock(hashtextextended(:key,6157))", key=DOMAIN)

    @staticmethod
    def domain_policy(conn):
        return execute(
            conn,
            "SELECT body_hash FROM execution.web_requests "
            "WHERE owner=:domain AND idempotency_key='service_policy' FOR SHARE",
            domain=DOMAIN,
        ).scalar_one_or_none()

    @staticmethod
    def check_legacy(conn):
        # Share the activation fence with no-policy command transactions.
        execute(
            conn,
            "SELECT pg_advisory_xact_lock_shared(hashtextextended(:key,:seed))",
            key=DOMAIN,
            seed=LEGACY_FENCE_SEED,
        )
        if ServiceQuota.domain_policy(conn) is not None:
            raise AgentFailure("SERVICE_POLICY_REQUIRED", "Capacity domain requires service policy")

    @staticmethod
    def try_legacy_worker_lease(conn):
        return execute(
            conn,
            "SELECT pg_try_advisory_lock_shared(hashtextextended(:key,:seed))",
            key=DOMAIN,
            seed=LEGACY_FENCE_SEED,
        ).scalar_one()

    @staticmethod
    def release_legacy_worker_lease(conn):
        execute(
            conn,
            "SELECT pg_advisory_unlock_shared(hashtextextended(:key,:seed))",
            key=DOMAIN,
            seed=LEGACY_FENCE_SEED,
        )

    @contextmanager
    def consumer_lease(self, engine, host_pin):
        """A Dispatcher advertises its owner only while its database session lives."""
        consumer = self.owner + ":" + host_pin
        with engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            execute(
                conn,
                "SELECT pg_advisory_lock_shared(hashtextextended(:consumer,:seed))",
                consumer=consumer,
                seed=CONSUMER_SEED,
            )
            try:
                yield conn
            finally:
                try:
                    execute(
                        conn,
                        "SELECT pg_advisory_unlock_shared(hashtextextended(:consumer,:seed))",
                        consumer=consumer,
                        seed=CONSUMER_SEED,
                    )
                except SQLAlchemyError:
                    # Never return an unreleased session lock to the pool.
                    conn.invalidate()

    def publish(self, conn):
        self.lock(conn)
        if self.domain_policy(conn) is None:
            acquired = execute(
                conn,
                "SELECT pg_try_advisory_xact_lock(hashtextextended(:key,:seed))",
                key=DOMAIN,
                seed=LEGACY_FENCE_SEED,
            ).scalar_one()
            if not acquired:
                raise AgentFailure("SERVICE_POLICY_BUSY", "Legacy dispatch is still active")
        execute(
            conn,
            "INSERT INTO execution.web_requests "
            "(owner,idempotency_key,operation,body_hash,object_id,response) "
            "VALUES (:domain,'service_policy','service_policy',:sha,'service_policy','{}'::jsonb) "
            "ON CONFLICT(owner,idempotency_key) DO UPDATE SET body_hash=EXCLUDED.body_hash",
            domain=DOMAIN,
            sha=self.binding["policy_sha256"],
        )

    def check(self, conn):
        if self.domain_policy(conn) != self.binding["policy_sha256"]:
            raise AgentFailure("RECOVERY_VERSION", "Local capacity policy changed")

    def admit(self, conn):
        self.check(conn)
        local, total = execute(
            conn,
            "SELECT count(*) FILTER (WHERE w.owner=:owner),count(*) FROM execution.web_runs w "
            "JOIN execution.web_requests h ON h.owner=w.owner AND h.idempotency_key='host_policy' "
            "AND h.body_hash=w.payload->>'host_policy_sha256' "
            "WHERE w.command_seq>w.processed_seq AND w.service_started_at IS NULL "
            "AND w.service_queue_deadline>clock_timestamp() AND w.expires_at>clock_timestamp() "
            "AND w.action<>'cancel' AND w.payload->'service_policy'->>'policy_sha256'=:sha",
            owner=self.owner,
            sha=self.binding["policy_sha256"],
        ).one()
        if local >= self.pending_limit or total >= self.policy.global_pending:
            raise AgentFailure("WEB_QUEUE_FULL", "Local service queue is full")

    def enqueue(self, conn, run_id, *, cancel=False):
        execute(
            conn,
            "UPDATE execution.web_runs SET service_enqueued_at=CASE WHEN "
            ":cancel AND service_started_at IS NOT NULL THEN service_enqueued_at "
            "ELSE clock_timestamp() END,"
            "service_queue_deadline=CASE WHEN :cancel THEN NULL ELSE "
            "clock_timestamp()+make_interval(secs=>:wait) END,"
            "service_started_at=CASE WHEN :cancel THEN service_started_at ELSE NULL END "
            "WHERE run_id=:run",
            run=run_id,
            cancel=cancel,
            wait=self.tier.queue_timeout_seconds,
        )

    def expire(self, conn):
        return (
            execute(
                conn,
                "UPDATE execution.web_runs SET processed_seq=command_seq,status_hint='failed',"
                "last_error=CAST(:error AS jsonb),updated_at=clock_timestamp(),"
                "service_queue_ms=service_queue_ms+greatest(0,"
                "(extract(epoch FROM service_queue_deadline-service_enqueued_at)*1000)::bigint) "
                "WHERE owner=:owner AND command_seq>processed_seq AND service_started_at IS NULL "
                "AND service_queue_deadline<=clock_timestamp() AND action<>'cancel' "
                "RETURNING *",
                owner=self.owner,
                error=json_value(
                    {
                        "code": "WEB_QUEUE_TIMEOUT",
                        "message": "等待执行超时，命令未派发",
                        "retryable": True,
                        "manual_action_required": False,
                    }
                ),
            )
            .mappings()
            .all()
        )

    def eligible(self, conn):
        # Rank each owner's available commands, then allocate the shared free slots.
        return execute(
            conn,
            """
            WITH consumers AS (
                -- pg_locks stores a bigint advisory key as high/low OIDs (objsubid=1).
                SELECT (l.classid::bigint << 32) | l.objid::bigint AS key
                FROM pg_catalog.pg_locks l JOIN pg_catalog.pg_stat_activity a ON a.pid=l.pid
                WHERE l.locktype='advisory' AND l.mode='ShareLock' AND l.objsubid=1 AND l.granted
                  AND a.usename=current_user AND a.datname=current_database()
            ), active AS (
                SELECT owner,count(*) AS used FROM execution.web_runs
                WHERE command_seq>processed_seq AND service_started_at IS NOT NULL
                  AND expires_at>clock_timestamp()
                GROUP BY owner
            ), candidates AS (
                SELECT w.run_id,w.owner,w.service_enqueued_at,
                    (w.payload->'service_policy'->'rules'->>'priority')::integer
                        + floor(extract(epoch FROM clock_timestamp()-w.service_enqueued_at)
                                / :aging) AS score,
                    least((w.payload->'service_policy'->'rules'->>'max_active')::integer,
                          (w.payload->'service_policy'->>'owner_slots')::integer)
                        - coalesce(a.used,0) AS spare
                FROM execution.web_runs w LEFT JOIN active a ON w.owner=a.owner
                JOIN execution.web_requests h ON h.owner=w.owner
                    AND h.idempotency_key='host_policy'
                    AND h.body_hash=w.payload->>'host_policy_sha256'
                WHERE w.command_seq>w.processed_seq AND w.service_started_at IS NULL
                  AND w.service_queue_deadline>clock_timestamp()
                  AND w.expires_at>clock_timestamp() AND w.action<>'cancel'
                  AND w.payload->'service_policy'->>'policy_sha256'=:sha
                  AND (w.owner=:owner OR
                       hashtextextended(w.owner||':'||h.body_hash,:consumer_seed)
                       IN (SELECT key FROM consumers))
            ), ranked AS (
                SELECT *,row_number() OVER (
                    PARTITION BY owner ORDER BY score DESC,service_enqueued_at,run_id
                ) AS place FROM candidates
            )
            SELECT run_id,owner FROM ranked WHERE place<=spare
            ORDER BY score DESC,service_enqueued_at,run_id
            LIMIT greatest(0,:capacity-(SELECT coalesce(sum(used),0) FROM active))
            """,
            capacity=self.policy.global_active,
            aging=self.policy.aging_seconds,
            sha=self.binding["policy_sha256"],
            owner=self.owner,
            consumer_seed=CONSUMER_SEED,
        ).all()

    def claim(self, conn, row):
        self.check(conn)
        if row["action"] == "cancel":
            return True
        if not any(candidate.run_id == row["run_id"] for candidate in self.eligible(conn)):
            return False
        execute(
            conn,
            "UPDATE execution.web_runs SET service_started_at=clock_timestamp() WHERE run_id=:r",
            r=row["run_id"],
        )
        return True

    def current_host_pin(self, conn, row):
        return (
            execute(
                conn,
                "SELECT body_hash=:pin FROM execution.web_requests "
                "WHERE owner=:owner AND idempotency_key='host_policy'",
                owner=self.owner,
                pin=row["payload"].get("host_policy_sha256"),
            ).scalar_one_or_none()
            is True
        )
