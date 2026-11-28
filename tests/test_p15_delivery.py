from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError
from streamlit.testing.v1 import AppTest

from datapilot.operations.delivery import ApprovalRecord, PreferencesUpdate, state_reason


def test_cooldown_and_escalation_never_override_capacity():
    now = datetime(2025, 5, 26, tzinfo=UTC)
    prior = {
        "latest_window": date(2025, 4, 28),
        "last_delivery": now - timedelta(minutes=2),
        "last_severity": "warning",
    }
    assert state_reason(prior, 1, 0, now=now, window=now.date(), severity="warning") == "cooldown"
    assert state_reason(prior, 1, 0, now=now, window=now.date(), severity="critical") is None
    assert state_reason(prior, 5, 0, now=now, window=now.date(), severity="critical") == "capacity"
    assert state_reason(prior, 0, 20, now=now, window=now.date(), severity="critical") == "capacity"


def test_recipient_forms_cannot_supply_executable_action_or_identity():
    with pytest.raises(ValidationError):
        ApprovalRecord(decision="approved", action="modify_invoice")
    with pytest.raises(ValidationError):
        PreferencesUpdate(expected_version=0, subscribed=True, recipient="another-owner")


def test_inbox_ui_keeps_read_and_approval_separate():
    ui = AppTest.from_string(
        "import streamlit as st\n"
        "from datapilot.web.ui_delivery import render_delivery\n"
        "class API:\n"
        "  def get(self, path):\n"
        "    if path.endswith('preferences'):\n"
        "      return dict(enabled=True, subscribed=True, version=1, muted_until=None)\n"
        "    return {'items':[dict(id='demo', run_id='demo-run', severity='critical',\n"
        "      metric_id='paid_invoice_revenue', window_end='2025-05-26', completion='partial',\n"
        "      verified_goals=2, state=st.session_state.get('inbox_state', 'unread'),\n"
        "      decision=st.session_state.get('inbox_decision'))]}\n"
        "  def post(self, path, body):\n"
        "    if path.endswith('feedback'): st.session_state.inbox_state=body['state']\n"
        "    else: st.session_state.inbox_decision=body['decision']\n"
        "render_delivery(API())\n"
    ).run(timeout=15)
    assert not ui.exception
    assert "inbox_state" not in ui.session_state and "inbox_decision" not in ui.session_state
    next(button for button in ui.button if button.label == "明确批准").click().run(timeout=15)
    assert ui.session_state["inbox_decision"] == "approved"
    assert "inbox_state" not in ui.session_state
    next(button for button in ui.button if button.label == "确认").click().run(timeout=15)
    assert not ui.exception and ui.session_state["inbox_state"] == "acknowledged"
