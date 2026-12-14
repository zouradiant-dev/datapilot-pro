"""Bounded outbox dispatch; ALL Agent execution remains in original P5B run_durable."""

import argparse
import asyncio
import json
import logging
import os
import subprocess
import sys
from contextlib import ExitStack, suppress

from langsmith import tracing_context
from sqlalchemy.exc import SQLAlchemyError

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.db.management import management_url
from datapilot.llm.drycleaning_planner import planner_transport
from datapilot.persistence.backend import Backend, execute
from datapilot.persistence.session import run_async, run_durable
from datapilot.rag.contracts import RagScope
from datapilot.reporting.contracts import ReportScope
from datapilot.web.config import load_policy
from datapilot.web.metric_cache import ReviewedMetric
from datapilot.web.profiles import ModelProfileCatalog
from datapilot.web.service import ProductService
from datapilot.web.service_observation import observe_run
from datapilot.web.service_quota import DOMAIN, ServiceQuota
from datapilot.web.store import WebStore
from datapilot.web.tenant_access import tenant_context

log = logging.getLogger(__name__)


def safe_error(exc):
    code = exc.error.code if isinstance(exc, AgentFailure) else "WEB_EXECUTION_ERROR"
    return {
        "code": code,
        "message": "执行未完成；检查任务状态后再决定是否恢复",
        "retryable": code in {"MODEL_TIMEOUT", "MODEL_RATE_LIMIT", "RECOVERY_BUSY"},
        "manual_action_required": code
        in {
            "RECOVERY_UNCERTAIN",
            "BUDGET_INVALID",
            "RECOVERY_CORRUPT",
            "RECOVERY_IDENTITY",
            "RECOVERY_POLICY_UNBOUND",
            "RECOVERY_VERSION",
            "CACHE_STALE",
            "METRIC_REVIEW_STALE",
            "WEB_DISPATCH_DENIED",
            "WEB_DISPATCH_UNAVAILABLE",
        },
    }


async def execute_one(settings, store, run_id, *, transport=None, fault=None, interrupt_after=None):
    with tenant_context(store.policy.tenant):
        return await _execute_one(
            settings,
            store,
            run_id,
            transport=transport,
            fault=fault,
            interrupt_after=interrupt_after,
        )


