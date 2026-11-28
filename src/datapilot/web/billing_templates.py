"""Reviewed monthly templates prepare ordinary, version-pinned billing Runs."""

from typing import Annotated, Literal
from uuid import UUID, uuid4

from fastapi import Header, Request
from pydantic import Field, model_validator

from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import DatasetId
from datapilot.ingestion.common import digest
from datapilot.ingestion.contracts import DTO, Digest
from datapilot.persistence.backend import execute, json_value
from datapilot.persistence.session import run_async
from datapilot.reporting.billing import BillingPair
from datapilot.semantics.contracts import BILLING_METRIC_IDS, MetricRequest, MetricWindow
from datapilot.web import tenant_access
from datapilot.web.billing_intent import canonical_question, resolve_billing_chat, role_mapping
from datapilot.web.chat_contracts import ChatSelection
from datapilot.web.contracts import Acknowledgement, DatabaseText, IdempotencyKey
from datapilot.web.intent import month_window
from datapilot.web.service_observation import observe_pending
from datapilot.web.store import dataset_payload, deny

PATH = "/api/v1/billing/monthly-templates"
Month = Annotated[str, Field(pattern=r"^[12][0-9]{3}-(0[1-9]|1[0-2])$")]


class MonthlySelection(DTO):
    month: Month
    billing_pair: BillingPair


class TemplateSave(MonthlySelection):
    name: DatabaseText = Field(min_length=1, max_length=80)
    metrics: list[str] = Field(min_length=1, max_length=len(BILLING_METRIC_IDS))
    include_net: bool = False
    reviewed: Literal[True]

    @model_validator(mode="after")
    def measures(self):
        ids = set(self.metrics)
        if not self.name.strip() or len(ids) != len(self.metrics) or ids - set(BILLING_METRIC_IDS):
            raise ValueError("Use a template name and distinct registered billing measures")
        if self.include_net and ids != {"billing_collected", "billing_refunded"}:
            raise ValueError("A net collection template uses exactly collections and refunds")
        return self


class TemplateView(DTO):
    template_id: DatasetId
    name: str
    review_sha256: Digest
    billing_pair: BillingPair
    metrics: list[str]
    include_net: bool


class TemplateList(DTO):
    templates: list[TemplateView] = Field(max_length=50)


class MonthlyPreview(MonthlySelection):
    template_id: DatasetId
    question: str
    metrics: list[MetricRequest]
    source_sha256: dict[str, Digest]
    preview_sha256: Digest


class MonthlySubmit(MonthlySelection):
    preview_sha256: Digest
    reviewed: Literal[True]


def pin_key(pin):
    return pin.dataset_id, pin.dataset_version


def source_contract(dataset, pin, role):
    mapping = role_mapping(dataset, pin, role)
    if not mapping:
        deny("BILLING_TEMPLATE_REVIEW", "来源缺少已确认的业务映射")
    semantic = next(
        s for s in dataset["semantics"] if s["semantic_version"] == pin.semantic_version
    )
    table = next(
        (t for t in dataset["schema"]["tables"] if t["table_id"] == mapping["table_id"]), None
    )
    names = {*mapping["fields"].values(), *mapping["grain"]}
    columns = {
        column["normalized_name"]: [
            column["original_name"],
            column["source_column"],
            column["logical_type"],
        ]
        for column in (table["columns"] if table else [])
        if column["normalized_name"] in names
    }
    if set(columns) != names:
        deny("BILLING_TEMPLATE_REVIEW", "已核对的字段在来源快照中不可用")
    return (
        mapping,
        semantic,
        {
            "dataset_id": pin.dataset_id,
            "domain": semantic["definition"]["domain_version"],
            "table": table["source_name"] if len(dataset["schema"]["tables"]) > 1 else None,
            "columns": columns,
            "primary_key": table["primary_key"],
            "mapping": {
                key: value
                for key, value in mapping.items()
                if key not in {"coverage_start", "coverage_end_exclusive"}
            },
        },
    )


