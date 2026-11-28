"""Local-only DataPilot workspace for a reviewed dry-cleaning POS export."""

import re
from datetime import date
from typing import Literal
from uuid import UUID

from fastapi import Header, Request
from fastapi.responses import JSONResponse
from pydantic import Field, field_validator, model_validator

from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import DatasetBinding, DatasetSchema, DatasetScope, ImportResult
from datapilot.ingestion.common import digest
from datapilot.ingestion.contracts import DTO, ColumnOverride, ConfirmationOverrides, Digest
from datapilot.llm.drycleaning_planner import planner_policy
from datapilot.operations.drycleaning import DETAIL_SHEET, HEADERS
from datapilot.operations.drycleaning_natural import INCOME_CHOICE_LABELS, income_choices, project
from datapilot.operations.drycleaning_plan import definitions, plan
from datapilot.runtime.mcp_client import dataset_session
from datapilot.semantics.contracts import MetricVersion, MetricWindow
from datapilot.web.contracts import (
    Acknowledgement,
    CreateTask,
    ErrorInfo,
    ErrorResponse,
    ImportUpload,
    MetricReview,
    SchemaReview,
    SemanticReview,
)
from datapilot.web.drycleaning_intent import enabled, interpret
from datapilot.web.service import DRYCLEANING_PURPOSE as PURPOSE
from datapilot.web.service_observation import observe_pending
from datapilot.web.store import dataset_payload, deny

MAX_DETAIL_ROWS = 1000
PATH = "/api/v1/drycleaning/uploads"


class DrycleaningReview(DTO):
    proposal_sha256: Digest
    reviewed: Literal[True]


class DrycleaningAdoption(DrycleaningReview):
    pack_version: Literal["drycleaning-1"] = "drycleaning-1"
    coverage_start: date
    coverage_end_exclusive: date

    @field_validator("coverage_start", "coverage_end_exclusive", mode="before")
    @classmethod
    def iso_date(cls, value):
        if isinstance(value, str) and re.fullmatch(r"[0-9]{4}-[0-9]{2}-[0-9]{2}", value):
            return date.fromisoformat(value)
        return value

    @model_validator(mode="after")
    def valid_window(self):
        self.coverage()
        return self

    def coverage(self):
        return MetricWindow(start=self.coverage_start, end_exclusive=self.coverage_end_exclusive)


class DrycleaningQuestion(DTO):
    question: str = Field(min_length=1, max_length=200)
    use_deepseek: bool = False


class DrycleaningChoice(DTO):
    label: str
    question: str


class DrycleaningClarification(ErrorInfo):
    choices: list[DrycleaningChoice]


class DrycleaningClarificationResponse(ErrorResponse):
    error: DrycleaningClarification


def require_local(product):
    product.require_drycleaning()


def _upload(product, upload_id, *, conn=None, update=False):
    require_local(product)
    upload = product.store.upload(str(upload_id), conn=conn, update=update)
    if upload.get("purpose") != PURPOSE:
        deny("P9_UPLOAD_REQUIRED", "请从干洗店问答工作区上传 POS Excel。")
    return upload


def _detail(proposal):
    tables = proposal["tables"]
    details = [t for t in tables if t["source_name"] == DETAIL_SHEET]
    if len(details) != 1 or any(t["source_name"] not in {DETAIL_SHEET, "汇总"} for t in tables):
        deny("P9_SCHEMA", "请选择包含「干洗店数据」工作表的原格式 POS 导出。")
    detail = details[0]
    if tuple(c["column"]["original_name"] for c in detail["columns"]) != HEADERS:
        deny("P9_SCHEMA", "导出表头与当前干洗店口径不匹配。")
    if not 0 < detail["row_count"] <= MAX_DETAIL_ROWS:
        deny("P9_ROW_LIMIT", "请选择含 1 至 1000 条明细的 Excel 导出。")
    return detail


def _binding(upload):
    if not (raw := upload.get("drycleaning_binding")):
        deny("P9_REVIEW_REQUIRED", "请先审阅并导入这个报表。")
    return ImportResult.model_validate(raw)


