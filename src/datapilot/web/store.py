"""Host-only metadata. Command outbox is not an Agent scheduler or a checkpoint."""

import hashlib
import secrets
from contextlib import contextmanager, nullcontext
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import sqlalchemy as sa
from sqlalchemy.engine import make_url

from datapilot.contracts import AgentFailure
from datapilot.ingestion.common import digest
from datapilot.persistence.backend import execute, json_value
from datapilot.web import tenant_access
from datapilot.web.config import STRUCTURE_CACHE_VERSION
from datapilot.web.profiles import BUILTIN_PROFILE_IDS
from datapilot.web.service_quota import ServiceQuota


def deny(code="WEB_FORBIDDEN", message="Host authorization or source version is invalid"):
    raise AgentFailure(code, message)


def token_hash(value):
    return hashlib.sha256(value.encode()).hexdigest()


def dataset_payload(row, *, purpose=None):
    if not row or digest(row["payload"]) != row["payload_hash"]:
        deny()
    if row["payload"].get("purpose") != purpose:
        deny()
    schema = row["payload"]["schema"]
    if (schema["dataset_id"], schema["version"], schema["source_sha256"]) != (
        row["dataset_id"],
        row["version"],
        row["source_sha256"],
    ):
        deny()
    return row["payload"]


class WebStore:
    def __init__(self, url, policy):
        if make_url(url).username != "datapilot_web":
            deny("ROLE_UNSAFE", "Use the isolated Web metadata identity")
        self.quota = ServiceQuota(policy) if policy.service_policy else None
        if self.quota:
            tier = self.quota.tier
            policy = policy.model_copy(
                update={
                    **tier.effective_features(policy),
                    "max_workers": min(policy.max_workers, tier.max_active),
                }
            )
            self.quota.binding["owner_slots"] = policy.max_workers
        self.policy = policy
        if policy.tenant:
            from datapilot.db.tenant_cell import assert_cell

            if url != policy.tenant.urls["web"].get_secret_value():
                deny("WEB_FORBIDDEN", "Web store must use its trusted cell role")
            assert_cell(url, str(policy.tenant.tenant_id))
        # Process-local trusted host provider; never reconstructed from an outbox payload.
        self.settings_provider = None
        self.engine = sa.create_engine(
            url, hide_parameters=True, connect_args={"connect_timeout": 5}
        )
        with self.engine.connect() as conn:
            if (
                not policy.tenant
                and conn.exec_driver_sql(
                    "SELECT to_regprocedure('execution.p10a_current_tenant()') IS NOT NULL"
                ).scalar_one()
                and conn.exec_driver_sql(
                    "SELECT execution.p10a_current_tenant() IS NOT NULL"
                ).scalar_one()
            ):
                self.close()
                deny("WEB_FORBIDDEN", "A bound tenant cell cannot use the legacy host")
            flags = conn.exec_driver_sql(
                "SELECT rolsuper OR rolcreatedb OR rolcreaterole OR rolreplication "
                "OR rolbypassrls OR rolinherit FROM pg_roles WHERE rolname=current_user"
            ).scalar_one()
            members = conn.exec_driver_sql(
                "SELECT count(*) FROM pg_auth_members WHERE "
                "member=(SELECT oid FROM pg_roles WHERE rolname=current_user)"
            ).scalar_one()
            ddl = conn.exec_driver_sql(
                "SELECT has_schema_privilege(current_user,'execution','CREATE') OR "
                "has_table_privilege(current_user,'execution.runs','DELETE')"
            ).scalar_one()
            if flags or members or ddl:
                self.close()
                deny("ROLE_UNSAFE", "Web role must have no inherited, DDL or runtime-delete power")

    def close(self):
        self.engine.dispose()

    def effective_settings(self, settings):
        if self.policy.tenant:
            settings = self.policy.tenant.settings(settings)
        return self.quota.tier.effective_settings(settings) if self.quota else settings

    def host_settings_hash(self, settings):
        excluded = {
            "api_key",
            "reader_database_url",
            "upload_reader_database_url",
            "runtime_database_url",
            "rag_reader_database_url",
        }
        identities = {}
        for name in excluded - {"api_key"}:
            secret = getattr(settings, name)
            if secret:
                u = make_url(secret.get_secret_value())
                identities[name] = {
                    "host": u.host,
                    "port": u.port,
                    "database": u.database,
                    "role": u.username,
                }
        return digest(
            {
                "owner": self.policy.owner,
                "settings": settings.execution_policy(),
                "identities": identities,
                **(
                    {"tenant_cell": self.policy.tenant.binding()}
                    if getattr(self.policy, "tenant", None)
                    else {}
                ),
                **(
                    {"service_policy": self.quota.binding}
                    if getattr(self.policy, "service_policy", None)
                    else {}
                ),
                **(
                    {"exact_metric_cache": "p11c-exact-v1"}
                    if getattr(self.policy, "exact_metric_cache", False)
                    else {}
                ),
                **(
                    {"structural_metric_cache": STRUCTURE_CACHE_VERSION}
                    if getattr(self.policy, "structural_metric_cache", False)
                    else {}
                ),
                **(
                    {"deterministic_metric_fallback": "p11c-preissue-v1"}
                    if getattr(self.policy, "deterministic_metric_fallback", False)
                    else {}
                ),
                **(
                    {"rag_embedding_profile": self.policy.rag_embedding_profile}
                    if self.policy.rag_embedding_profile
                    else {}
                ),
            }
        )

    def publish_host_settings(self, settings, *, profiles=None, disable_profiles=False):
        # Only the trusted API configuration lifecycle calls this; workers only compare.
        with self.transaction() as conn:
            if self.quota:
                self.quota.publish(conn)
            else:
                ServiceQuota.check_legacy(conn)
            self._lock_owner(conn)
            profile_id = None
            if profiles is not None:
                profile_id, settings = self.resolve_model_profile(profiles, settings, conn=conn)
            elif disable_profiles and not self.policy.tenant:
                execute(
                    conn,
                    "UPDATE execution.web_requests SET retired=true WHERE owner=:o "
                    "AND idempotency_key='host_model_profile' AND operation='host_model_profile'",
                    o=self.policy.owner,
                )
            self._put_host_record(
                conn, "host_policy", "host_policy", self.host_settings_hash(settings)
            )
            return profile_id, settings

    def _lock_owner(self, conn):
        execute(
            conn, "SELECT pg_advisory_xact_lock(hashtextextended(:o,6153))", o=self.policy.owner
        )

    def _put_host_record(self, conn, name, object_id, hashed):
        execute(
            conn,
            "INSERT INTO execution.web_requests "
            "(owner,idempotency_key,operation,body_hash,object_id,response) "
            "VALUES (:o,:n,:n,:h,:id,'{}'::jsonb) "
            "ON CONFLICT(owner,idempotency_key) DO UPDATE SET "
            "body_hash=EXCLUDED.body_hash,object_id=EXCLUDED.object_id,retired=false",
            o=self.policy.owner,
            n=name,
            h=hashed,
            id=object_id,
        )

    def _model_profile(self, conn):
        return execute(
            conn,
            "SELECT object_id,body_hash FROM execution.web_requests WHERE owner=:o "
            "AND idempotency_key='host_model_profile' AND operation='host_model_profile' "
            "AND NOT retired",
            o=self.policy.owner,
        ).one_or_none()

    def resolve_model_profile(self, profiles, settings, *, conn=None):
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            saved = self._model_profile(conn)
            if saved is None:
                return None, settings
            profile_id, pinned_hash = saved
            if profiles.configured(profile_id):
                candidate = self.effective_settings(profiles.settings_for(profile_id))
                if self.host_settings_hash(candidate) == pinned_hash:
                    return profile_id, candidate
            deny("RECOVERY_VERSION", "Saved model profile is unavailable or has changed")

    def active_profile_id(self):
        with self.transaction() as conn:
            saved = self._model_profile(conn)
            return saved.object_id if saved else None

    def set_active_profile(self, profile_id, settings, *, current, key, confirmed):
        if self.policy.tenant:
            deny()
        with self.transaction() as conn:
            if self.quota:
                self.quota.lock(conn)
            else:
                ServiceQuota.check_legacy(conn)
            self._lock_owner(conn)
            current_id, current_settings = current
            self.check_host_settings(current_settings, conn=conn)
            saved = self._model_profile(conn)
            if (saved.object_id if saved else None) != current_id:
                deny("RECOVERY_VERSION", "Current model profile changed")
            selection = digest({"profile_id": profile_id, "confirmed": confirmed})
            old = execute(
                conn,
                "SELECT operation,body_hash,retired FROM execution.web_requests "
                "WHERE owner=:o AND idempotency_key=:k",
                o=self.policy.owner,
                k=key,
            ).one_or_none()
            if old:
                if old.retired:
                    deny("WEB_EXPIRED", "The original command has expired")
                if (old.operation, old.body_hash) != ("model_select", selection):
                    deny("WEB_IDEMPOTENCY_CONFLICT", "Key is bound to another request")
                return False
            if execute(
                conn,
                "SELECT EXISTS (SELECT 1 FROM execution.web_runs WHERE "
                "owner=:o AND command_seq>processed_seq AND expires_at>now())",
                o=self.policy.owner,
            ).scalar_one():
                deny("WEB_BUSY", "有任务正在执行中，请等待完成或取消后再切换模型 Profile")
            execute(
                conn,
                "INSERT INTO execution.web_requests "
                "(owner,idempotency_key,operation,body_hash,object_id,response) "
                "VALUES (:o,:k,'model_select',:h,:id,'{}'::jsonb)",
                o=self.policy.owner,
                k=key,
                h=selection,
                id=profile_id,
            )
            hashed = self.host_settings_hash(settings)
            self._put_host_record(conn, "host_model_profile", profile_id, hashed)
            self._put_host_record(conn, "host_policy", "host_policy", hashed)
            return True

    def _host_policy_hash(self, conn):
        return execute(
            conn,
            "SELECT body_hash FROM execution.web_requests WHERE owner=:o "
            "AND idempotency_key='host_policy' AND operation='host_policy' FOR SHARE",
            o=self.policy.owner,
        ).scalar_one_or_none()

    def check_host_settings(self, settings, *, conn=None):
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            if self.quota:
                self.quota.check(conn)
            else:
                ServiceQuota.check_legacy(conn)
            actual = self._host_policy_hash(conn)
        if actual != self.host_settings_hash(settings):
            deny("RECOVERY_VERSION", "Current host policy differs; reauthorization is required")

    @contextmanager
    def transaction(self):
        with self.engine.begin() as conn:
            yield conn

    def active_session(self, conn, actor):
        expiry = execute(
            conn,
            "SELECT expires_at FROM execution.web_sessions WHERE session_hash=:s "
            "AND owner=:o AND expires_at>clock_timestamp() FOR SHARE",
            s=actor,
            o=self.policy.owner,
        ).scalar_one_or_none()
        if expiry is None:
            deny("WEB_FORBIDDEN", "Current host session is required")
        if self.policy.tenant:
            tenant_access.session_principal(conn, self.policy.tenant, actor)
        return expiry

    def session(self, authority=None):
        token, csrf = secrets.token_urlsafe(32), secrets.token_urlsafe(32)
        with self.transaction() as conn:
            expiry = datetime.now(UTC) + timedelta(hours=8)
            principal = None
            if self.policy.tenant:
                if authority is None:
                    tenant_access.reject()
                subject, expiry = authority
                principal = tenant_access.membership(conn, self.policy.tenant, subject)
            key = token_hash(token)
            execute(
                conn,
                "INSERT INTO execution.web_sessions "
                "(session_hash,owner,csrf_hash,expires_at) VALUES (:s,:o,:c,:e)",
                s=key,
                o=self.policy.owner,
                c=token_hash(csrf),
                e=expiry,
            )
            if principal:
                execute(
                    conn,
                    "INSERT INTO execution.p10a_session_authority(session_hash,subject,epoch,role) "
                    "VALUES (:s,:subject,:epoch,:role)",
                    s=key,
                    subject=principal.subject,
                    epoch=principal.epoch,
                    role=principal.role,
                )
        return token, csrf

    def authenticate(self, token, csrf=None, *, with_principal=False):
        if not token or len(token) > 128:
            deny()
        with self.transaction() as conn:
            row = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_sessions WHERE session_hash=:s",
                    s=token_hash(token),
                )
                .mappings()
                .one_or_none()
            )
            if (
                not row
                or row["owner"] != self.policy.owner
                or row["expires_at"] <= datetime.now(UTC)
            ):
                deny()
            if csrf is not None and not secrets.compare_digest(row["csrf_hash"], token_hash(csrf)):
                deny("WEB_CSRF", "A current host session and CSRF token are required")
            key = row["session_hash"]
            principal = (
                tenant_access.session_principal(conn, self.policy.tenant, key)
                if self.policy.tenant
                else None
            )
        return (key, principal) if with_principal else key

    def put_upload(self, upload_id, payload, *, conn=None):
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            execute(
                conn,
                "INSERT INTO execution.web_uploads "
                "(upload_id,owner,payload,payload_hash,expires_at) "
                "VALUES (:id,:o,CAST(:p AS jsonb),:h,:e) "
                "ON CONFLICT(upload_id) DO UPDATE SET payload=EXCLUDED.payload,"
                "payload_hash=EXCLUDED.payload_hash WHERE web_uploads.owner=EXCLUDED.owner",
                id=upload_id,
                o=self.policy.owner,
                p=json_value(payload),
                h=digest(payload),
                e=datetime.now(UTC) + timedelta(seconds=self.policy.ttl_seconds),
            )

    def upload(self, upload_id, *, conn=None, update=False):
        lock = " FOR UPDATE" if update else (" FOR SHARE" if conn is not None else "")
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            row = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_uploads WHERE upload_id=:id "
                    "AND owner=:o AND expires_at>now()" + lock,
                    id=upload_id,
                    o=self.policy.owner,
                )
                .mappings()
                .one_or_none()
            )
        if not row or digest(row["payload"]) != row["payload_hash"]:
            deny()
        return row["payload"]

    def grant(self, schema, *, purpose=None):
        payload = {"schema": schema.model_dump(mode="json"), "semantics": [], "metrics": []}
        if purpose is not None:
            payload["purpose"] = purpose
        with self.transaction() as conn:
            execute(
                conn,
                "INSERT INTO execution.web_datasets "
                "(owner,dataset_id,version,source_sha256,payload,payload_hash) "
                "VALUES (:o,:id,:v,:s,CAST(:p AS jsonb),:h) ON CONFLICT DO NOTHING",
                o=self.policy.owner,
                id=schema.dataset_id,
                v=schema.version,
                s=schema.source_sha256,
                p=json_value(payload),
                h=digest(payload),
            )

    def dataset(self, id_, version, *, purpose=None):
        with self.transaction() as conn:
            return dataset_payload(self.dataset_grant(conn, id_, version), purpose=purpose)

    def dataset_grant(self, conn, id_, version):
        return (
            execute(
                conn,
                "SELECT * FROM execution.web_datasets WHERE owner=:o "
                "AND dataset_id=:id AND version=:v AND enabled FOR SHARE",
                o=self.policy.owner,
                id=id_,
                v=version,
            )
            .mappings()
            .one_or_none()
        )

    def datasets(self, *, offset=0, limit=100):
        if not 0 <= offset <= 1_000_000 or not 1 <= limit <= 100:
            deny("WEB_PAGE", "Use a bounded dataset page")
        with self.transaction() as conn:
            return [
                dataset_payload(r)
                for r in execute(
                    conn,
                    "SELECT * FROM execution.web_datasets "
                    "WHERE owner=:o AND enabled AND payload->>'purpose' IS NULL "
                    "ORDER BY dataset_id,version LIMIT :n OFFSET :off",
                    o=self.policy.owner,
                    n=limit + 1,
                    off=offset,
                )
                .mappings()
                .all()
            ]

    def has_dataset(self, id_):
        with self.transaction() as conn:
            return (
                execute(
                    conn,
                    "SELECT 1 FROM execution.web_datasets WHERE owner=:o AND dataset_id=:id "
                    "AND enabled AND payload->>'purpose' IS NULL LIMIT 1",
                    o=self.policy.owner,
                    id=id_,
                ).first()
                is not None
            )

    def definition(self, record, kind, *, purpose=None):
        with self.transaction() as conn:
            row = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_datasets WHERE owner=:o "
                    "AND dataset_id=:id AND version=:v AND enabled FOR UPDATE",
                    o=self.policy.owner,
                    id=record.dataset_id,
                    v=record.dataset_version,
                )
                .mappings()
                .one_or_none()
            )
            p = dataset_payload(row, purpose=purpose)
            value = record.model_dump(mode="json")
            if value not in p[kind]:
                p[kind].append(value)
            execute(
                conn,
                "UPDATE execution.web_datasets SET payload=CAST(:p AS jsonb),"
                "payload_hash=:h WHERE owner=:o AND dataset_id=:id AND version=:v",
                p=json_value(p),
                h=digest(p),
                o=self.policy.owner,
                id=record.dataset_id,
                v=record.dataset_version,
            )

    def corpus(self, target, pin):
        payload = pin.model_dump(mode="json")
        with self.transaction() as conn:
            execute(
                conn,
                "INSERT INTO execution.web_corpora "
                "(owner,corpus_id,index_version,dataset_id,dataset_version,payload,payload_hash) "
                "VALUES (:o,:id,:v,:d,:dv,CAST(:p AS jsonb),:h) ON CONFLICT DO NOTHING",
                o=self.policy.owner,
                id=target.corpus_id,
                v=pin.index_version,
                d=target.dataset_id,
                dv=target.dataset_version,
                p=json_value(payload),
                h=digest(payload),
            )

    def corpora(self, *, corpus_id=None, conn=None):
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            rows = (
                execute(
                    conn,
                    "SELECT c.*,d.payload AS dataset_payload,"
                    "d.payload_hash AS dataset_payload_hash,"
                    "d.source_sha256 FROM execution.web_corpora c "
                    "JOIN execution.web_datasets d ON d.owner=c.owner "
                    "AND d.dataset_id=c.dataset_id AND d.version=c.dataset_version "
                    "WHERE c.owner=:o AND d.enabled "
                    "AND (CAST(:id AS text) IS NULL OR c.corpus_id=:id) "
                    "ORDER BY c.corpus_id,c.index_version LIMIT 100 FOR SHARE OF c",
                    o=self.policy.owner,
                    id=corpus_id,
                )
                .mappings()
                .all()
            )
        for row in rows:
            if digest(row["payload"]) != row["payload_hash"]:
                deny()
            from datapilot.rag.contracts import CorpusPin

            pin = CorpusPin.model_validate(row["payload"])
            if (pin.corpus_id, pin.index_version) != (row["corpus_id"], row["index_version"]):
                deny()
            dataset_payload(
                {
                    "dataset_id": row["dataset_id"],
                    "version": row["dataset_version"],
                    "source_sha256": row["source_sha256"],
                    "payload": row["dataset_payload"],
                    "payload_hash": row["dataset_payload_hash"],
                }
            )
        return rows

    def run(self, run_id, conn=None):
        if conn is None:
            with self.transaction() as c:
                return self.run(run_id, c)
        row = (
            execute(
                conn,
                "SELECT * FROM execution.web_runs WHERE run_id=:id "
                "AND owner=:o AND expires_at>now() FOR UPDATE",
                id=run_id,
                o=self.policy.owner,
            )
            .mappings()
            .one_or_none()
        )
        if not row or digest(row["payload"]) != row["payload_hash"]:
            deny()
        if self.policy.tenant and tenant_access.actor(self.policy.tenant):
            tenant_access.authorize_run(conn, self.policy.tenant, row)
        return dict(row)

    def check_tenant_run(self, conn, row):
        if self.policy.tenant:
            tenant_access.authorize_run(conn, self.policy.tenant, row)

    def confirm_tenant_read(self, run_id, actor):
        if self.policy.tenant:
            with self.transaction() as conn:
                self.run(run_id, conn)
                self.active_session(conn, actor)

    def _tenant_request_key(self, key):
        principal = tenant_access.actor(self.policy.tenant)
        if not principal:
            return key
        return "tenant-" + digest({"subject": principal.subject, "key": key})

    @staticmethod
    def check_idempotency(key):
        if (
            not 8 <= len(key) <= 128
            or not all(c.isalnum() or c in "_-" for c in key)
            or key in {"host_policy", "host_model_profile"}
        ):
            deny("WEB_IDEMPOTENCY", "Use an 8-128 character idempotency key")

    def check_task_profile(self, conn, payload):
        if self.policy.tenant:
            return
        pinned_id = payload.get("model_profile_id")
        saved = self._model_profile(conn)
        if saved is None and pinned_id is None:
            return
        policy_hash = self._host_policy_hash(conn)
        active_id = saved.object_id if saved and saved.body_hash == policy_hash else None
        expected_id = None if active_id in BUILTIN_PROFILE_IDS else active_id
        if pinned_id != expected_id or (
            active_id and payload.get("host_policy_sha256", policy_hash) != policy_hash
        ):
            deny("RECOVERY_VERSION", "Current model profile differs from the task policy")

    def replay(self, key, operation, body, run_id=None):
        key = self._tenant_request_key(key)
        hashed = digest(
            {"owner": self.policy.owner, "operation": operation, "run_id": run_id, "body": body}
        )
        with self.transaction() as conn:
            old = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_requests WHERE owner=:o AND idempotency_key=:k",
                    o=self.policy.owner,
                    k=key,
                )
                .mappings()
                .one_or_none()
            )
            if not old:
                return None
            if old["retired"]:
                deny("WEB_EXPIRED", "The original command has expired")
            if (old["operation"], old["body_hash"]) != (operation, hashed):
                deny("WEB_IDEMPOTENCY_CONFLICT", "Key is bound to another request")
            self.run(old["object_id"], conn)
            return old["response"]

    def command(
        self,
        key,
        operation,
        body,
        *,
        run_id=None,
        payload=None,
        no_op=False,
        conn=None,
        cache_actor=None,
    ):
        """Serialize identical requests and changes to one run in a single PG transaction."""
        self.check_idempotency(key)
        principal = tenant_access.actor(self.policy.tenant, required=True)
        if (
            principal
            and principal.role == "analyst"
            and (
                operation == "approve" or (operation == "create" and not payload["require_review"])
            )
        ):
            deny("WEB_FORBIDDEN", "An authorized reviewer must approve this tenant task")
        key = self._tenant_request_key(key)
        hashed = digest(
            {"owner": self.policy.owner, "operation": operation, "run_id": run_id, "body": body}
        )
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            if self.quota:
                self.quota.lock(conn)
            else:
                ServiceQuota.check_legacy(conn)
            self._lock_owner(conn)
            execute(
                conn,
                "SELECT pg_advisory_xact_lock(hashtextextended(:key,6154))",
                key=self.policy.owner + ":" + key,
            )
            old = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_requests WHERE owner=:o AND idempotency_key=:k",
                    o=self.policy.owner,
                    k=key,
                )
                .mappings()
                .one_or_none()
            )
            if old:
                if old["retired"]:
                    deny("WEB_EXPIRED", "The original command has expired")
                if old["operation"] != operation:
                    deny("WEB_IDEMPOTENCY_CONFLICT", "Key is bound to another request")
                original = self.run(old["object_id"], conn)
                if (old["operation"], old["body_hash"]) != (operation, hashed):
                    # Only the additive Web policy pin may differ on an upgrade retry.
                    # Return the OLD acknowledgement; never upgrade the saved task's authority.
                    legacy = {k: v for k, v in body.items() if k != "host_policy_sha256"}
                    legacy_hash = digest(
                        {
                            "owner": self.policy.owner,
                            "operation": operation,
                            "run_id": run_id,
                            "body": legacy,
                        }
                    )
                    if not (
                        operation == old["operation"] == "create"
                        and "host_policy_sha256" not in original["payload"]
                        and original["payload"] == legacy
                        and old["body_hash"] == legacy_hash
                    ):
                        deny("WEB_IDEMPOTENCY_CONFLICT", "Key is already bound to another request")
                return old["response"]
            if (
                principal
                and tenant_access.membership(
                    conn,
                    self.policy.tenant,
                    principal.subject,
                    principal.epoch,
                ).role
                != principal.role
            ):
                tenant_access.reject()
            if operation == "create":
                self.check_task_profile(conn, payload)
                if self.quota:
                    if payload.get("service_policy") != self.quota.binding:
                        deny("RECOVERY_IDENTITY", "Command must bind the trusted service policy")
                    self.quota.admit(conn)
                else:
                    count = execute(
                        conn,
                        "SELECT count(*) FROM execution.web_runs WHERE "
                        "owner=:o AND command_seq>processed_seq AND expires_at>now()",
                        o=self.policy.owner,
                    ).scalar_one()
                    if count >= self.policy.max_pending:
                        deny("WEB_QUEUE_FULL", "Local pending task limit reached")
                run_id = str(uuid4())
                execute(
                    conn,
                    "INSERT INTO execution.web_runs "
                    "(run_id,owner,payload,payload_hash,action,expires_at) "
                    "VALUES (:id,:o,CAST(:p AS jsonb),:h,'start',:e)",
                    id=run_id,
                    o=self.policy.owner,
                    p=json_value(payload),
                    h=digest(payload),
                    e=datetime.now(UTC) + timedelta(seconds=self.policy.ttl_seconds),
                )
            else:
                row = self.run(run_id, conn)
                if operation != "cancel":
                    self.check_task_profile(conn, row["payload"])
                if row["cancel_requested"] and operation != "cancel":
                    deny("CANCELLED", "Accepted cancellation cannot be reversed")
                if row["command_seq"] != row["processed_seq"]:
                    if operation != "cancel":
                        deny("WEB_BUSY", "An earlier command is still being processed")
                if self.quota and operation != "cancel" and not no_op:
                    if row["payload"].get("service_policy") != self.quota.binding:
                        deny("RECOVERY_VERSION", "Run service policy differs")
                    self.quota.admit(conn)
                if (
                    self.policy.reviewed_metric_policy
                    and operation == "approve"
                    and body.get("confirmed") is True
                    and cache_actor
                ):
                    from datapilot.web.metric_cache import bind_approval

                    bind_approval(conn, self, row, cache_actor)
                if no_op:
                    execute(
                        conn,
                        "UPDATE execution.web_runs SET command_seq=command_seq+1,"
                        "processed_seq=command_seq+1,updated_at=now() WHERE run_id=:id",
                        id=run_id,
                    )
                else:
                    execute(
                        conn,
                        "UPDATE execution.web_runs SET action=:a,"
                        "command_seq=command_seq+1,cancel_requested=cancel_requested OR :c,"
                        "updated_at=now() "
                        "WHERE run_id=:id",
                        a=operation,
                        c=operation == "cancel",
                        id=run_id,
                    )
            if self.quota and not no_op:
                self.quota.enqueue(conn, run_id, cancel=operation == "cancel")
            if principal:
                tenant_access.bind_command(
                    conn,
                    run_id,
                    1 if operation == "create" else row["command_seq"] + 1,
                    principal,
                    create=operation == "create",
                )
            response = {"schema_version": "api-v1", "run_id": run_id, "accepted": True}
            execute(
                conn,
                "INSERT INTO execution.web_requests "
                "(owner,idempotency_key,operation,body_hash,object_id,response) "
                "VALUES (:o,:k,:op,:h,:id,CAST(:r AS jsonb))",
                o=self.policy.owner,
                k=key,
                op=operation,
                h=hashed,
                id=run_id,
                r=json_value(response),
            )
            return response

    def dispatch_start(self, run_id):
        """Reuse the outbox status hint to bound launches; never replay a lost launch."""
        with self.transaction() as conn:
            if self.quota:
                self.quota.lock(conn)
                if not execute(
                    conn,
                    "SELECT pg_try_advisory_xact_lock(hashtextextended(:r,6155))",
                    r=run_id,
                ).scalar_one():
                    return None
            else:
                ServiceQuota.check_legacy(conn)
            seq, marked = self._start_dispatch(conn, run_id)
        if self.quota and marked:
            from datapilot.web.service_observation import observe_dispatch_block

            observe_dispatch_block(self, run_id)
        return seq

    def _start_dispatch(self, conn, run_id):
        row = self.run(run_id, conn)
        seq = row["command_seq"]
        if seq == row["processed_seq"]:
            return None, False
        if self.quota and row["action"] != "cancel":
            if row["payload"].get(
                "service_policy"
            ) != self.quota.binding or not self.quota.current_host_pin(conn, row):
                marked = self.mark(
                    run_id,
                    seq,
                    "blocked",
                    {
                        "code": "RECOVERY_VERSION",
                        "message": "服务策略已变更，须重新授权",
                        "retryable": False,
                        "manual_action_required": True,
                    },
                    conn=conn,
                )
                return None, marked
            if row["service_started_at"] is not None:
                return None, self.dispatch_failed(run_id, seq, conn=conn)
            if not any(candidate.run_id == run_id for candidate in self.quota.eligible(conn)):
                return None, False
        hint = row["status_hint"].split(":")
        previous = len(hint) == 3 and hint[1] == str(seq)
        if previous and not hint[2].isdigit():
            return None, self.dispatch_failed(run_id, seq, conn=conn)
        attempts = int(hint[2]) if previous else 0
        if previous and (hint[0] != "dispatch_busy" or attempts >= 3):
            return None, self.dispatch_failed(run_id, seq, conn=conn)
        execute(
            conn,
            "UPDATE execution.web_runs SET status_hint=:h,updated_at=now() WHERE run_id=:r",
            r=run_id,
            h=f"dispatching:{seq}:{attempts + 1}",
        )
        return seq, False

    def dispatch_failed(self, run_id, seq, *, conn=None):
        if conn is None:
            with self.transaction() as c:
                marked = self.dispatch_failed(run_id, seq, conn=c)
            if self.quota and marked:
                from datapilot.web.service_observation import observe_dispatch_block

                observe_dispatch_block(self, run_id)
            return marked
        return self.mark(
            run_id,
            seq,
            "blocked",
            {
                "code": "WEB_DISPATCH_FAILED",
                "message": "后台进程未确认完成；请人工核对，不自动重派",
                "retryable": False,
                "manual_action_required": True,
            },
            conn=conn,
        )

    def dispatch_busy(self, run_id, seq):
        # Exit 75 is reserved for failure to acquire a slot BEFORE any Runtime work.
        with self.transaction() as conn:
            row = self.run(run_id, conn)
            hint = row["status_hint"].split(":")
            if len(hint) != 3 or hint[:2] != ["dispatching", str(seq)]:
                return
            execute(
                conn,
                "UPDATE execution.web_runs SET status_hint=:h,updated_at=now() "
                "WHERE run_id=:r AND owner=:o AND command_seq=:s AND processed_seq<:s",
                o=self.policy.owner,
                r=run_id,
                s=seq,
                h=f"dispatch_busy:{seq}:{hint[2]}",
            )

    def pending(self):
        if self.quota:
            from datapilot.web.service_observation import observe_expired

            with self.transaction() as conn:
                self.quota.lock(conn)
                self.quota.check(conn)
                expired = self.quota.expire(conn)
                controls = (
                    execute(
                        conn,
                        "SELECT w.run_id FROM execution.web_runs w "
                        "JOIN execution.web_requests h ON h.owner=w.owner "
                        "AND h.idempotency_key='host_policy' WHERE w.owner=:o "
                        "AND w.command_seq>w.processed_seq AND w.expires_at>clock_timestamp() "
                        "AND (w.action='cancel' OR w.service_started_at IS NOT NULL OR "
                        "w.payload->'service_policy' IS DISTINCT FROM CAST(:binding AS jsonb) OR "
                        "w.payload->>'host_policy_sha256' IS DISTINCT FROM h.body_hash) "
                        "ORDER BY w.service_enqueued_at LIMIT 100",
                        o=self.policy.owner,
                        binding=json_value(self.quota.binding),
                    )
                    .scalars()
                    .all()
                )
                ready = controls + [
                    row.run_id
                    for row in self.quota.eligible(conn)
                    if row.owner == self.policy.owner and row.run_id not in controls
                ]
            observe_expired(self, expired)
            return ready
        with self.transaction() as conn:
            ServiceQuota.check_legacy(conn)
            return [
                r[0]
                for r in execute(
                    conn,
                    "SELECT run_id FROM execution.web_runs WHERE "
                    "owner=:o AND command_seq>processed_seq AND expires_at>now() "
                    "ORDER BY created_at LIMIT 100",
                    o=self.policy.owner,
                ).all()
            ]

    def claim_service_command(self, run_id, seq):
        if not self.quota:
            return True
        from datapilot.web.service_observation import observe_dispatch_block, observe_expired

        orphan = False
        with self.transaction() as conn:
            self.quota.lock(conn)
            expired = self.quota.expire(conn)
            row = self.run(run_id, conn)
            if row["command_seq"] != seq or row["processed_seq"] >= seq:
                claimed = False
            elif row["service_started_at"] is not None and row["action"] != "cancel":
                self.dispatch_failed(run_id, seq, conn=conn)
                claimed = False
                orphan = True
            elif (
                row["action"] != "cancel"
                and row["payload"].get("service_policy") != self.quota.binding
            ):
                deny("RECOVERY_VERSION", "Run service policy differs")
            else:
                claimed = self.quota.claim(conn, row)
        observe_expired(self, expired)
        if orphan:
            observe_dispatch_block(self, run_id)
        return claimed

    def mark(self, run_id, seq, status, error=None, *, conn=None):
        timings = (
            ",service_queue_ms=service_queue_ms+greatest(0,(extract(epoch FROM "
            "service_started_at-service_enqueued_at)*1000)::bigint),"
            "service_processing_ms=service_processing_ms+greatest(0,(extract(epoch FROM "
            "clock_timestamp()-service_started_at)*1000)::bigint)"
            if self.quota
            else ""
        )
        with self.transaction() if conn is None else nullcontext(conn) as conn:
            return execute(
                conn,
                "UPDATE execution.web_runs SET processed_seq=:s,status_hint=:st,"
                f"last_error=CAST(:e AS jsonb),updated_at=clock_timestamp(){timings} "
                "WHERE run_id=:id AND owner=:o AND command_seq=:s AND processed_seq<:s",
                s=seq,
                st=status,
                e=json_value(error),
                id=run_id,
                o=self.policy.owner,
            )
