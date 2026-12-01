"""P15 trusted publication and transactional delivery to the local P6C inbox."""

from contextlib import contextmanager
from datetime import date, timedelta
from typing import Literal
from uuid import UUID, uuid4

from pydantic import Field, ValidationError, model_validator

from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import DatasetId, Version
from datapilot.ingestion.common import digest
from datapilot.ingestion.contracts import DTO, Digest, Name
from datapilot.operations.investigation import runtime_identity
from datapilot.operations.signal_host import SnapshotResolver
from datapilot.operations.signals import Held, Metric, Severity
from datapilot.persistence.backend import Backend, execute, json_value
from datapilot.rag.contracts import RagScope
from datapilot.web.store import deny

LEASE_SECONDS = 30
DELIVERY_TTL = timedelta(days=1)
PREFERENCE_TTL = timedelta(days=30)
COOLDOWN = timedelta(minutes=15)
BURST_WINDOW = timedelta(minutes=10)
BURST = 5
PENDING = 20


class Receipt(DTO):
    owner: str = Field(min_length=1, max_length=64)
    run_id: UUID
    signal_id: Digest
    policy_id: Name
    dataset_id: DatasetId
    dataset_version: Version
    source_sha256: Digest
    grant_hash: Digest
    generation: DatasetId
    runtime_sha256: Digest
    manifest_sha256: Digest
    report_sha256: Digest
    metric_id: Metric
    window_end: date
    severity: Severity
    completion: Literal["completed", "partial"]
    verified_goals: int = Field(ge=1, le=8)
    rag: RagScope | None = None

    @model_validator(mode="after")
    def one_authorized_corpus(self):
        if self.rag and (
            self.rag.owner != self.owner
            or self.rag.allow_saas
            or len(self.rag.corpora) != 1
            or [(b.dataset_id, b.version) for b in self.rag.datasets.bindings]
            != [(self.dataset_id, self.dataset_version)]
        ):
            raise ValueError("Background scope must match the publication source and owner")
        return self


class PreferencesUpdate(DTO):
    expected_version: int = Field(ge=0, le=2**53 - 1)
    subscribed: bool
    mute_seconds: int = Field(default=0, ge=0, le=86400)


class InboxFeedback(DTO):
    state: Literal["acknowledged", "ignored"]


class ApprovalRecord(DTO):
    decision: Literal["approved", "rejected"]


class DeliveryPolicyParams(DTO):
    """Bounded, versioned notification throttling and digest policy. Critical alerts never defer."""

    schema_version: Literal["p17-delivery-policy-v1"] = "p17-delivery-policy-v1"
    cooldown_minutes: int = Field(default=15, ge=5, le=1440)
    burst_window_minutes: int = Field(default=10, ge=5, le=120)
    burst_limit: int = Field(default=5, ge=1, le=50)
    pending_limit: int = Field(default=20, ge=1, le=100)
    digest_warning_only: bool = False


DEFAULT_P15_DELIVERY_PARAMS = DeliveryPolicyParams()


def db_now(conn):
    return conn.exec_driver_sql("SELECT clock_timestamp()").scalar_one()


def state_reason(
    latest,
    recent,
    pending,
    *,
    now,
    window,
    severity,
    policy: DeliveryPolicyParams | None = None,
):
    cfg = policy or DEFAULT_P15_DELIVERY_PARAMS
    if latest and window < latest["latest_window"]:
        return "stale_window"
    if cfg.digest_warning_only and severity == "warning":
        return "digest_deferred"
    if pending >= cfg.pending_limit or recent >= cfg.burst_limit:
        return "capacity"
    cooldown = timedelta(minutes=cfg.cooldown_minutes)
    if latest and latest["last_delivery"] and now - latest["last_delivery"] < cooldown:
        if severity != "critical" or latest["last_severity"] != "warning":
            return "cooldown"
    return None


