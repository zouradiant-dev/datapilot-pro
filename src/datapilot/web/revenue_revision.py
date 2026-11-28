"""Reviewed monthly revenue comparison over two authorized publication snapshots."""

import hashlib
from datetime import UTC, datetime
from decimal import Decimal, localcontext
from typing import Annotated, Literal
from uuid import NAMESPACE_URL, uuid5

from pydantic import AwareDatetime, Field, TypeAdapter, field_validator, model_validator

from datapilot.datasets.contracts import DatasetId, Version
from datapilot.ingestion.common import digest
from datapilot.ingestion.contracts import DTO, Digest
from datapilot.persistence.backend import execute, json_value
from datapilot.reporting.contracts import RevenueProcedureRef, RevenueRevisionBinding
from datapilot.semantics.contracts import MetricRequest
from datapilot.semantics.recipes import BLUEPRINTS
from datapilot.web.chat import ChatService
from datapilot.web.contracts import CreateTask, MetricFact, TaskStatus
from datapilot.web.intent import month_window
from datapilot.web.service import report_view
from datapilot.web.store import dataset_payload, deny

SIDES = ("before", "after")
_aware_datetime = TypeAdapter(AwareDatetime)


class RevisionRequest(DTO):
    dataset_id: DatasetId
    month: str = Field(pattern=r"^[12][0-9]{3}-(0[1-9]|1[0-2])$")
    before_known_at: AwareDatetime
    after_known_at: AwareDatetime

    @field_validator("before_known_at", "after_known_at", mode="before")
    @classmethod
    def timestamp(cls, value):
        if isinstance(value, str):
            value = _aware_datetime.validate_json(json_value(value), strict=True)
        return value.astimezone(UTC) if isinstance(value, datetime) and value.tzinfo else value

    @model_validator(mode="after")
    def ordered(self):
        if self.before_known_at >= self.after_known_at:
            raise ValueError("The first knowledge cutoff must precede the second")
        return self


class RevisionSubmit(RevisionRequest):
    reviewed: Literal[True]
    preview_sha256: Digest


class RevenueSnapshot(DTO):
    known_at: AwareDatetime
    event_id: int = Field(gt=0)
    version: Version
    recorded_at: AwareDatetime
    source_sha256: Digest
    request: MetricRequest


class RevisionPreview(DTO):
    procedure: RevenueProcedureRef
    before: RevenueSnapshot
    after: RevenueSnapshot
    preview_sha256: Digest


class RevisionAccepted(DTO):
    revision_id: DatasetId
    before_run_id: DatasetId
    after_run_id: DatasetId
    preview: RevisionPreview


class RevisionSide(DTO):
    run_id: DatasetId
    status: TaskStatus
    fact: MetricFact | None = None
    missing_requirements: list[dict] = Field(default_factory=list, max_length=64)


class RevisionResult(DTO):
    revision: RevisionAccepted
    before: RevisionSide
    after: RevisionSide
    status: Literal["pending", "completed", "partial", "unavailable", "blocked"]
    delta_cny: Annotated[str, Field(max_length=164)] | None = None


def revenue_basis(definition, entity):
    _, roles = BLUEPRINTS["paid_invoice_revenue"]
    return {
        "policy": definition["policy"],
        "currency": definition["currency"],
        "paid_values": sorted(definition["paid_values"]),
        "mapping": {
            k: entity[k]
            for k in (
                "table_id",
                "grain",
                "amount_storage",
                "currency_constant",
                "timezone",
                "null_policy",
            )
        }
        | {
            "fields": {
                name: column
                for name, column in entity["fields"].items()
                if name in roles or name == "currency"
            }
        },
    }


def confirmed_revenue(payload, window, side):
    definitions = [m for m in payload["metrics"] if m["metric_id"] == "paid_invoice_revenue"]
    if len(definitions) != 1:
        deny("METRIC_CONFIRMATION_REQUIRED", "每个快照须有唯一已确认的已支付账单收入定义")
    metric = definitions[0]
    mappings = [
        e
        for s in payload["semantics"]
        if s["semantic_version"] == metric["semantic_version"]
        and s["definition_sha256"] == metric["semantic_sha256"]
        for e in s["definition"]["entities"]
        if e["entity"] == "invoices"
    ]
    if len(mappings) != 1 or metric["definition"]["currency"] != "CNY":
        deny("REVISION_INCOMPARABLE", "试点需要已确认的 CNY 账单映射")
    request = MetricRequest.model_validate_json(
        json_value(
            {
                **{
                    k: metric[k]
                    for k in (
                        "dataset_id",
                        "dataset_version",
                        "metric_id",
                        "metric_version",
                        "semantic_version",
                    )
                },
                "goal_id": "revision_" + side,
                "window": window,
            }
        )
    )
    return request, revenue_basis(metric["definition"], mappings[0])


