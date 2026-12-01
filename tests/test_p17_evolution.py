"""Unit tests for P17 controlled proactive evolution: bounds, replay gate, reflection and UI."""

import json
from datetime import date, timedelta
from decimal import Decimal
from uuid import uuid4

import pytest
from langchain_core.messages import AIMessage
from pydantic import ValidationError
from streamlit.testing.v1 import AppTest

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.operations.evolution import (
    EvolutionProposalSpec,
    PeriodicReflectionConfig,
    PlaybookReplayCase,
    ReplayCase,
    evaluate_signal_cases,
    list_playbook_versions,
    load_active_playbook,
    load_active_signal_params,
    load_signal_params_version,
    reflect_playbook,
    reflect_signal_policy,
    reflect_with_llm,
    shadow_replay_playbook,
    shadow_replay_signal,
    synthesize_replay_cases,
)
from datapilot.operations.investigation import (
    InvestigationPlaybook,
    PlaybookRule,
    match_playbook,
    resolve_followup_metrics,
)
from datapilot.operations.signals import (
    DEFAULT_P13_PARAMS,
    DetectorParams,
    SignalEvent,
    compare,
)
from datapilot.orchestration.budget import BudgetLedger
from datapilot.orchestration.contracts import BudgetLimits
from datapilot.orchestration.model import Gateway
from datapilot.orchestration.runtime import Cancellation
from datapilot.semantics.contracts import MetricRequest, MetricValue, MetricWindow


def _revenue_values(*amounts: str) -> list[MetricValue]:
    return [MetricValue(value=a, unit="CNY", window_days=28) for a in amounts]


def test_detector_params_enforce_hard_bounds_and_ordering():
    with pytest.raises(ValidationError):
        DetectorParams(revenue_warning_rel=Decimal("0.01"))
    with pytest.raises(ValidationError):
        DetectorParams(revenue_warning_rel=Decimal("0.45"), revenue_critical_rel=Decimal("0.30"))
    with pytest.raises(ValidationError):
        DetectorParams(extra_excluded_days=[date(2025, 11, 11), date(2025, 11, 11)])
    with pytest.raises(ValidationError):
        DetectorParams(arbitrary_sql="SELECT 1")


def test_monotonic_drift_detects_slow_creep_without_breaking_p13_defaults():
    # Matches the P16 H04 slow-drift shape: 200 -> 217 -> 233 -> 252
    values = _revenue_values("200", "217", "233", "252")
    assert compare("paid_invoice_revenue", values).severity is None
    tuned = DetectorParams(enable_monotonic_drift=True, drift_min_total_rel=Decimal("0.20"))
    result = compare("paid_invoice_revenue", values, params=tuned)
    assert result.severity == "warning"


def test_shadow_replay_approves_measurable_gain_and_blocks_noop_or_regression():
    cases = [
        ReplayCase(
            case_id="drift-pos",
            metric_id="paid_invoice_revenue",
            end=date(2025, 6, 2),
            values=["200", "217", "233", "252"],
            expected_incident=True,
        ),
        ReplayCase(
            case_id="calendar-fp",
            metric_id="paid_invoice_revenue",
            end=date(2025, 11, 17),
            values=["200", "205", "198", "340"],
            expected_incident=False,
            calendar_event=True,
        ),
        ReplayCase(
            case_id="true-spike",
            metric_id="paid_invoice_revenue",
            end=date(2025, 8, 4),
            values=["200", "204", "196", "320"],
            expected_incident=True,
        ),
    ]
    proposal = reflect_signal_policy(
        [
            {"delivery_id": str(uuid4()), "label": "missed_drift", "note": "H04"},
            {"delivery_id": str(uuid4()), "label": "false_positive_calendar", "note": "H05"},
        ],
        cases,
        DEFAULT_P13_PARAMS,
    )
    assert proposal.detector_params is not None
    assert proposal.detector_params.enable_monotonic_drift is True
    assert date(2025, 11, 16) in proposal.detector_params.extra_excluded_days

    passed = shadow_replay_signal(cases, DEFAULT_P13_PARAMS, proposal.detector_params)
    assert passed.gate_passed is True
    assert passed.baseline.fn == 1 and passed.baseline.fp == 1
    assert passed.candidate.fn == 0 and passed.candidate.fp == 0
    assert passed.candidate.f1 == 1.0
    assert passed.replay_sha256 is not None

    # No-op candidate is blocked by gate
    noop = shadow_replay_signal(cases, DEFAULT_P13_PARAMS, DEFAULT_P13_PARAMS)
    assert noop.gate_passed is False
    assert "no_policy_change" in noop.gate_reasons

    # Overly strict candidate that drops true spike is blocked by gate
    regressed = DetectorParams(
        revenue_warning_rel=Decimal("0.50"),
        revenue_warning_abs=Decimal("500"),
        revenue_critical_abs=Decimal("1000"),
        revenue_critical_rel=Decimal("0.80"),
    )
    blocked = shadow_replay_signal(cases, DEFAULT_P13_PARAMS, regressed)
    assert blocked.gate_passed is False
    assert "no_measurable_gain" in blocked.gate_reasons
    assert evaluate_signal_cases(cases, regressed).fn == 2


