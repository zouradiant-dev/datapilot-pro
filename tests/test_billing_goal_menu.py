"""Trusted menu parsing and bounded provider suggestions, without model calls."""

import json
from datetime import date

import pytest
from langchain_core.messages import AIMessage

from datapilot.semantics.contracts import MetricWindow
from datapilot.web.billing_assist import CLARIFY, UNAVAILABLE, goal_menu_choice, response_issue
from datapilot.web.billing_cues import GOAL_MENU_METRICS, GoalMenu, features, goal_menu_request

MAY = MetricWindow(start=date(2025, 5, 1), end_exclusive=date(2025, 6, 1))


@pytest.mark.parametrize(
    "text,topic,unit,contextual",
    [
        ("想看看2025年5月的美元回款情况，推荐几个关键指标", "collections", "USD", False),
        ("那这个月的开票情况呢？", "invoicing", None, True),
        ("同月帮我核对付款稳定性", "payment_quality", None, True),
    ],
)
def test_goal_menu_accepts_closed_natural_phrasing(text, topic, unit, contextual):
    parsed = goal_menu_request(text, MAY)
    assert (parsed.topic, parsed.window, parsed.currency, parsed.contextual) == (
        topic,
        MAY,
        unit,
        contextual,
    )
    assert features(text, MAY)[0] is None


@pytest.mark.parametrize(
    "text",
    [
        "2025年5月的回款情况，排除下月补缴",
        "2025年5月的回款情况，只关注某个客户",
        "2025年5月的回款情况，demo@example.invalid",
        "2025年5月和2025年6月的开票情况",
        "2025年6月的付款稳定性",
        "同月2025年5月的回款情况",
    ],
)
def test_goal_menu_does_not_drop_unknown_restrictions(text):
    assert goal_menu_request(text, MAY) is None


def reply(metrics=None, **changes):
    payload = {"action": "propose", "month_slot": "selected", "metrics": metrics} | changes
    return AIMessage(content=json.dumps(payload), response_metadata={"finish_reason": "stop"})


def test_model_can_choose_distinct_subsets_from_the_same_menu():
    parsed = goal_menu_request("查2025年5月回款表现")
    offered = GOAL_MENU_METRICS[parsed.topic]
    menu = GoalMenu(parsed, offered)
    one = reply(["billing_collected"])
    two = reply(["billing_refunded", "billing_collected"])
    assert goal_menu_choice(one, menu).metrics == ("billing_collected",)
    assert goal_menu_choice(two, menu).metrics == ("billing_collected", "billing_refunded")
    assert response_issue(one, offered) == response_issue(two, offered) == UNAVAILABLE


@pytest.mark.parametrize(
    "answer",
    [
        reply(["billing_refunded"]),
        reply(["billing_collected", "billing_void_invoiced"]),
        reply(["billing_collected", "billing_collected"]),
        reply(["billing_collected"], month_slot="2025-05"),
        reply(["billing_collected"], amount="verified"),
        reply(["billing_collected"], dataset_id="outside-scope"),
    ],
)
def test_model_cannot_expand_or_change_the_reviewed_dimensions(answer):
    parsed = goal_menu_request("查2025年5月回款表现")
    menu = GoalMenu(parsed, GOAL_MENU_METRICS[parsed.topic])
    choice = goal_menu_choice(answer, menu)
    assert not choice.metrics and choice.issue == UNAVAILABLE
    clarify = AIMessage(content='{"action":"clarify"}', response_metadata={"finish_reason": "stop"})
    assert goal_menu_choice(clarify, menu).issue == CLARIFY