def monthly_binding(grants, selection, metrics, *, include_net):
    pair = selection.billing_pair
    window = month_window(*map(int, selection.month.split("-")))
    contracts, proof, datasets = {}, {}, {}
    for pin, role in pair.roles():
        dataset, grant = grants[pin_key(pin)]
        datasets[pin.dataset_id] = dataset
        mapping, semantic, contracts[role] = source_contract(dataset, pin, role)
        if pair.currency is not None and "currency" not in mapping["fields"]:
            deny("BILLING_TEMPLATE_REVIEW", "按原币月结需要映射每份所选来源的逐行币种列")
        start, end = mapping.get("coverage_start"), mapping.get("coverage_end_exclusive")
        if not start or not end or start > window["start"] or end < window["end_exclusive"]:
            deny("BILLING_TEMPLATE_COVERAGE", "参与快照的已确认覆盖区间须覆盖整个业务月")
        proof[role] = {
            "source_sha256": grant["source_sha256"],
            "semantic_sha256": semantic["definition_sha256"],
            "generation": str(grant["cache_generation"]),
        }
    question = canonical_question(
        metrics, MetricWindow.model_validate_json(json_value(window)), net=include_net
    )
    draft = resolve_billing_chat(question, ChatSelection(billing_pair=pair), datasets.values())
    task = draft.request
    if not task or {metric.metric_id for metric in task.metrics} != set(metrics):
        deny("BILLING_TEMPLATE_REVIEW", "请审阅并确认模板需要的指标和版本")
    measure_basis, measure_proof = {}, {}
    for metric in task.metrics:
        record = next(
            row
            for row in datasets[metric.dataset_id]["metrics"]
            if (row["metric_id"], row["metric_version"], row["semantic_version"])
            == (metric.metric_id, metric.metric_version, metric.semantic_version)
        )
        measure_basis[metric.metric_id] = {
            key: value
            for key, value in record["definition"].items()
            if key not in {"dataset_id", "dataset_version", "semantic_version"}
        }
        measure_proof[metric.metric_id] = record["definition_sha256"]
    return task, {
        "basis": {"sources": contracts, "measures": measure_basis},
        "sources": proof,
        "metrics": measure_proof,
    }


