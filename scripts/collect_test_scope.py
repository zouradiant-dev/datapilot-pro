"""Collect the exact public CI scope instead of maintaining stale test counts."""

import argparse
import hashlib
import json
import sys
from pathlib import Path

import pytest

DEDICATED_LANES = ("p10a", "p10b", "p16")


class Scope:
    def pytest_collection_finish(self, session):
        items = session.items
        ids = [item.nodeid for item in items]
        if len(set(ids)) != len(ids):
            raise ValueError("CI collection contains duplicate test identities")
        lanes = {lane: [] for lane in ("nonintegration", "pg", *DEDICATED_LANES, "live")}
        live_only = 0
        for item in items:
            pg = item.get_closest_marker("integration") is not None
            live = item.get_closest_marker("live") is not None
            dedicated = [lane for lane in DEDICATED_LANES if item.get_closest_marker(lane)]
            if dedicated and (len(dedicated) != 1 or not pg or live):
                raise ValueError(
                    "Dedicated rehearsals require exactly one dedicated marker and no Live"
                )
            lane = "pg" if pg else "nonintegration"
            if dedicated:
                lane = dedicated[0]
            elif live:
                lane = "live"
            lanes[lane].append(item.nodeid)
            live_only += int(live and not pg)
        self.result = {
            "scope": "standard-ci",
            "full_ci": False,
            "planned_tests": len(items),
            "planned_ci_tests": len(lanes["pg"]) + len(lanes["nonintegration"]),
            "planned_pg_tests": len(lanes["pg"]),
            "planned_nonintegration_tests": len(lanes["nonintegration"]),
            **{f"planned_{lane}_tests": len(lanes[lane]) for lane in DEDICATED_LANES},
            "planned_live_tests": len(lanes["live"]),
            "planned_live_only_tests": live_only,
            "nodeids_sha256": hashlib.sha256("\n".join(ids).encode()).hexdigest(),
            "lane_nodeids_sha256": {
                lane: hashlib.sha256("\n".join(nodes).encode()).hexdigest()
                for lane, nodes in lanes.items()
            },
            "ci_result": "NOT_RUN",
        }


def main():
    sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args()
    scope = Scope()
    result = pytest.main(["--collect-only", "-q", "-p", "no:cacheprovider"], plugins=[scope])
    if result:
        raise SystemExit(result)
    args.output.write_text(json.dumps(scope.result, indent=2) + "\n", encoding="utf-8")


if __name__ == "__main__":
    main()
