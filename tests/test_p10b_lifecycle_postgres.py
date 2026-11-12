"""Maintenance mutation only inside the P10B foreign synthetic cell."""

import asyncio
import json
import os
from pathlib import Path
from uuid import UUID, uuid4

import pytest
from p10b_fixtures import p10b_cells as p10b_cells

from datapilot.contracts import AgentFailure
from datapilot.operations.lifecycle import CACHE_TABLE, ApplyStopped, Lifecycle
from datapilot.persistence.backend import execute
from datapilot.persistence.session import run_async, run_durable

pytestmark = [pytest.mark.integration, pytest.mark.p10b]


def scopes(cell, run_ids, cache_ids):
    with cell.engine("maintenance") as engine, engine.connect() as conn:
        saver = execute(
            conn,
            "SELECT thread_id,count(*) FROM checkpoints.checkpoints "
            "WHERE thread_id=ANY(:ids) GROUP BY thread_id ORDER BY thread_id",
            ids=run_ids,
        ).all()
    with cell.engine("owner") as engine, engine.connect() as conn:
        return {
            "runs": execute(
                conn,
                "SELECT run_id FROM execution.runs WHERE run_id=ANY(:ids) ORDER BY run_id",
                ids=run_ids,
            )
            .scalars()
            .all(),
            "saver": saver,
            "cache": execute(
                conn,
                "SELECT cache_key FROM execution.web_metric_cache "
                "WHERE cache_key=ANY(:ids) ORDER BY cache_key",
                ids=cache_ids,
            )
            .scalars()
            .all(),
            "audits": conn.exec_driver_sql(
                "SELECT count(*) FROM execution.retention_audit"
            ).scalar_one(),
            "customers": conn.exec_driver_sql("SELECT count(*) FROM saas.customers").scalar_one(),
            "evidence": conn.exec_driver_sql("SELECT count(*) FROM catalog.evidence").scalar_one(),
        }


def setup_runs(cell, ordered, review_run):
    settings = cell.settings.model_copy(update={"tenant_cell_id": UUID(cell.tenant_id)})
    assert settings.llm_mode == "fake"

    async def initialize():
        return await asyncio.gather(
            *(
                run_durable(
                    settings,
                    run,
                    "查询客户总数",
                    owner="p10b-synthetic-operator",
                    authorize_dispatch=lambda: None,
                    require_review=(run == review_run),
                )
                for run in ordered
            )
        )

    results = run_async(initialize())
    for run, result in zip(ordered, results, strict=True):
        assert result["status"] == ("awaiting_review" if run == review_run else "succeeded")
    with cell.engine("owner") as engine, engine.begin() as conn:
        for index, run in enumerate(ordered):
            execute(
                conn,
                "UPDATE execution.runs SET expires_at=now()-make_interval(secs=>:age) "
                "WHERE run_id=:run",
                age=600 - index,
                run=run,
            )