def test_playbook_distillation_validation_and_matching():
    proposal = reflect_playbook(
        [{"delivery_id": str(uuid4()), "label": "insufficient_context", "note": "need churn"}],
        None,
    )
    assert proposal.playbook is not None
    pb_cases = [
        PlaybookReplayCase(
            case_id="pb-rev-1",
            metric_id="paid_invoice_revenue",
            direction="decrease",
            severity="warning",
            expected_followup=True,
        ),
        PlaybookReplayCase(
            case_id="pb-rev-fp",
            metric_id="paid_invoice_revenue",
            direction="increase",
            severity="warning",
            expected_followup=False,
        ),
    ]
    report = shadow_replay_playbook(None, proposal.playbook, pb_cases)
    assert report.gate_passed is True
    assert report.candidate.tp == 1 and report.candidate.fp == 0

    # Empty replay set fails closed
    empty_report = shadow_replay_playbook(None, proposal.playbook, [])
    assert empty_report.gate_passed is False
    assert "empty_replay_set" in empty_report.gate_reasons

    # Duplicate trigger rules are rejected by shadow replay gate
    dup_pb = InvestigationPlaybook(
        playbook_id="dup_playbook",
        rules=[
            PlaybookRule(
                metric_id="paid_invoice_revenue",
                direction="decrease",
                min_severity="warning",
                follow_up_metrics=["paid_invoice_revenue"],
            ),
            PlaybookRule(
                metric_id="paid_invoice_revenue",
                direction="decrease",
                min_severity="warning",
                follow_up_metrics=["subscription_churn"],
            ),
        ],
    )
    dup_report = shadow_replay_playbook(None, dup_pb, pb_cases)
    assert dup_report.gate_passed is False
    assert "duplicate_playbook_trigger" in dup_report.gate_reasons

    # Match against a committed SignalEvent shape
    base = date(2025, 2, 10)
    event = SignalEvent.model_validate_json(
        json.dumps(
            {
                "signal_id": "a" * 64,
                "policy_id": "p1",
                "approval_sha256": "b" * 64,
                "dataset_id": "00000000-0000-4000-8000-000000000001",
                "dataset_version": 1,
                "source_sha256": "c" * 64,
                "metric_id": "paid_invoice_revenue",
                "metric_version": 1,
                "metric_sha256": "d" * 64,
                "semantic_version": 1,
                "semantic_sha256": "e" * 64,
                "watermark": "2025-06-02",
                "direction": "decrease",
                "severity": "critical",
                "comparison": {
                    "unit": "CNY",
                    "baseline": "300",
                    "current": "100",
                    "delta": "-200",
                    "relative_change": "-0.666667",
                    "severity": "critical",
                },
                "references": [
                    {
                        "evidence_id": "00000000-0000-4000-8000-00000000001" + str(i),
                        "verification_id": "00000000-0000-4000-8000-00000000002" + str(i),
                        "window": {
                            "start": (base + timedelta(days=28 * i)).isoformat(),
                            "end_exclusive": (base + timedelta(days=28 * (i + 1))).isoformat(),
                        },
                        "evidence_sha256": "1" * 64,
                        "verification_sha256": "2" * 64,
                    }
                    for i in range(4)
                ],
            }
        )
    )
    matched = match_playbook(proposal.playbook, event)
    assert matched is not None
    assert matched.follow_up_metrics == ["paid_invoice_revenue", "subscription_churn"]


