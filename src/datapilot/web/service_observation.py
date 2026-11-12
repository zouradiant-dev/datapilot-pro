"""Best-effort, private P11D samples from existing outbox and Journal evidence."""

from datetime import UTC, datetime

from datapilot.ingestion.common import digest
from datapilot.persistence.backend import Backend, execute
from datapilot.persistence.provider_health import HealthWindow, ProviderHealth
from datapilot.reporting.contracts import CrossSourceReport
from datapilot.web.slo import append_observation, mark_observation_loss


def _stream(store):
    return store.policy.private_data_dir / "service-observations.jsonl"


def _append(store, kind, sample, binding):
    append_observation(
        _stream(store),
        kind,
        {
            **sample,
            "tier": binding["service_tier"],
            "policy_version": binding["policy_version"],
        },
    )


def observe_admission(store, started_at, latency, status, outcome, *, boundary_denial=False):
    if not outcome:
        if 200 <= status < 300:
            outcome = "accepted"
        else:
            outcome = {403: "forbidden", 429: "rate_limited"}.get(status, "error")
    _append(
        store,
        "admission",
        {
            "timestamp": started_at.isoformat(),
            "outcome": outcome,
            "latency_ms": latency,
            "expected_denial": (
                True
                if boundary_denial
                else False
                if outcome in {"accepted", "queue_full"}
                else None
            ),
            "denied_without_side_effects": True if boundary_denial else None,
        },
        store.quota.binding,
    )


def _task_sample(row, outcome, **fields):
    return {
        "timestamp": row["created_at"].isoformat(),
        "sample_id": row["run_id"],
        "revision": 2 * row["processed_seq"],
        "outcome": outcome,
        "end_to_end_ms": max(0, (row["updated_at"] - row["created_at"]).total_seconds() * 1000),
        "queue_ms": row["service_queue_ms"],
        "processing_ms": row["service_processing_ms"],
        "queue_deadline": (
            row["service_queue_deadline"].isoformat() if row["service_queue_deadline"] else None
        ),
        **fields,
    }


def observe_expired(store, expired):
    try:
        for row in expired:
            binding = row["payload"].get("service_policy")
            if binding:
                _append(store, "task", _task_sample(row, "queue_timeout"), binding)
    except (KeyError, TypeError, ValueError):
        mark_observation_loss(_stream(store))


def observe_pending(store, run_id):
    if not store.quota:
        return
    try:
        row = store.run(run_id)
        binding = row["payload"].get("service_policy")
        if binding and (
            row["processed_seq"] < row["command_seq"]
            or (row["status_hint"] in {"awaiting_review", "paused"})
        ):
            _append(
                store,
                "task",
                {
                    "timestamp": row["created_at"].isoformat(),
                    "sample_id": run_id,
                    "revision": 2 * row["command_seq"] - 1,
                    "outcome": "pending",
                },
                binding,
            )
    except Exception:
        mark_observation_loss(_stream(store))


def observe_dispatch_block(store, run_id):
    try:
        row = store.run(run_id)
        error = row["last_error"] or {}
        binding = row["payload"].get("service_policy")
        if (
            binding
            and row["command_seq"] == row["processed_seq"]
            and error.get("code") in {"WEB_DISPATCH_FAILED", "RECOVERY_VERSION"}
        ):
            _append(store, "task", _task_sample(row, "blocked", manual_intervention=True), binding)
    except Exception:
        mark_observation_loss(_stream(store))


def _observe_health(store, backend, routing):
    health = ProviderHealth(backend, routing.failover)
    with backend.transaction() as conn:
        now = execute(
            conn, "SELECT (extract(epoch FROM clock_timestamp())*1000)::bigint"
        ).scalar_one()
        for profile in routing.profiles:
            if profile.profile_id not in routing.allowed_profiles:
                continue
            snapshot = execute(
                conn,
                "SELECT state FROM execution.provider_health WHERE health_key=:key",
                key=health.key(profile),
            ).scalar_one_or_none()
            state = HealthWindow(routing.failover, snapshot, now).snapshot() if snapshot else None
            _append(
                store,
                "health",
                {
                    "timestamp": datetime.now(UTC).isoformat(),
                    "state": state["state"] if state and state["sample_count"] else "unknown",
                },
                store.quota.binding,
            )


