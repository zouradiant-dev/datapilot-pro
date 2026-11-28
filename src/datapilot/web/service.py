"""Trusted product host adapters. The UI and the model cannot import these services."""

import hashlib
import json
import re
from pathlib import Path
from uuid import uuid4

from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import DatasetBinding, DatasetScope, ImportRequest
from datapilot.db.management import management_url
from datapilot.ingestion.common import digest
from datapilot.ingestion.confirmation import confirm_schema
from datapilot.ingestion.contracts import ParseLimits, ParseOptions, SchemaConfirmation
from datapilot.ingestion.parser import parse_bytes
from datapilot.ingestion.profiling import propose_schema
from datapilot.ingestion.service import IngestionService
from datapilot.llm.drycleaning_planner import planner_settings
from datapilot.llm.egress import DENIED_MESSAGE, ModelEgress, scope_sha256
from datapilot.persistence.backend import Backend, execute
from datapilot.persistence.inspection import inspect_run
from datapilot.rag.contracts import CorpusPin, RagScope, Target
from datapilot.reporting.billing import BILLING_NET_POLICY, BillingPair
from datapilot.reporting.contracts import DocumentFact, DocumentGoal, ReportScope, UnboundMetricGoal
from datapilot.reporting.opaque_planner import NATURAL_POLICY, POLICY, NaturalPlannerBinding
from datapilot.reporting.service import billing_net_line
from datapilot.runtime.mcp_client import dataset_session
from datapilot.semantics.contracts import (
    BILLING_COUNT_IDS,
    BILLING_INVOICE_IDS,
    BILLING_METRIC_IDS,
    BILLING_REFUND_ID,
    CASH_METRIC_IDS,
    CASH_REFUND_IDS,
    NATIVE_CASH_CURRENCIES,
    refund_basis_label,
)
from datapilot.semantics.registry import RegistryStore
from datapilot.web.admission import AdmissionGate
from datapilot.web.billing_intent import billing_question, role_mapping
from datapilot.web.cash_intent import cash_scope_issue, cash_window_issue
from datapilot.web.config import STRUCTURE_CACHE_VERSION, private_directory
from datapilot.web.contracts import CitationView, ErrorInfo, MetricFact, ReportView, TaskView
from datapilot.web.store import dataset_payload, deny

DRYCLEANING_PURPOSE = "drycleaning"

_INVOICE_SCOPE_LIMITS = (
    (
        r"(?:只|仅)(?:看|统计|计算|汇总|纳入|限)\s*(?:指定)?客户|"
        r"(?:筛选|限定|按)\s*(?:指定)?客户|\b(?:filter(?:ed)?\s+by|only\s+for)\s+customer\b",
        "客户筛选",
    ),
    (
        r"同比|环比|\b(?:year[- ]over[- ]year|month[- ]over[- ]month|yoy|mom)\b",
        "同比或环比计算",
    ),
    (
        r"逐笔|逐行|(?:列出|查看|提供)\s*(?:业务|账单|发票)?明细|\b(?:itemized|row[- ]level)\b",
        "逐笔明细",
    ),
    (r"(?:收款|到账|付款|支付)(?:日(?:期)?|时间)|\b(?:receipt|payment)\s+date\b", "非开票日期口径"),
)


def metric_scope_requirements(request):
    """Preserve requirements outside the confirmed invoice and cash measures."""
    ids = {metric.metric_id for metric in request.metrics}
    cash_ids = ids.intersection(CASH_METRIC_IDS)
    if "paid_invoice_revenue" not in ids and not cash_ids:
        return request.causal_requested, []
    causal = request.causal_requested or bool(
        re.search(
            r"(?:解释|分析|说明|查明|给出).{0,24}原因|为什么|为何|"
            r"\b(?:explain|identify|determine)\b.{0,48}\bcause\b",
            request.question,
            re.I,
        )
    )
    missing = [
        label
        for pattern, label in _INVOICE_SCOPE_LIMITS
        if "paid_invoice_revenue" in ids and re.search(pattern, request.question, re.I)
    ]
    if cash_ids:
        cash_goals = [m for m in request.metrics if m.metric_id in cash_ids]
        cash_issue = cash_scope_issue(request.question, cash_ids) or cash_window_issue(
            request.question, cash_goals
        )
        if (
            cash_ids.intersection(NATIVE_CASH_CURRENCIES)
            and len({(m.dataset_id, m.dataset_version, m.semantic_version) for m in cash_goals})
            != 1
        ):
            cash_issue = "按原币分别汇总须使用同一账单和字段映射版本。"
        if cash_issue:
            missing.append(cash_issue)
    if not missing:
        return causal, []
    # One report-only gap preserves the goal budget even if several dimensions are missing.
    used = {metric.goal_id for metric in request.metrics}
    goal_id = "unbound_metric_scope"
    for suffix in range(1, len(used) + 1):
        if goal_id not in used:
            break
        goal_id = f"unbound_metric_scope_{suffix}"
    return causal, [
        UnboundMetricGoal(
            goal_id=goal_id,
            description="、".join(missing),
            reason="p3_evidence_required",
        )
    ]


def safe_name(name, extensions):
    if (
        not re.fullmatch(r"[\w .-]{1,128}", name)
        or name.strip() != name
        or Path(name).suffix.lower() not in extensions
        or name.startswith(".")
        or name.split(".")[0].upper() in {"CON", "PRN", "AUX", "NUL"}
        or re.match(r"^(COM|LPT)[0-9](\.|$)", name, re.I)
    ):
        deny("UPLOAD_NAME", "Use a plain supported filename without paths")
    return name


