from typing import Annotated
from uuid import UUID

from fastapi import Header, Request

from datapilot.persistence.session import run_async
from datapilot.web.contracts import IdempotencyKey
from datapilot.web.revenue_revision import (
    RevenueRevisionService,
    RevisionAccepted,
    RevisionPreview,
    RevisionRequest,
    RevisionResult,
    RevisionSubmit,
)
from datapilot.web.service_observation import observe_pending

PATH = "/api/v1/tasks/revenue-revisions"


def register_revenue_revision_routes(app, product):
    service = RevenueRevisionService(product)

    @app.post(PATH + "/preview", response_model=RevisionPreview)
    def preview(request: RevisionRequest, http: Request):
        result, binding, _ = run_async(service.prepare(request))
        with product.store.transaction() as conn:
            product.store.active_session(conn, http.state.actor_session_hash)
            service.check_review(conn, request, result, binding)
        return result

    @app.post(PATH, response_model=RevisionAccepted)
    def submit(
        request: RevisionSubmit, http: Request, idempotency_key: Annotated[IdempotencyKey, Header()]
    ):
        result = run_async(service.submit(request, idempotency_key, http.state.actor_session_hash))
        for run_id in (result.before_run_id, result.after_run_id):
            observe_pending(product.store, run_id)
        return result

    @app.get(PATH + "/{id_}", response_model=RevisionResult)
    def revision(id_: UUID, http: Request):
        return run_async(service.result(str(id_), http.state.actor_session_hash))
