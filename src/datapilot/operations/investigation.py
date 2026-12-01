"""Local host adapter from committed P13 signals to the original P5B/P6B run."""

import argparse
import json
from contextlib import contextmanager
from hashlib import sha256
from pathlib import Path
from typing import Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import Field, model_validator
from sqlalchemy.engine import make_url
from sqlalchemy.exc import SQLAlchemyError

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import DatasetBinding, DatasetScope
from datapilot.db.management import management_url
from datapilot.harness.metric_verification import equal_value
from datapilot.ingestion.common import digest, read_file
from datapilot.ingestion.contracts import DTO, Name, ParseFailure
from datapilot.operations.signal_host import SnapshotResolver, _verified_window, build_signal
from datapilot.operations.signals import Held, Metric, Severity, SignalEvent, SignalPolicy, compare
from datapilot.persistence.backend import Backend, execute
from datapilot.persistence.inspection import inspect_run
from datapilot.persistence.session import run_async, run_durable
from datapilot.rag.contracts import CorpusPin, RagScope
from datapilot.reporting.contracts import (
    DocumentGoal,
    InvestigationBinding,
    ReportScope,
    confirm_finite_scope,
)
from datapilot.semantics.contracts import MetricRequest
from datapilot.web.config import load_policy
from datapilot.web.service_quota import ServiceQuota
from datapilot.web.store import WebStore, dataset_payload

QUESTION = "Compare the confirmed metric for the signal window and the preceding comparable window."


class Background(DTO):
    corpus: CorpusPin
    question: str = Field(min_length=1, max_length=256, pattern=r"\S")


StepKind = Literal["metric", "document"]
StepCondition = Literal["always", "on_unresolved", "on_critical"]
PlaybookMetric = Literal[
    "paid_invoice_revenue",
    "subscription_churn",
    "customer_churn",
    "active_subscriptions",
    "usage",
    "pos_receipt_total",
    "pos_refund_total",
    "pos_receipt_less_refunds",
    "pos_order_amount",
    "pos_order_count",
    "pos_member_recharge",
    "pos_member_spend",
    "billing_valid_invoiced",
    "billing_collected",
    "billing_refunded",
    "billing_retry_invoices",
    "billing_multiple_success_invoices",
]


class InvestigationStep(DTO):
    """Bounded, ordered investigation step; non-executable host checklist item."""

    step_kind: StepKind
    metric_id: PlaybookMetric | None = None
    condition: StepCondition = "always"
    max_tool_calls: int = Field(default=2, ge=1, le=4)

    @model_validator(mode="after")
    def match_step_kind(self):
        if self.step_kind == "metric" and self.metric_id is None:
            raise ValueError("metric step requires metric_id")
        if self.step_kind == "document" and self.metric_id is not None:
            raise ValueError("document step must not specify metric_id")
        return self


class PlaybookRule(DTO):
    """Non-executable, versioned follow-up checklist bound to verified P3 metrics only."""

    metric_id: Metric
    direction: Literal["increase", "decrease", "any"] = "any"
    min_severity: Severity = "warning"
    follow_up_metrics: list[PlaybookMetric] = Field(min_length=1, max_length=4)
    steps: list[InvestigationStep] = Field(default_factory=list, max_length=6)
    background_question: str | None = Field(
        default=None, min_length=1, max_length=256, pattern=r"\S"
    )


class InvestigationPlaybook(DTO):
    schema_version: Literal["p17-investigation-playbook-v1"] = "p17-investigation-playbook-v1"
    playbook_id: Name
    rules: list[PlaybookRule] = Field(min_length=1, max_length=8)


def match_playbook(playbook: InvestigationPlaybook, event: SignalEvent) -> PlaybookRule | None:
    rank = {"warning": 1, "critical": 2}
    for rule in playbook.rules:
        if (
            rule.metric_id == event.metric_id
            and rule.direction in {"any", event.direction}
            and rank[event.severity] >= rank[rule.min_severity]
        ):
            return rule
    return None


