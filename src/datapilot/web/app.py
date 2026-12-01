"""Loopback-only, versioned host API. No HTTP route initializes or migrates a database."""

import asyncio
import re
import secrets
from contextlib import asynccontextmanager, suppress
from datetime import UTC, date, datetime
from pathlib import Path
from time import monotonic
from typing import Annotated, Literal
from uuid import UUID

from fastapi import FastAPI, File, Form, Header, Query, Request, UploadFile
from fastapi.exceptions import RequestValidationError
from fastapi.openapi.utils import get_openapi
from fastapi.responses import JSONResponse, Response

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import ImportResult
from datapilot.db.management import management_url
from datapilot.ingestion.contracts import ParseFailure, ParseOptions
from datapilot.persistence.session import run_async
from datapilot.semantics.contracts import MetricVersion, SemanticDraft, SemanticVersion
from datapilot.web import tenant_access
from datapilot.web.billing_assist import enabled as billing_assist_enabled
from datapilot.web.billing_detail import RefundDetailView, approved_refund_detail
from datapilot.web.billing_templates import register_billing_templates
from datapilot.web.billing_trace import register_billing_trace
from datapilot.web.body_limit import BodyLimit
from datapilot.web.chat_routes import register_chat_routes
from datapilot.web.config import ROOT, load_policy
from datapilot.web.contracts import (
    Acknowledgement,
    CorporaView,
    CreateTask,
    DatasetView,
    DatasetViews,
    DocumentIngested,
    ErrorResponse,
    HealthView,
    ImportUpload,
    MetricFact,
    MetricReview,
    ReportView,
    SchemaReview,
    SemanticReview,
    SessionIdentityView,
    SessionView,
    TaskAction,
    TaskIDs,
    TaskView,
    TraceView,
    UploadView,
)
from datapilot.web.delivery_routes import register_delivery_routes
from datapilot.web.drycleaning_routes import register_drycleaning_routes, require_local
from datapilot.web.request_limit import RequestLimiter
from datapilot.web.revenue_revision_routes import register_revenue_revision_routes
from datapilot.web.service import ProductService, preview, public_schema, report_view
from datapilot.web.service_observation import observe_admission, observe_pending
from datapilot.web.store import WebStore, deny
from datapilot.web.worker import Dispatcher