def public_schema(payload):
    value = {**payload, "schema": dict(payload["schema"])}
    value["schema"]["name"] = re.sub(r"^web_[a-f0-9]{12} ", "", value["schema"]["name"])
    value["schema"].pop("physical_schema", None)
    value["schema"]["tables"] = [
        {k: v for k, v in t.items() if k != "physical_name"} for t in payload["schema"]["tables"]
    ]
    return value


def preview(payload):
    """Profiles and schema, never original private row values."""
    p = payload["proposal"]
    tables = []
    for t in p["tables"]:
        columns = [
            {k: v for k, v in c.items() if k not in {"examples", "minimum", "maximum"}}
            for c in t["columns"]
        ]
        tables.append(
            {
                **{
                    k: v
                    for k, v in t.items()
                    if k not in {"preview_rows", "preview_source_rows", "columns"}
                },
                "columns": columns,
            }
        )
    return {
        "schema_version": "api-v1",
        "upload_id": payload["id"],
        "proposal_sha256": p["proposal_sha256"],
        "upload": p["upload"],
        "tables": tables,
        "candidate_relations": p["candidate_relations"],
        "confirmation": payload.get("confirmation"),
        "row_values_redacted": True,
    }


def report_view(run_id, report):
    facts, citations = [], []
    for claim in report.claims:
        if claim.kind == "metric":
            b = claim.metric
            definition = b.context.definition
            if b.request.metric_id in BILLING_METRIC_IDS:
                filters = {
                    "currency": definition.currency,
                    "policy": definition.policy,
                    "event_date": "invoice_date"
                    if b.request.metric_id in BILLING_INVOICE_IDS
                    else (
                        "refund_date"
                        if b.request.metric_id == BILLING_REFUND_ID
                        else "attempted_at"
                    ),
                    "timezone": "SOURCE_LOCAL_DATE",
                }
            elif b.request.metric_id in CASH_METRIC_IDS:
                filters = {
                    "currency": definition.currency,
                    "policy": definition.policy,
                    "event_date": "refunded_at"
                    if b.request.metric_id in CASH_REFUND_IDS
                    else "paid_at",
                    "timezone": "SOURCE_LOCAL_DATE",
                }
                if b.request.metric_id in CASH_REFUND_IDS:
                    filters["refund_basis"] = refund_basis_label(definition.policy)
            else:
                filters = {
                    "currency": definition.currency,
                    "paid_values": definition.paid_values,
                    "churn_values": definition.churn_values,
                    "non_churn_end_values": definition.non_churn_end_values,
                    "feature": definition.feature,
                }
            facts.append(
                MetricFact(
                    goal_id=claim.goal_id,
                    request=b.request,
                    value=b.value,
                    evidence_id=b.evidence_id,
                    verification_id=b.verification.verification_id,
                    source_sha256=b.source_sha256,
                    semantic_sha256=b.context.semantic_sha256,
                    metric_sha256=b.context.metric_sha256,
                    evidence_sha256=b.evidence_sha256,
                    verification_sha256=b.verification_sha256,
                    query_sha256=b.query_sha256,
                    result_sha256=b.result_sha256,
                    verified_at=b.verified_at,
                    filters=filters,
                )
            )
        for doc in claim.documents:
            citations.append(
                CitationView(
                    artifact_id=doc.artifact_id,
                    citation=doc.citation.model_dump(mode="json"),
                    quotation=doc.excerpt if not report.authorization_scope.metrics else "",
                )
            )
    lines = [
        "# SaaS 可验证报告",
        "",
        "业务状态：" + report.business_completion.status,
        "文档引述仅说明来源明确记载的内容，不证明业务数值或因果。"
        if not report.authorization_scope.metrics
        else "文档背景不证明因果；原文和业务明细不传入浏览器。",
        "",
    ]
    for fact in facts:
        r = fact.request
        period = f"[{r.window.start},{r.window.end_exclusive})" if r.window else f"as_of={r.as_of}"
        lines.append(
            f"- {r.metric_id}: {fact.value.value} {fact.value.unit}; {period}; "
            f"Evidence {fact.evidence_id}; Verification {fact.verification_id}"
        )
        if r.metric_id in CASH_REFUND_IDS:
            lines.append(f"  以来源退款日归期，{fact.filters['refund_basis']}。")
        elif r.metric_id in CASH_METRIC_IDS:
            lines.append("  以来源付款日归期，包含后来发生退款的成功扣款。")
        elif r.metric_id in BILLING_METRIC_IDS:
            if fact.filters["currency"] == "XXX" and r.metric_id not in BILLING_COUNT_IDS:
                lines.append("  金额使用来源单位，报表未标注具体币种。")
            if r.metric_id == "billing_multiple_success_invoices":
                lines.append(
                    "  每张发票在第二次成功付款时计一次。先前已达两次的发票，本月再付款不重复计数。"
                    "可按发票编号核对支付明细。"
                )
    for c in citations:
        lines.append(
            f"- 文档引用 Chunk {c.citation.chunk_id}，"
            f"行 {c.citation.line_start}–{c.citation.line_end}（描述性背景）"
        )
    billing_units = {
        fact.filters["currency"]
        for fact in facts
        if fact.request.metric_id in BILLING_METRIC_IDS
        and fact.request.metric_id not in BILLING_COUNT_IDS
    }
    if len(billing_units) > 1:
        lines.append(
            "各来源金额按已确认的原币或来源单位分别列示。"
            if any(fact.request.metric_id == BILLING_REFUND_ID for fact in facts)
            else "开票和收款使用不同来源单位，按各自单位分别列示，未计算差额或汇兑。"
        )
    if report.billing_net:
        lines.append(billing_net_line(report.billing_net))
    missing = [m.model_dump(mode="json") for c in report.claims for m in c.missing_requirements]
    lines += [
        "- 待补证据：" + code
        for codes in report.business_completion.missing_evidence.values()
        for code in codes
    ]
    return ReportView(
        run_id=run_id,
        authorization_sha256=report.authorization_sha256,
        execution_status=report.execution_status,
        business_completion=report.business_completion,
        facts=facts,
        citations=citations,
        charts=[
            {
                "kind": c.kind,
                "unit": c.unit,
                "points": [
                    {
                        "goal_id": p.goal_id,
                        "value": p.metric.value.value,
                        "evidence_id": p.metric.evidence_id,
                    }
                    for p in c.points
                ],
            }
            for c in report.charts
        ],
        missing_requirements=missing,
        markdown="\n".join(lines),
        billing_net=report.billing_net,
        billing_refund_detail=report.authorization_scope.billing_refund_detail,
    )


