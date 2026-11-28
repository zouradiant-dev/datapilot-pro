"""Profile and candidate regressions with real PostgreSQL and scoped MCP."""

import pytest
from fastapi.testclient import TestClient
from test_chat_postgres import conversation, message
from test_web_postgres import api as api
from test_web_postgres import import_sample, post

from datapilot.web.app import create_app

pytestmark = pytest.mark.integration


def test_profile_survives_new_session_and_rejects_stale_edits(api):
    client, app, settings = api
    path = "/api/v1/conversations/profile"
    assert client.get(path).json() == {"revision": 0, "profile": None}
    change = {
        "expected_revision": 0,
        "profile": {"timezone": "Asia/Singapore", "report_format": "table"},
    }
    result = post(client, path, change)
    assert result == {"revision": 1, "profile": change["profile"]}
    assert client.post(path, json=change).status_code == 409
    policy = app.state.store.policy
    with TestClient(create_app(policy=policy, settings=settings, dispatch=False)) as restarted:
        restarted.headers["Origin"] = policy.ui_origin
        session = restarted.post(
            "/api/v1/session", headers={"X-DataPilot-Host-Key": policy.secret.get_secret_value()}
        )
        assert session.status_code == 200
        assert restarted.get(path).json() == result
        assert (
            restarted.post(path, json={"expected_revision": 1, "profile": None}).status_code == 403
        )
        restarted.headers["X-CSRF-Token"] = session.json()["csrf_token"]
        assert post(restarted, path, {"expected_revision": 1, "profile": None}) == {
            "revision": 2,
            "profile": None,
        }


def test_followup_uses_summary_for_candidate_and_waits_for_approval(api):
    client, _, _ = api
    sample = import_sample(client)["metrics"][0]
    cid = conversation(client)
    original = message(client, cid, "2025年10月收入")
    assert original["run_id"] is None
    for i in range(8):
        filler = message(client, cid, f"请澄清事项 {i}")
        assert filler["draft"]["request"] is None
    followup = message(client, cid, "换成11月")
    candidate = followup["draft"]["request"]
    assert candidate["require_review"] is True
    metric = candidate["metrics"][0]
    assert metric["dataset_id"] == sample["dataset_id"]
    assert metric["metric_version"] == sample["metric_version"]
    assert metric["window"] == {"start": "2025-11-01", "end_exclusive": "2025-12-01"}
    assert followup["run_id"] is None
    unrelated = message(client, conversation(client), "换成11月")
    assert unrelated["draft"]["request"] is None