def test_proposal_spec_rejects_mixed_or_empty_payload():
    with pytest.raises(ValidationError):
        EvolutionProposalSpec(kind="signal_policy", rationale="missing params")
    with pytest.raises(ValidationError):
        EvolutionProposalSpec(
            kind="investigation_playbook",
            rationale="wrong payload",
            detector_params=DEFAULT_P13_PARAMS,
        )


def test_delivery_ui_renders_evolution_review_and_triggers_promote():
    ui = AppTest.from_string(
        "import streamlit as st\n"
        "from datapilot.web.ui_delivery import render_delivery\n"
        "class API:\n"
        "  def get(self, path):\n"
        "    if path.endswith('preferences'):\n"
        "      return dict(enabled=True, subscribed=True, version=1, muted_until=None)\n"
        "    if path.endswith('inbox'):\n"
        "      return {'items': []}\n"
        "    return {\n"
        "      'active_versions': {\n"
        "        'signal_policy': {'version': 0, 'spec': {}},\n"
        "        'investigation_playbook': {'version': 0, 'spec': None},\n"
        "      },\n"
        "      'proposals': [{\n"
        "        'proposal_id': 'prop-1', 'kind': 'signal_policy', 'status': 'pending_review',\n"
        "        'gate_passed': True, 'proposal_sha256': 'a'*64, 'replay_sha256': 'b'*64,\n"
        "        'proposal': {'rationale': '开启慢漂移检测'},\n"
        "        'replay_report': {\n"
        "          'baseline': {'f1': 0.5, 'fp': 1, 'fn': 1},\n"
        "          'candidate': {'f1': 1.0, 'fp': 0, 'fn': 0},\n"
        "        },\n"
        "      }],\n"
        "    }\n"
        "  def post(self, path, body, key=None):\n"
        "    st.session_state.last_post = (path, body, key)\n"
        "render_delivery(API())\n"
    ).run(timeout=15)
    assert not ui.exception
    next(b for b in ui.button if b.label == "基于反馈反思信号检测策略").click().run(timeout=15)
    assert not ui.exception
    path, body, key = ui.session_state["last_post"]
    assert path == "/proactive/evolution/propose"
    assert body == {"kind": "signal_policy"}
    assert key and key.startswith("evo-signal_policy-")
    next(b for b in ui.button if b.label == "批准晋升").click().run(timeout=15)
    assert not ui.exception
    path, body, _ = ui.session_state["last_post"]
    assert path == "/proactive/evolution/proposals/prop-1/promote"
    assert body["expected_active_version"] == 0
    assert body["expected_proposal_sha256"] == "a" * 64


def test_runtime_loaders_fallback_cleanly_and_reject_tampered_hash(monkeypatch):
    class _Result:
        def __init__(self, row):
            self._row = row

        def mappings(self):
            return self

        def one_or_none(self):
            return self._row

        def all(self):
            return self._row

    monkeypatch.setattr("datapilot.operations.evolution.execute", lambda *_a, **_kw: _Result(None))
    assert load_active_signal_params(object(), "owner") == (0, DEFAULT_P13_PARAMS)
    assert load_active_playbook(object(), "owner") == (0, None)

    tampered = {"version": 1, "spec": {"enable_monotonic_drift": True}, "spec_sha256": "0" * 64}
    monkeypatch.setattr(
        "datapilot.operations.evolution.execute", lambda *_a, **_kw: _Result(tampered)
    )
    with pytest.raises(AgentFailure) as exc:
        load_active_signal_params(object(), "owner")
    assert exc.value.error.code == "P17_CORRUPT"

    fb_rows = [
        {
            "delivery_id": str(uuid4()),
            "label": "false_positive_calendar",
            "window_end": date(2025, 11, 17),
            "body": {
                "metric_id": "paid_invoice_revenue",
                "comparison": {"baseline": "200", "current": "340"},
            },
        }
    ]
    monkeypatch.setattr(
        "datapilot.operations.evolution.execute", lambda *_a, **_kw: _Result(fb_rows)
    )
    cases = synthesize_replay_cases(object(), "owner")
    assert len(cases) == 1
    assert cases[0].calendar_event is True
    assert cases[0].expected_incident is False
    assert cases[0].values == ["200", "200", "200", "340"]