def ordered_followup_metrics(
    rule: PlaybookRule,
    *,
    severity: Severity = "warning",
    unresolved: bool = False,
) -> list[PlaybookMetric]:
    """Return follow-up metrics in priority order, filtering conditional on-demand steps."""
    if not rule.steps:
        return list(rule.follow_up_metrics)
    ordered: list[PlaybookMetric] = []
    for step in rule.steps:
        if step.step_kind != "metric" or step.metric_id is None:
            continue
        if step.condition == "on_critical" and severity != "critical":
            continue
        if step.condition == "on_unresolved" and not unresolved:
            continue
        if step.metric_id not in ordered:
            ordered.append(step.metric_id)
    return ordered


def resolve_followup_metrics(
    grant_payload: dict,
    primary_requests: list[MetricRequest],
    rule: PlaybookRule | None,
    *,
    severity: Severity = "warning",
    unresolved: bool = False,
) -> list[MetricRequest]:
    """Expand confirmed secondary metrics from a matched playbook rule in priority order."""
    if rule is None or not primary_requests:
        return []
    primary = primary_requests[-1]
    semantics = {s["semantic_version"]: s for s in grant_payload.get("semantics", [])}
    extras: list[MetricRequest] = []
    seen = {primary.metric_id}
    for metric_id in ordered_followup_metrics(rule, severity=severity, unresolved=unresolved):
        if metric_id in seen:
            continue
        candidates = [
            m
            for m in grant_payload.get("metrics", [])
            if m.get("metric_id") == metric_id and m.get("semantic_version") in semantics
        ]
        if not candidates:
            continue
        latest = max(candidates, key=lambda m: (m["metric_version"], m["semantic_version"]))
        extras.append(
            MetricRequest(
                goal_id=f"p17_followup_{metric_id}_{primary.window.end_exclusive:%Y%m%d}",
                dataset_id=primary.dataset_id,
                dataset_version=primary.dataset_version,
                semantic_version=latest["semantic_version"],
                metric_id=metric_id,
                metric_version=latest["metric_version"],
                window=primary.window,
            )
        )
        seen.add(metric_id)
        if len(primary_requests) + len(extras) >= 4:
            break
    return extras


class InvestigationPolicy(DTO):
    schema_version: Literal["p14-investigation-policy-v1"]
    signal: SignalPolicy
    plan: Literal["planner", "template"] = "planner"
    model_calls: int = Field(default=4, ge=1, le=8)
    total_tokens: int = Field(default=12000, ge=100, le=36000)
    replans: int = Field(default=1, ge=0, le=1)
    background: Background | None = None


def runtime_identity(settings):
    url = make_url(settings.runtime_database_url.get_secret_value())
    return digest(
        dict(host=url.host, port=url.port or 5432, database=url.database, role=url.username)
    )


def binding_row(conn, owner, signal_id):
    return (
        execute(
            conn,
            "SELECT run_id,binding_sha256,runtime_sha256 FROM execution.p14_investigations "
            "WHERE owner=:owner AND signal_id=:signal",
            owner=owner,
            signal=signal_id,
        )
        .mappings()
        .one_or_none()
    )


@contextmanager
def worker_slot(store):
    with store.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
        if not ServiceQuota.try_legacy_worker_lease(conn):
            raise AgentFailure("RECOVERY_BUSY", "Capacity policy is changing")
        slot = None
        try:
            if ServiceQuota.domain_policy(conn) is not None:
                raise AgentFailure("P14_SCOPE", "P14 requires the unbound local capacity domain")
            for slot_id in range(store.policy.max_workers):
                key = f"{store.policy.owner}:{slot_id}"
                if execute(
                    conn, "SELECT pg_try_advisory_lock(hashtextextended(:key,6156))", key=key
                ).scalar_one():
                    slot = key
                    break
            if slot is None:
                raise AgentFailure("RECOVERY_BUSY", "No local host worker slot is free")
            yield
        finally:
            if slot is not None:
                execute(conn, "SELECT pg_advisory_unlock(hashtextextended(:key,6156))", key=slot)
            ServiceQuota.release_legacy_worker_lease(conn)


