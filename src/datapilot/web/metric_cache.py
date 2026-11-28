"""Private Web cache of verified P3 references for one reviewed metric."""

import unicodedata
from datetime import datetime, timedelta

from datapilot.harness.metric_verification import equal_value
from datapilot.ingestion.common import digest
from datapilot.persistence.backend import CACHE_WRITE_LOCK, execute, json_value
from datapilot.reporting.contracts import MetricBridge
from datapilot.semantics.contracts import COMPUTATION_VERSION
from datapilot.web.config import STRUCTURE_CACHE_VERSION
from datapilot.web.store import dataset_payload, deny

VERSION = "p11c-exact-v1"
STRUCTURE_FIELDS = frozenset(
    {
        "schema_version",
        "owner",
        "question",
        "datasets",
        "metrics",
        "document_goal",
        "causal_requested",
    }
)


def eligible(payload):
    scope = payload["report_scope"]
    metrics = scope["metrics"]
    if (
        payload.get("require_review")
        and not payload.get("rag_scope")
        and not scope.get("document_goal")
        and not scope.get("causal_requested")
        and not scope.get("unbound_metric_goals")
        and not scope.get("revenue_revision")
        and len(scope["datasets"]["bindings"]) == len(metrics) == 1
        and metrics[0]["metric_id"] == "paid_invoice_revenue"
        and metrics[0].get("intent", "measure") == "measure"
        and metrics[0].get("window") is not None
    ):
        return metrics[0]
    return None


def _grant(conn, store, metric):
    row = store.dataset_grant(conn, metric["dataset_id"], metric["dataset_version"])
    payload = dataset_payload(row)
    if not _metric_definition(payload, metric):
        deny("WEB_FORBIDDEN", "Current metric grant is required")
    return row


def _metric_definition(payload, metric):
    return next(
        (
            m
            for m in payload["metrics"]
            if all(m[k] == metric[k] for k in ("metric_id", "metric_version", "semantic_version"))
        ),
        None,
    )


def _host_policy(conn, owner):
    return execute(
        conn,
        "SELECT body_hash FROM execution.web_requests WHERE owner=:o "
        "AND idempotency_key='host_policy' AND operation='host_policy' FOR SHARE",
        o=owner,
    ).scalar_one_or_none()


def _structure_scope(payload):
    scope = payload["report_scope"]
    if (
        payload.get("structural_cache_policy") != STRUCTURE_CACHE_VERSION
        or scope.keys() != STRUCTURE_FIELDS
        or scope["question"] != payload["question"]
    ):
        deny("METRIC_REVIEW_REQUIRED", "The complete scope is not eligible for structural review")
    return {key: value for key, value in scope.items() if key != "question"}


def _review_hash(row, grant):
    payload = row["payload"]
    return digest(
        {
            "policy": STRUCTURE_CACHE_VERSION,
            "run_id": row["run_id"],
            "owner": row["owner"],
            "payload_sha256": row["payload_hash"],
            "question_sha256": digest({"question": payload["question"]}),
            "scope_sha256": digest(payload["report_scope"]),
            "generation": str(grant["cache_generation"]),
        }
    )


