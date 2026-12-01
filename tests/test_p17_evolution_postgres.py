"""P17 real PostgreSQL lifecycle: feedback -> propose -> replay gate -> promote -> rollback."""

from datetime import date
from uuid import UUID

import pytest
from test_p14_investigation_postgres import cell as cell
from test_p15_delivery_postgres import prepared as prepared

from datapilot.contracts import AgentFailure
from datapilot.operations.delivery import PreferencesUpdate
from datapilot.operations.evolution import (
    EvolutionService,
    PeriodicReflectionConfig,
    PromoteDecision,
    ProposeRequest,
    ReplayCase,
    RollbackRequest,
    SignalFeedbackInput,
)
from datapilot.operations.signals import DEFAULT_P13_PARAMS
from datapilot.persistence.session import run_async
from datapilot.web.store import token_hash

pytestmark = pytest.mark.integration


def _deliver_one(prepared):
    cell, host, delivery, _signal, signal_id = prepared
    token, _ = delivery.store.session()
    actor = token_hash(token)
    delivery.switch(True)
    delivery.preferences(actor, PreferencesUpdate(expected_version=0, subscribed=True))
    dispatched = run_async(host.dispatch(signal_id))
    assert dispatched["status"] == "completed"
    run_async(host.publish_existing(signal_id, delivery.admit))
    delivery.work_once()
    items = delivery.inbox(actor)
    assert len(items) == 1
    return cell, delivery.store, actor, UUID(str(items[0]["id"]))


def test_p17_feedback_propose_promote_and_rollback_in_postgres(prepared):
    cell, store, actor, delivery_id = _deliver_one(prepared)
    service = EvolutionService(store, cell.settings)

    recorded = service.record_feedback(
        actor,
        delivery_id,
        SignalFeedbackInput(label="missed_drift", note="slow monotonic increase"),
    )
    assert recorded["label"] == "missed_drift"

    cases = [
        ReplayCase(
            case_id="drift-1",
            metric_id="paid_invoice_revenue",
            end=date(2025, 6, 2),
            values=["200", "217", "233", "252"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="cal-fp",
            metric_id="paid_invoice_revenue",
            end=date(2025, 11, 17),
            values=["200", "205", "198", "340"],
            expected_incident=False,
            calendar_event=True,
        ),
    ]
    # No-op proposal is rejected by shadow replay gate and cannot be promoted
    blocked = service.propose(
        actor,
        "p17-noop-key-1",
        ProposeRequest(
            kind="signal_policy", replay_cases=cases, candidate_params=DEFAULT_P13_PARAMS
        ),
    )
    assert blocked["gate_passed"] is False
    assert blocked["status"] == "rejected_by_gate"
    with pytest.raises(AgentFailure) as exc:
        service.promote(
            actor,
            UUID(blocked["proposal_id"]),
            PromoteDecision(
                expected_active_version=0,
                expected_proposal_sha256=blocked["proposal_sha256"],
                expected_replay_sha256=blocked["replay_sha256"],
            ),
        )
    assert exc.value.error.code == "P17_NOT_PROMOTABLE"

    # Reflected proposal passes shadow replay gate and is idempotent on same key
    req = ProposeRequest(kind="signal_policy", replay_cases=cases)
    proposed = service.propose(actor, "p17-drift-key-1", req)
    assert proposed["gate_passed"] is True
    assert proposed["status"] == "pending_review"
    assert service.propose(actor, "p17-drift-key-1", req)["proposal_id"] == proposed["proposal_id"]

    # Wrong expected_active_version raises P17_VERSION_CONFLICT
    with pytest.raises(AgentFailure) as conflict:
        service.promote(
            actor,
            UUID(proposed["proposal_id"]),
            PromoteDecision(
                expected_active_version=99,
                expected_proposal_sha256=proposed["proposal_sha256"],
                expected_replay_sha256=proposed["replay_sha256"],
            ),
        )
    assert conflict.value.error.code == "P17_VERSION_CONFLICT"

    # Valid promotion activates v1
    promoted = service.promote(
        actor,
        UUID(proposed["proposal_id"]),
        PromoteDecision(
            expected_active_version=0,
            expected_proposal_sha256=proposed["proposal_sha256"],
            expected_replay_sha256=proposed["replay_sha256"],
        ),
    )
    assert promoted["status"] == "promoted"
    assert promoted["promoted_version"] == 1
    listing = service.list_proposals(actor)
    assert listing["active_versions"]["signal_policy"]["version"] == 1
    assert listing["active_versions"]["signal_policy"]["spec"]["enable_monotonic_drift"] is True

    # Rollback returns active version to built-in v0
    rolled = service.rollback(
        actor, RollbackRequest(kind="signal_policy", expected_active_version=1)
    )
    assert rolled == {"kind": "signal_policy", "rolled_back_version": 1, "active_version": 0}
    assert service.list_proposals(actor)["active_versions"]["signal_policy"]["version"] == 0

    # Verify auto-synthesized replay from DB feedback + signal events works without manual cases
    service.record_feedback(
        actor,
        delivery_id,
        SignalFeedbackInput(label="false_positive_calendar", note="holiday spike"),
    )
    auto_prop = service.propose(actor, "p17-auto-cal-1", ProposeRequest(kind="signal_policy"))
    assert auto_prop["gate_passed"] is True
    assert auto_prop["replay_report"]["candidate"]["fp"] == 0

    # Periodic reflection stays idle when new feedback count is below threshold
    idle = service.run_periodic_reflection(
        actor, config=PeriodicReflectionConfig(min_feedback_count=5, kinds=["signal_policy"])
    )
    assert idle["status"] == "idle"
    assert idle["results"]["signal_policy"]["reason"] == "insufficient_feedback"

    # Playbook distillation & promotion
    pb_prop = service.propose(
        actor, "p17-playbook-key-1", ProposeRequest(kind="investigation_playbook")
    )
    assert pb_prop["gate_passed"] is True
    pb_prom = service.promote(
        actor,
        UUID(pb_prop["proposal_id"]),
        PromoteDecision(
            expected_active_version=0,
            expected_proposal_sha256=pb_prop["proposal_sha256"],
            expected_replay_sha256=pb_prop["replay_sha256"],
        ),
    )
    assert pb_prom["promoted_version"] == 1

    # Verify MCP read-only roles have zero privileges on P17 evolution tables
    with cell.owner.begin() as conn:
        for role in ("datapilot_reader", "datapilot_upload_reader", "datapilot_rag_reader"):
            for table in (
                "execution.p17_signal_feedback",
                "execution.p17_policy_versions",
                "execution.p17_evolution_proposals",
                "execution.p17_promotion_audit",
            ):
                assert (
                    conn.exec_driver_sql(
                        f"SELECT has_table_privilege('{role}','{table}','SELECT')"
                    ).scalar_one()
                    is False
                )