class InvestigationHost:
    def __init__(self, settings, store, policy: InvestigationPolicy):
        if (
            store.policy.tenant
            or store.quota
            or settings.tenant_cell_id
            or settings.llm_mode != "fake"
            or settings.api_key is not None
            or not settings.runtime_database_url
        ):
            raise ValueError("Use the isolated local P14 configuration")
        self.settings = settings.model_copy(
            update={
                "max_model_calls": min(settings.max_model_calls, policy.model_calls),
                "max_total_tokens": min(settings.max_total_tokens, policy.total_tokens),
                "max_replans": min(settings.max_replans, policy.replans),
            }
        )
        self.store, self.policy = store, policy
        self.owner = store.policy.owner
        self.runtime_sha256 = runtime_identity(self.settings)
        self.resolver = SnapshotResolver(self.settings, store)

    def ready(self):
        with self.store.transaction() as conn:
            return execute(
                conn,
                "SELECT s.signal_id FROM execution.p13_signal_events s "
                "WHERE s.owner=:owner AND s.body->>'approval_sha256'=:policy "
                "AND NOT EXISTS (SELECT 1 FROM execution.p14_investigations i "
                "WHERE i.owner=s.owner AND i.signal_id=s.signal_id) "
                "ORDER BY s.created_at,s.signal_id LIMIT 1",
                owner=self.owner,
                policy=digest(self.policy.signal),
            ).scalar_one_or_none()

    def signal(self, conn, signal_id):
        row = execute(
            conn,
            "SELECT body,body_sha256 FROM execution.p13_signal_events "
            "WHERE owner=:owner AND signal_id=:signal",
            owner=self.owner,
            signal=signal_id,
        ).one_or_none()
        if row is None:
            raise AgentFailure("P14_SCOPE", "No authorized committed signal")
        event = SignalEvent.model_validate_json(json.dumps(row.body))
        if (event.signal_id, digest(event), event.approval_sha256) != (
            signal_id,
            row.body_sha256,
            digest(self.policy.signal),
        ):
            raise AgentFailure("P14_SIGNAL_INVALID", "Signal identity or receipt differs")
        return event

    def backend(self, run_id):
        return Backend(self.settings.runtime_database_url.get_secret_value(), run_id, self.owner)

    def cancel(self, signal_id):
        with self.store.transaction() as conn:
            row = binding_row(conn, self.owner, signal_id)
        if row is None or row["runtime_sha256"] != self.runtime_sha256:
            return {"status": "blocked", "reason": "P14_RUN_NOT_BOUND"}
        run_id = str(row["run_id"])
        backend = self.backend(run_id)
        try:
            backend.cancel()
        except AgentFailure as exc:
            return {"status": "blocked", "reason": exc.error.code}
        finally:
            backend.close()
        return {"status": "cancel_requested", "run_id": run_id}

    def recheck(self, conn, event, snapshot, rag):
        if self.signal(conn, event.signal_id) != event:
            raise AgentFailure("P14_SIGNAL_INVALID", "Signal changed after admission")
        try:
            self.resolver.recheck(conn, self.policy.signal, snapshot)
        except Held as exc:
            raise AgentFailure("P14_STALE", "Signal snapshot is no longer current") from exc
        if rag:
            pin = rag.corpora[0]
            matches = self.store.corpora(corpus_id=pin.corpus_id, conn=conn)
            if not any(
                match["payload"] == pin.model_dump(mode="json")
                and (match["dataset_id"], match["dataset_version"])
                == (event.dataset_id, event.dataset_version)
                for match in matches
            ):
                raise AgentFailure("P14_STALE", "Background index is no longer authorized")

    async def dispatch(self, signal_id, *, resume=False, transport=None, interrupt_after=None):
        try:
            return await self._dispatch(
                signal_id,
                resume=resume,
                transport=transport,
                interrupt_after=interrupt_after,
                publication=None,
            )
        except Held as exc:
            return {"status": "stale", "reason": exc.reason}
        except AgentFailure as exc:
            code = exc.error.code
            status = {"RECOVERY_BUSY": "busy", "P14_STALE": "stale"}.get(code, "blocked")
            return {"status": status, "reason": code}
        except (ValueError, SQLAlchemyError):
            return {"status": "blocked", "reason": "P14_VERIFICATION_UNAVAILABLE"}

    async def publish_existing(self, signal_id, publication):
        return await self._dispatch(
            signal_id, resume=False, transport=None, interrupt_after=None, publication=publication
        )

    async def _dispatch(self, signal_id, *, resume, transport, interrupt_after, publication):
        from datapilot.operations.evolution import (
            list_playbook_versions,
            load_active_playbook,
            load_signal_params_version,
        )

        with self.store.transaction() as conn:
            event = self.signal(conn, signal_id)
            pinned_params = load_signal_params_version(conn, self.owner, event.detector_version)
            existing_bound = binding_row(conn, self.owner, signal_id)
            if existing_bound is not None:
                playbook_candidates = list_playbook_versions(conn, self.owner)
                playbook_version, active_playbook = playbook_candidates[0]
            else:
                playbook_version, active_playbook = load_active_playbook(conn, self.owner)
                playbook_candidates = [(playbook_version, active_playbook)]
            grant_row = self.resolver._grant(conn, event.dataset_id)
            grant_payload = dataset_payload(grant_row) if grant_row is not None else {}
        signal_policy = self.policy.signal
        async with self.resolver.resolve(
            signal_policy,
            event.references[-1].window.end_exclusive,
            params=pinned_params,
            detector_version=event.detector_version,
        ) as (snapshot, context, tools):
            pairs = [
                await _verified_window(tools, context, request, link)
                for request, link in zip(snapshot.requests, event.references, strict=True)
            ]
            values, references = zip(*pairs, strict=True)
            comparison = compare(
                signal_policy.metric_id, list(values), params=snapshot.detector_params
            )
            repro_values = (
                [
                    str(v.numerator)
                    if signal_policy.metric_id == "subscription_churn"
                    else str(v.value)
                    for v in values
                ]
                if event.window_values is not None
                else None
            )
            if (
                comparison.severity is None
                or build_signal(
                    self.owner,
                    signal_policy,
                    snapshot,
                    comparison,
                    list(references),
                    window_values=repro_values,
                )
                != event
            ):
                raise AgentFailure("P14_SIGNAL_INVALID", "Signal could not be reproduced")
        scope = DatasetScope(
            bindings=[DatasetBinding(dataset_id=event.dataset_id, version=event.dataset_version)]
        )
        primary_metrics = list(snapshot.requests[-2:])
        background = self.policy.background

        def _assemble_binding(pv: int, pb):
            rule = match_playbook(pb, event) if pb else None
            followups = resolve_followup_metrics(
                grant_payload, primary_metrics, rule, severity=event.severity
            )
            all_metrics = [*primary_metrics, *followups]
            doc, rag_scope = None, None
            if background:
                doc = DocumentGoal(
                    goal_id="background",
                    question=(
                        rule.background_question
                        if rule and rule.background_question
                        else background.question
                    ),
                    purpose="locate",
                    metric_goals=[r.goal_id for r in all_metrics],
                )
                rag_scope = RagScope(
                    owner=self.owner,
                    corpora=[background.corpus],
                    datasets=scope,
                    embedding_profile=self.store.policy.rag_embedding_profile,
                )
            adm_input = {
                "signal": digest(event),
                "policy": digest(self.policy),
                "grant": snapshot.grant_hash,
                "generation": snapshot.generation,
                "settings": self.settings.execution_policy(),
                "runtime": self.runtime_sha256,
                "rag": rag_scope.model_dump(mode="json") if rag_scope else None,
            }
            if pv > 0 and pb is not None:
                adm_input["playbook"] = {"version": pv, "sha256": digest(pb)}
            return all_metrics, doc, rag_scope, digest(adm_input)

        metrics, document, rag, admission = _assemble_binding(playbook_version, active_playbook)
        if existing_bound is not None and admission != existing_bound["binding_sha256"]:
            for pv, pb in playbook_candidates[1:]:
                cand_metrics, cand_doc, cand_rag, cand_adm = _assemble_binding(pv, pb)
                if cand_adm == existing_bound["binding_sha256"]:
                    metrics, document, rag, admission = (
                        cand_metrics,
                        cand_doc,
                        cand_rag,
                        cand_adm,
                    )
                    break
        report_scope = ReportScope(
            owner=self.owner,
            question=QUESTION,
            datasets=scope,
            metrics=metrics,
            document_goal=document,
            investigation=InvestigationBinding(
                signal_id=signal_id,
                admission_sha256=admission,
                plan=self.policy.plan,
            ),
        )
        if rag:
            report_scope = confirm_finite_scope(
                report_scope, rag, confirmation_ref=f"p14-host-receipt:{admission}"
            )
        run_id = str(uuid5(NAMESPACE_URL, f"datapilot:p14:{self.owner}:{signal_id}"))

        def authorize():
            with self.store.transaction() as conn:
                self.recheck(conn, event, snapshot, rag)

        with worker_slot(self.store):
            with self.store.transaction() as conn:
                self.recheck(conn, event, snapshot, rag)
                inserted = (
                    publication is None
                    and not resume
                    and execute(
                        conn,
                        "INSERT INTO execution.p14_investigations "
                        "(owner,signal_id,run_id,binding_sha256,runtime_sha256) "
                        "VALUES (:owner,:signal,:run,:binding,:runtime) "
                        "ON CONFLICT (owner,signal_id) DO NOTHING RETURNING run_id",
                        owner=self.owner,
                        signal=signal_id,
                        run=run_id,
                        binding=admission,
                        runtime=self.runtime_sha256,
                    ).scalar_one_or_none()
                    is not None
                )
                bound = binding_row(conn, self.owner, signal_id)
                if bound is None:
                    raise AgentFailure("P14_RUN_NOT_BOUND", "No prior dispatch to resume")
                if (str(bound["run_id"]), bound["binding_sha256"], bound["runtime_sha256"]) != (
                    run_id,
                    admission,
                    self.runtime_sha256,
                ):
                    raise AgentFailure("P14_STALE", "Stored investigation binding differs")
            options = dict(owner=self.owner, report_scope=report_scope, rag_scope=rag)
            if inserted or resume:
                if resume:
                    before = await inspect_run(
                        self.settings,
                        run_id,
                        self.owner,
                        QUESTION,
                        report_scope=report_scope,
                        rag_scope=rag,
                    )
                    if before["unknown"]:
                        return {
                            "status": "blocked",
                            "reason": "RECOVERY_UNCERTAIN",
                            "run_id": run_id,
                        }
                    resume = before["next"] and not before["review"]
                if inserted or resume:
                    await run_durable(
                        self.settings,
                        run_id,
                        QUESTION,
                        **options,
                        resume=resume,
                        transport=transport,
                        interrupt_after=interrupt_after,
                        authorize_dispatch=authorize,
                        ttl_seconds=self.store.policy.ttl_seconds,
                    )
            result = await inspect_run(
                self.settings,
                run_id,
                self.owner,
                QUESTION,
                report_scope=report_scope,
                rag_scope=rag,
            )
            with self.store.transaction() as conn:
                self.recheck(conn, event, snapshot, rag)
                backend = self.backend(run_id)
                try:
                    # Hold the original runtime row lock until the publication decision.
                    with backend.transaction() as runtime:
                        record = backend.authorize(runtime)
                        if record["cancelled"]:
                            return {"status": "blocked", "reason": "CANCELLED", "run_id": run_id}
                        projected = project(
                            result, run_id, event, report_scope, values[-2:], reused=not inserted
                        )
                        if publication is not None and projected["status"] in {
                            "completed",
                            "partial",
                        }:
                            result = publication(conn, projected, event, snapshot, rag, record)
                            conn.commit()  # Register while the runtime guard still holds.
                            return result
                        if publication is not None:
                            return {"status": "blocked", "reason": "REPORT_NOT_PUBLISHABLE"}
                        return projected
                finally:
                    backend.close()


