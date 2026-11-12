"""P6C session/CSRF routes for local P15 recipient actions."""

from uuid import UUID

from fastapi import Request

from datapilot.operations.delivery import ApprovalRecord, Delivery, InboxFeedback, PreferencesUpdate
from datapilot.web.store import deny


def register_delivery_routes(app, service):
    def delivery():
        return Delivery(service.store, service.settings)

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