def _model_evidence(store, settings, run_id, outcome, usage):
    result = {}
    source = {"local_mock": "mock", "provider_opt_in": "provider"}.get(
        store.policy.service_observation_context
    )
    if settings.llm_mode == "fake":
        source = "mock"
    if usage:
        result["charged_tokens"] = usage["total_tokens"]
        if source:
            result["usage_source"] = source
            if usage["usage_complete"]:
                result["tokens"] = usage["reported_tokens"]
    backend = Backend(settings.runtime_database_url.get_secret_value(), run_id, store.policy.owner)
    try:
        with backend.transaction() as conn:
            backend.authorize(conn)
            calls = (
                execute(
                    conn,
                    "SELECT status,model_route,usage FROM execution.calls "
                    "WHERE run_id=:r AND kind='model' ORDER BY call_key",
                    r=run_id,
                )
                .mappings()
                .all()
            )
        if source and calls:
            result["usage_source"] = source
        routed = [call for call in calls if call["model_route"]]
        routes = [call["model_route"] for call in routed]
        alternatives = [
            call
            for call in routed
            if call["model_route"].get("attempt_number") == 2 or call["model_route"].get("bypassed")
        ]
        result.update(
            route_versions=sorted({route["policy_version"] for route in routes}),
            provider_attempts=[route["attempt_id"] for route in routes][:20],
        )
        if alternatives:
            result["failover_eligible"] = True
            result["failover_succeeded"] = any(
                call["status"] == "complete" for call in alternatives
            )
        elif outcome == "uncertain":
            result["failover_eligible"] = False
        routing = settings.model_routing
        if routing and routing.failover:
            try:
                _observe_health(store, backend, routing)
            except Exception:
                pass  # Health samples are best effort and never change the breaker.
        if routing and source and calls and len(routed) == len(calls):
            priced = {profile.profile_id: profile for profile in routing.profiles}
            total, refs = 0, set()
            for call in routed:
                measured = call["usage"]
                profile = priced.get(call["model_route"]["profile_id"])
                if not profile or not measured:
                    break
                total += (
                    measured["input_tokens"] * profile.input_microusd_per_million
                    + measured["output_tokens"] * profile.output_microusd_per_million
                )
                refs.add((profile.price_source, profile.price_effective.isoformat()))
            else:
                result["estimated_cost_microusd"] = (total + 999_999) // 1_000_000
                result["estimate_price_ref"] = digest(sorted(refs))
        return result
    finally:
        backend.close()


def observe_run(store, run_id, seq, settings, *, result=None, error=None, cache_entry=None):
    try:
        row = store.run(run_id)
        if row["processed_seq"] != seq or row["command_seq"] != seq:
            return
        binding = row["payload"].get("service_policy")
        if not binding:
            return
        if error:
            outcome = "uncertain" if error["code"] == "RECOVERY_UNCERTAIN" else "blocked"
            report = None
        else:
            outcome = result["status"]
            report = result.get("cross_source_report")
            execution_error = result.get("error")
            if execution_error and execution_error.code == "RECOVERY_UNCERTAIN":
                outcome = "uncertain"
            elif isinstance(report, CrossSourceReport):
                outcome = report.business_completion.status
            elif outcome == "succeeded":
                # A successful graph without verified business evidence is insufficient.
                outcome = "failed"
            elif outcome not in {"unavailable", "failed", "blocked", "cancelled", "unsupported"}:
                return
        cache_hit = bool(row.get("cache_hit")) and isinstance(report, CrossSourceReport)
        cache_proof = {}
        if cache_hit and cache_entry is not None:
            metric = report.claims[0].metric
            observed = {
                "evidence": metric.evidence_id,
                "evidence_hash": metric.evidence_sha256,
                "verification": metric.verification.verification_id,
                "verification_hash": metric.verification_sha256,
            }
            matches = all(cache_entry.get(key) == value for key, value in observed.items())
            cache_proof = {
                "cache_false_hit": not matches,
                "cache_fresh": matches,
                "cache_proof_sha256": digest([row["cache_hit"]["entry_hash"], observed]),
            }
        try:
            model = _model_evidence(store, settings, run_id, outcome, (result or {}).get("usage"))
        except Exception:
            model = {}  # Missing audit evidence remains missing, independent of publication.
        resumed = row["action"] == "resume"
        recovery_proof, recovery_proven = None, None
        if resumed:
            if outcome == "completed":
                recovery_proof = result.get("recovery_proof_sha256")
                recovery_proven = True if recovery_proof else None
            else:
                recovery_proven = False
        sample = _task_sample(
            row,
            outcome,
            verified=outcome == "completed" and isinstance(report, CrossSourceReport),
            lawful_unavailable=(
                True if outcome == "unavailable" and isinstance(report, CrossSourceReport) else None
            ),
            recovery_attempted=resumed,
            recovery_proven=recovery_proven,
            recovery_proof_sha256=recovery_proof,
            manual_intervention=(
                outcome == "uncertain" or bool(error and error["manual_action_required"])
            ),
            cache_hit=cache_hit,
            cache_decision="verified_hit" if cache_hit else "no_published_hit",
            budget_token_limit=settings.max_total_tokens,
            budget_calls_limit=settings.max_model_calls,
            **cache_proof,
            **model,
        )
        _append(store, "task", sample, binding)
    except Exception:
        # No collector, exporter or file error may alter an acknowledged Run.
        mark_observation_loss(_stream(store))