class ProductService:
    def __init__(self, settings, store):
        self._settings, self.store, self.policy = (
            store.effective_settings(settings),
            store,
            store.policy,
        )
        self._host_bound = False
        self.admission = AdmissionGate(self.policy, store, self._settings)

    @property
    def settings(self):
        return self._settings

    @settings.setter
    def settings(self, value):
        value = self.store.effective_settings(value)
        if self._host_bound:
            self.store.publish_host_settings(value)
        self._settings = value
        self.admission.update_settings(value)

    def bind_host_settings(self):
        self.store.publish_host_settings(self.settings)
        self._host_bound = True

    def upload(self, data, name, options=None, *, purpose=None):
        safe_name(name, {".xlsx"} if purpose == "drycleaning" else {".csv", ".xlsx"})
        parsed = parse_bytes(data, name, options=options or ParseOptions(), limits=ParseLimits())
        proposal = propose_schema(parsed)
        id_ = str(uuid4())
        ref = id_ + "/" + name
        path = self.policy.object_path(ref)
        private_directory(path.parent)
        path.write_bytes(data)
        p = {"id": id_, "object_ref": ref, "proposal": proposal.model_dump(mode="json")}
        if purpose is not None:
            p["purpose"] = purpose
        self.store.put_upload(id_, p)
        return preview(p)

    def confirm(self, id_, request, *, purpose=None):
        from datapilot.ingestion.contracts import SchemaProposal

        # Keep expiration cleanup and schema adoption on the same upload row lock.
        with self.store.transaction() as conn:
            p = self.store.upload(id_, conn=conn, update=True)
            if p.get("purpose") != purpose:
                deny()
            proposal = SchemaProposal.model_validate_json(json.dumps(p["proposal"]))
            if proposal.proposal_sha256 != request.proposal_sha256:
                deny("SCHEMA_STALE", "Review the current schema proposal")
            path = self.policy.object_path(p["object_ref"])
            data = parse_bytes(
                path.read_bytes(), path.name, options=proposal.options, limits=proposal.limits
            )
            confirmed = confirm_schema(
                data, proposal, reviewed=request.reviewed, overrides=request.overrides
            )
            p["confirmation"] = confirmed.model_dump(mode="json")
            self.store.put_upload(id_, p, conn=conn)
        return preview(p)

    def require_drycleaning(self):
        if (
            self.policy.tenant
            or self.policy.telemetry != "off"
            or self.settings.llm_mode != "fake"
            or self.settings.model_routing is not None
            or self.admission.enabled
        ):
            deny("P9_LOCAL_REQUIRED", "干洗店问答需要本机单用户、关闭遥测和本地 Agent 模式。")

    def run_settings(self, payload):
        scope = payload["report_scope"]
        if scope.get("planner_policy"):
            self.require_drycleaning()
            if not payload.get("drycleaning_source"):
                deny("WEB_SCOPE", "私密 Planner 必须绑定干洗店报表授权。")
            return planner_settings(self.settings, scope)
        if self.settings.llm_mode != "live":
            return self.settings
        target = scope_sha256(payload)
        review = next(
            (r for r in self.policy.model_egress_reviews if r.scope_sha256 == target), None
        )
        return self.settings.model_copy(
            update={
                "model_egress": ModelEgress(review=review, sealed_admission=self.admission.enabled)
            }
        )

    def drycleaning_source(self, reference, *, conn=None):
        self.require_drycleaning()
        upload = self.store.upload(reference["upload_id"], conn=conn)
        adoption = upload.get("drycleaning_adoption")
        binding = upload.get("drycleaning_binding") or {}
        if (
            upload.get("purpose") != DRYCLEANING_PURPOSE
            or not adoption
            or digest(adoption) != reference["adoption_sha256"]
            or (binding.get("dataset_id"), binding.get("version"), binding.get("source_sha256"))
            != (adoption["dataset_id"], adoption["dataset_version"], adoption["source_sha256"])
        ):
            deny("WEB_SOURCE_CHANGED", "报表授权或已审阅口径已变化，请重新选择。")
        return adoption

    async def dataset(self, id_, version, *, purpose=None):
        p = self.store.dataset(id_, version, purpose=purpose)
        scope = DatasetScope(bindings=[DatasetBinding(dataset_id=id_, version=version)])
        async with dataset_session(self.settings, scope) as tools:
            schema = await tools.schema(id_)
        if schema.model_dump(mode="json") != p["schema"]:
            deny("WEB_SOURCE_CHANGED", "Authorized Dataset snapshot changed")
        return p

    async def billing_sources(self, pair):
        bindings = {
            pin.dataset_id: DatasetBinding(dataset_id=pin.dataset_id, version=pin.dataset_version)
            for pin, _ in pair.roles()
        }
        datasets = {
            binding.dataset_id: self.store.dataset(binding.dataset_id, binding.version)
            for binding in bindings.values()
        }
        async with dataset_session(
            self.settings, DatasetScope(bindings=list(bindings.values()))
        ) as tools:
            await self._check_dataset_schemas(tools, datasets)
        return datasets

    @staticmethod
    async def _check_dataset_schemas(tools, datasets):
        for dataset_id, snapshot in datasets.items():
            schema = await tools.schema(dataset_id)
            if schema.model_dump(mode="json") != snapshot["schema"]:
                deny("WEB_SOURCE_CHANGED", "Authorized Dataset snapshot changed")

    async def import_upload(self, id_, request, *, purpose=None):
        p = self.store.upload(id_)
        if p.get("purpose") != purpose:
            deny()
        if request.dataset_id:
            # Existing IDs must have been explicitly granted to this host first.
            if not self.store.has_dataset(request.dataset_id):
                deny()
        if not p.get("confirmation") or (
            p["confirmation"]["confirmation_sha256"] != request.confirmation_sha256
        ):
            deny("SCHEMA_CONFIRMATION_REQUIRED", "Confirm the current schema before importing")
        importer = IngestionService(
            management_url("ingest"), storage_dir=self.policy.private_data_dir / "sources"
        )
        try:
            result = importer.import_file(
                self.policy.object_path(p["object_ref"]),
                SchemaConfirmation.model_validate_json(json.dumps(p["confirmation"])),
                ImportRequest(
                    name="web_"
                    + hashlib.sha256(self.policy.owner.encode()).hexdigest()[:12]
                    + " "
                    + request.name,
                    dataset_id=request.dataset_id,
                ),
            )
        finally:
            importer.close()
        if purpose is None:
            scope = DatasetScope(
                bindings=[DatasetBinding(dataset_id=result.dataset_id, version=result.version)]
            )
            async with dataset_session(self.settings, scope) as tools:
                self.store.grant(await tools.schema(result.dataset_id))
        return result

    async def confirm_definition(self, request, kind, *, purpose=None, verified_schema=None):
        d = request.draft
        if verified_schema is None:
            await self.dataset(d.dataset_id, d.dataset_version, purpose=purpose)
        else:
            self.require_drycleaning()
            if purpose != DRYCLEANING_PURPOSE or (
                verified_schema.dataset_id,
                verified_schema.version,
            ) != (d.dataset_id, d.dataset_version):
                deny("WEB_SCOPE", "指标口径必须使用当前审阅报表。")
            granted = self.store.dataset(d.dataset_id, d.dataset_version, purpose=purpose)
            if granted["schema"] != verified_schema.model_dump(mode="json"):
                deny("WEB_SOURCE_CHANGED", "报表快照已改变，请重新上传。")
        registry = RegistryStore(management_url("registry"))
        try:
            record = (
                registry.confirm_semantics(d, reviewed=request.reviewed)
                if kind == "semantics"
                else registry.confirm_metric(d, reviewed=request.reviewed)
            )
        finally:
            registry.close()
        self.store.definition(record, kind, purpose=purpose)
        return record

    async def documents(self, id_, version, data, name, reviewed):
        if self.policy.rag_embedding_profile:
            deny("WEB_EMBEDDING_PROFILE", "Qwen原件请使用既有受控摄取CLI；本界面摄取默认BGE不变")
        await self.dataset(id_, version)
        safe_name(name, {".txt", ".md"})
        if not reviewed or len(data) > 256 * 1024:
            deny("DOCUMENT_REVIEW_REQUIRED", "Review a supported document within 256 KiB")
        from datapilot.rag.models import LocalEmbedding
        from datapilot.rag.storage import IngestionService as RagIngestor
        from datapilot.rag.storage import make_pin

        target = Target(
            corpus_id=str(uuid4()), owner=self.policy.owner, dataset_id=id_, dataset_version=version
        )
        scope = RagScope(
            owner=self.policy.owner,
            datasets=DatasetScope(bindings=[DatasetBinding(dataset_id=id_, version=version)]),
        )
        ref = str(uuid4()) + "/" + name
        path = self.policy.object_path(ref)
        private_directory(path.parent)
        path.write_bytes(data)
        ingestor = RagIngestor(management_url("rag_ingest"), LocalEmbedding())
        try:
            manifest, ver, reused, usage = ingestor.ingest(
                target, [path], scope=scope, reviewed=True
            )
        finally:
            ingestor.close()
        pin = make_pin(manifest, ver)
        self.store.corpus(target, pin)
        return {
            "corpus_id": target.corpus_id,
            "index_version": ver,
            "reused": reused,
            "source_sha256": hashlib.sha256(data).hexdigest(),
            "embedding_fixture": manifest.model.fixture,
            "usage": usage.model_dump() if usage else None,
        }

    async def task_payload(
        self,
        request,
        *,
        allow_unconfirmed=False,
        revenue_revision=None,
        drycleaning_source=None,
        drycleaning_planner=None,
        drycleaning_natural=None,
        verified_billing_sources=None,
    ):
        from datapilot.runtime.mcp_client import metric_session

        if (drycleaning_planner or drycleaning_natural is not None) and not drycleaning_source:
            deny("WEB_SCOPE", "私密 Planner 必须绑定干洗店报表授权。")
        natural = None
        if drycleaning_natural is not None:
            if drycleaning_planner not in (POLICY, NATURAL_POLICY):
                deny("WEB_SCOPE", "自然问法必须绑定已启用的私密 Planner。")
            natural = NaturalPlannerBinding.model_validate(drycleaning_natural)
            drycleaning_planner = NATURAL_POLICY
        if drycleaning_source:
            adoption = self.drycleaning_source(drycleaning_source)
            if (
                request.documents
                or revenue_revision
                or not request.metrics
                or any(
                    (metric.dataset_id, metric.dataset_version)
                    != (adoption["dataset_id"], adoption["dataset_version"])
                    or metric.semantic_version != adoption["semantic_version"]
                    or metric.metric_version != adoption["metric_versions"].get(metric.metric_id)
                    for metric in request.metrics
                )
            ):
                deny("WEB_SCOPE", "指标必须使用该报表已审阅的口径和版本。")
        if revenue_revision and not request.require_review:
            deny("WEB_APPROVAL", "收入修订核对需要执行审批")
        if request.documents is None and re.search(
            r"文档|\.(?:md|txt)(?![A-Za-z0-9])", request.question, re.I
        ):
            deny(
                "DOCUMENT_SCOPE_REQUIRED",
                "原问题包含文档目标，请明确授权Corpus及用途；不能静默只执行指标部分。",
            )
        if request.documents and request.documents.purpose is None and not allow_unconfirmed:
            deny("DOCUMENT_CONFIRMATION_REQUIRED", "请先确认文档用途；不会自动推断为总结")
        bindings, sources, contexts = {}, {}, []
        billing_datasets = {}
        if pair := request.billing_pair:
            ids, window, issue = billing_question(request.question)
            if (
                issue
                or set(ids) != {m.metric_id for m in request.metrics}
                or any(m.window != window for m in request.metrics)
            ):
                deny("WEB_SCOPE", issue or "问题与选择的对账指标或年月不一致。")
            for pin, role in pair.roles():
                if pin.dataset_id not in billing_datasets:
                    billing_datasets[pin.dataset_id] = (
                        verified_billing_sources.get(pin.dataset_id)
                        if verified_billing_sources is not None
                        else self.store.dataset(pin.dataset_id, pin.dataset_version)
                    )
                dataset = billing_datasets[pin.dataset_id]
                mapping = role_mapping(dataset, pin, role) if dataset else None
                if not mapping:
                    deny("METRIC_CONFIRMATION_REQUIRED", "对账所需的发票或支付语义版本未获授权。")
                if pair.currency is not None and "currency" not in mapping["fields"]:
                    deny("BILLING_TRACE_REVIEW", "按原币对账需要映射每份所选来源的逐行币种列。")
                bindings[pin.dataset_id] = DatasetBinding(
                    dataset_id=pin.dataset_id, version=pin.dataset_version
                )
                sources[pin.dataset_id] = dataset["schema"]["source_sha256"]
        if drycleaning_source:
            dataset_id, version = adoption["dataset_id"], adoption["dataset_version"]
            granted = self.store.dataset(dataset_id, version, purpose=DRYCLEANING_PURPOSE)
            b = DatasetBinding(dataset_id=dataset_id, version=version)
            reviewed = {
                (m["metric_id"], m["metric_version"], m["semantic_version"])
                for m in granted["metrics"]
            }
            if any(
                (m.metric_id, m.metric_version, m.semantic_version) not in reviewed
                for m in request.metrics
            ):
                deny("METRIC_CONFIRMATION_REQUIRED", "Host review of metric policy is required")
            async with metric_session(self.settings, DatasetScope(bindings=[b])) as tools:
                schema = await tools.schema(dataset_id)
                if (
                    schema.model_dump(mode="json") != granted["schema"]
                    or schema.source_sha256 != adoption["source_sha256"]
                ):
                    deny("WEB_SOURCE_CHANGED", "报表快照已改变，请重新上传。")
                for metric in request.metrics:
                    contexts.append((await tools.context(metric)).context_sha256)
            bindings[dataset_id] = b
            sources[dataset_id] = schema.source_sha256
        else:
            for metric in request.metrics:
                p = billing_datasets.get(metric.dataset_id) or await self.dataset(
                    metric.dataset_id, metric.dataset_version
                )
                b = DatasetBinding(dataset_id=metric.dataset_id, version=metric.dataset_version)
                if metric.dataset_id in bindings and bindings[metric.dataset_id] != b:
                    deny("WEB_SCOPE", "One Dataset version per run is required")
                bindings[metric.dataset_id] = b
                sources[metric.dataset_id] = p["schema"]["source_sha256"]
                if not any(
                    m["metric_id"] == metric.metric_id
                    and m["metric_version"] == metric.metric_version
                    and m["semantic_version"] == metric.semantic_version
                    for m in p["metrics"]
                ):
                    deny("METRIC_CONFIRMATION_REQUIRED", "Host review of metric policy is required")
                if not pair:
                    async with metric_session(self.settings, DatasetScope(bindings=[b])) as tools:
                        contexts.append((await tools.context(metric)).context_sha256)
            if pair:
                async with metric_session(
                    self.settings, DatasetScope(bindings=list(bindings.values()))
                ) as tools:
                    if verified_billing_sources is None:
                        await self._check_dataset_schemas(tools, billing_datasets)
                    for metric in request.metrics:
                        context = await tools.context(metric)
                        if context.source_sha256 != sources[metric.dataset_id]:
                            deny("WEB_SOURCE_CHANGED", "Authorized Dataset snapshot changed")
                        if not pair.allows_metric(
                            context.definition.policy, context.definition.currency
                        ):
                            deny("WEB_SCOPE", "已审阅的指标口径或币种与所选账套不一致。")
                        if request.billing_refund_detail and (
                            not context.definition
                            or context.definition.currency != request.billing_refund_detail.currency
                        ):
                            deny("BILLING_TRACE_REVIEW", "已审阅的指标币种与所选退款明细不一致。")
                        contexts.append(context.context_sha256)
        doc_goal, rag = None, None
        if request.documents:
            selected = []
            for id_ in request.documents.corpus_ids:
                matches = [
                    c
                    for c in self.store.corpora(corpus_id=id_)
                    if c["corpus_id"] == id_
                    and (
                        not request.metrics
                        or (c["dataset_id"], c["dataset_version"])
                        in {(b.dataset_id, b.version) for b in bindings.values()}
                    )
                ]
                if len(matches) != 1:
                    deny("WEB_SCOPE", "Choose a current host-authorized document index")
                if not request.metrics:
                    c = matches[0]
                    p = await self.dataset(c["dataset_id"], c["dataset_version"])
                    b = DatasetBinding(dataset_id=c["dataset_id"], version=c["dataset_version"])
                    if b.dataset_id in bindings and bindings[b.dataset_id] != b:
                        deny("WEB_SCOPE", "One Dataset version per run is required")
                    bindings[b.dataset_id] = b
                    sources[b.dataset_id] = p["schema"]["source_sha256"]
                selected.append(CorpusPin.model_validate(matches[0]["payload"]))
            rag = RagScope(
                owner=self.policy.owner,
                corpora=selected,
                datasets=DatasetScope(bindings=list(bindings.values())),
                embedding_profile=self.policy.rag_embedding_profile,
            )
            doc_goal = DocumentGoal(
                goal_id="documents",
                question=request.documents.question,
                metric_goals=request.documents.metric_goals,
                purpose=request.documents.purpose,
                required_facts=[
                    DocumentFact(fact_id=f.fact_id, description=f.description)
                    for f in request.documents.required_facts
                ],
                independent_facts=request.documents.independent_facts,
            )
        causal, unbound = metric_scope_requirements(request)
        report = ReportScope(
            owner=self.policy.owner,
            question=request.question,
            datasets=DatasetScope(bindings=list(bindings.values())),
            metrics=request.metrics,
            document_goal=doc_goal,
            causal_requested=causal,
            unbound_metric_goals=unbound,
            revenue_revision=revenue_revision,
            planner_policy=drycleaning_planner,
            natural_planner=natural,
            billing_pair=request.billing_pair,
            billing_refund_detail=request.billing_refund_detail,
            billing_net_policy=(
                BILLING_NET_POLICY
                if request.billing_pair and "净收款" in request.question
                else None
            ),
        )
        report_payload = report.model_dump(mode="json")
        return {
            "question": request.question,
            "require_review": request.require_review,
            "report_scope": report_payload,
            "rag_scope": rag.model_dump(mode="json") if rag else None,
            "sources": sources,
            "contexts": contexts,
            "host_policy_sha256": self.store.host_settings_hash(self.settings),
            "settings": planner_settings(self.settings, report_payload).execution_policy(),
            **({"drycleaning_source": drycleaning_source} if drycleaning_source else {}),
            **({"service_policy": self.store.quota.binding} if self.store.quota else {}),
            **(
                {"structural_cache_policy": STRUCTURE_CACHE_VERSION}
                if self.policy.structural_metric_cache
                else {}
            ),
        }

    def check_dispatch_authority(self, id_, payload, *, conn=None, generations=None):
        """Recheck revocable host metadata without opening a new business session."""
        if conn is None:
            with self.store.transaction() as current:
                return self.check_dispatch_authority(
                    id_, payload, conn=current, generations=generations
                )
        chat = None
        if payload.get("goal_confirmation"):
            from datapilot.web.chat import ChatService

            chat = ChatService(self)
            chat._lock(conn)
        self.store.check_host_settings(self.settings, conn=conn)
        row = self.store.run(id_, conn)
        self.store.check_tenant_run(conn, row)
        if row["payload"] != payload:
            deny("RECOVERY_IDENTITY", "Run payload changed during execution")
        if chat:
            chat.confirmed_run_goal(payload, id_, conn=conn)
        purpose = None
        if source := payload.get("drycleaning_source"):
            self.drycleaning_source(source, conn=conn)
            purpose = DRYCLEANING_PURPOSE
        scope = payload["report_scope"]
        if scope.get("planner_policy") and purpose != DRYCLEANING_PURPOSE:
            deny("WEB_SCOPE", "私密 Planner 必须绑定干洗店报表授权。")
        bindings = {(b["dataset_id"], b["version"]) for b in scope["datasets"]["bindings"]}
        observed_generations = {}
        pair = (
            BillingPair.model_validate(scope["billing_pair"]) if scope.get("billing_pair") else None
        )
        for dataset_id, version in sorted(bindings):
            grant = self.store.dataset_grant(conn, dataset_id, version)
            current = dataset_payload(grant, purpose=purpose)
            if pair:
                for pin, role in pair.roles():
                    if pin.dataset_id != dataset_id:
                        continue
                    mapping = role_mapping(current, pin, role)
                    if not mapping or (
                        pair.currency is not None and "currency" not in mapping["fields"]
                    ):
                        deny("METRIC_CONFIRMATION_REQUIRED", "对账来源的语义授权已变化。")
            observed_generations[dataset_id, version] = grant["cache_generation"]
            if (
                scope.get("revenue_revision")
                and str(grant["cache_generation"])
                != (scope["revenue_revision"]["grant_generation"])
            ):
                deny("WEB_SOURCE_CHANGED", "收入核对快照授权世代已变化")
            if current["schema"]["source_sha256"] != payload["sources"][dataset_id]:
                deny("WEB_SOURCE_CHANGED", "Authorized Dataset snapshot changed")
            for metric in scope["metrics"]:
                if (metric["dataset_id"], metric["dataset_version"]) == (
                    dataset_id,
                    version,
                ) and not any(
                    all(
                        m[k] == metric[k]
                        for k in ("metric_id", "metric_version", "semantic_version")
                    )
                    and (
                        not pair
                        or pair.allows_metric(
                            m["definition"]["policy"], m["definition"]["currency"]
                        )
                    )
                    for m in current["metrics"]
                ):
                    deny("METRIC_CONFIRMATION_REQUIRED", "Host review of metric policy is required")
        for pin in (payload.get("rag_scope") or {}).get("corpora", []):
            if not any(
                row["payload"] == pin and (row["dataset_id"], row["dataset_version"]) in bindings
                for row in self.store.corpora(corpus_id=pin["corpus_id"], conn=conn)
            ):
                deny("WEB_SCOPE", "Host-authorized document index changed")
        if generations is not None and observed_generations != generations:
            deny("WEB_SOURCE_CHANGED", "Dataset grant changed before publication")
        return row, observed_generations

    def publication_guard(self, conn, id_, payload, generations, reviewed_metric=None):
        row, _ = self.check_dispatch_authority(id_, payload, conn=conn, generations=generations)
        if row["cancel_requested"]:
            deny("WEB_FORBIDDEN", "Cancelled run cannot publish a report")
        if reviewed_metric:
            return reviewed_metric.guard(conn)
        return row, None

    async def authorize_run(self, id_):
        with self.store.transaction() as conn:
            self.store.check_host_settings(self.settings, conn=conn)
            row = self.store.run(id_, conn)
            self.store.check_tenant_run(conn, row)
        p = row["payload"]
        drycleaning_source = p.get("drycleaning_source")
        if drycleaning_source:
            self.require_drycleaning()
        if "structure_sha256" in (row.get("cache_approval") or {}) and not row["cancel_requested"]:
            from datapilot.web.metric_cache import ReviewedMetric

            with self.store.transaction() as conn:
                row, _ = ReviewedMetric(self.store, row).guard(conn)
        if p.get("goal_confirmation"):
            from datapilot.web.chat import ChatService

            await ChatService(self).authorized_goal_payload(p, id_)
            return row
        if p["report_scope"].get("document_goal"):
            deny("RECOVERY_IDENTITY", "旧RAG任务没有当前可信确认记录；不自动迁移或重新执行")
        if not drycleaning_source:
            for b in p["report_scope"]["datasets"]["bindings"]:
                actual = await self.dataset(b["dataset_id"], b["version"])
                if actual["schema"]["source_sha256"] != p["sources"][b["dataset_id"]]:
                    deny()
        # Rebuild the scope with exact current host grants, not client parameters.
        from datapilot.web.contracts import CreateTask, DocumentQuery

        rs = ReportScope.model_validate_json(json.dumps(p["report_scope"]))
        if rs.revenue_revision:
            self.check_dispatch_authority(id_, p)
        docs = (
            DocumentQuery(
                question=rs.document_goal.question,
                metric_goals=rs.document_goal.metric_goals,
                corpus_ids=[c["corpus_id"] for c in p["rag_scope"]["corpora"]],
                purpose=rs.document_goal.purpose,
                required_facts=[
                    {"fact_id": f.fact_id, "description": f.description}
                    for f in rs.document_goal.required_facts
                ],
            )
            if rs.document_goal
            else None
        )
        fresh = await self.task_payload(
            CreateTask(
                question=p["question"],
                metrics=rs.metrics,
                documents=docs,
                require_review=p["require_review"],
                causal_requested=rs.causal_requested,
                billing_pair=rs.billing_pair,
                billing_refund_detail=rs.billing_refund_detail,
            ),
            allow_unconfirmed=True,  # Historical scopes remain unconfirmed, never upgraded.
            revenue_revision=rs.revenue_revision,
            drycleaning_source=drycleaning_source,
            drycleaning_planner=rs.planner_policy,
            drycleaning_natural=rs.natural_planner,
        )
        # Legacy registered runs still undergo the original P5B manifest checks.
        # Old unregistered tasks cannot execute without the new infrastructure pin.
        if "host_policy_sha256" not in p:
            fresh.pop("host_policy_sha256")
        if fresh != p:
            deny("RECOVERY_VERSION", "Host policy or confirmed scope changed")
        return row

    def ensure_no_unknown(self, run_id):
        backend = Backend(
            self.settings.runtime_database_url.get_secret_value(), run_id, self.policy.owner
        )
        try:
            with backend.engine.connect() as conn:
                if execute(
                    conn,
                    "SELECT 1 FROM execution.calls WHERE run_id=:r "
                    "AND status IN ('issued','uncertain') LIMIT 1",
                    r=run_id,
                ).first():
                    deny("RECOVERY_UNCERTAIN", "先对账未知调用，不能以新合同替代")
        finally:
            backend.close()

    async def cancel_runtime(self, run_id):
        """Reuse the existing monotonic cancellation for a revoked Web confirmation."""
        from datapilot.persistence.inspection import control_state

        row = self.store.run(run_id)
        _, terminal = await control_state(
            self.settings, run_id, self.policy.owner, row["payload"]["question"]
        )
        if terminal:
            return
        backend = Backend(
            self.settings.runtime_database_url.get_secret_value(), run_id, self.policy.owner
        )
        try:
            try:
                backend.cancel()
            except AgentFailure as exc:
                with backend.engine.connect() as conn:
                    exists = execute(
                        conn, "SELECT 1 FROM execution.runs WHERE run_id=:r", r=run_id
                    ).first()
                if exists or exc.error.code != "RECOVERY_FORBIDDEN":
                    raise
        finally:
            backend.close()

    async def inspect(self, id_, *, actor=None):
        row = await self.authorize_run(id_)
        p = row["payload"]
        backend = Backend(
            self.settings.runtime_database_url.get_secret_value(), id_, self.policy.owner
        )
        try:
            with backend.engine.connect() as conn:
                exists = execute(
                    conn, "SELECT 1 FROM execution.runs WHERE run_id=:run", run=id_
                ).first()
        finally:
            backend.close()
        if not exists:
            if actor is not None:
                self.store.confirm_tenant_read(id_, actor)
            error = row["last_error"]
            status = (
                "blocked"
                if (error or {}).get("manual_action_required")
                else "cancelled"
                if row["cancel_requested"]
                else "failed"
                if error
                else "pending"
            )
            return TaskView(
                run_id=id_,
                status=status,
                usage={} if status == "cancelled" else None,
                error=ErrorInfo(**error) if error else None,
                expires_at=row["expires_at"],
                question=p["question"],
                requested_metrics=ReportScope.model_validate_json(
                    json.dumps(p["report_scope"])
                ).metrics,
            ), None
        row, generations = self.check_dispatch_authority(id_, p)
        settings = self.run_settings(p)
        report_scope = ReportScope.model_validate_json(json.dumps(p["report_scope"]))
        rag_scope = RagScope.model_validate(p["rag_scope"]) if p["rag_scope"] else None
        for _ in range(2):
            command = row["command_seq"], row["processed_seq"]
            observed = await inspect_run(
                settings,
                id_,
                self.policy.owner,
                p["question"],
                report_scope=report_scope,
                rag_scope=rag_scope,
            )
            report = observed["report"]
            if not (report or self.policy.tenant or observed["unknown"]):
                break
            with self.store.transaction() as conn:
                if report:
                    from datapilot.web.metric_cache import ReviewedMetric

                    reviewed = (
                        ReviewedMetric(self.store, row)
                        if self.store.policy.reviewed_metric_policy and row.get("cache_approval")
                        else None
                    )
                    row, _ = self.publication_guard(conn, id_, p, generations, reviewed)
                else:
                    row, _ = self.check_dispatch_authority(
                        id_, p, conn=conn, generations=generations
                    )
                if actor is not None:
                    self.store.active_session(conn, actor)
            # An acknowledged command has already written its checkpoint and call results.
            # Re-read after a concurrent transition before combining them with the new row.
            if (row["command_seq"], row["processed_seq"]) == command:
                break
        else:
            deny("WEB_BUSY", "任务状态刚刚更新，请刷新后查看")
        s = observed["state"]
        if report and row["processed_seq"] < row["command_seq"]:
            report = None
            s = {**s, "status": "running", "business_completion": None}
        status = (
            "awaiting_review"
            if observed["review"]
            else "running"
            if observed["next"]
            else "completed"
            if s.get("status") == "succeeded"
            else s.get("status", "pending")
        )
        if status in {"running", "pending"} and row["command_seq"] == row["processed_seq"]:
            status = "paused"
        error = row["last_error"]
        if error is None and s.get("error") is not None:
            original = s["error"]
            error = {
                "code": original.code,
                "message": DENIED_MESSAGE
                if original.code == "MODEL_EGRESS_DENIED"
                else "执行未完成；请检查模型或工具状态",
                "retryable": original.retryable,
                "manual_action_required": original.code == "MODEL_EGRESS_DENIED",
            }
        if observed["unknown"] and row["command_seq"] == row["processed_seq"]:
            error = {
                "code": "RECOVERY_UNCERTAIN",
                "message": "外部调用结果未知；请人工对账，禁止自动重发",
                "manual_action_required": True,
            }
            status = "blocked"
        elif error:
            status = "blocked" if error["manual_action_required"] else "failed"
        if report and status == "completed":
            status = report.business_completion.status
        if (
            row["cancel_requested"]
            and status not in {"completed", "partial", "unavailable"}
            and not (error or {}).get("manual_action_required")
        ):
            status = "cancelled"
        tasks = [
            {
                "task_id": r.task_id,
                "worker": r.worker,
                "status": r.status,
                "plan_version": r.plan_version,
            }
            for r in s.get("results", {}).values()
        ]
        return TaskView(
            run_id=id_,
            status=status,
            execution_status=s.get("status"),
            business_completion=s.get("business_completion")
            or (report.business_completion if report else None),
            plan_version=s.get("plan_version"),
            steps=s.get("steps", 0),
            tasks=tasks,
            usage=observed["usage"],
            error=ErrorInfo(**error) if error else None,
            expires_at=row["expires_at"],
            report_available=report is not None
            and not error
            and s.get("status") in {"succeeded", "unavailable"},
            question=p["question"],
            requested_metrics=report_scope.metrics,
        ), report
