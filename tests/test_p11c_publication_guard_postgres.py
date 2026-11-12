"""Frozen SAFE-14 publication controls through real Web, PostgreSQL and MCP."""

import json
from contextlib import contextmanager
from pathlib import Path

import pytest
from test_exact_metric_cache_postgres import metric, provision_host, run
from test_model_routing import routing_input
from test_model_routing_postgres import mock_endpoint
from test_structural_metric_cache_postgres import confirm, pending, stage

from datapilot.config import Settings
from datapilot.persistence.backend import execute
from datapilot.persistence.session import run_async
from datapilot.web import service as web_service
from datapilot.web.metric_cache import review_structure
from datapilot.web.worker import execute_one

pytestmark = pytest.mark.integration
PLAN = Path(__file__).parents[1] / "docs/research/p11c-structural-cache-admission-v2.json"


@contextmanager
def matrix_host(settings, path, arm, name="A", *, intercept=None, rejection=None):
    fixtures = json.loads(PLAN.read_bytes())["fixtures"]
    data = fixtures["definitions"][name]
    fixture = {
        **data,
        "columns": fixtures["schema"],
        "amount_column": "amount",
        "metric": data["metric_id"],
        "host_reviewed_aliases_for_january": list(data["host_reviewed_questions"].values()),
    }

    def reply(body, _headers):
        assert body["messages"][0]["content"].startswith("REPORT_PLAN_JSON:")
        if intercept:
            overridden = intercept(_headers)
            if overridden is not None:
                return overridden
        goal = data["goal_id"]
        plan = {
            "tasks": [
                {"task_id": goal, "worker": "sql", "instruction": "Compute reviewed revenue"},
                {
                    "task_id": "report",
                    "worker": "report",
                    "instruction": "Project verified fact",
                    "dependencies": [goal],
                },
            ]
        }
        return (
            200,
            {
                "id": "p11c-matrix-plan",
                "object": "chat.completion",
                "created": 1,
                "model": "compatible-fixture",
                "choices": [
                    {
                        "index": 0,
                        "finish_reason": "stop",
                        "message": {"role": "assistant", "content": json.dumps(plan)},
                    }
                ],
                "usage": {"prompt_tokens": 20, "completion_tokens": 10, "total_tokens": 30},
            },
            {},
        )

    with mock_endpoint("compatible-fixture", reply) as (url, wire):
        config = routing_input(compatible=url)
        config["profiles"] = config["profiles"][1:]
        config["allowed_profiles"] = ["compatible-local"]
        if rejection:
            config["failover"] = {"account_scope": "p11c-matrix-" + path.name}
            config["profiles"][0]["rejection"] = rejection
        settings = Settings.model_validate(
            {**settings.model_dump(), "llm_mode": "live", "model_routing": config}
        )
        with contextmanager(provision_host)(
            settings,
            path,
            wire,
            exact=arm == "wording_exact",
            structural=arm == "structure_exact",
            fixture=fixture,
        ) as host:
            yield host


def approve(host, **changes):
    id_ = pending(host, **changes)
    if host[1].policy.structural_metric_cache:
        stage(host[1], id_)
    confirm(host, id_)
    return id_


@pytest.mark.parametrize(
    "arm,change",
    [
        (arm, change)
        for arm in ("off", "wording_exact", "structure_exact")
        for change in ("revoke", "generation")
    ]
    + [("structure_exact", "receipt")],
)
def test_safe14_revocation_after_proof_blocks_http_and_outbox(
    portable_pg, tmp_path, monkeypatch, arm, change
):
    with matrix_host(portable_pg, tmp_path, arm) as host:
        client, store, settings, request, _, _, wire = host
        seed = approve(host)
        evidence = metric(run(host, seed), "247.99")
        target = approve(host)
        path = f"/api/v1/tasks/{target}/report"
        original_inspect = web_service.inspect_run
        responses = []

        async def after_scoped_proof(*args, **kwargs):
            observed = await original_inspect(*args, **kwargs)
            assert observed["report"] and observed["report"].business_completion.status == (
                "completed"
            )
            if change == "receipt":
                assert review_structure(store, target, revoke=True)["status"] == "revoked"
            else:
                with store.transaction() as conn:
                    for enabled in (False, True) if change == "generation" else (False,):
                        assert (
                            execute(
                                conn,
                                "UPDATE execution.web_datasets SET enabled=:e "
                                "WHERE owner=:o AND dataset_id=:d",
                                e=enabled,
                                o=store.policy.owner,
                                d=request["metrics"][0]["dataset_id"],
                            ).rowcount
                            == 1
                        )
            return observed

        def fault(point):
            if point != "metric_cache_before_publish":
                return
            row = store.run(target)
            assert row["processed_seq"] < row["command_seq"]
            if arm != "off":
                assert row["cache_hit"]["evidence"] == evidence
            with monkeypatch.context() as hook:
                hook.setattr(web_service, "inspect_run", after_scoped_proof)
                responses.append(client.get(path))

        assert run_async(execute_one(settings, store, target, fault=fault))
        assert len(responses) == 1 and responses[0].status_code == 403
        assert "facts" not in responses[0].json()
        row = store.run(target)
        assert row["processed_seq"] == row["command_seq"] and row["status_hint"] == "blocked"
        assert (
            row["last_error"]["code"]
            == {
                "revoke": "WEB_FORBIDDEN",
                "generation": "WEB_SOURCE_CHANGED",
                "receipt": "METRIC_REVIEW_STALE",
            }[change]
        )
        assert client.get(path).status_code == 403
        assert len(wire) == (2 if arm == "off" else 1)
