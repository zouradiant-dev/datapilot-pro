"""Current-candidate multi-policy P12 clock and worker-loss controls."""

from concurrent.futures import ThreadPoolExecutor
from threading import Barrier

import pytest
from test_p12_monitoring_postgres import cell as cell
from test_p12_monitoring_postgres import claim, event, finish, history, set_policy
from test_p12_monitoring_postgres import monitor as monitor
from test_p12_monitoring_postgres import (
    test_database_clock_and_bounded_concurrent_catch_up as check_bounded_catch_up,
)
from test_p12_monitoring_postgres import (
    test_policy_cancellation_version_revocation_and_global_stop as check_old_policy_fenced,
)
from test_p12_monitoring_postgres import (
    test_process_exit_before_claim_before_commit_and_after_commit as check_worker_process_loss,
)

pytestmark = pytest.mark.integration


def test_bounded_catch_up(monitor, monkeypatch):
    check_bounded_catch_up(monitor, monkeypatch)


def test_old_policy_fenced(monitor):
    check_old_policy_fenced(monitor)


def test_worker_process_loss(monitor):
    check_worker_process_loss(monitor)


def test_three_policies_share_real_capacity(monitor):
    policies = [f"p16_contention_{i}" for i in range(3)]
    submitted = {}
    for policy in policies:
        set_policy(monitor, policy)
        submitted[event(monitor, policy, "compete")["run_id"]] = policy
    barrier = Barrier(3, timeout=10)

    def work():
        barrier.wait()
        return claim(monitor)

    with ThreadPoolExecutor(max_workers=3) as pool:
        jobs = [pool.submit(work) for _ in policies]
        leased = [row for job in jobs if (row := job.result(timeout=15))]
    assert len(leased) == 2 and len({row["run_id"] for row in leased}) == 2
    assert claim(monitor) is None
    assert all(finish(monitor, row) for row in leased)
    remaining = claim(monitor)
    assert remaining["run_id"] in submitted.keys() - {row["run_id"] for row in leased}
    assert finish(monitor, remaining)
    assert all(history(monitor, policy)[0]["state"] == "completed" for policy in policies)