def test_resolve_followup_metrics_expands_confirmed_secondary_and_skips_unconfirmed():
    ds_id = "00000000-0000-4000-8000-000000000001"
    primary = [
        MetricRequest(
            goal_id="p13_paid_invoice_revenue_20250602",
            dataset_id=ds_id,
            dataset_version=1,
            semantic_version=1,
            metric_id="paid_invoice_revenue",
            metric_version=1,
            window=MetricWindow(start=date(2025, 5, 5), end_exclusive=date(2025, 6, 2)),
        )
    ]
    rule = PlaybookRule(
        metric_id="paid_invoice_revenue",
        direction="decrease",
        min_severity="warning",
        follow_up_metrics=["paid_invoice_revenue", "subscription_churn"],
    )
    # Without confirmed subscription_churn in grant_payload, nothing is fabricated
    assert resolve_followup_metrics({"semantics": [], "metrics": []}, primary, rule) == []

    grant_payload = {
        "semantics": [{"semantic_version": 2}],
        "metrics": [
            {"metric_id": "subscription_churn", "metric_version": 1, "semantic_version": 2},
            {"metric_id": "subscription_churn", "metric_version": 3, "semantic_version": 2},
        ],
    }
    extras = resolve_followup_metrics(grant_payload, primary, rule)
    assert len(extras) == 1
    assert extras[0].metric_id == "subscription_churn"
    assert extras[0].metric_version == 3
    assert extras[0].semantic_version == 2
    assert extras[0].goal_id == "p17_followup_subscription_churn_20250602"


@pytest.mark.asyncio
async def test_llm_reflector_uses_gateway_enforces_bounds_and_rejects_invalid_output():
    class _MockTransport:
        def __init__(self, reply: str):
            self.reply = reply
            self.seen_messages = []

        async def respond(self, messages, tools):
            self.seen_messages = messages
            return AIMessage(
                content=self.reply,
                usage_metadata={"input_tokens": 120, "output_tokens": 45, "total_tokens": 165},
            )

    delivery_id = uuid4()
    valid_spec = EvolutionProposalSpec(
        kind="signal_policy",
        rationale="基于用户备注开启单调慢漂移检测",
        evidence_delivery_ids=[delivery_id],
        detector_params=DetectorParams(enable_monotonic_drift=True),
    )
    settings = Settings(llm_mode="fake", _env_file=None)
    ledger = BudgetLedger(BudgetLimits(calls=2, tokens=10000))
    transport = _MockTransport(valid_spec.model_dump_json())
    gateway = Gateway(transport, settings, ledger, Cancellation())

    cases = [
        ReplayCase(
            case_id="drift-1",
            metric_id="paid_invoice_revenue",
            end=date(2025, 6, 2),
            values=["200", "217", "233", "252"],
            expected_incident=True,
        )
    ]
    proposed = await reflect_with_llm(
        "signal_policy",
        [{"delivery_id": delivery_id, "label": "missed_drift", "note": "连续四周缓步上涨"}],
        cases,
        DEFAULT_P13_PARAMS,
        None,
        gateway,
    )
    assert proposed.detector_params is not None
    assert proposed.detector_params.enable_monotonic_drift is True
    assert ledger.accounts["root"].usage.calls == 1
    assert shadow_replay_signal(cases, DEFAULT_P13_PARAMS, proposed.detector_params).gate_passed

    # Out-of-bounds threshold returned by model must fail closed
    bad_transport = _MockTransport(
        json.dumps(
            {
                "kind": "signal_policy",
                "rationale": "escape bounds",
                "evidence_delivery_ids": [],
                "detector_params": {"revenue_warning_rel": "0.01"},
            }
        )
    )
    bad_gateway = Gateway(bad_transport, settings, ledger, Cancellation())
    with pytest.raises(AgentFailure) as exc:
        await reflect_with_llm("signal_policy", [], cases, DEFAULT_P13_PARAMS, None, bad_gateway)
    assert exc.value.error.code == "P17_REFLECTION_INVALID"