def create_app(*, policy=None, settings=None, dispatch=True, policy_file=None):
    policy_file = Path(policy_file or ROOT / "artifacts/web/host.json")
    policy = policy or load_policy(policy_file)
    settings = settings or Settings()
    if policy.tenant:
        settings = policy.tenant.settings(settings)
    elif settings.tenant_cell_id:
        raise ValueError("A tenant cell requires its trusted Web policy")
    with tenant_access.tenant_context(policy.tenant):
        store = WebStore(management_url("web"), policy)
    policy = store.policy
    limiter = RequestLimiter(policy.request_rate) if policy.request_rate else None
    service = ProductService(settings, store)
    service.bind_host_settings()
    service.admission.validate()
    store.settings_provider = lambda: service.settings

    @asynccontextmanager
    async def lifespan(app):
        dispatcher = Dispatcher(store, policy_file) if dispatch else None
        job = asyncio.create_task(dispatcher.run()) if dispatcher else None
        yield
        if dispatcher:
            await dispatcher.close()
            job.cancel()
            with suppress(asyncio.CancelledError):
                await job
        store.close()

    app = FastAPI(
        responses={code: {"model": ErrorResponse} for code in (403, 409, 413, 422, 429, 500)},
        telemetry={
            "tracing": False,
            "metrics": False,
            "logs": False,
            "operation_spans": False,
            "auto_configure": False,
        },
        title="DataPilot Pro local API",
        version="1.0",
        lifespan=lifespan,
        docs_url="/api/v1/docs",
        openapi_url="/api/v1/openapi.json",
        redoc_url=None,
    )
    app.state.store, app.state.service = store, service
    app.add_middleware(BodyLimit)
    register_chat_routes(app, service)
    register_billing_templates(app, service)
    register_billing_trace(app, service)
    register_delivery_routes(app, service)
    register_drycleaning_routes(app, service)
    register_revenue_revision_routes(app, service)

    def openapi():
        if app.openapi_schema is None:
            spec = get_openapi(title=app.title, version=app.version, routes=app.routes)
            spec["components"]["securitySchemes"] = {
                "HostSession": {"type": "apiKey", "in": "cookie", "name": "datapilot_session"},
                "CSRF": {"type": "apiKey", "in": "header", "name": "X-CSRF-Token"},
            }
            if policy.tenant:
                bootstrap_scheme = "TenantBearer"
                spec["components"]["securitySchemes"][bootstrap_scheme] = {
                    "type": "http",
                    "scheme": "bearer",
                }
            else:
                bootstrap_scheme = "HostBootstrap"
                spec["components"]["securitySchemes"][bootstrap_scheme] = {
                    "type": "apiKey",
                    "in": "header",
                    "name": "X-DataPilot-Host-Key",
                    "description": "Host/UI server only. Never expose to browser/model.",
                }
            for path, operations in spec["paths"].items():
                for method, operation in operations.items():
                    operation["security"] = (
                        [{bootstrap_scheme: []}]
                        if path == "/api/v1/session"
                        else [{"HostSession": [], **({"CSRF": []} if method == "post" else {})}]
                    )
            app.openapi_schema = spec
        return app.openapi_schema

    app.openapi = openapi

    def response_error(code, message, status=403, retryable=False, manual=False):
        return JSONResponse(
            status_code=status,
            content=ErrorResponse(
                error={
                    "code": code,
                    "message": message,
                    "retryable": retryable,
                    "manual_action_required": manual,
                }
            ).model_dump(mode="json"),
        )

    @app.exception_handler(AgentFailure)
    async def domain_error(request, exc):
        code = exc.error.code
        if request.url.path in {
            "/api/v1/billing/invoice-trace",
            "/api/v1/billing/reconciliation-month",
        } and code in {
            "BILLING_TRACE_QUERY",
            "BILLING_TRACE_REVIEW",
            "BILLING_TRACE_EVIDENCE",
            "BILLING_TRACE_LIMIT",
            "BILLING_TRACE_CONFLICT",
            "BILLING_TRACE_AMOUNT",
            "BILLING_TRACE_MISSING",
        }:
            return response_error(
                code, exc.error.message, 404 if code == "BILLING_TRACE_MISSING" else 422
            )
        if request.url.path.startswith("/api/v1/drycleaning/") and code in {
            "P9_GOAL_LIMIT",
            "P9_LOCAL_REQUIRED",
            "P9_METRIC_UNAVAILABLE",
            "P9_MONTH_REQUIRED",
            "P9_QUESTION_UNSUPPORTED",
            "P9_REVIEW_CONFLICT",
            "P9_REVIEW_REQUIRED",
            "P9_ROW_LIMIT",
            "P9_SCHEMA",
            "P9_UPLOAD_REQUIRED",
        }:
            status = {"P9_LOCAL_REQUIRED": 403, "P9_REVIEW_CONFLICT": 409}.get(code, 422)
            return response_error(code, exc.error.message, status)
        if store.quota and code == "WEB_QUEUE_FULL":
            request.state.service_outcome = "queue_full"
            return response_error(code, "本地服务队列已满，请稍后重试", 429, retryable=True)
        if store.quota:
            if code in {"GOAL_UNSUPPORTED", "DOCUMENT_SCOPE_REQUIRED"}:
                request.state.service_outcome = "unsupported"
            elif code not in {"WEB_FORBIDDEN", "WEB_SCOPE", "WEB_CSRF"}:
                request.state.service_outcome = "error"
        return response_error(
            code,
            "请求被拒绝或证据无法校验；请检查授权、版本与确认状态",
            409
            if code
            in {
                "WEB_BUSY",
                "WEB_IDEMPOTENCY_CONFLICT",
                "SCHEMA_STALE",
                "P15_VERSION_CONFLICT",
                "P17_VERSION_CONFLICT",
                "CHAT_MEMORY_CONFLICT",
                "REVISION_REVIEW_CHANGED",
                "BILLING_TEMPLATE_REVIEW_CHANGED",
            }
            else 403,
            manual=code == "RECOVERY_UNCERTAIN",
        )

    @app.exception_handler(ParseFailure)
    async def parse_error(request, exc):
        return response_error(exc.error.code, "文件未通过有界解析或 Schema 校验", 422)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request, exc):
        return response_error("WEB_VALIDATION", "请求格式不符合 API 契约", 422)

    @app.exception_handler(Exception)
    async def internal_error(request, exc):
        return response_error("WEB_INTERNAL", "服务暂时无法处理请求；内部详情不公开", 500)

    @app.middleware("http")
    async def guard(request, call_next):
        measure = (
            store.quota
            and request.method == "POST"
            and (
                request.url.path == "/api/v1/tasks"
                or re.fullmatch(r"/api/v1/tasks/[^/]+/(?:approve|resume)", request.url.path)
                or re.fullmatch(
                    r"/api/v1/conversations/[^/]+/messages/[^/]+/launch", request.url.path
                )
            )
        )
        started = monotonic() if measure else None
        started_at = datetime.now(UTC) if measure else None

        def observe(response, *, boundary_denial=False):
            if measure:
                observe_admission(
                    store,
                    started_at,
                    (monotonic() - started) * 1000,
                    response.status_code,
                    getattr(request.state, "service_outcome", None),
                    boundary_denial=boundary_denial,
                )
            return response

        if request.headers.get("host") != policy.api_host:
            return observe(
                response_error("WEB_HOST", "Host is not authorized"), boundary_denial=True
            )
        origin = request.headers.get("origin")
        if origin and origin != policy.ui_origin:
            return observe(
                response_error("WEB_ORIGIN", "Origin is not authorized"), boundary_denial=True
            )
        # Reject before multipart buffers or arbitrary request bodies are allocated.
        length = request.headers.get("content-length", "0")
        if not length.isdigit() or int(length) > 11 * 1024**2:
            return observe(response_error("WEB_BODY_LIMIT", "Request body exceeds quota", 413))
        if request.method not in {"GET", "POST"}:
            return response_error("WEB_METHOD", "Method is not supported", 405)
        if request.method == "POST" and origin != policy.ui_origin:
            return observe(
                response_error("WEB_ORIGIN", "Mutations require an authorized Origin"),
                boundary_denial=True,
            )
        bootstrap = request.url.path == "/api/v1/session"

        def rate_rejected():
            return observe(response_error("WEB_RATE_LIMIT", "Request rate exceeds quota", 429))

        if limiter and not limiter.allow_ingress(bootstrap=bootstrap):
            return rate_rejected()
        principal = None
        try:
            if not bootstrap:
                request.state.actor_session_hash, principal = store.authenticate(
                    request.cookies.get("datapilot_session"),
                    request.headers.get("x-csrf-token", "") if request.method == "POST" else None,
                    with_principal=True,
                )
                if (
                    principal
                    and principal.role == "analyst"
                    and request.method == "POST"
                    and not (
                        request.url.path == "/api/v1/session/logout"
                        or request.url.path.startswith(("/api/v1/tasks", "/api/v1/conversations"))
                    )
                ):
                    deny()
            elif request.method != "POST" or (
                not policy.tenant
                and not secrets.compare_digest(
                    request.headers.get("x-datapilot-host-key", ""),
                    policy.secret.get_secret_value(),
                )
            ):
                deny()
        except AgentFailure:
            return observe(
                response_error("WEB_FORBIDDEN", "A current host-authorized session is required"),
                boundary_denial=True,
            )
        if (
            limiter
            and not bootstrap
            and not limiter.allow_subject(principal.subject if principal else policy.owner)
        ):
            return rate_rejected()
        with tenant_access.tenant_context(policy.tenant, principal):
            result = await call_next(request)
        result.headers["Cache-Control"] = "no-store"
        result.headers["X-Content-Type-Options"] = "nosniff"
        result.headers["Referrer-Policy"] = "no-referrer"
        return observe(result)

    @app.post("/api/v1/session", response_model=SessionView)
    def session(request: Request):
        authority = (
            tenant_access.verify_bearer(policy.tenant, request.headers.get("authorization"))
            if policy.tenant
            else None
        )
        token, csrf = store.session(authority)
        response = JSONResponse(
            {
                "schema_version": "api-v1",
                "csrf_token": csrf,
                "deployment": "isolated-tenant-pilot"
                if policy.tenant
                else "trusted-local-single-user",
            }
        )
        response.set_cookie(
            "datapilot_session",
            token,
            httponly=True,
            samesite="strict",
            max_age=tenant_access.TOKEN_LIFETIME_SECONDS if policy.tenant else 8 * 3600,
            path="/api/v1",
        )
        return response

    @app.get("/api/v1/session/current", response_model=SessionIdentityView)
    def current_session(request: Request):
        if not policy.tenant:
            deny()
        principal = tenant_access.actor(policy.tenant, required=True)
        with store.transaction() as conn:
            store.active_session(conn, request.state.actor_session_hash)
        return SessionIdentityView(subject=principal.subject, role=principal.role)

    @app.post("/api/v1/session/logout", status_code=204, response_class=Response)
    def logout_session(request: Request):
        if not policy.tenant:
            deny()
        store.expire_session(request.state.actor_session_hash)
        response = Response(status_code=204)
        response.delete_cookie(
            "datapilot_session", path="/api/v1", httponly=True, samesite="strict"
        )
        return response

    @app.get("/api/v1/health", response_model=HealthView)
    def health():
        with store.transaction() as conn:
            conn.exec_driver_sql("SELECT 1 FROM execution.web_runs LIMIT 0")
        assist = billing_assist_enabled(service)
        return {
            "status": "ready",
            "mode": settings.llm_mode,
            "durable": True,
            "telemetry": policy.telemetry,
            "production_multi_tenant": False,
            "billing_intent_assist": assist,
            "billing_intent_default": assist and policy.billing_intent_default,
        }

    @app.post("/api/v1/uploads", response_model=UploadView)
    async def upload(
        file: Annotated[UploadFile, File()],
        options: str = Form("{}"),
        purpose: Literal["drycleaning"] | None = Form(None),
    ):
        if purpose is not None:
            require_local(service)
        data = await file.read(10 * 1024**2 + 1)
        try:
            opts = ParseOptions.model_validate_json(options)
        except ValueError:
            deny("WEB_VALIDATION", "Invalid parser options")
        if purpose is None:
            return await asyncio.to_thread(service.upload, data, file.filename or "", opts)
        return await asyncio.to_thread(
            service.upload, data, file.filename or "", opts, purpose=purpose
        )

    @app.post("/api/v1/samples", response_model=UploadView)
    def sample():
        path = ROOT / "tests/fixtures/semantics/saas_metrics.xlsx"
        return service.upload(path.read_bytes(), path.name)

    @app.get("/api/v1/uploads/{id_}", response_model=UploadView)
    def get_upload(id_: str):
        return preview(store.upload(id_))

    @app.post("/api/v1/uploads/{id_}/confirm", response_model=UploadView)
    def confirm(id_: str, request: SchemaReview):
        return service.confirm(id_, request)

    @app.post(
        "/api/v1/uploads/{id_}/import",
        response_model=ImportResult,
    )
    def import_upload(id_: str, request: ImportUpload):
        return run_async(service.import_upload(id_, request))

    @app.get("/api/v1/datasets", response_model=DatasetViews)
    def datasets(offset: int = Query(0, ge=0, le=1_000_000), limit: int = Query(100, ge=1, le=100)):
        rows = store.datasets(offset=offset, limit=limit)
        return {
            "datasets": [public_schema(p) for p in rows[:limit]],
            "offset": offset,
            "limit": limit,
            "next_offset": offset + limit if len(rows) > limit else None,
        }

    @app.get("/api/v1/datasets/{id_}/versions/{version}", response_model=DatasetView)
    def dataset(id_: str, version: int):
        return public_schema(run_async(service.dataset(id_, version)))

    @app.get(
        "/api/v1/datasets/{id_}/versions/{version}/sample-mapping",
        response_model=SemanticDraft,
    )
    def sample_mapping(id_: str, version: int):
        p = run_async(service.dataset(id_, version))
        # An explicit template ONLY for the committed synthetic fixture, never guessed.
        import hashlib

        from datapilot.data.semantic_demo import mapping_draft
        from datapilot.datasets.contracts import DatasetSchema

        schema = DatasetSchema.model_validate(p["schema"])
        usd_sample = "c7b082b97cd81ce2fcc69552572e7cb2580131de90d681f1ae3101ee915c343a"
        mixed_sample = "7ffdb1ef0a772a8e487af506638c04f670e012420abcd8eecbce813eb1240a63"
        if schema.source_sha256 in (usd_sample, mixed_sample):
            # The exercise has a proposed calendar window, not certified merchant coverage.
            mixed = schema.source_sha256 == mixed_sample
            if len(schema.tables) != 1:
                deny("MANUAL_MAPPING_REQUIRED", "Review the source table mapping")
            table = schema.tables[0]
            names = {c.original_name: c.normalized_name for c in table.columns}
            fields = {
                "record_id": "id",
                "amount": "amount",
                "payment_status": "payment_status",
                "paid_at": "paid_at",
                "refunded_at": "refunded_at",
            }
            if mixed:
                fields.update(currency="currency", refund_amount="refund_amount")
            if table.row_count != (5 if mixed else 987) or not set(fields.values()) <= names.keys():
                deny("MANUAL_MAPPING_REQUIRED", "Review the source header mapping")
            return SemanticDraft(
                dataset_id=schema.dataset_id,
                dataset_version=schema.version,
                entities=[
                    {
                        "entity": "invoices",
                        "table_id": table.table_id,
                        "fields": {role: names[name] for role, name in fields.items()},
                        "grain": [names["id"]],
                        "amount_storage": "major",
                        "currency_constant": None if mixed else "USD",
                        "timezone": "SOURCE_LOCAL_DATE",
                        "coverage_start": date(2024, 9, 1) if mixed else date(2024, 10, 1),
                        "coverage_end_exclusive": date(2024, 12, 1) if mixed else date(2025, 3, 1),
                    }
                ],
            )
        sample = ROOT / "tests/fixtures/semantics/saas_metrics.xlsx"
        if p["schema"]["source_sha256"] != hashlib.sha256(sample.read_bytes()).hexdigest():
            deny("MANUAL_MAPPING_REQUIRED", "Provide a reviewed semantic mapping for your data")
        return mapping_draft(schema)

    @app.post(
        "/api/v1/semantics/confirm",
        response_model=SemanticVersion,
    )
    def semantics(request: SemanticReview):
        return run_async(service.confirm_definition(request, "semantics"))

    @app.post(
        "/api/v1/metrics/confirm",
        response_model=MetricVersion,
    )
    def metric(request: MetricReview):
        return run_async(service.confirm_definition(request, "metrics"))

    @app.post(
        "/api/v1/datasets/{id_}/versions/{version}/documents", response_model=DocumentIngested
    )
    async def documents(
        id_: str, version: int, file: Annotated[UploadFile, File()], reviewed: bool = Form(False)
    ):
        data = await file.read(256 * 1024 + 1)
        return await asyncio.to_thread(
            run_async, service.documents(id_, version, data, file.filename or "", reviewed)
        )

    @app.get("/api/v1/corpora", response_model=CorporaView)
    def corpora():
        return {
            "corpora": [
                {k: row[k] for k in ("corpus_id", "index_version", "dataset_id", "dataset_version")}
                for row in store.corpora()
            ]
        }

    @app.post("/api/v1/tasks", response_model=Acknowledgement)
    def create(request: CreateTask, idempotency_key: str = Header(...)):
        if service.admission.enabled:
            deny(
                "SMOKE_GOAL_CONFIRMATION_REQUIRED",
                "Smoke runs must use a confirmed Web Goal admission",
            )
        if request.documents:
            deny("GOAL_CONFIRMATION_REQUIRED", "文档任务须通过对话中的完整有限合同确认")
        payload = run_async(service.task_payload(request))
        accepted = store.command(idempotency_key, "create", payload, payload=payload)
        observe_pending(store, accepted["run_id"])
        return accepted

    @app.get("/api/v1/tasks", response_model=TaskIDs)
    def tasks():
        with store.transaction() as conn:
            from datapilot.persistence.backend import execute

            principal = tenant_access.actor(policy.tenant)
            if (
                principal
                and tenant_access.membership(
                    conn, policy.tenant, principal.subject, principal.epoch
                ).role
                != principal.role
            ):
                tenant_access.reject()
            filter_by_subject = principal and principal.role != "reviewer"
            subject_filter = (
                "AND EXISTS (SELECT 1 FROM execution.p10a_run_authority a "
                "WHERE a.run_id=web_runs.run_id AND a.subject=:subject AND a.epoch=:epoch) "
                if filter_by_subject
                else ""
            )
            ids = (
                execute(
                    conn,
                    "SELECT run_id FROM execution.web_runs WHERE owner=:o "
                    f"AND expires_at>now() {subject_filter}ORDER BY created_at DESC LIMIT 30",
                    o=policy.owner,
                    **(
                        {"subject": principal.subject, "epoch": principal.epoch}
                        if filter_by_subject
                        else {}
                    ),
                )
                .scalars()
                .all()
            )
        return {"run_ids": ids}

    @app.get("/api/v1/tasks/{id_}", response_model=TaskView)
    def task(id_: UUID, incoming: Request):
        return run_async(service.inspect(str(id_), actor=incoming.state.actor_session_hash))[0]

    @app.post("/api/v1/tasks/{id_}/{action}", response_model=Acknowledgement)
    def action(
        id_: UUID,
        action: str,
        request: TaskAction,
        incoming: Request,
        idempotency_key: str = Header(...),
    ):
        if action not in {"approve", "resume", "cancel"}:
            deny("WEB_ACTION", "Unsupported task action")
        row = store.run(str(id_))
        if action in {"approve", "resume"} and service.admission.enabled:
            service.admission.check_run(str(id_))
        if action != "cancel":
            run_async(service.authorize_run(str(id_)))
        old = store.replay(idempotency_key, action, request.model_dump(mode="json"), str(id_))
        if old and action != "cancel":
            return old
        if action == "cancel":
            from datapilot.persistence.backend import Backend
            from datapilot.persistence.inspection import control_state

            _, terminal = run_async(
                control_state(service.settings, str(id_), policy.owner, row["payload"]["question"])
            )
            result = old or store.command(
                idempotency_key,
                action,
                request.model_dump(mode="json"),
                run_id=str(id_),
                no_op=terminal,
            )
            if not terminal:
                backend = Backend(
                    service.settings.runtime_database_url.get_secret_value(), str(id_), policy.owner
                )
                try:
                    try:
                        backend.cancel()
                    except AgentFailure as exc:
                        # Missing Runtime is legitimate only before initialization. The
                        # monotonic outbox flag then prevents starting after registration.
                        from datapilot.persistence.backend import execute

                        with backend.engine.connect() as conn:
                            exists = execute(
                                conn, "SELECT 1 FROM execution.runs WHERE run_id=:r", r=str(id_)
                            ).first()
                        if exists or exc.error.code != "RECOVERY_FORBIDDEN":
                            raise
                finally:
                    backend.close()
            return result
        view, _ = run_async(service.inspect(str(id_), actor=incoming.state.actor_session_hash))
        if action == "approve" and (view.status != "awaiting_review" or not request.confirmed):
            deny("WEB_APPROVAL", "Only a reviewed pending host approval can proceed")
        if action == "resume" and view.status not in {"paused", "failed"}:
            deny("WEB_RESUME", "Only a safely paused or retryable run may resume")
        if view.error and view.error.manual_action_required and action != "cancel":
            deny("RECOVERY_UNCERTAIN", "Manual reconciliation is required")
        result = store.command(
            idempotency_key,
            action,
            request.model_dump(mode="json"),
            run_id=str(id_),
            cache_actor=incoming.state.actor_session_hash if action == "approve" else None,
        )
        observe_pending(store, str(id_))
        return result

    @app.get("/api/v1/tasks/{id_}/report", response_model=ReportView)
    def report(id_: UUID, incoming: Request):
        view, verified = run_async(
            service.inspect(str(id_), actor=incoming.state.actor_session_hash)
        )
        if not view.report_available:
            deny("REPORT_NOT_READY", "No currently verified authorized report is available")
        return report_view(str(id_), verified)

    @app.get("/api/v1/tasks/{id_}/billing-refund-detail", response_model=RefundDetailView)
    def billing_refund_detail(id_: UUID, incoming: Request):
        return run_async(
            approved_refund_detail(service, str(id_), incoming.state.actor_session_hash)
        )

    @app.get("/api/v1/tasks/{id_}/report.csv", response_class=Response)
    def export_report(id_: UUID, incoming: Request):
        from datapilot.web.report_csv import report_csv

        return Response(
            content=report_csv(report(id_, incoming)),
            media_type="text/csv; charset=utf-8",
            headers={
                "Content-Disposition": f'attachment; filename="datapilot-{id_}.csv"',
                "Cache-Control": "no-store",
                "X-Content-Type-Options": "nosniff",
            },
        )

    @app.get("/api/v1/tasks/{id_}/evidence/{evidence_id}", response_model=MetricFact)
    def evidence(id_: UUID, evidence_id: UUID, incoming: Request):
        view = report(id_, incoming)
        matches = [f for f in view.facts if f.evidence_id == str(evidence_id)]
        if len(matches) != 1:
            deny()
        return matches[0]

    @app.get("/api/v1/tasks/{id_}/trace", response_model=TraceView)
    def trace(id_: UUID, incoming: Request):
        view, _ = run_async(service.inspect(str(id_), actor=incoming.state.actor_session_hash))
        payload = store.run(str(id_))["payload"]
        runtime = service.run_settings(payload)
        if view.execution_status is None:
            # A host-authorized outbox command may precede runtime registration.
            # No calls have been observed yet; do not fabricate a runtime record.
            return TraceView(
                run_id=str(id_),
                usage_source="provider" if runtime.llm_mode == "live" else "mock",
                calls=[],
                routes=[],
                journal_replay_is_provider_cache=False,
                cost={"amount": None, "status": "price_and_invoice_not_available"},
                remote_telemetry=False,
                local_export_succeeded=None,
            )
        from datapilot.web.telemetry import public_trace

        planner_only = bool(payload["report_scope"].get("planner_policy"))
        result = public_trace(
            runtime, str(id_), policy, **({"planner_only": True} if planner_only else {})
        )
        store.confirm_tenant_read(str(id_), incoming.state.actor_session_hash)
        return result

    return app


def factory():
    return create_app(policy_file=__import__("os").environ.get("DATAPILOT_WEB_HOST_FILE"))