def test_tenant_lifecycle_rehearsal(p10b_cells, monkeypatch):
    foreign, source = (p10b_cells[name] for name in ("foreign", "source"))
    assert foreign.name == "foreign" and foreign.tenant_id != source.tenant_id
    held, uncertain, review, active, eligible, followup = ordered = [str(uuid4()) for _ in range(6)]
    expired, unexpired = [uuid4().hex * 2 for _ in range(2)]
    setup_runs(foreign, ordered, review)
    with foreign.engine("owner") as engine, engine.begin() as conn:
        execute(
            conn,
            "INSERT INTO execution.calls(run_id,call_key,fingerprint,kind,account,status) "
            "VALUES (:run,'p10b-unknown','synthetic','tool','root','uncertain')",
            run=uncertain,
        )
        for key, age in ((expired, -600), (unexpired, 600)):
            execute(
                conn,
                "INSERT INTO execution.web_metric_cache"
                "(cache_key,scope_key,entry,entry_hash,expires_at) "
                "VALUES (:key,:key,'{}'::jsonb,:key,now()+make_interval(secs=>:age))",
                key=key,
                age=age,
            )
    with pytest.raises(ValueError, match="not bound"):
        Lifecycle(source.url("maintenance"), foreign.tenant_id)
    operator = Lifecycle(foreign.url("maintenance"), foreign.tenant_id)
    try:
        operator.retainer.hold(held, active=True, reason="synthetic legal hold")
        original = scopes(foreign, ordered, [expired, unexpired])
        first = operator.preview(limit=2)
        assert not first["runs"] and first["blocked_runs"] == [held, uncertain]
        with foreign.engine("owner") as engine, engine.begin() as conn:
            execute(conn, "SELECT pg_advisory_xact_lock(hashtextextended(:r,9182))", r=active)
            next_page = operator.preview(limit=2, after=first["next_cursor"])
            assert next_page["blocked_runs"] == [review, active] and not next_page["runs"]
        plan = operator.preview(limit=2, after=next_page["next_cursor"], include_cache=True)
        assert [item["run_id"] for item in plan["runs"]] == [eligible, followup]
        assert plan["metric_cache"]["counts"] == {CACHE_TABLE: 1}
        assert scopes(foreign, ordered, [expired, unexpired]) == original

        approved = {"reviewed": True, "confirm_hash": plan["plan_hash"]}
        operator.retainer.hold(followup, active=True, reason="synthetic late legal hold")
        with pytest.raises(AgentFailure, match="hold"):
            operator.apply(plan, **approved)
        assert scopes(foreign, ordered, [expired, unexpired]) == original
        operator.retainer.hold(followup, active=False, reason="synthetic hold lifted")

        real_purge = operator.retainer.purge

        def interrupt(point):
            assert point == "after_checkpoints"
            raise RuntimeError("synthetic transaction interruption")

        def purge(run_id, **kwargs):
            return real_purge(run_id, **kwargs, fault=(interrupt if run_id == followup else None))

        with monkeypatch.context() as fault:
            fault.setattr(operator.retainer, "purge", purge)
            with pytest.raises(ApplyStopped) as stopped:
                operator.apply(plan, **approved)
        assert stopped.value.completed == [eligible]
        partial = scopes(foreign, ordered, [expired, unexpired])
        assert eligible not in partial["runs"] and followup in partial["runs"]
        assert partial["saver"] == [row for row in original["saver"] if row[0] != eligible]
        assert partial["audits"] == original["audits"] + 1
        assert partial["cache"] == original["cache"]

        # Reopening proves no in-process record is needed to resume the approved batch.
        operator.close()
        operator = Lifecycle(foreign.url("maintenance"), foreign.tenant_id)
        resumed = operator.apply(plan, **approved)
        assert resumed["already_purged_runs"] == [eligible]
        assert resumed["purged_runs"] == [followup] and resumed["metric_cache"] == "purged"
        final = scopes(foreign, ordered, [expired, unexpired])
        assert set(final["runs"]) == set(ordered[:4])
        assert {row[0] for row in final["saver"]} == set(ordered[:4])
        assert final["cache"] == [unexpired] and final["audits"] == original["audits"] + 3
        assert (final["customers"], final["evidence"]) == (
            original["customers"],
            original["evidence"],
        )
        repeated = operator.apply(plan, **approved)
        assert repeated["already_purged_runs"] == [eligible, followup]
        assert not repeated["purged_runs"] and repeated["metric_cache"] == "already_purged"
        assert scopes(foreign, ordered, [expired, unexpired]) == final
        with foreign.engine("owner") as engine, engine.connect() as conn:
            assert conn.exec_driver_sql(
                "SELECT NOT has_table_privilege("
                "'datapilot_maintenance','catalog.evidence','DELETE') "
                "AND NOT has_table_privilege('datapilot_maintenance','saas.customers','DELETE')"
            ).scalar_one()
    finally:
        operator.close()
    Path(os.environ["DATAPILOT_P10B_OUTPUT"], "P10B-LIFECYCLE.json").write_text(
        json.dumps(
            {
                "status": "passed",
                "retained_by_hold_review_uncertainty": 3,
                "active_lease_blocked": True,
                "foreign_cell_rejected": True,
                "stale_plan_preflight_denied": True,
                "atomic_saver_failure_rolled_back": True,
                "exact_batch_resumed_and_replayed": True,
                "purged_run_threads": 2,
                "expired_metric_cache_purged": 1,
                "unexpired_metric_cache_preserved": 1,
                "business_and_p3_preserved": True,
                "external_provider_calls": 0,
            },
            indent=2,
        ),
        encoding="utf-8",
    )