class BillingTemplates:
    def __init__(self, product):
        self.product = product
        self.store = product.store

    def _identity(self, conn, actor):
        self.store.active_session(conn, actor)
        tenant = tenant_access.actor(self.store.policy.tenant, required=True)
        return {
            "tenant": tenant.tenant_id if tenant else None,
            "owner": self.store.policy.owner,
            "subject": tenant.subject if tenant else "",
            "epoch": tenant.epoch if tenant else 0,
        }

    def _grants(self, conn, *pairs):
        grants = {}
        for id_, version in sorted({pin_key(pin) for pair in pairs for pin, _ in pair.roles()}):
            grant = self.store.dataset_grant(conn, id_, version)
            grants[id_, version] = dataset_payload(grant), grant
        return grants

    @staticmethod
    def _saved(row):
        if not row or digest(row["review"]) != row["review_hash"]:
            deny("BILLING_TEMPLATE_UNAVAILABLE", "月结模板不可用")
        return TemplateSave.model_validate(row["review"]["request"])

    def _view(self, row):
        request = self._saved(row)
        return TemplateView(
            template_id=str(row["template_id"]),
            name=request.name,
            metrics=request.metrics,
            review_sha256=row["review_hash"],
            billing_pair=request.billing_pair,
            include_net=request.include_net,
        )

    def list(self, actor):
        with self.store.transaction() as conn:
            identity = self._identity(conn, actor)
            rows = execute(
                conn,
                "SELECT * FROM execution.web_billing_templates "
                "WHERE owner=:owner AND subject=:subject AND epoch=:epoch "
                "ORDER BY created_at DESC,template_id DESC LIMIT 50",
                **identity,
            ).mappings()
            visible = []
            for row in rows:
                saved = self._saved(row)
                try:
                    grants = self._grants(conn, saved.billing_pair)
                except AgentFailure as exc:
                    if exc.error.code != "WEB_FORBIDDEN":
                        raise
                    continue
                if all(
                    str(grants[pin_key(pin)][1]["cache_generation"])
                    == row["review"]["sources"][role]["generation"]
                    for pin, role in saved.billing_pair.roles()
                ):
                    visible.append(self._view(row))
            return TemplateList(templates=visible)

    def save(self, request, key, actor):
        with self.store.transaction() as conn:
            # Identical submissions serialize without granting modification of old reviews.
            execute(
                conn,
                "SELECT pg_advisory_xact_lock(hashtextextended(:key,6153))",
                key=self.store.policy.owner,
            )
            identity = self._identity(conn, actor)
            _, proof = monthly_binding(
                self._grants(conn, request.billing_pair),
                request,
                request.metrics,
                include_net=request.include_net,
            )
            review = {"request": request.model_dump(mode="json"), **proof}
            row = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_billing_templates WHERE owner=:owner "
                    "AND subject=:subject AND epoch=:epoch AND request_key=:key",
                    **identity,
                    key=key,
                )
                .mappings()
                .one_or_none()
            )
            if row:
                if row["request_hash"] != digest(request):
                    deny("WEB_IDEMPOTENCY_CONFLICT", "此提交键已绑定另一份模板")
                if row["review_hash"] != digest(review):
                    deny("BILLING_TEMPLATE_REVIEW_CHANGED", "来源或授权已变化，请重新审阅模板")
                return self._view(row)
            row = (
                execute(
                    conn,
                    "INSERT INTO execution.web_billing_templates "
                    "(template_id,tenant_id,owner,subject,epoch,request_key,request_hash,"
                    "review,review_hash) VALUES (:id,:tenant,:owner,:subject,:epoch,:key,"
                    ":request_hash,CAST(:review AS jsonb),:sha) "
                    "RETURNING *",
                    **identity,
                    id=str(uuid4()),
                    key=key,
                    request_hash=digest(request),
                    review=json_value(review),
                    sha=digest(review),
                )
                .mappings()
                .one()
            )
            return self._view(row)

    def _prepare(self, conn, id_, request, actor):
        identity = self._identity(conn, actor)
        row = (
            execute(
                conn,
                "SELECT * FROM execution.web_billing_templates WHERE owner=:owner "
                "AND subject=:subject AND epoch=:epoch AND template_id=:id",
                **identity,
                id=id_,
            )
            .mappings()
            .one_or_none()
        )
        saved = self._saved(row)
        grants = self._grants(conn, saved.billing_pair, request.billing_pair)
        _, original = monthly_binding(grants, saved, saved.metrics, include_net=saved.include_net)
        review = row["review"]
        if digest({"request": saved.model_dump(mode="json"), **original}) != row["review_hash"]:
            deny("BILLING_TEMPLATE_REVIEW_CHANGED", "原模板来源或授权已变化，请重新审阅模板")
        task, proof = monthly_binding(grants, request, saved.metrics, include_net=saved.include_net)
        if proof["basis"] != review["basis"]:
            deny("BILLING_TEMPLATE_REVIEW_CHANGED", "新版本的来源、字段或口径与模板不同")
        binding = {
            "template_id": id_,
            "template_sha256": row["review_hash"],
            "month": request.month,
            "task": task.model_dump(mode="json"),
            **proof,
        }
        preview = MonthlyPreview(
            template_id=id_,
            month=request.month,
            billing_pair=request.billing_pair,
            question=task.question,
            metrics=task.metrics,
            preview_sha256=digest(binding),
            source_sha256={
                role: source["source_sha256"] for role, source in proof["sources"].items()
            },
        )
        return preview, task, row["review_hash"]

    def preview(self, id_, request, actor):
        with self.store.transaction() as conn:
            return self._prepare(conn, id_, request, actor)[0]

    async def submit(self, id_, request, key, actor):
        if self.product.admission.enabled:
            deny("SMOKE_GOAL_CONFIRMATION_REQUIRED", "评估宿主须使用原有合同准入")
        with self.store.transaction() as conn:
            preview, task, review_hash = self._prepare(conn, id_, request, actor)
        if request.preview_sha256 != preview.preview_sha256:
            deny("BILLING_TEMPLATE_REVIEW_CHANGED", "预览已变化，请重新审阅本月快照")
        payload = await self.product.task_payload(task)
        binding = {
            "template_id": id_,
            "template_sha256": review_hash,
            "month": request.month,
            "preview_sha256": preview.preview_sha256,
        }
        with self.store.transaction() as conn:
            if self.store.quota:
                self.store.quota.lock(conn)
            execute(
                conn,
                "SELECT pg_advisory_xact_lock(hashtextextended(:key,6153))",
                key=self.store.policy.owner,
            )
            self.store.check_host_settings(self.product.settings, conn=conn)
            current, _, _ = self._prepare(conn, id_, request, actor)
            if current != preview:
                deny("BILLING_TEMPLATE_REVIEW_CHANGED", "预览已变化，请重新审阅本月快照")
            result = self.store.command(key, "create", binding, payload=payload, conn=conn)
            self.product.check_dispatch_authority(
                result["run_id"], self.store.run(result["run_id"], conn)["payload"], conn=conn
            )
        return result


def register_billing_templates(app, product):
    templates = BillingTemplates(product)

    @app.get(PATH, response_model=TemplateList)
    def list_templates(http: Request):
        return templates.list(http.state.actor_session_hash)

    @app.post(PATH, response_model=TemplateView)
    def save_template(
        request: TemplateSave,
        http: Request,
        key: Annotated[IdempotencyKey, Header(alias="Idempotency-Key")],
    ):
        return templates.save(request, key, http.state.actor_session_hash)

    @app.post(PATH + "/{id_}/preview", response_model=MonthlyPreview)
    def preview_template(id_: UUID, request: MonthlySelection, http: Request):
        return templates.preview(str(id_), request, http.state.actor_session_hash)

    @app.post(PATH + "/{id_}/runs", response_model=Acknowledgement)
    def create_monthly_run(
        id_: UUID,
        request: MonthlySubmit,
        http: Request,
        key: Annotated[IdempotencyKey, Header(alias="Idempotency-Key")],
    ):
        result = run_async(templates.submit(str(id_), request, key, http.state.actor_session_hash))
        observe_pending(product.store, result["run_id"])
        return result
