from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from uuid import UUID

import pytest
from pydantic import ValidationError

from datapilot.contracts import AgentFailure
from datapilot.operations.lifecycle import CACHE_TABLE, RUN_TABLES, ApplyStopped, Lifecycle

RUNS = [str(UUID(int=i)) for i in range(1, 5)]
TENANT = str(UUID(int=10))
CELL = "a" * 64


class LocalFixture(Lifecycle):
    def __init__(self):
        self.tenant_id = TENANT
        self.retainer = self
        self.now = datetime.now(UTC)
        self.runs = {run: i for i, run in enumerate(RUNS)}
        self.block = {}
        self.removed = []
        self.expired_cache = True
        self.failure_at = None

    def _scan(self, limit, after):
        start = self.runs[after.run_id] + 1 if after else 0
        return CELL, [(run, self.now + timedelta(seconds=i)) for i, run in enumerate(RUNS)][
            start : start + limit + 1
        ]

    def plan(self, run):
        if run in self.block:
            raise AgentFailure("RETENTION_BLOCKED", self.block[run])
        return {
            "run_id": run,
            "eligible": True,
            "plan_hash": f"{self.runs[run]:064x}",
            "counts": dict.fromkeys(RUN_TABLES, 1),
        }

    def cache_retention(self, *, apply=False, reviewed=False, confirm_hash=None):
        if apply:
            assert reviewed is True and confirm_hash == "b" * 64
            self.expired_cache = False
        return {
            "plan_hash": "b" * 64 if self.expired_cache else "c" * 64,
            "counts": {CACHE_TABLE: int(self.expired_cache)},
        }

    def purge(self, run, *, reviewed=False, confirm_hash=None):
        assert reviewed is True and confirm_hash == self.plan(run)["plan_hash"]
        if run == self.failure_at:
            raise RuntimeError("synthetic transaction interrupted")
        self.removed.append(run)

    @contextmanager
    def _lease(self):
        yield CELL

    def _run_pending(self, item):
        return item.run_id not in self.removed and self.plan(item.run_id)["eligible"]

    def _cache_pending(self, item):
        return item is not None and self.expired_cache


@pytest.mark.parametrize(
    "query",
    (
        "",
        "?sslmode=require&sslrootcert=/operator/ca.pem",
        "?sslmode=verify-full",
        "?sslmode=verify-full&sslrootcert=/operator/ca.pem&host=other",
    ),
)
def test_unverified_or_ambiguous_maintenance_endpoint_rejected(query):
    with pytest.raises(ValueError, match="maintenance endpoint with verified TLS"):
        Lifecycle("postgresql+psycopg://datapilot_maintenance@local.invalid/db" + query, TENANT)


def test_preview_bounds_and_pages_past_expected_ineligible_runs():
    lifecycle = LocalFixture()
    lifecycle.block[RUNS[0]] = "An explicit retention hold exists"
    first = lifecycle.preview(limit=1)
    assert not first["runs"] and first["blocked_runs"] == RUNS[:1]
    assert first["next_cursor"]["run_id"] == RUNS[0]
    assert first["metric_cache"] is None
    second = lifecycle.preview(limit=3, after=first["next_cursor"], include_cache=True)
    assert [item["run_id"] for item in second["runs"]] == RUNS[1:]
    assert second["next_cursor"] is None and second["metric_cache"]["counts"][CACHE_TABLE] == 1
    assert not lifecycle.removed and lifecycle.expired_cache
    for limit in (0, 65, True):
        with pytest.raises(ValueError, match="page size"):
            lifecycle.preview(limit=limit)


def test_unexpected_integrity_block_stops_preview():
    lifecycle = LocalFixture()
    lifecycle.block[RUNS[1]] = "Budget ledger integrity is inconsistent"
    with pytest.raises(AgentFailure, match="ledger integrity"):
        lifecycle.preview()
    assert not lifecycle.removed


def test_review_scope_and_preflight_guard_all_writes():
    lifecycle = LocalFixture()
    plan = lifecycle.preview(include_cache=True)
    with pytest.raises(AgentFailure, match="exact current tenant plan"):
        lifecycle.apply(plan, confirm_hash=plan["plan_hash"])
    with pytest.raises(AgentFailure, match="exact current tenant plan"):
        lifecycle.apply(plan, reviewed=True, confirm_hash="1" * 64)
    plan["runs"][0]["counts"]["execution.calls"] = 999
    with pytest.raises(ValidationError, match="preview hash"):
        lifecycle.apply(plan, reviewed=True, confirm_hash=plan["plan_hash"])
    clean = lifecycle.preview(include_cache=True)
    lifecycle.block[RUNS[1]] = "An explicit retention hold exists"
    with pytest.raises(AgentFailure, match="hold"):
        lifecycle.apply(clean, reviewed=True, confirm_hash=clean["plan_hash"])
    assert not lifecycle.removed and lifecycle.expired_cache


def test_interrupted_apply_reports_progress_then_replays_remaining_items_only():
    lifecycle = LocalFixture()
    plan = lifecycle.preview(include_cache=True)
    approved = {"reviewed": True, "confirm_hash": plan["plan_hash"]}
    lifecycle.failure_at = RUNS[1]
    with pytest.raises(ApplyStopped) as stopped:
        lifecycle.apply(plan, **approved)
    assert stopped.value.completed == RUNS[:1]
    assert lifecycle.removed == RUNS[:1] and lifecycle.expired_cache
    lifecycle.failure_at = None
    resumed = lifecycle.apply(plan, **approved)
    assert resumed["already_purged_runs"] == RUNS[:1]
    assert resumed["purged_runs"] == RUNS[1:]
    assert resumed["metric_cache"] == "purged"
    again = lifecycle.apply(plan, **approved)
    assert not again["purged_runs"] and again["already_purged_runs"] == RUNS
    assert again["metric_cache"] == "already_purged" and lifecycle.removed == RUNS
