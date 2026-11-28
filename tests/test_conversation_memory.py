from datetime import UTC, date, datetime

import pytest
from pydantic import ValidationError
from test_chat_contracts import catalog

from datapilot.web.chat_contracts import ChatSelection
from datapilot.web.conversation_memory import (
    WINDOW_BYTES,
    WINDOW_MESSAGES,
    ProfileUpdate,
    build_memory,
    month_followup_selection,
)
from datapilot.web.intent import resolve


def row(sequence, *, text="继续", draft=False, run_id=None, **payload):
    return {
        "message_id": str(sequence),
        "sequence": sequence,
        "run_id": run_id,
        "payload": {
            "text": text,
            "draft": {"request": {"metrics": []}} if draft else None,
            **payload,
        },
    }


def build(rows):
    return build_memory(
        {"conversation_id": "test", "expires_at": datetime.now(UTC)},
        rows,
        lambda item: item["payload"],
    )


def test_candidate_survives_leaving_recent_window():
    memory = build([row(1, run_id="original"), *(row(i) for i in range(2, 12))])
    assert len(memory.window) == WINDOW_MESSAGES
    assert memory.metadata.last_sequence == 11
    assert memory.summary.covered_until_sequence == 3
    assert memory.latest_candidate.run_id == "original"
    assert memory.summary.latest_candidate.text == ""


def test_window_respects_utf8_budget_and_latest_correction():
    memory = build(
        [
            row(1, run_id="superseded"),
            row(2, text="字" * 1300, draft=True, supersedes="1"),
            row(3, text="字" * 1300, draft=True),
        ]
    )
    assert sum(len(t.text.encode("utf-8")) for t in memory.window) <= WINDOW_BYTES
    assert [t.message_id for t in memory.window] == ["3"]
    assert memory.latest_candidate.message_id == "3"
    assert memory.summary.latest_candidate.message_id == "2"


def test_rejected_and_superseded_runs_cannot_supply_context():
    memory = build(
        [
            row(1, run_id="superseded"),
            row(2, run_id="rejected", supersedes="1"),
            row(3, goal_event={"action": "rejected", "message_id": "2"}),
            row(4, upload_id="upload"),
        ]
    )
    assert memory.latest_candidate is None
    assert memory.window == ()
    assert memory.metadata.last_sequence == 4


def test_month_change_preserves_original_question_and_pinned_metric():
    today = date(2026, 11, 11)
    datasets = catalog()
    prior = resolve("2025年10月收入", ChatSelection(), datasets, today=today)
    previous = {"metrics": [m.model_dump(mode="json") for m in prior.request.metrics]}
    question = "换成11月"
    selection = month_followup_selection(question, ChatSelection(), today, previous)
    draft = resolve(question, selection, datasets, today=today, previous=previous)
    assert draft.request.question == question
    assert draft.request.require_review is True
    metric = draft.request.metrics[0]
    assert metric.metric_version == prior.request.metrics[0].metric_version
    assert metric.window.start == date(2025, 11, 1)


@pytest.mark.parametrize("profile", [{"role": "reviewer"}, {"timezone": "../UTC"}])
def test_profile_accepts_only_presentation_and_time_preferences(profile):
    with pytest.raises(ValidationError):
        ProfileUpdate.model_validate({"profile": profile, "expected_revision": 0})
