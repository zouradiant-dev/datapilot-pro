"""Same PostgreSQL cell is restarted by the isolated outer harness."""

import json
import os
import time
from pathlib import Path

import pytest
from test_p12_monitoring_postgres import cell as cell
from test_p12_monitoring_postgres import claim, event, finish, history, set_policy
from test_p12_monitoring_postgres import monitor as monitor

from datapilot.operations.monitoring import call

pytestmark = [
    pytest.mark.integration,
    pytest.mark.p16,
    pytest.mark.skipif(
        os.getenv("DATAPILOT_P16_REHEARSAL") != "restart",
        reason="Run the P16 restart suite with the isolated native gate",
    ),
]


def test_restart_preserves_pending_run_and_fences_old_worker(monitor):
    out = Path(os.environ["DATAPILOT_P16_RESTART"])
    set_policy(monitor, "p16_pg_restart")
    run_id = event(monitor, "p16_pg_restart", "one-window")["run_id"]
    old = claim(monitor)
    assert old["run_id"] == run_id and old["fence"] == 1
    before = call(monitor.owner, "SELECT pg_postmaster_start_time()")
    (out / "RESTART-READY.json").write_text(json.dumps({"run_id": run_id}), encoding="utf-8")
    for _ in range(180):
        if (out / "RESTART-DONE.json").is_file():
            break
        time.sleep(0.5)
    else:
        pytest.fail("Outer harness did not finish the PostgreSQL restart")
    after = call(monitor.owner, "SELECT pg_postmaster_start_time()")
    assert after > before
    row = history(monitor, "p16_pg_restart")[0]
    assert row["run_id"] == run_id and row["state"] == "leased"
    assert event(monitor, "p16_pg_restart", "one-window") == {
        "status": "duplicate",
        "run_id": run_id,
    }
    remaining = call(
        monitor.owner,
        "SELECT extract(epoch FROM CAST(:expiry AS timestamptz)-clock_timestamp())",
        expiry=old["lease_until"],
    )
    if remaining > 0:
        time.sleep(float(remaining) + 0.06)
    assert not finish(monitor, old)
    fresh = claim(monitor)
    assert fresh["run_id"] == run_id and fresh["fence"] == 2
    assert not finish(monitor, old) and finish(monitor, fresh)
    assert history(monitor, "p16_pg_restart")[0]["state"] == "completed"
    result = {
        "run_id": run_id,
        "postmaster_changed": True,
        "final_fence": 2,
        "old_lease_denied": True,
        "duplicate_trigger_denied": True,
    }
    (out / "PG-RESTART.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