async def _execute_one(settings, store, run_id, *, transport, fault, interrupt_after):
    # Independent dispatch lease survives API restart. Original P5B lease still guards graph.
    with store.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as lock:
        acquired = execute(
            lock, "SELECT pg_try_advisory_lock(hashtextextended(:r,6155))", r=run_id
        ).scalar_one()
        if not acquired:
            return False
        slot = next(
            (
                s
                for s in range(store.policy.max_workers)
                if execute(
                    lock,
                    "SELECT pg_try_advisory_lock(hashtextextended(:host,6156))",
                    host=store.policy.owner + ":" + str(s),
                ).scalar_one()
            ),
            None,
        )
        if slot is None:
            execute(lock, "SELECT pg_advisory_unlock(hashtextextended(:r,6155))", r=run_id)
            return False
        global_slot = None
        legacy_lease = False
        try:
            if store.quota:
                global_slot = next(
                    (
                        s
                        for s in range(store.quota.policy.global_active)
                        if execute(
                            lock,
                            "SELECT pg_try_advisory_lock(hashtextextended(:key,6158))",
                            key=f"{DOMAIN}:{s}",
                        ).scalar_one()
                    ),
                    None,
                )
                if global_slot is None:
                    return False
            else:
                legacy_lease = ServiceQuota.try_legacy_worker_lease(lock)
                if not legacy_lease or ServiceQuota.domain_policy(lock) is not None:
                    return False
            row = store.run(run_id)
            if row["command_seq"] == row["processed_seq"]:
                return False
            seq = row["command_seq"]
            try:
                # The caller and persisted Settings are comparison inputs, never authority.
                current = store.settings_provider() if store.settings_provider else Settings()
                current = store.effective_settings(current)
                settings = store.effective_settings(settings)
                if store.host_settings_hash(settings) != store.host_settings_hash(current):
                    raise AgentFailure("RECOVERY_VERSION", "Caller configuration is stale")
                settings = current
                store.check_host_settings(settings)
                if not store.claim_service_command(run_id, seq):
                    return False
                model_profile_id = (
                    store.active_profile_id()
                    if not store.policy.tenant and current.model_routing is None
                    else None
                )
                service = ProductService(current, store, model_profile_id=model_profile_id)
                if row["action"] != "cancel" and service.admission.enabled:
                    service.admission.check_run(run_id)
                p = row["payload"]
                runtime = settings if row["cancel_requested"] else service.run_settings(p)
                backend = Backend(
                    settings.runtime_database_url.get_secret_value(), run_id, store.policy.owner
                )
                try:
                    with backend.engine.connect() as conn:
                        exists = execute(
                            conn, "SELECT 1 FROM execution.runs WHERE run_id=:r", r=run_id
                        ).first()
                finally:
                    backend.close()
                generations = None
                if not row["cancel_requested"]:
                    await service.authorize_run(run_id)
                    _, generations = service.check_dispatch_authority(run_id, p)

                reviewed_metric = (
                    ReviewedMetric(store, row)
                    if store.policy.reviewed_metric_policy
                    and row.get("cache_approval")
                    and not row["cancel_requested"]
                    else None
                )

                def authorize_dispatch():
                    try:
                        current_row, _ = service.check_dispatch_authority(
                            run_id, p, generations=generations
                        )
                        if (store.policy.tenant or p["report_scope"].get("planner_policy")) and (
                            current_row["cancel_requested"]
                            or current_row["command_seq"] != seq
                            or current_row["processed_seq"] >= seq
                        ):
                            raise AgentFailure(
                                "WEB_FORBIDDEN", "The authorized command is no longer current"
                            )
                        if reviewed_metric and reviewed_metric.structural:
                            with store.transaction() as conn:
                                reviewed_metric.guard(conn)
                    except AgentFailure as exc:
                        raise AgentFailure(
                            "WEB_DISPATCH_DENIED", "Current host authority denied further work"
                        ) from exc
                    except SQLAlchemyError as exc:
                        raise AgentFailure(
                            "WEB_DISPATCH_UNAVAILABLE", "Host authority could not be checked"
                        ) from exc

                def acknowledge(result):
                    publishing = reviewed_metric or result.get("cross_source_report") is not None
                    if not (publishing or store.policy.tenant):
                        store.mark(run_id, seq, result["status"])
                        return None
                    if publishing and fault:
                        fault("metric_cache_before_publish")
                    with store.transaction() as conn:
                        current_row, expiry = service.publication_guard(
                            conn, run_id, p, generations, reviewed_metric
                        )
                        if current_row["command_seq"] != seq or current_row["processed_seq"] >= seq:
                            raise AgentFailure(
                                "WEB_FORBIDDEN", "Publication command was superseded"
                            )
                        cache_entry = (
                            reviewed_metric.publish(conn, current_row, expiry, result)
                            if reviewed_metric
                            else None
                        )
                        store.mark(run_id, seq, result["status"], conn=conn)
                    return cache_entry

                report_scope = ReportScope.model_validate_json(json.dumps(p["report_scope"]))
                options = dict(
                    owner=store.policy.owner,
                    require_review=p["require_review"],
                    ttl_seconds=store.policy.ttl_seconds,
                    report_scope=report_scope,
                    rag_scope=RagScope.model_validate_json(json.dumps(p["rag_scope"]))
                    if p["rag_scope"]
                    else None,
                    fault=fault,
                    authorize_dispatch=authorize_dispatch,
                    reviewed_metric=reviewed_metric,
                )

                async def run(**execution):
                    if report_scope.planner_policy is None:
                        return await run_durable(
                            runtime, run_id, transport=transport, **options, **execution
                        )
                    if transport is not None:
                        raise AgentFailure(
                            "P9_PLANNER_POLICY", "Use the approved Planner transport"
                        )
                    natural = report_scope.natural_planner
                    cues = {"cues": natural.cues} if natural else {}
                    with tracing_context(enabled=False):
                        async with planner_transport(
                            runtime, len(report_scope.metrics), **cues
                        ) as planner:
                            return await run_durable(
                                runtime, run_id, transport=planner, **options, **execution
                            )

                if not exists:
                    # Original Saver/interrupt initializes with zero model/metric work.
                    # Re-read the durable outbox after initialization, before any execution.
                    fresh = store.run(run_id)
                    if fresh["cancel_requested"]:
                        store.mark(run_id, fresh["command_seq"], "cancelled")
                        if store.quota:
                            observe_run(
                                store,
                                run_id,
                                fresh["command_seq"],
                                settings,
                                result={"status": "cancelled"},
                            )
                        return True
                    if fresh["processed_seq"] >= seq or fresh["command_seq"] != seq:
                        return False
                    store.check_host_settings(settings)
                    if "host_policy_sha256" not in p:
                        raise AgentFailure(
                            "RECOVERY_POLICY_UNBOUND",
                            "Legacy pending task needs host reauthorization",
                        )
                    result = await run(
                        question=p["question"],
                        interrupt_before=["planner"],
                    )
                    if result["status"] == "awaiting_review":
                        acknowledge(result)
                        return True
                fresh = store.run(run_id)
                if fresh["cancel_requested"]:
                    from datapilot.persistence.inspection import control_state

                    _, terminal = await control_state(
                        settings, run_id, store.policy.owner, p["question"]
                    )
                    if not terminal:
                        backend = Backend(
                            settings.runtime_database_url.get_secret_value(),
                            run_id,
                            store.policy.owner,
                        )
                        try:
                            backend.cancel()
                        finally:
                            backend.close()
                    store.mark(run_id, fresh["command_seq"], "cancelled")
                    if store.quota:
                        observe_run(
                            store,
                            run_id,
                            fresh["command_seq"],
                            settings,
                            result={"status": "cancelled"},
                        )
                    return True
                if fresh["processed_seq"] >= seq or fresh["command_seq"] != seq:
                    return False
                store.check_host_settings(settings)
                result = await run(
                    resume=True,
                    approve=True if row["action"] == "approve" else None,
                    interrupt_after=interrupt_after,
                    collect_recovery_proof=bool(store.quota and row["action"] == "resume"),
                )
                cache_entry = acknowledge(result)
                if store.quota:
                    observe_run(store, run_id, seq, runtime, result=result, cache_entry=cache_entry)
            except Exception as exc:
                error = safe_error(exc)
                store.mark(run_id, seq, "blocked", error)
                if store.quota:
                    observe_run(store, run_id, seq, settings, error=error)
            return True
        finally:
            if legacy_lease:
                ServiceQuota.release_legacy_worker_lease(lock)
            if global_slot is not None:
                execute(
                    lock,
                    "SELECT pg_advisory_unlock(hashtextextended(:key,6158))",
                    key=f"{DOMAIN}:{global_slot}",
                )
            execute(
                lock,
                "SELECT pg_advisory_unlock(hashtextextended(:host,6156))",
                host=store.policy.owner + ":" + str(slot),
            )
            execute(lock, "SELECT pg_advisory_unlock(hashtextextended(:r,6155))", r=run_id)