def review_structure(store, run_id, *, reviewed=False, confirm_hash=None, revoke=False):
    """Local operator stages a review. Web approval subsequently binds its session."""
    if (
        not store.policy.structural_metric_cache
        or (revoke and (reviewed or confirm_hash))
        or (not revoke and reviewed != bool(confirm_hash))
    ):
        deny("METRIC_REVIEW_REQUIRED", "Select a valid structural review operation")
    with store.transaction() as conn:
        row = store.run(run_id, conn)
        current = row["structural_review"]
        if revoke:
            if not current:
                deny("METRIC_REVIEW_REQUIRED", "No finite intent review to revoke")
            review = {**current, "state": "revoked"}
        else:
            store.check_tenant_run(conn, row)
            payload = row["payload"]
            metric = eligible(payload)
            _structure_scope(payload)
            if (
                metric is None
                or row["cancel_requested"]
                or row["status_hint"] != "awaiting_review"
                or row["command_seq"] != row["processed_seq"]
                or row["cache_approval"] is not None
                or _host_policy(conn, row["owner"]) != payload["host_policy_sha256"]
                or (current and current["state"] == "revoked")
            ):
                deny("METRIC_REVIEW_REQUIRED", "Review an eligible pending metric task")
            grant = _grant(conn, store, metric)
            definition = _metric_definition(grant["payload"], metric)
            if definition["definition"]["currency"] != "CNY":
                deny("METRIC_REVIEW_REQUIRED", "Structural review requires a confirmed CNY metric")
            review_hash = _review_hash(row, grant)
            if not reviewed:
                return {
                    "status": "review_required",
                    "review_sha256": review_hash,
                    "report_scope": payload["report_scope"],
                    "metric_contexts": payload["contexts"],
                    "sources": payload["sources"],
                }
            if review_hash != confirm_hash:
                deny("METRIC_REVIEW_STALE", "Review the current complete request")
            now = execute(conn, "SELECT clock_timestamp()").scalar_one()
            review = {
                "state": "reviewed",
                "review_sha256": review_hash,
                "expires_at": min(row["expires_at"], now + timedelta(minutes=15)).isoformat(),
            }
        execute(
            conn,
            "UPDATE execution.web_runs SET structural_review=CAST(:p AS jsonb) WHERE run_id=:r",
            r=run_id,
            p=json_value(review),
        )
    return {"status": review["state"], "review_sha256": review["review_sha256"]}


def _structure_receipt(conn, row, grant, actor):
    review = row["structural_review"]
    _structure_scope(row["payload"])
    if (
        not isinstance(review, dict)
        or review.get("state") != "reviewed"
        or review.get("review_sha256") != _review_hash(row, grant)
    ):
        deny("METRIC_REVIEW_STALE", "Finite intent review was revoked or changed")
    try:
        expiry = datetime.fromisoformat(review["expires_at"])
    except (KeyError, TypeError, ValueError):
        deny("METRIC_REVIEW_STALE", "Invalid finite intent expiry")
    now = execute(conn, "SELECT clock_timestamp()").scalar_one()
    if expiry.tzinfo is None or expiry <= now:
        deny("METRIC_REVIEW_STALE", "Finite intent review expired")
    return digest({"review": review, "actor": actor}), expiry


def bind_approval(conn, store, row, actor):
    metric = eligible(row["payload"])
    structural = store.policy.structural_metric_cache and row["structural_review"] is not None
    if metric is None or not (
        structural or store.policy.exact_metric_cache or store.policy.deterministic_metric_fallback
    ):
        return
    if row["cache_approval"] is not None or row["status_hint"] != "awaiting_review":
        deny("WEB_APPROVAL", "Cache admission requires the original review")
    grant = _grant(conn, store, metric)
    store.active_session(conn, actor)
    approval = {"actor": actor, "generation": str(grant["cache_generation"])}
    if structural:
        approval["structure_sha256"], _ = _structure_receipt(conn, row, grant, actor)
    execute(
        conn,
        "UPDATE execution.web_runs SET cache_approval=CAST(:p AS jsonb) WHERE run_id=:r",
        r=row["run_id"],
        p=json_value(approval),
    )


