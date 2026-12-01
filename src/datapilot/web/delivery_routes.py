"""P6C session/CSRF routes for local P15 recipient actions and P17 controlled evolution."""

from typing import Annotated
from uuid import UUID

from fastapi import Header, Request

from datapilot.operations.delivery import ApprovalRecord, Delivery, InboxFeedback, PreferencesUpdate
from datapilot.operations.evolution import (
    EvolutionService,
    MetricSelectionInput,
    PromoteDecision,
    ProposeRequest,
    RollbackRequest,
    SignalFeedbackInput,
)
from datapilot.web.contracts import IdempotencyKey
from datapilot.web.store import deny


def register_delivery_routes(app, service):
    def delivery():
        return Delivery(service.store, service.settings)

    def evolution():
        return EvolutionService(service.store, service.settings)

    @app.get("/api/v1/proactive/preferences")
    def preferences(request: Request):
        if service.store.policy.tenant:
            deny("P15_DISABLED", "Tenant delivery is unavailable")
        if not service.store.policy.proactive_delivery:
            return {"enabled": False}
        return delivery().preferences(request.state.actor_session_hash)

    @app.post("/api/v1/proactive/preferences")
    def update_preferences(request: Request, body: PreferencesUpdate):
        return delivery().preferences(request.state.actor_session_hash, body)

    @app.get("/api/v1/proactive/inbox")
    def inbox(request: Request):
        return {"items": delivery().inbox(request.state.actor_session_hash)}

    @app.post("/api/v1/proactive/inbox/{id_}/feedback")
    def feedback(id_: UUID, request: Request, body: InboxFeedback):
        return delivery().act(request.state.actor_session_hash, id_, feedback=body.state)

    @app.post("/api/v1/proactive/proposals/{id_}/decision")
    def decision(id_: UUID, request: Request, body: ApprovalRecord):
        return delivery().act(request.state.actor_session_hash, id_, decision=body.decision)

    @app.post("/api/v1/proactive/inbox/{id_}/label")
    def label_signal(id_: UUID, request: Request, body: SignalFeedbackInput):
        return evolution().record_feedback(request.state.actor_session_hash, id_, body)

    @app.get("/api/v1/proactive/evolution/proposals")
    def evolution_proposals(request: Request):
        return evolution().list_proposals(request.state.actor_session_hash)

    @app.post("/api/v1/proactive/evolution/propose")
    def evolution_propose(
        request: Request,
        body: ProposeRequest,
        key: Annotated[IdempotencyKey, Header(alias="Idempotency-Key")],
    ):
        return evolution().propose(request.state.actor_session_hash, key, body)

    @app.post("/api/v1/proactive/evolution/proposals/{id_}/promote")
    def evolution_promote(id_: UUID, request: Request, body: PromoteDecision):
        return evolution().promote(request.state.actor_session_hash, id_, body)

    @app.post("/api/v1/proactive/evolution/proposals/{id_}/reject")
    def evolution_reject(id_: UUID, request: Request, body: PromoteDecision):
        return evolution().reject(request.state.actor_session_hash, id_, body)

    @app.post("/api/v1/proactive/evolution/rollback")
    def evolution_rollback(request: Request, body: RollbackRequest):
        return evolution().rollback(request.state.actor_session_hash, body)

    @app.post("/api/v1/proactive/evolution/metric-selections")
    def evolution_metric_selection(request: Request, body: MetricSelectionInput):
        return evolution().record_metric_selection(request.state.actor_session_hash, body)