class Dispatcher:
    """Supervise only local process slots; DAG/budget/recovery are LangGraph's responsibility."""

    def __init__(self, store, policy_file):
        self.store, self.policy_file = store, str(policy_file)
        self.children = {}
        self.sequences = {}
        self.stopping = False
        self.poll_failures = 0
        self.last_error = None

    async def run(self):
        quota = getattr(self.store, "quota", None)
        presence = None
        leased_pin = None
        with ExitStack() as leases:
            while not self.stopping:
                try:
                    if quota:
                        current = (
                            self.store.settings_provider()
                            if self.store.settings_provider
                            else Settings()
                        )
                        host_pin = self.store.host_settings_hash(
                            self.store.effective_settings(current)
                        )
                        if host_pin != leased_pin:
                            leases.close()
                            presence = leases.enter_context(
                                quota.consumer_lease(self.store.engine, host_pin)
                            )
                            leased_pin = host_pin
                        execute(presence, "SELECT 1")
                    self.poll()
                    self.poll_failures = 0
                    self.last_error = None
                except Exception:
                    leases.close()
                    leased_pin = None
                    self.poll_failures += 1
                    self.last_error = "WEB_DISPATCH_UNAVAILABLE"
                    log.error(
                        "Web dispatcher poll failed (%s/3); details redacted", self.poll_failures
                    )
                    if self.poll_failures >= 3:
                        # A broken dispatcher must release its consumer presence.
                        return
                await asyncio.sleep(0.5 * max(1, self.poll_failures))

    def poll(self):
        for id_, child in list(self.children.items()):
            code = child.poll()
            if code is not None:
                seq = self.sequences[id_]
                if code == 75:
                    self.store.dispatch_busy(id_, seq)
                else:
                    # CAS leaves acknowledged commands alone; every unacknowledged exit,
                    # even exit 0, is uncertain and cannot be automatically relaunched.
                    self.store.dispatch_failed(id_, seq)
                self.children.pop(id_)
                self.sequences.pop(id_)
        for id_ in self.store.pending():
            if len(self.children) >= self.store.policy.max_workers:
                break
            if id_ in self.children:
                continue
            # Advisory probe avoids launch storms while an orphan worker is still active.
            with self.store.transaction() as conn:
                free = execute(
                    conn, "SELECT pg_try_advisory_xact_lock(hashtextextended(:r,6155))", r=id_
                ).scalar_one()
                capacity = free and any(
                    execute(
                        conn,
                        "SELECT pg_try_advisory_xact_lock(hashtextextended(:host,6156))",
                        host=self.store.policy.owner + ":" + str(slot),
                    ).scalar_one()
                    for slot in range(self.store.policy.max_workers)
                )
            if not capacity:
                continue
            seq = self.store.dispatch_start(id_)
            if seq is None:
                continue
            flags = subprocess.CREATE_NO_WINDOW if sys.platform == "win32" else 0
            try:
                self.children[id_] = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "datapilot.web.worker",
                        id_,
                        "--host-file",
                        self.policy_file,
                    ],
                    stdout=subprocess.DEVNULL,
                    stderr=subprocess.DEVNULL,
                    creationflags=flags,
                    env={**os.environ, "PYTHONUTF8": "1"},
                )
                self.sequences[id_] = seq
            except Exception:
                self.store.dispatch_failed(id_, seq)
                log.error("Web worker launch failed; task quarantined, details redacted")

    async def close(self):
        self.stopping = True
        # Ordinary shutdown does not cancel the business run; children may safely finish.
        for child in self.children.values():
            if child.poll() is None:
                with suppress(subprocess.TimeoutExpired):
                    await asyncio.to_thread(child.wait, timeout=1)
        # Do not kill orphan workers on API shutdown. PG leases bound subsequent dispatch.


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("run_id")
    parser.add_argument("--host-file", required=True)
    args = parser.parse_args()
    policy = load_policy(args.host_file)
    with tenant_context(policy.tenant):
        store = WebStore(management_url("web"), policy)
    try:
        settings = Settings()
        if not policy.tenant:
            settings = store.effective_settings(settings)
            profiles = ModelProfileCatalog.for_host(args.host_file, settings, store.policy)
            if profiles is not None:
                _, settings = store.resolve_model_profile(profiles, settings)
            store.settings_provider = lambda: settings
        completed = run_async(execute_one(settings, store, args.run_id))
        if not completed:
            raise SystemExit(75)
    finally:
        store.close()


if __name__ == "__main__":
    main()