def register_drycleaning_routes(app, product):
    @app.get("/api/v1/drycleaning/model")
    def model():
        require_local(product)
        live_planner = planner_policy() is not None
        return {
            "deepseek_enabled": enabled(product.settings),
            "planner_mode": "deepseek" if live_planner else "local",
        }

    @app.post(PATH + "/{upload_id}/prepare", response_model=ImportResult)
    async def prepare(upload_id: UUID, review: DrycleaningReview):
        upload = _upload(product, upload_id)
        proposal = upload["proposal"]
        _detail(proposal)
        if proposal["proposal_sha256"] != review.proposal_sha256:
            deny("SCHEMA_STALE", "请重新审阅当前文件。")
        if binding := upload.get("drycleaning_binding"):
            return ImportResult.model_validate(binding).model_copy(update={"reused": True})
        overrides = ConfirmationOverrides(
            columns=[
                ColumnOverride(
                    table_id=t["table_id"],
                    column=c["column"]["normalized_name"],
                    logical_type="TEXT",
                )
                for t in proposal["tables"]
                for c in t["columns"]
            ]
        )
        confirmation = product.confirm(
            str(upload_id),
            SchemaReview(
                proposal_sha256=review.proposal_sha256, reviewed=True, overrides=overrides
            ),
            purpose=PURPOSE,
        )["confirmation"]
        source = confirmation["source_sha256"]
        result = await product.import_upload(
            str(upload_id),
            ImportUpload(
                confirmation_sha256=confirmation["confirmation_sha256"],
                name="drycleaning-" + source[:32],
            ),
            purpose=PURPOSE,
        )
        with product.store.transaction() as conn:
            upload = _upload(product, upload_id, conn=conn, update=True)
            if "drycleaning_binding" not in upload:
                upload["drycleaning_binding"] = result.model_dump(mode="json")
                product.store.put_upload(str(upload_id), upload, conn=conn)
        return result

    @app.post(PATH + "/{upload_id}/adopt")
    async def adopt(upload_id: UUID, review: DrycleaningAdoption, http: Request):
        upload = _upload(product, upload_id)
        binding = _binding(upload)
        if upload["proposal"]["proposal_sha256"] != review.proposal_sha256:
            deny("SCHEMA_STALE", "请重新审阅当前文件。")
        reviewed = review.model_dump(mode="json")
        if previous := upload.get("drycleaning_adoption"):
            if previous["review"] != reviewed:
                deny("P9_REVIEW_CONFLICT", "已审阅的覆盖区间不可覆盖。请重新上传后采用新口径。")
            return previous
        scope = DatasetScope(
            bindings=[DatasetBinding(dataset_id=binding.dataset_id, version=binding.version)]
        )
        async with dataset_session(product.settings, scope) as tools:
            schema = await tools.schema(binding.dataset_id)
        if schema.source_sha256 != binding.source_sha256:
            deny("WEB_SOURCE_CHANGED", "报表快照已改变，请重新上传。")
        semantic, drafts = definitions(schema, review.coverage())
        with product.store.transaction() as conn:
            product.store.active_session(conn, http.state.actor_session_hash)
            if _binding(_upload(product, upload_id, conn=conn)) != binding:
                deny("WEB_SOURCE_CHANGED", "报表授权已变化，请重新选择。")
        product.store.grant(schema, purpose=PURPOSE)
        semantic_record = await product.confirm_definition(
            SemanticReview(draft=semantic, reviewed=True),
            "semantics",
            purpose=PURPOSE,
            verified_schema=schema,
        )
        versions = {}
        for draft in drafts:
            pinned = draft.model_copy(update={"semantic_version": semantic_record.semantic_version})
            record = await product.confirm_definition(
                MetricReview(draft=pinned, reviewed=True),
                "metrics",
                purpose=PURPOSE,
                verified_schema=schema,
            )
            versions[record.metric_id] = record.metric_version
        adoption = {
            "review": reviewed,
            "dataset_id": binding.dataset_id,
            "dataset_version": binding.version,
            "source_sha256": binding.source_sha256,
            "semantic_version": semantic_record.semantic_version,
            "metric_versions": versions,
        }
        with product.store.transaction() as conn:
            product.store.active_session(conn, http.state.actor_session_hash)
            current = _upload(product, upload_id, conn=conn, update=True)
            if _binding(current) != binding:
                deny("WEB_SOURCE_CHANGED", "报表授权已变化，请重新选择。")
            if (previous := current.get("drycleaning_adoption")) and previous != adoption:
                deny("P9_REVIEW_CONFLICT", "该报表已采用另一份审阅口径。")
            current["drycleaning_adoption"] = adoption
            product.store.put_upload(str(upload_id), current, conn=conn)
        return adoption

    @app.post(
        PATH + "/{upload_id}/ask",
        response_model=Acknowledgement,
        responses={422: {"model": ErrorResponse | DrycleaningClarificationResponse}},
    )
    async def ask(
        upload_id: UUID,
        request: DrycleaningQuestion,
        http: Request,
        idempotency_key: str = Header(...),
    ):
        upload = _upload(product, upload_id)
        binding = _binding(upload)
        if not (adoption := upload.get("drycleaning_adoption")):
            deny("P9_REVIEW_REQUIRED", "请先审阅报表覆盖期间并采用指标口径。")
        source = {"upload_id": str(upload_id), "adoption_sha256": digest(adoption)}
        body = {**source, **request.model_dump(mode="json")}

        def check_authority(conn):
            product.store.active_session(conn, http.state.actor_session_hash)
            product.drycleaning_source(source, conn=conn)
            grant = product.store.dataset_grant(conn, binding.dataset_id, binding.version)
            if dataset_payload(grant, purpose=PURPOSE)["schema"]["source_sha256"] != (
                binding.source_sha256
            ):
                deny("WEB_SOURCE_CHANGED", "报表快照已改变，请重新上传。")

        if old := product.store.replay(idempotency_key, "create", body):
            with product.store.transaction() as conn:
                check_authority(conn)
            return old
        granted = product.store.dataset(binding.dataset_id, binding.version, purpose=PURPOSE)
        schema = DatasetSchema.model_validate(granted["schema"])
        definitions = [
            MetricVersion.model_validate(record)
            for record in granted["metrics"]
            if record["semantic_version"] == adoption["semantic_version"]
            and adoption["metric_versions"].get(record["metric_id"]) == record["metric_version"]
        ]
        coverage = DrycleaningAdoption.model_validate(adoption["review"]).coverage()
        selected_planner = planner_policy()
        natural = None
        try:
            metrics = plan(request.question, schema, definitions, coverage)
        except AgentFailure as exc:
            if exc.error.code not in {
                "P9_METRIC_UNAVAILABLE",
                "P9_MONTH_REQUIRED",
                "P9_QUESTION_UNSUPPORTED",
            }:
                raise
            if choices := income_choices(request.question):
                with product.store.transaction() as conn:
                    check_authority(conn)
                clarification = DrycleaningClarificationResponse(
                    error=DrycleaningClarification(
                        code="P9_METRIC_AMBIGUOUS",
                        message="请先选择「收入」要用的统计口径。月份会保持不变。",
                        choices=[
                            DrycleaningChoice(label=label, question=question)
                            for label, question in zip(INCOME_CHOICE_LABELS, choices, strict=True)
                        ],
                    )
                )
                return JSONResponse(status_code=422, content=clarification.model_dump(mode="json"))
            if selected_planner is None:
                raise
            try:
                natural = project(request.question)
            except AgentFailure as projection_error:
                if projection_error.error.code in {
                    "P9_COMPARISON_UNSUPPORTED",
                    "P9_COMPARISON_PERIOD",
                    "P9_GOAL_LIMIT",
                }:
                    raise projection_error from None
                raise exc from None
            periods = natural.period_questions or (natural.canonical_question,)
            metrics = [
                metric
                for question in periods
                for metric in plan(question, schema, definitions, coverage)
            ]
            if len(metrics) > 6:
                deny("P9_GOAL_LIMIT", "本次最多可核验六个指标与月份组合，请缩小范围。")
            if natural.period_questions and len({metric.goal_id for metric in metrics}) != len(
                metrics
            ):
                deny("P9_COMPARISON_PERIOD", "请选择两个不同的月份，跨年请注明年份。")
        if selected_planner and not enabled(product.settings):
            deny("P9_PLANNER_KEY", "本机尚未配置 DeepSeek Planner 密钥。")

        def authorize():
            with product.store.transaction() as conn:
                check_authority(conn)

        if request.use_deepseek and selected_planner is None:
            candidate = await interpret(
                request.question,
                product.settings,
                upload_id=upload_id,
                owner=product.policy.owner,
                authorize=authorize,
            )
            if candidate:
                try:
                    candidate_metrics = plan(candidate, schema, definitions, coverage)
                except AgentFailure:
                    candidate_metrics = None
                if candidate_metrics == metrics:
                    metrics = candidate_metrics
        payload = await product.task_payload(
            CreateTask(question=request.question, metrics=metrics, require_review=False),
            drycleaning_source=source,
            drycleaning_planner=selected_planner,
            drycleaning_natural=(
                {"cues": list(natural.cues), "intents": list(natural.intents)}
                if natural is not None
                else None
            ),
        )
        with product.store.transaction() as conn:
            check_authority(conn)
            accepted = product.store.command(
                idempotency_key, "create", body, payload=payload, conn=conn
            )
        observe_pending(product.store, accepted["run_id"])
        return accepted
