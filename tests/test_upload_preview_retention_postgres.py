"""Expire synthetic uploads and apply the trusted maintenance plan against real PG."""

from contextlib import closing

import pytest
import sqlalchemy as sa
from test_web_postgres import api as api
from test_web_postgres import post

from datapilot.contracts import AgentFailure
from datapilot.db.management import management_url
from datapilot.web.uploads_retention import PreviewRemovalPlan, UploadPreviewRetention

pytestmark = pytest.mark.integration


def test_reviewed_plan_removes_only_expired_unconfirmed_previews(api):
    client, app, _ = api
    store = app.state.store
    previews = [post(client, "/api/v1/samples", {}) for _ in range(4)]
    expired, damaged, confirmed, active = [entry["upload_id"] for entry in previews]
    paths = {
        id_: store.policy.object_path(store.upload(id_)["object_ref"])
        for id_ in (expired, damaged, confirmed, active)
    }
    post(
        client,
        f"/api/v1/uploads/{confirmed}/confirm",
        {"proposal_sha256": previews[2]["proposal_sha256"], "reviewed": True},
    )
    owner_engine = sa.create_engine(management_url("owner"), hide_parameters=True)
    with closing(owner_engine.connect()) as conn, conn.begin():
        for id_ in (expired, damaged, confirmed):
            conn.execute(
                sa.text(
                    "UPDATE execution.web_uploads SET expires_at=now()-interval '1 second' "
                    "WHERE upload_id=:upload"
                ),
                {"upload": id_},
            )
    owner_engine.dispose()

    retainer = UploadPreviewRetention(store)
    plan = retainer.plan()
    assert {str(item.upload_id) for item in plan.items} == {expired, damaged}
    assert all(path.is_file() for path in paths.values())
    assert paths[expired].name not in plan.model_dump_json()
    with pytest.raises(AgentFailure, match="Review and confirm"):
        retainer.apply(plan, reviewed=True, confirm_hash="0" * 64)
    with pytest.raises(AgentFailure, match="Review and confirm"):
        retainer.apply(
            plan.model_copy(update={"host_sha256": "0" * 64}),
            reviewed=True,
            confirm_hash=plan.sha256(),
        )
    assert all(path.is_file() for path in paths.values())

    original = paths[damaged].read_bytes()
    paths[damaged].write_bytes(b"modified")
    with pytest.raises(AgentFailure, match="hash does not match"):
        retainer.apply(plan, reviewed=True, confirm_hash=plan.sha256())
    assert all(path.is_file() for path in paths.values())
    paths[damaged].write_bytes(original)
    # Simulate an unlink committed to the filesystem before a database rollback.
    paths[damaged].unlink()
    approved = PreviewRemovalPlan.model_validate_json(plan.model_dump_json())
    result = retainer.apply(approved, reviewed=True, confirm_hash=approved.sha256())
    assert result["removed"] == result["already_removed"] == 1
    assert not (paths[expired].exists() or paths[damaged].exists())
    assert paths[confirmed].exists() and paths[active].exists()
    assert not retainer.plan().items
    assert (
        retainer.apply(approved, reviewed=True, confirm_hash=approved.sha256())["already_removed"]
        == 2
    )
    assert client.get(f"/api/v1/uploads/{expired}").status_code == 403
    assert client.get(f"/api/v1/uploads/{active}").status_code == 200

    with store.transaction() as conn:
        payload = conn.execute(
            sa.text("SELECT payload FROM execution.web_uploads WHERE upload_id=:upload"),
            {"upload": expired},
        ).scalar_one()
    assert set(payload) == {"id", "discarded_preview"}