def comparison_status(before: RevisionSide, after: RevisionSide):
    if before.fact and after.fact:
        if any(f.value.unit != "CNY" or f.value.value is None for f in (before.fact, after.fact)):
            deny("REVISION_INCOMPARABLE", "证据币种与核对模板不一致")
        with localcontext() as context:
            context.prec = 164  # Both P3 decimal strings are bounded at 80 characters.
            delta = Decimal(after.fact.value.value) - Decimal(before.fact.value.value)
        return "completed", format(delta, "f")
    if "blocked" in {before.status, after.status}:
        return "blocked", None
    if before.fact or after.fact:
        return "partial", None
    if {before.status, after.status} & {"pending", "running", "awaiting_review", "paused"}:
        return "pending", None
    return "unavailable", None


class RevenueRevisionService:
    def __init__(self, product):
        self.product, self.store = product, product.store

    def _snapshots(self, conn, request):
        # Serialize with import and activation. Acquire the lock before the event reads.
        key = int.from_bytes(
            hashlib.sha256(request.dataset_id.encode()).digest()[:8], "big", signed=True
        )
        execute(conn, "SELECT pg_advisory_xact_lock(:key)", key=key)
        if request.after_known_at > execute(conn, "SELECT clock_timestamp()").scalar_one():
            deny("REVISION_FUTURE_CUTOFF", "知识截点不能晚于数据库当前时间")
        result = {}
        for side in SIDES:
            cutoff = getattr(request, side + "_known_at")
            publication = (
                execute(
                    conn,
                    "SELECT * FROM execution.revenue_snapshot(:id,:owner,:cutoff)",
                    id=request.dataset_id,
                    owner=self.store.policy.owner,
                    cutoff=cutoff,
                )
                .mappings()
                .one_or_none()
            )
            if not publication:
                deny("REVISION_SNAPSHOT_UNAVAILABLE", "至少一个截点没有可授权的发布快照")
            grant = self.store.dataset_grant(conn, request.dataset_id, publication["version"])
            dataset_payload(grant)
            result[side] = (cutoff, dict(publication), grant)
        return result

    async def prepare(self, request):
        if self.product.admission.enabled:
            deny("SMOKE_GOAL_CONFIRMATION_REQUIRED", "试点评估使用独立宿主")
        with self.store.transaction() as conn:
            selected = self._snapshots(conn, request)
        year, month = map(int, request.month.split("-"))
        window = month_window(year, month)
        snapshots, tasks, bases = {}, {}, {}
        procedure = RevenueProcedureRef()
        for side, (cutoff, publication, grant) in selected.items():
            metric, bases[side] = confirmed_revenue(dataset_payload(grant), window, side)
            snapshots[side] = RevenueSnapshot(
                known_at=cutoff, **publication, source_sha256=grant["source_sha256"], request=metric
            )
            question = (
                f"月度收入修订核对 v1 {request.month} "
                f"{'修订前' if side == 'before' else '修订后'} "
                f"截至 {cutoff.isoformat()}"
            )
            tasks[side] = await self.product.task_payload(
                CreateTask(question=question, metrics=[metric], require_review=True),
                revenue_revision=RevenueRevisionBinding(
                    procedure=procedure,
                    side=side,
                    known_at=cutoff,
                    publication_event_id=publication["event_id"],
                    basis_sha256=digest(bases[side]),
                    grant_generation=str(grant["cache_generation"]),
                ),
            )
        if bases["before"] != bases["after"]:
            deny("REVISION_INCOMPARABLE", "两个快照的收入政策或字段语义不同")
        review = {
            "procedure": procedure.model_dump(mode="json"),
            **{s: snapshot.model_dump(mode="json") for s, snapshot in snapshots.items()},
        }
        binding = {
            "review": review,
            "tasks": {s: digest(p) for s, p in tasks.items()},
            "basis": bases["before"],
            "grants": {s: str(x[2]["cache_generation"]) for s, x in selected.items()},
        }
        preview = RevisionPreview.model_validate_json(
            json_value({**review, "preview_sha256": digest(binding)})
        )
        return preview, binding, tasks

    def _accepted(self, conn, row):
        if row is None or digest(row["binding"]) != row["binding_hash"]:
            deny("REVISION_UNAVAILABLE", "核对记录不可用")
        binding = row["binding"]
        preview = RevisionPreview.model_validate_json(
            json_value({**binding["review"], "preview_sha256": row["binding_hash"]})
        )
        for side in SIDES:
            run_id = row[side + "_run"]
            run = self.store.run(run_id, conn)
            if run["payload_hash"] != binding["tasks"][side]:
                deny("RECOVERY_IDENTITY", "核对 Run 与审阅时的任务不同")
            self.product.check_dispatch_authority(run_id, run["payload"], conn=conn)
        return RevisionAccepted(
            revision_id=str(row["id"]),
            before_run_id=row["before_run"],
            after_run_id=row["after_run"],
            preview=preview,
        )

    def _existing(self, conn, key, hashed):
        row = (
            execute(
                conn,
                "SELECT * FROM execution.web_revenue_revisions "
                "WHERE owner=:owner AND request_key=:key",
                owner=self.store.policy.owner,
                key=key,
            )
            .mappings()
            .one_or_none()
        )
        if row:
            if row["request_hash"] != hashed:
                deny("WEB_IDEMPOTENCY_CONFLICT", "核对请求已绑定另一份审阅内容")
            return self._accepted(conn, row)
        return None

    def check_review(self, conn, request, preview, binding):
        selected = self._snapshots(conn, request)
        for side, (_, event, grant) in selected.items():
            snap = getattr(preview, side)
            metric, basis = confirmed_revenue(
                dataset_payload(grant), snap.request.window.model_dump(mode="json"), side
            )
            if (
                event["event_id"] != snap.event_id
                or grant["source_sha256"] != snap.source_sha256
                or str(grant["cache_generation"]) != binding["grants"][side]
                or metric != snap.request
                or basis != binding["basis"]
            ):
                deny("REVISION_REVIEW_CHANGED", "核对快照或定义变化，请重新审阅")

    async def submit(self, request, key, actor):
        key = self.store._tenant_request_key(key)
        hashed = digest(request)
        with self.store.transaction() as conn:
            self.store.active_session(conn, actor)
            if old := self._existing(conn, key, hashed):
                return old
        preview, binding, tasks = await self.prepare(request)
        if preview.preview_sha256 != request.preview_sha256:
            deny("REVISION_REVIEW_CHANGED", "核对快照或定义变化，请重新审阅")
        revision_id = str(
            uuid5(NAMESPACE_URL, digest({"owner": self.store.policy.owner, "key": key}))
        )
        with self.store.transaction() as conn:
            ChatService(self.product)._lock(conn)
            self.store.active_session(conn, actor)
            self.store.check_host_settings(self.product.settings, conn=conn)
            if old := self._existing(conn, key, hashed):
                return old
            self.check_review(conn, request, preview, binding)
            runs = {
                s: self.store.command(
                    f"revision-{revision_id}-{s}", "create", tasks[s], payload=tasks[s], conn=conn
                )["run_id"]
                for s in SIDES
            }
            tenant = self.store.policy.tenant
            row = (
                execute(
                    conn,
                    "INSERT INTO execution.web_revenue_revisions "
                    "(id,tenant_id,owner,request_key,request_hash,before_run,after_run,"
                    "binding,binding_hash) VALUES "
                    "(:id,:tenant,:owner,:key,:hash,:before,:after,CAST(:binding AS jsonb),:sha) "
                    "RETURNING *",
                    id=revision_id,
                    tenant=str(tenant.tenant_id) if tenant else None,
                    owner=self.store.policy.owner,
                    key=key,
                    hash=hashed,
                    before=runs["before"],
                    after=runs["after"],
                    binding=json_value(binding),
                    sha=preview.preview_sha256,
                )
                .mappings()
                .one()
            )
            return self._accepted(conn, row)

    async def result(self, revision_id, actor):
        with self.store.transaction() as conn:
            self.store.active_session(conn, actor)
            row = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_revenue_revisions WHERE id=:id AND owner=:owner",
                    id=revision_id,
                    owner=self.store.policy.owner,
                )
                .mappings()
                .one_or_none()
            )
            accepted = self._accepted(conn, row)
        results, pins = {}, {}
        for side in SIDES:
            run_id = getattr(accepted, side + "_run_id")
            payload = self.store.run(run_id)["payload"]
            _, generation = self.product.check_dispatch_authority(run_id, payload)
            state, report = await self.product.inspect(run_id, actor=actor)
            pins[side] = (run_id, payload, generation)
            fact, missing = None, []
            if state.report_available:
                view = report_view(run_id, report)
                if view.facts:
                    snap = getattr(accepted.preview, side)
                    context = next(c.metric.context for c in report.claims if c.kind == "metric")
                    if (
                        len(view.facts) != 1
                        or view.facts[0].request != snap.request
                        or view.facts[0].source_sha256 != snap.source_sha256
                        or digest(
                            revenue_basis(
                                context.definition.model_dump(mode="json"),
                                context.entity.model_dump(mode="json"),
                            )
                        )
                        != payload["report_scope"]["revenue_revision"]["basis_sha256"]
                    ):
                        deny("RECOVERY_IDENTITY", "已验证结果与核对快照不同")
                    fact = view.facts[0]
                missing = view.missing_requirements
            results[side] = RevisionSide(
                run_id=run_id, status=state.status, fact=fact, missing_requirements=missing
            )
        with self.store.transaction() as conn:
            for side in SIDES:
                run_id, payload, generation = pins[side]
                current, _ = self.product.check_dispatch_authority(
                    run_id, payload, conn=conn, generations=generation
                )
                if results[side].fact and (
                    current["cancel_requested"] or current["processed_seq"] < current["command_seq"]
                ):
                    deny("REVISION_UNAVAILABLE", "核对 Run 状态已变动，请刷新")
            self.store.active_session(conn, actor)
        status, delta = comparison_status(results["before"], results["after"])
        return RevisionResult(revision=accepted, **results, status=status, delta_cny=delta)
