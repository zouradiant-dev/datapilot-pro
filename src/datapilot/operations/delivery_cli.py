"""Trusted local P15 switch, publication, worker and reconciliation inspection."""

import argparse
import json
from hashlib import sha256
from pathlib import Path
from uuid import UUID

from sqlalchemy.exc import SQLAlchemyError

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.db.management import management_url
from datapilot.ingestion.common import read_file
from datapilot.ingestion.contracts import ParseFailure
from datapilot.operations.delivery import Delivery
from datapilot.operations.investigation import InvestigationHost, InvestigationPolicy
from datapilot.operations.signals import Held
from datapilot.persistence.session import run_async
from datapilot.web.config import load_policy
from datapilot.web.store import WebStore


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--host-file", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    for command in ("enable", "stop", "work-once"):
        sub.add_parser(command)
    sub.add_parser("status").add_argument("delivery_id", type=UUID)
    enqueue = sub.add_parser("enqueue")
    enqueue.add_argument("signal_id")
    enqueue.add_argument("--policy", type=Path, required=True)
    enqueue.add_argument("--approved-sha256", required=True)
    args = parser.parse_args()
    try:
        settings = Settings(llm_mode="fake", api_key=None)
        store = WebStore(management_url("web"), load_policy(args.host_file))
        try:
            delivery = Delivery(store, settings)
            if args.command == "enqueue":
                body = read_file(args.policy, 32768)
                if args.policy.is_symlink() or sha256(body).hexdigest() != args.approved_sha256:
                    raise ValueError("Unapproved local investigation policy")
                policy = InvestigationPolicy.model_validate_json(body)
                host = InvestigationHost(settings, store, policy)
                result = run_async(host.publish_existing(args.signal_id, delivery.admit))
            elif args.command in {"enable", "stop"}:
                result = delivery.switch(args.command == "enable")
            elif args.command == "status":
                result = delivery.status(args.delivery_id)
            else:
                result = delivery.work_once()
        finally:
            store.close()
    except AgentFailure as exc:
        result = {"status": "blocked", "reason": exc.error.code}
    except Held as exc:
        result = {"status": "stale", "reason": exc.reason}
    except (OSError, ValueError, SQLAlchemyError, ParseFailure):
        result = {"status": "blocked", "reason": "P15_HOST_UNAVAILABLE"}
    print(json.dumps(result, ensure_ascii=False))


if __name__ == "__main__":
    main()