class Delivery:
    def __init__(self, store, settings):
        if store.policy.tenant or settings.tenant_cell_id or not store.policy.proactive_delivery:
            deny("P15_DISABLED", "Trusted local delivery must be enabled by the host")
        if not settings.runtime_database_url:
            deny("P15_DISABLED", "A bound runtime is required")
        self.store, self.settings = store, settings
        self.owner = store.policy.owner
        self.runtime_sha256 = runtime_identity(settings)
        self.resolver = SnapshotResolver(settings, store)

    def owner_lock(self, conn):
        execute(
            conn, "SELECT pg_advisory_xact_lock(hashtextextended(:owner,61515))", owner=self.owner
        )

    def audit(self, conn, event, *, id_=None, version=None, actor=None):
        execute(
            conn,
            "INSERT INTO execution.p15_delivery_audit"
            "(owner,delivery_id,event,version,actor_sha256) "
            "VALUES (:owner,:id,:event,:version,:actor)",
            owner=self.owner,
            id=id_,
            event=event,
            version=version,
            actor=digest({"actor": actor, "owner": self.owner}) if actor else None,
        )

    def control(self, conn):
        return (
            conn.exec_driver_sql(
                "SELECT enabled,generation FROM execution.p15_delivery_control "
                "WHERE singleton FOR SHARE"
            )
            .mappings()
            .one()
        )

    def switch(self, enabled):
        with self.store.transaction() as conn:
            row = execute(
                conn,
                "UPDATE execution.p15_delivery_control "
                "SET enabled=:enabled,generation=generation+1 "
                "WHERE singleton AND enabled<>:enabled RETURNING generation",
                enabled=enabled,
            ).one_or_none()
            if row:
                self.audit(conn, "switch_on" if enabled else "switch_off", version=row.generation)
            return dict(self.control(conn))

    def preference(self, conn, *, lock=True):
        return (
            execute(
                conn,
                "SELECT * FROM execution.p15_preferences WHERE owner=:owner"
                + (" FOR SHARE" if lock else ""),
                owner=self.owner,
            )
            .mappings()
            .one_or_none()
        )

    @staticmethod
    def subscribed(pref, now):
        return bool(pref and pref["subscribed"] and pref["expires_at"] > now)

    def preferences(self, actor, change=None):
        with self.store.transaction() as conn:
            self.store.active_session(conn, actor)
            if change is not None:
                self.owner_lock(conn)
            pref = self.preference(conn)
            now = db_now(conn)
            version = pref["version"] if pref else 0
            if change is not None:
                if change.expected_version != version:
                    deny("P15_VERSION_CONFLICT", "Refresh the notification preference")
                version += 1
                until = (
                    now + timedelta(seconds=change.mute_seconds) if change.mute_seconds else None
                )
                pref = (
                    execute(
                        conn,
                        "INSERT INTO execution.p15_preferences VALUES "
                        "(:owner,:version,:subscribed,:muted,:expiry,:actor) "
                        "ON CONFLICT (owner) DO UPDATE SET version=EXCLUDED.version,"
                        "subscribed=EXCLUDED.subscribed,muted_until=EXCLUDED.muted_until,"
                        "expires_at=EXCLUDED.expires_at,actor_sha256=EXCLUDED.actor_sha256 "
                        "RETURNING *",
                        owner=self.owner,
                        version=version,
                        subscribed=change.subscribed,
                        muted=until if change.subscribed else None,
                        expiry=now + PREFERENCE_TTL if change.subscribed else now,
                        actor=digest({"actor": actor, "owner": self.owner}),
                    )
                    .mappings()
                    .one()
                )
                self.audit(
                    conn,
                    "preference_update" if change.subscribed else "preference_revoked",
                    version=version,
                    actor=actor,
                )
            return {
                "enabled": True,
                "version": version,
                "subscribed": self.subscribed(pref, now),
                "muted_until": pref["muted_until"] if pref else None,
                "expires_at": pref["expires_at"] if pref else None,
            }

    def admit(self, conn, projection, event, snapshot, rag, runtime):
        """Called only in the P14 verified-publication transaction."""
        control = self.control(conn)
        self.owner_lock(conn)
        pref = self.preference(conn)
        now = db_now(conn)
        report = projection["report"]
        receipt = Receipt(
            owner=self.owner,
            run_id=UUID(projection["run_id"]),
            signal_id=event.signal_id,
            policy_id=event.policy_id,
            dataset_id=event.dataset_id,
            dataset_version=event.dataset_version,
            source_sha256=event.source_sha256,
            grant_hash=snapshot.grant_hash,
            generation=snapshot.generation,
            runtime_sha256=self.runtime_sha256,
            manifest_sha256=runtime["manifest_hash"],
            report_sha256=digest(report),
            metric_id=event.metric_id,
            window_end=event.references[-1].window.end_exclusive,
            severity=event.severity,
            completion=projection["status"],
            verified_goals=len(report["business_completion"]["verified_goals"]),
            rag=rag,
        )
        family = digest(
            {
                "policy": event.policy_id,
                "metric": event.metric_id,
                "dataset": event.dataset_id,
                "version": event.dataset_version,
                "source": event.source_sha256,
                "metric_sha": event.metric_sha256,
                "semantic_sha": event.semantic_sha256,
            }
        )
        group = digest({"family": family, "window": str(receipt.window_end)})
        existing = (
            execute(
                conn,
                "SELECT id,status FROM execution.p15_outbox "
                "WHERE owner=:owner AND group_key=:group",
                owner=self.owner,
                group=group,
            )
            .mappings()
            .one_or_none()
        )
        if existing:
            return {
                "status": "duplicate",
                "delivery_id": str(existing["id"]),
                "outbox_status": existing["status"],
            }
        reason = self.policy_reason(control, pref, now)
        if reason is None:
            reason = self.admission_limit(conn, family, receipt, now)
        id_ = uuid4()
        status = "suppressed" if reason else "queued"
        execute(
            conn,
            "INSERT INTO execution.p15_outbox (owner,id,group_key,family_key,window_end,severity,"
            "receipt,receipt_sha256,generation,preference_version,status,reason,expires_at) "
            "VALUES (:owner,:id,:group,:family,:end,:severity,CAST(:receipt AS jsonb),:hash,"
            ":generation,:preference,:status,:reason,:expiry)",
            owner=self.owner,
            id=id_,
            group=group,
            family=family,
            end=receipt.window_end,
            severity=receipt.severity,
            receipt=json_value(receipt.model_dump(mode="json")),
            hash=digest(receipt),
            generation=control["generation"],
            preference=pref["version"] if pref else 0,
            status=status,
            reason=reason,
            expiry=min(now + DELIVERY_TTL, runtime["expires_at"]),
        )
        self.audit(conn, reason or status, id_=id_)
        return {"status": status, "delivery_id": str(id_), "reason": reason}

    def policy_reason(self, control, pref, now):
        if not control["enabled"]:
            return "delivery_stopped"
        if not self.subscribed(pref, now):
            return "unsubscribed"
        if pref["muted_until"] and pref["muted_until"] > now:
            return "muted"
        return None

    def admission_limit(self, conn, family, receipt, now):
        from datapilot.operations.evolution import load_active_delivery_policy

        _, policy = load_active_delivery_policy(conn, self.owner)
        latest = (
            execute(
                conn,
                "SELECT (SELECT max(window_end) FROM execution.p15_outbox "
                "WHERE owner=:owner AND family_key=:family) latest_window,"
                "recent.last_delivery,recent.last_severity FROM (SELECT 1) seed LEFT JOIN LATERAL "
                "(SELECT coalesce(sent_at,created_at) last_delivery,severity last_severity "
                "FROM execution.p15_outbox WHERE owner=:owner AND family_key=:family "
                "AND status IN ('queued','claimed','sent') "
                "ORDER BY created_at DESC LIMIT 1) recent ON true",
                owner=self.owner,
                family=family,
            )
            .mappings()
            .one()
        )
        totals = execute(
            conn,
            "SELECT count(*) FILTER (WHERE created_at>:since "
            "AND status IN ('queued','claimed','sent')),"
            "count(*) FILTER (WHERE expires_at>:now AND status IN ('queued','claimed')) "
            "FROM execution.p15_outbox WHERE owner=:owner",
            owner=self.owner,
            since=now - timedelta(minutes=policy.burst_window_minutes),
            now=now,
        ).one()
        return state_reason(
            latest if latest["latest_window"] is not None else None,
            *totals,
            now=now,
            window=receipt.window_end,
            severity=receipt.severity,
            policy=policy,
        )

    def read_receipt(self, row):
        try:
            receipt = Receipt.model_validate_json(json_value(row["receipt"]))
        except ValidationError:
            return None
        if receipt.owner != self.owner or digest(receipt) != row["receipt_sha256"]:
            return None
        return receipt

    @contextmanager
    def current(self, conn, receipt):
        """Hold the original Web source and runtime locks through the delivery decision."""
        if receipt is None or receipt.runtime_sha256 != self.runtime_sha256:
            yield False
            return
        try:
            self.resolver.recheck(conn, receipt, receipt)
        except (Held, AgentFailure):
            yield False
            return
        if receipt.rag:
            pin = receipt.rag.corpora[0]
            if not any(
                row["payload"] == pin.model_dump(mode="json")
                and (row["dataset_id"], row["dataset_version"])
                == (receipt.dataset_id, receipt.dataset_version)
                for row in self.store.corpora(corpus_id=pin.corpus_id, conn=conn)
            ):
                yield False
                return
        backend = Backend(
            self.settings.runtime_database_url.get_secret_value(), str(receipt.run_id), self.owner
        )
        try:
            with backend.engine.begin() as runtime:
                try:
                    row = backend.authorize(runtime)
                except AgentFailure as exc:
                    if exc.error.code not in {
                        "RECOVERY_FORBIDDEN",
                        "RECOVERY_EXPIRED",
                        "RECOVERY_IDENTITY",
                    }:
                        raise
                    yield False
                    return
                yield not row["cancelled"] and row["manifest_hash"] == receipt.manifest_sha256
        finally:
            backend.close()

    def row(self, conn, id_, *, lock=False):
        statement = "SELECT * FROM execution.p15_outbox WHERE owner=:owner AND id=:id"
        return (
            execute(
                conn,
                statement + (" FOR UPDATE" if lock else ""),
                owner=self.owner,
                id=id_,
            )
            .mappings()
            .one_or_none()
        )

    def transition(self, conn, id_, status, reason=None):
        execute(
            conn,
            "UPDATE execution.p15_outbox SET status=:status,reason=:reason,lease_token=NULL,"
            "lease_until=NULL,sent_at=CASE WHEN :status='sent' THEN clock_timestamp() END "
            "WHERE owner=:owner AND id=:id",
            owner=self.owner,
            id=id_,
            status=status,
            reason=reason,
        )
        self.audit(conn, reason or status, id_=id_)
        return {"status": status, "delivery_id": str(id_), "reason": reason}

    def claim(self):
        with self.store.transaction() as conn:
            row = (
                execute(
                    conn,
                    "SELECT id,attempts FROM execution.p15_outbox WHERE owner=:owner "
                    "AND (status='queued' OR "
                    "(status='claimed' AND lease_until<=clock_timestamp())) "
                    "ORDER BY created_at,id LIMIT 1 FOR UPDATE SKIP LOCKED",
                    owner=self.owner,
                )
                .mappings()
                .one_or_none()
            )
            if row is None:
                return {"status": "idle"}
            if row["attempts"] >= 3:
                return self.transition(conn, row["id"], "needs_reconciliation", "lease_exhausted")
            token = uuid4()
            execute(
                conn,
                "UPDATE execution.p15_outbox SET status='claimed',lease_token=:token,"
                "lease_until=clock_timestamp()+make_interval(secs=>:seconds),attempts=attempts+1 "
                "WHERE owner=:owner AND id=:id",
                owner=self.owner,
                id=row["id"],
                token=token,
                seconds=LEASE_SECONDS,
            )
            self.audit(conn, "claimed", id_=row["id"], version=row["attempts"] + 1)
            return {"status": "claimed", "id": row["id"], "token": token}

    def work_once(self, fault=None):
        claim = self.claim()
        if claim["status"] != "claimed":
            return claim
        if fault:
            fault("after_claim")
        outcome = self.finish(claim["id"], claim["token"], fault)
        if fault:
            fault("after_commit")
        return outcome

    def finish(self, id_, token, fault=None):
        with self.store.transaction() as conn:
            before = self.row(conn, id_)
            if not before or before["lease_token"] != token:
                return {"status": "lease_lost"}
            receipt = self.read_receipt(before)
            with self.current(conn, receipt) as valid:
                control = self.control(conn)
                self.owner_lock(conn)
                pref = self.preference(conn)
                row = self.row(conn, id_, lock=True)
                now = db_now(conn)
                if row["lease_token"] != token or row["lease_until"] <= now:
                    return {"status": "lease_lost"}
                if receipt is None:
                    return self.transition(conn, id_, "needs_reconciliation", "receipt_invalid")
                reason = self.policy_reason(control, pref, now)
                if reason is None and (
                    control["generation"] != row["generation"]
                    or pref["version"] != row["preference_version"]
                ):
                    reason = "policy_changed"
                if reason is None and (row["expires_at"] <= now or not valid):
                    reason = "expired" if row["expires_at"] <= now else "authorization_changed"
                if (
                    reason is None
                    and execute(
                        conn,
                        "SELECT 1 FROM execution.p15_outbox WHERE owner=:owner "
                        "AND family_key=:family AND window_end>:window AND status='sent' LIMIT 1",
                        owner=self.owner,
                        family=row["family_key"],
                        window=row["window_end"],
                    ).first()
                ):
                    reason = "stale_window"
                if reason:
                    return self.transition(conn, id_, "suppressed", reason)
                inserted = execute(
                    conn,
                    "INSERT INTO execution.p15_inbox(owner,id) VALUES (:owner,:id) "
                    "ON CONFLICT DO NOTHING RETURNING id",
                    owner=self.owner,
                    id=id_,
                ).scalar_one_or_none()
                if inserted is None:
                    return self.transition(conn, id_, "needs_reconciliation", "inbox_conflict")
                if fault:
                    fault("after_inbox_insert")
                execute(
                    conn,
                    "INSERT INTO execution.p15_action_proposals "
                    "VALUES (:owner,:id,'review_signal',:expiry)",
                    owner=self.owner,
                    id=id_,
                    expiry=row["expires_at"],
                )
                result = self.transition(conn, id_, "sent")
                conn.commit()  # Keep the runtime cancellation fence through inbox commit.
                return result

    def status(self, id_):
        with self.store.transaction() as conn:
            row = self.row(conn, id_)
            if row is None:
                deny("P15_NOT_FOUND", "No local delivery")
            state, reason = row["status"], row["reason"]
            if (
                state == "sent"
                and not execute(
                    conn,
                    "SELECT 1 FROM execution.p15_inbox i JOIN execution.p15_action_proposals p "
                    "USING(owner,id) WHERE i.owner=:owner AND i.id=:id",
                    owner=self.owner,
                    id=id_,
                ).first()
            ):
                state, reason = "needs_reconciliation", "inbox_missing"
            return {"status": state, "reason": reason, "attempts": row["attempts"]}

    def inbox(self, actor):
        with self.store.transaction() as conn:
            self.store.active_session(conn, actor)
            if not self.subscribed(self.preference(conn, lock=False), db_now(conn)):
                return []
            rows = (
                execute(
                    conn,
                    "SELECT o.*,i.state,i.delivered_at,p.kind,a.decision "
                    "FROM execution.p15_inbox i "
                    "JOIN execution.p15_outbox o USING(owner,id) "
                    "JOIN execution.p15_action_proposals p USING(owner,id) "
                    "LEFT JOIN execution.p15_approval_records a USING(owner,id) "
                    "WHERE i.owner=:owner AND o.status='sent' AND o.expires_at>clock_timestamp() "
                    "ORDER BY i.delivered_at DESC,i.id LIMIT 30",
                    owner=self.owner,
                )
                .mappings()
                .all()
            )
            items = []
            for row in rows:
                receipt = self.read_receipt(row)
                with self.current(conn, receipt) as valid:
                    if valid:
                        items.append(
                            {
                                "id": row["id"],
                                "run_id": receipt.run_id,
                                "metric_id": receipt.metric_id,
                                "window_end": receipt.window_end,
                                "severity": receipt.severity,
                                "completion": receipt.completion,
                                "verified_goals": receipt.verified_goals,
                                "state": row["state"],
                                "delivered_at": row["delivered_at"],
                                "proposal": row["kind"],
                                "decision": row["decision"],
                            }
                        )
            self.store.active_session(conn, actor)
            return items if self.subscribed(self.preference(conn), db_now(conn)) else []

    def act(self, actor, id_, *, feedback=None, decision=None):
        with self.store.transaction() as conn:
            self.store.active_session(conn, actor)
            row = self.row(conn, id_)
            receipt = self.read_receipt(row) if row and row["status"] == "sent" else None
            with self.current(conn, receipt) as valid:
                now = db_now(conn)
                if (
                    not valid
                    or row["expires_at"] <= now
                    or not self.subscribed(self.preference(conn), now)
                ):
                    deny("P15_NOT_FOUND", "No currently authorized local notification")
                item = (
                    execute(
                        conn,
                        "SELECT i.state,p.expires_at FROM execution.p15_inbox i "
                        "JOIN execution.p15_action_proposals p USING(owner,id) "
                        "WHERE i.owner=:owner AND i.id=:id FOR UPDATE OF i",
                        owner=self.owner,
                        id=id_,
                    )
                    .mappings()
                    .one_or_none()
                )
                if item is None or item["expires_at"] <= db_now(conn):
                    deny("P15_NOT_FOUND", "The notification has expired")
                if feedback is not None:
                    if item["state"] != feedback:
                        execute(
                            conn,
                            "UPDATE execution.p15_inbox SET state=:state "
                            "WHERE owner=:owner AND id=:id",
                            owner=self.owner,
                            id=id_,
                            state=feedback,
                        )
                        self.audit(conn, feedback, id_=id_, actor=actor)
                    conn.commit()
                    return {"state": feedback}
                existing = execute(
                    conn,
                    "SELECT decision FROM execution.p15_approval_records "
                    "WHERE owner=:owner AND id=:id",
                    owner=self.owner,
                    id=id_,
                ).scalar_one_or_none()
                if existing and existing != decision:
                    deny("P15_VERSION_CONFLICT", "An explicit decision is already recorded")
                if not existing:
                    execute(
                        conn,
                        "INSERT INTO execution.p15_approval_records"
                        "(owner,id,decision,actor_sha256) "
                        "VALUES (:owner,:id,:decision,:actor)",
                        owner=self.owner,
                        id=id_,
                        decision=decision,
                        actor=digest({"actor": actor, "owner": self.owner}),
                    )
                    self.audit(conn, decision, id_=id_, actor=actor)
                conn.commit()
                return {"decision": decision}
