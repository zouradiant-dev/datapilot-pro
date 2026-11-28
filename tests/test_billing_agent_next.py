"""Independent synthetic billing questions for the local-rule and model boundary."""

import json
from datetime import date
from pathlib import Path

import pytest

from datapilot.semantics.contracts import MetricWindow
from datapilot.web.billing_cues import features, goal_menu_request

CASES = json.loads(
    (Path(__file__).parent / "fixtures" / "billing_agent_next_gold.json").read_bytes()
)["cases"]


def selected_month(case):
    if month_label := case.get("selected_month"):
        year, month = map(int, month_label.split("-"))
        return MetricWindow(
            start=date(year, month, 1),
            end_exclusive=date(year + (month == 12), month % 12 + 1, 1),
        )
    return None


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_frozen_rule_only_outcomes(case):
    projected, issue = features(case["question"], selected_month(case))
    if case["kind"] == "fixed":
        assert projected is not None and issue is None
        assert projected.window.start.strftime("%Y-%m") == case["month"]
        assert set(projected.metrics) == set(case["goals"])
        if detail := case.get("detail"):
            assert projected.refund_detail.goal == detail
            assert projected.refund_detail.currency == case["currency"]
    else:
        assert projected is None and issue


@pytest.mark.parametrize("case", CASES, ids=lambda case: case["id"])
def test_frozen_menu_admission(case):
    request = goal_menu_request(case["question"], selected_month(case))
    if case["kind"] == "choice":
        assert request is not None and request.window is not None
        assert request.window.start.strftime("%Y-%m") == case["month"]
        assert request.contextual == ("selected_month" in case)
    else:
        assert request is None