class ReviewedMetric:
    def __init__(self, store, row):
        self.store, self.run_id, self.owner = store, row["run_id"], store.policy.owner
        self.payload, self.approval = row["payload"], row["cache_approval"]
        self.metric = eligible(self.payload)
        self.outcome = "MISS"
        version = STRUCTURE_CACHE_VERSION if self.structural else VERSION
        self.scope_key = digest(
            [version, self.owner, self.payload["host_policy_sha256"], self.approval["generation"]]
        )
        scope = self.payload["report_scope"]
        scope_key_fields = (
            _structure_scope(self.payload)
            if self.structural
            else {**scope, "question": unicodedata.normalize("NFC", scope["question"]).strip()}
        )
        self.key = digest(
            {
                "scope": self.scope_key,
                "report": scope_key_fields,
                "contexts": self.payload["contexts"],
                "sources": self.payload["sources"],
                "tool": "scoped-mcp/recompute_metric",
                "computation": COMPUTATION_VERSION,
                "verifier": "six-layers-1",
                "document_index": "none",
            }
        )

    @property
    def structural(self):
        return "structure_sha256" in self.approval

    @property
    def cache_enabled(self):
        return self.store.policy.exact_metric_cache or self.structural

    def guard(self, conn):
        row = self.store.run(self.run_id, conn)
        if (
            row["payload"] != self.payload
            or row["cache_approval"] != self.approval
            or row["cancel_requested"]
            or _host_policy(conn, self.owner) != self.payload["host_policy_sha256"]
        ):
            deny("WEB_FORBIDDEN", "Reviewed run authority changed")
        grant = _grant(conn, self.store, self.metric)
        if (
            str(grant["cache_generation"]) != self.approval["generation"]
            or grant["source_sha256"] != self.payload["sources"][self.metric["dataset_id"]]
        ):
            deny("WEB_FORBIDDEN", "Reviewed source generation changed")
        expiry = self.store.active_session(conn, self.approval["actor"])
        if self.structural:
            receipt, expires = _structure_receipt(conn, row, grant, self.approval["actor"])
            if not self.store.policy.structural_metric_cache or (
                receipt != self.approval["structure_sha256"]
            ):
                deny("METRIC_REVIEW_STALE", "Finite intent receipt does not match this approval")
            expiry = min(expiry, expires)
        return row, min(expiry, row["expires_at"])

    def entry(self, conn):
        return (
            execute(
                conn,
                "SELECT * FROM execution.web_metric_cache WHERE cache_key=:k "
                "AND scope_key=:s AND expires_at>clock_timestamp() FOR SHARE",
                k=self.key,
                s=self.scope_key,
            )
            .mappings()
            .one_or_none()
        )

    def current_context(self, reporting):
        context = reporting.contexts[self.metric["goal_id"]]
        return (
            context is not None
            and context.definition.currency == "CNY"
            and self.payload["contexts"] == [context.context_sha256]
        )

    def candidate(self, reporting):
        if not self.cache_enabled or not self.current_context(reporting):
            return None
        with self.store.transaction() as conn:
            self.guard(conn)
            row = self.entry(conn)
        if row and digest(row["entry"]) != row["entry_hash"]:
            self.outcome = "INVALID"
            return None
        return row

    def allow_preissue_fallback(self, reporting):
        if not self.store.policy.deterministic_metric_fallback or not self.current_context(
            reporting
        ):
            return False
        with self.store.transaction() as conn:
            self.guard(conn)
        return True

    async def reuse(self, reporting):
        row = self.candidate(reporting)
        if row is None:
            return None
        item = row["entry"]
        required = {"evidence", "evidence_hash", "verification", "verification_hash", "observed"}
        if set(item) != required or not all(isinstance(value, str) for value in item.values()):
            self.outcome = "INVALID"
            return None
        try:
            observed = datetime.fromisoformat(item["observed"])
        except ValueError:
            self.outcome = "INVALID"
            return None
        if observed.tzinfo is None:
            self.outcome = "INVALID"
            return None
        request = reporting.requests[self.metric["goal_id"]]
        tools = reporting.tools[request.dataset_id]
        evidence = await tools.evidence(request.dataset_id, item["evidence"])
        verification = await tools.verification(request.dataset_id, item["verification"])
        if (
            digest(evidence) != item["evidence_hash"]
            or digest(verification) != item["verification_hash"]
            or verification.verdict != "verified"
            or evidence.proof is None
            or evidence.proof.status != "computed"
            or evidence.value is None
            or evidence.value.unit != "CNY"
        ):
            self.outcome = "INVALID"
            return None
        proof = await tools.recompute(request)
        if (
            proof.status != "computed"
            or proof != evidence.proof
            or not equal_value(proof.value, evidence.value)
        ):
            self.outcome = "STALE"
            return None
        bridge = MetricBridge(
            request=request,
            source_sha256=evidence.source_sha256,
            context=reporting.contexts[request.goal_id],
            evidence_id=evidence.evidence_id,
            evidence_sha256=item["evidence_hash"],
            query_sha256=evidence.query_sha256,
            result_sha256=evidence.result_sha256,
            verification=verification,
            verification_sha256=item["verification_hash"],
            verdict="verified",
            value=evidence.value,
            verified_at=observed,
        )
        reporting.proofs[evidence.evidence_id] = (evidence, verification)
        reporting.verify_metric(bridge)
        with self.store.transaction() as conn:
            current, _ = self.guard(conn)
            entry = self.entry(conn)
            if entry is None or entry["entry_hash"] != row["entry_hash"]:
                self.outcome = "STALE"
                return None
            hit = {"entry_hash": row["entry_hash"], "evidence": evidence.evidence_id}
            if current["cache_hit"] and current["cache_hit"] != hit:
                deny("RECOVERY_IDENTITY", "Cache result changed for this run")
            execute(
                conn,
                "UPDATE execution.web_runs SET cache_hit=CAST(:p AS jsonb) WHERE run_id=:r",
                r=self.run_id,
                p=json_value(hit),
            )
        self.outcome = "HIT_STRUCTURE" if self.structural else "HIT_EXACT"
        return bridge

    def _fill(self, conn, bridge, expiry):
        if bridge.verdict != "verified" or bridge.value.unit != "CNY":
            return
        item = {
            "evidence": bridge.evidence_id,
            "evidence_hash": bridge.evidence_sha256,
            "verification": bridge.verification.verification_id,
            "verification_hash": bridge.verification_sha256,
            "observed": bridge.verified_at.isoformat(),
        }
        until = min(expiry, bridge.verified_at + timedelta(minutes=15))
        execute(conn, CACHE_WRITE_LOCK)
        execute(
            conn,
            "INSERT INTO execution.web_metric_cache "
            "(cache_key,scope_key,entry,entry_hash,expires_at) "
            "SELECT :k,:s,CAST(:e AS jsonb),:h,:expiry WHERE :expiry>clock_timestamp() "
            "AND (EXISTS(SELECT 1 FROM execution.web_metric_cache WHERE cache_key=:k) OR "
            "((SELECT count(*) FROM execution.web_metric_cache)<256 AND "
            "(SELECT count(*) FROM execution.web_metric_cache WHERE scope_key=:s)<32)) "
            "ON CONFLICT(cache_key) DO UPDATE SET entry=EXCLUDED.entry,"
            "entry_hash=EXCLUDED.entry_hash,expires_at=EXCLUDED.expires_at "
            "WHERE execution.web_metric_cache.expires_at<=clock_timestamp()",
            k=self.key,
            s=self.scope_key,
            e=json_value(item),
            h=digest(item),
            expiry=until,
        )

    def publish(self, conn, row, expiry, result):
        report = result.get("cross_source_report")
        bridge = (
            report.claims[0].metric
            if result["status"] == "succeeded"
            and report
            and report.business_completion.status == "completed"
            and len(report.claims) == 1
            else None
        )
        if row["cache_hit"] and bridge:
            entry = self.entry(conn)
            if (
                entry is None
                or entry["entry_hash"] != row["cache_hit"]["entry_hash"]
                or digest(entry["entry"]) != entry["entry_hash"]
                or bridge.evidence_id != row["cache_hit"]["evidence"]
            ):
                deny("CACHE_STALE", "Cache observation expired before publication")
            return entry["entry"]
        elif bridge and self.cache_enabled:
            self._fill(conn, bridge, expiry)
        return None