def test_periodic_reflection_config_bounds():
    cfg = PeriodicReflectionConfig(min_feedback_count=2, kinds=["signal_policy"])
    assert cfg.min_feedback_count == 2
    with pytest.raises(ValidationError):
        PeriodicReflectionConfig(min_feedback_count=0)


def test_delivery_ui_renders_billing_and_pos_notifications_without_keyerror():
    ui = AppTest.from_string(
        "from datapilot.web.ui_delivery import render_delivery\n"
        "class API:\n"
        "  def get(self, path):\n"
        "    if path.endswith('preferences'):\n"
        "      return dict(enabled=True, subscribed=True, version=1, muted_until=None)\n"
        "    if path.endswith('inbox'):\n"
        "      return {'items': [\n"
        "        {'id': 'd1', 'run_id': 'r1', 'metric_id': 'billing_collected',\n"
        "         'window_end': '2025-06-02', 'severity': 'warning', 'completion': 'completed',\n"
        "         'verified_goals': 2, 'state': 'unread', 'decision': None},\n"
        "        {'id': 'd2', 'run_id': 'r2', 'metric_id': 'pos_receipt_less_refunds',\n"
        "         'window_end': '2025-06-09', 'severity': 'critical', 'completion': 'completed',\n"
        "         'verified_goals': 2, 'state': 'unread', 'decision': None},\n"
        "      ]}\n"
        "    return {\n"
        "      'active_versions': {\n"
        "        'signal_policy': {'version': 0, 'spec': {}},\n"
        "        'investigation_playbook': {'version': 0, 'spec': None},\n"
        "      },\n"
        "      'proposals': [],\n"
        "    }\n"
        "  def post(self, path, body, key=None):\n"
        "    return {}\n"
        "render_delivery(API())\n"
    ).run(timeout=15)
    assert not ui.exception
    headers = [h.value for h in ui.subheader]
    assert any("账单对账实收" in h for h in headers)
    assert any("干洗净实收" in h for h in headers)


def test_synthesize_replay_cases_uses_actual_window_values_for_drift(monkeypatch):
    class _Result:
        def __init__(self, rows):
            self._rows = rows

        def mappings(self):
            return self

        def all(self):
            return self._rows

    did = str(uuid4())
    fake_rows = [
        {
            "delivery_id": did,
            "label": "missed_drift",
            "window_end": date(2025, 6, 2),
            "body": {
                "metric_id": "billing_collected",
                "comparison": {"baseline": "9200", "current": "7600", "unit": "USD"},
                "window_values": ["10000", "9200", "8450", "7600"],
            },
        }
    ]
    monkeypatch.setattr(
        "datapilot.operations.evolution.execute", lambda *_a, **_kw: _Result(fake_rows)
    )
    cases = synthesize_replay_cases(object(), "owner")
    assert len(cases) == 1
    assert cases[0].values == ["10000", "9200", "8450", "7600"]
    assert cases[0].unit == "USD"
    # Static P13 misses the 4-window monotonic drift; drift-enabled detector catches it!
    assert evaluate_signal_cases(cases, DEFAULT_P13_PARAMS).fn == 1
    assert evaluate_signal_cases(cases, DetectorParams(enable_monotonic_drift=True)).tp == 1


def test_pinned_version_loaders_support_historical_versions_and_fail_closed(monkeypatch):
    assert load_signal_params_version(object(), "owner", 0) == DEFAULT_P13_PARAMS

    class _Result:
        def __init__(self, row):
            self._row = row

        def mappings(self):
            return self

        def one_or_none(self):
            return self._row

        def all(self):
            return self._row

    monkeypatch.setattr("datapilot.operations.evolution.execute", lambda *_a, **_kw: _Result(None))
    with pytest.raises(AgentFailure) as exc:
        load_signal_params_version(object(), "owner", 1)
    assert exc.value.error.code == "P17_CORRUPT"

    monkeypatch.setattr("datapilot.operations.evolution.execute", lambda *_a, **_kw: _Result([]))
    assert list_playbook_versions(object(), "owner") == [(0, None)]