def project(result, run_id, event, scope, expected_values, *, reused):
    base = {
        "run_id": run_id,
        "signal_id": event.signal_id,
        "reused": reused,
        "usage": result["usage"],
    }
    state = result["state"]
    if result["unknown"] or not result["usage"]["usage_complete"]:
        return {"status": "blocked", "reason": "RECOVERY_UNCERTAIN", **base}
    if result["next"]:
        return {"status": "paused", **base}
    report = result["report"]
    if report is None or report.business_completion.status not in {"completed", "partial"}:
        error = state.get("error")
        return {
            "status": "blocked",
            "reason": error.code if error else "NO_VERIFIED_REPORT",
            **base,
        }
    if report.authorization_scope != scope:
        return {"status": "stale", "reason": "REPORT_SCOPE_CHANGED", **base}
    expected = dict(
        zip(
            (r.goal_id for r in scope.metrics[: len(expected_values)]),
            expected_values,
            strict=True,
        )
    )
    facts = [c.metric for c in report.claims if c.kind == "metric"]
    if not facts or any(
        fact.source_sha256 != event.source_sha256
        or fact.context is None
        or (
            fact.request.goal_id in expected
            and (
                fact.context.metric_sha256 != event.metric_sha256
                or fact.context.semantic_sha256 != event.semantic_sha256
                or not equal_value(fact.value, expected.get(fact.request.goal_id))
            )
        )
        for fact in facts
    ):
        return {"status": "stale", "reason": "P3_REPORT_MISMATCH", **base}
    return {
        "status": report.business_completion.status,
        **base,
        "report": report.model_dump(mode="json"),
        "signal": event.model_dump(mode="json"),
        "hypotheses": [],
        "attribution": "unavailable",
    }


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--approved-sha256", required=True)
    parser.add_argument("--host-file", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("dispatch-ready")
    for action in ("dispatch", "resume", "cancel"):
        sub.add_parser(action).add_argument("signal_id")
    args = parser.parse_args()
    try:
        body = read_file(args.policy, 32768)
        if args.policy.is_symlink() or sha256(body).hexdigest() != args.approved_sha256:
            raise ValueError("Unapproved local policy")
        policy = InvestigationPolicy.model_validate_json(body)
        host_policy = load_policy(args.host_file)
        store = WebStore(management_url("web"), host_policy)
        try:
            host = InvestigationHost(Settings(llm_mode="fake", api_key=None), store, policy)
            signal_id = host.ready() if args.command == "dispatch-ready" else args.signal_id
            if signal_id is None:
                result = {"status": "idle"}
            elif len(signal_id) != 64 or any(char not in "0123456789abcdef" for char in signal_id):
                raise ValueError("Invalid signal ID")
            elif args.command == "cancel":
                result = host.cancel(signal_id)
            else:
                result = run_async(host.dispatch(signal_id, resume=args.command == "resume"))
        finally:
            store.close()
    except (AgentFailure, ValueError, ParseFailure, OSError, SQLAlchemyError):
        result = {"status": "blocked", "reason": "P14_HOST_UNAVAILABLE"}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
