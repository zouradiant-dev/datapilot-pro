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
    MetricSelectionInput,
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
    return cell, host, delivery, signal_id, actor, UUID(str(items[0]["id"]))


def test_p17_feedback_propose_promote_and_rollback_in_postgres(prepared):
    cell, host, delivery, signal_id, actor, delivery_id = _deliver_one(prepared)
    service = EvolutionService(delivery.store, cell.settings)

    recorded = service.record_feedback(
        actor,
        delivery_id,
        SignalFeedbackInput(label="false_positive_calendar", note="holiday spike"),
    )
    assert recorded["label"] == "false_positive_calendar"

    # Forged client replay_cases cannot bypass host-fixed DB replay set
    forged = [
        ReplayCase(
            case_id="forged-1",
            metric_id="paid_invoice_revenue",
            end=date(2025, 6, 2),
            values=["200", "217", "233", "252"],
            expected_incident=True,
        )
    ]
    blocked = service.propose(
        actor,
        "p17-noop-key-1",
        ProposeRequest(
            kind="signal_policy", replay_cases=forged, candidate_params=DEFAULT_P13_PARAMS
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

    # Host-synthesized proposal passes shadow replay gate and is idempotent on same key
    req = ProposeRequest(kind="signal_policy")
    proposed = service.propose(actor, "p17-cal-key-1", req)
    assert proposed["gate_passed"] is True
    assert proposed["status"] == "pending_review"
    assert proposed["replay_report"]["candidate"]["fp"] == 0
    assert service.propose(actor, "p17-cal-key-1", req)["proposal_id"] == proposed["proposal_id"]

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

    # Valid promotion activates v1 (excludes signal's calendar day)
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
    assert len(listing["active_versions"]["signal_policy"]["spec"]["extra_excluded_days"]) == 1

    # Cross-version resume: existing investigation still resumes cleanly after v0->v1 promotion!
    resumed_after_sig = run_async(host.dispatch(signal_id, resume=True))
    assert resumed_after_sig["status"] == "completed"

    # Rollback returns active version to built-in v0
    rolled = service.rollback(
        actor, RollbackRequest(kind="signal_policy", expected_active_version=1)
    )
    assert rolled == {"kind": "signal_policy", "rolled_back_version": 1, "active_version": 0}
    assert service.list_proposals(actor)["active_versions"]["signal_policy"]["version"] == 0

    # Periodic reflection stays idle when new feedback count is below threshold
    idle = service.run_periodic_reflection(
        actor, config=PeriodicReflectionConfig(min_feedback_count=5, kinds=["signal_policy"])
    )
    assert idle["status"] == "idle"
    assert idle["results"]["signal_policy"]["reason"] == "insufficient_feedback"

    # Playbook distillation & promotion evaluated against real host signal outcomes
    service.record_feedback(
        actor,
        delivery_id,
        SignalFeedbackInput(label="useful_incident", note="helpful alert"),
    )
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

    # Cross-version resume: existing v0-playbook investigation still resumes after playbook v1!
    resumed_after_pb = run_async(host.dispatch(signal_id, resume=True))
    assert resumed_after_pb["status"] == "completed"

    # Delivery policy safety: ignoring a critical alert never suppresses critical alerts
    delivery.act(actor, delivery_id, feedback="ignored")
    crit_del = service.propose(actor, "p17-delivery-crit-1", ProposeRequest(kind="delivery_policy"))
    assert crit_del["gate_passed"] is False

    # Delivery policy evolution on ignored warning alert -> promote v1 -> rollback v0
    with cell.owner.begin() as conn:
        conn.exec_driver_sql(
            "UPDATE execution.p15_outbox SET severity='warning' WHERE id=%s",
            (str(delivery_id),),
        )
    del_prop = service.propose(actor, "p17-delivery-warn-1", ProposeRequest(kind="delivery_policy"))
    assert del_prop["gate_passed"] is True
    assert del_prop["proposal"]["delivery_policy"]["digest_warning_only"] is True
    del_prom = service.promote(
        actor,
        UUID(del_prop["proposal_id"]),
        PromoteDecision(
            expected_active_version=0,
            expected_proposal_sha256=del_prop["proposal_sha256"],
            expected_replay_sha256=del_prop["replay_sha256"],
        ),
    )
    assert del_prom["promoted_version"] == 1
    assert service.rollback(
        actor, RollbackRequest(kind="delivery_policy", expected_active_version=1)
    ) == {"kind": "delivery_policy", "rolled_back_version": 1, "active_version": 0}

    # Metric alias ranking evolution from real user selections -> promote v1 -> rollback v0
    for _ in range(2):
        service.record_metric_selection(
            actor,
            MetricSelectionInput(
                term="回款",
                selected_metric_id="billing_collected",
                candidate_metrics=["paid_invoice_revenue", "billing_collected"],
            ),
        )
    alias_prop = service.propose(
        actor, "p17-alias-key-1", ProposeRequest(kind="metric_alias_ranking")
    )
    assert alias_prop["gate_passed"] is True
    assert alias_prop["replay_report"]["candidate"]["tp"] == 2
    alias_prom = service.promote(
        actor,
        UUID(alias_prop["proposal_id"]),
        PromoteDecision(
            expected_active_version=0,
            expected_proposal_sha256=alias_prop["proposal_sha256"],
            expected_replay_sha256=alias_prop["replay_sha256"],
        ),
    )
    assert alias_prom["promoted_version"] == 1
    assert service.rollback(
        actor, RollbackRequest(kind="metric_alias_ranking", expected_active_version=1)
    ) == {"kind": "metric_alias_ranking", "rolled_back_version": 1, "active_version": 0}

    # Unsubscribing invalidates feedback recording (reuses P15 transactional validity checks)
    delivery.preferences(actor, PreferencesUpdate(expected_version=1, subscribed=False))
    with pytest.raises(AgentFailure) as unsub_exc:
        service.record_feedback(
            actor,
            delivery_id,
            SignalFeedbackInput(label="useful_incident", note="should fail when unsubscribed"),
        )
    assert unsub_exc.value.error.code == "P17_NOT_FOUND"

    # Verify MCP read-only roles have zero privileges on P17 evolution tables (including 0025)
    with cell.owner.begin() as conn:
        for role in ("datapilot_reader", "datapilot_upload_reader", "datapilot_rag_reader"):
            for table in (
                "execution.p17_signal_feedback",
                "execution.p17_policy_versions",
                "execution.p17_evolution_proposals",
                "execution.p17_promotion_audit",
                "execution.p17_metric_selection_feedback",
            ):
                assert (
                    conn.exec_driver_sql(
                        f"SELECT has_table_privilege('{role}','{table}','SELECT')"
                    ).scalar_one()
                    is False
                )
