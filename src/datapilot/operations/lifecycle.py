"""Tenant-scoped scheduled previews and reviewed retention of existing Run threads."""

import argparse
import json
import os
import re
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path
from typing import Annotated, Literal
from uuid import UUID

from pydantic import AfterValidator, Field, field_validator, model_validator
from sqlalchemy.engine import make_url

from datapilot.contracts import AgentFailure, Contract
from datapilot.db.tenant_cell import assert_cell, assert_cell_connection
from datapilot.ingestion.common import digest
from datapilot.persistence.backend import execute
from datapilot.persistence.retention import CHECKPOINTS, EXECUTION, Retainer

VERSION = "p10b-retention-v1"
MAX_RUNS = 64
PLAN_BYTES = 128 * 1024
LEASE_SEED = 6180
RUN_TABLES = {f"execution.{name}" for name in EXECUTION} | {
    f"checkpoints.{name}" for name in CHECKPOINTS
}
CACHE_TABLE = "execution.web_metric_cache"
CACHE_SCOPE = "expired_metric_cache"
EXPECTED_BLOCKS = frozenset(
    {
        "A runtime or dispatch lease is active",
        "Run is missing or has not expired",
        "Web retention is unexpired or a host command is pending",
        "An explicit retention hold exists",
        "An external outcome needs reconciliation",
        "Budget reservations are outstanding",
        "Active, paused or awaiting-review checkpoint",
        "Only a verified terminal graph state can be purged",
        "Another run still references an artifact",
    }
)


def canonical_uuid(value):
    parsed = UUID(value)
    if str(parsed) != value or parsed.int == 0:
        raise ValueError("Use a canonical nonzero UUID")
    return value


UUIDText = Annotated[str, Field(max_length=36), AfterValidator(canonical_uuid)]
SHA = Annotated[str, Field(pattern=r"^[0-9a-f]{64}$")]
Count = Annotated[int, Field(ge=0)]


class Cursor(Contract):
    expires_at: str = Field(max_length=40)
    run_id: UUIDText

    @field_validator("expires_at")
    @classmethod
    def absolute_time(cls, value):
        instant = datetime.fromisoformat(value)
        if instant.tzinfo is None or instant.isoformat() != value:
            raise ValueError("Use a canonical timestamp with an explicit offset")
        return value


class RunPlan(Contract):
    run_id: UUIDText
    plan_hash: SHA
    counts: dict[str, Count]

    @field_validator("counts")
    @classmethod
    def exact_tables(cls, counts):
        if counts.keys() != RUN_TABLES:
            raise ValueError("Unexpected Run retention tables")
        return counts


class CachePlan(Contract):
    plan_hash: SHA
    counts: dict[str, Count]

    @field_validator("counts")
    @classmethod
    def exact_table(cls, counts):
        if counts.keys() != {CACHE_TABLE} or not 1 <= counts[CACHE_TABLE] <= 256:
            raise ValueError("Unexpected metric-cache retention scope")
        return counts


class Preview(Contract):
    version: Literal["p10b-retention-v1"]
    tenant_id: UUIDText
    cell_sha256: SHA
    runs: list[RunPlan] = Field(max_length=MAX_RUNS)
    blocked_runs: list[UUIDText] = Field(max_length=MAX_RUNS)
    next_cursor: Cursor | None
    metric_cache: CachePlan | None
    plan_hash: SHA

    @model_validator(mode="after")
    def exact_preview(self):
        ids = [item.run_id for item in self.runs] + self.blocked_runs
        if len(ids) > MAX_RUNS or len(set(ids)) != len(ids):
            raise ValueError("Duplicate or oversized retention preview")
        if digest(self.model_dump(mode="json", exclude={"plan_hash"})) != self.plan_hash:
            raise ValueError("Retention preview hash does not match its contents")
        return self


class ApplyStopped(AgentFailure):
    def __init__(self, completed):
        super().__init__("LIFECYCLE_STOPPED", "Retention stopped. Reconcile the exact batch.")
        self.completed = completed


def reject():
    raise AgentFailure("LIFECYCLE_REVIEW_REQUIRED", "Review the exact current tenant plan")


class Lifecycle:
    """Discovery and approval wrapper. All writes use the original Retainer."""

    def __init__(self, url, tenant_id):
        target = make_url(url)
        self.tenant_id = canonical_uuid(tenant_id)
        root_cert = target.query.get("sslrootcert")
        if (
            target.drivername != "postgresql+psycopg"
            or target.username != "datapilot_maintenance"
            or not (target.host and target.database)
            or not re.fullmatch(r"[A-Za-z0-9.-]+|[0-9A-Fa-f:]+", target.host)
            or target.query.keys() - {"sslmode", "sslrootcert", "sslcert", "sslkey"}
            or target.query.get("sslmode") != "verify-full"
            or not isinstance(root_cert, str)
            or not root_cert
        ):
            raise ValueError("Use a single tenant-cell maintenance endpoint with verified TLS")
        self._endpoint = [target.host, target.port or 5432, target.database]
        assert_cell(url, self.tenant_id)
        self.retainer = Retainer(url, tenant_id=self.tenant_id)

    def close(self):
        self.retainer.close()

    def _cell_pin(self, conn):
        server = execute(
            conn,
            "SELECT current_database(),oid,inet_server_addr()::text,inet_server_port(), "
            "(SELECT ssl FROM pg_catalog.pg_stat_ssl WHERE pid=pg_backend_pid()) "
            "FROM pg_catalog.pg_database WHERE datname=current_database()",
        ).one()
        if server[-1] is not True:
            raise ValueError("Maintenance connection did not negotiate TLS")
        return digest(
            {"tenant": self.tenant_id, "endpoint": self._endpoint, "server": list(server)}
        )

    def _scan(self, limit, after):
        with self.retainer._transaction() as conn:
            position = (
                {"at": datetime.fromisoformat(after.expires_at), "run": after.run_id}
                if after
                else {}
            )
            suffix = "AND (expires_at,run_id)>(:at,:run) " if after else ""
            rows = execute(
                conn,
                "SELECT run_id,expires_at FROM execution.runs WHERE expires_at<=clock_timestamp() "
                f"{suffix}ORDER BY expires_at,run_id LIMIT :limit",
                limit=limit + 1,
                **position,
            ).all()
            return self._cell_pin(conn), rows

    def preview(self, *, limit=32, after=None, include_cache=False):
        if type(limit) is not int or not 1 <= limit <= MAX_RUNS:
            raise ValueError("Choose a retention page size between 1 and 64")
        after = Cursor.model_validate(after) if after is not None else None
        cell_pin, rows = self._scan(limit, after)
        runs, blocked = [], []
        for run_id, _ in rows[:limit]:
            try:
                item = self.retainer.plan(run_id)
            except AgentFailure as exc:
                if (
                    exc.error.code != "RETENTION_BLOCKED"
                    or exc.error.message not in EXPECTED_BLOCKS
                ):
                    raise
                blocked.append(run_id)
            else:
                runs.append({key: item[key] for key in ("run_id", "plan_hash", "counts")})
        cursor = (
            {"run_id": rows[limit - 1][0], "expires_at": rows[limit - 1][1].isoformat()}
            if len(rows) > limit
            else None
        )
        cache = None
        if include_cache:
            found = self.retainer.cache_retention()
            if found["counts"][CACHE_TABLE]:
                cache = {key: found[key] for key in ("plan_hash", "counts")}
        payload = {
            "version": VERSION,
            "tenant_id": self.tenant_id,
            "cell_sha256": cell_pin,
            "runs": runs,
            "blocked_runs": blocked,
            "next_cursor": cursor,
            "metric_cache": cache,
        }
        return Preview.model_validate({**payload, "plan_hash": digest(payload)}).model_dump()

    @contextmanager
    def _lease(self):
        with self.retainer.engine.connect().execution_options(isolation_level="AUTOCOMMIT") as conn:
            try:
                conn.exec_driver_sql("SET statement_timeout = '15s'")
                assert_cell_connection(conn, self.tenant_id)
                if not execute(
                    conn,
                    "SELECT pg_try_advisory_lock(hashtextextended(:tenant,:seed))",
                    tenant=self.tenant_id,
                    seed=LEASE_SEED,
                ).scalar_one():
                    raise AgentFailure(
                        "LIFECYCLE_BUSY", "Another scheduled maintenance batch is active"
                    )
                yield self._cell_pin(conn)
            finally:
                # Close the physical session so even an uncertain lock acquisition cannot
                # leak a session advisory lock back into the pool.
                conn.invalidate()

    def _receipt(self, conn, scope, item):
        rows = (
            execute(
                conn,
                "SELECT counts FROM execution.retention_audit "
                "WHERE run_id_hash=:scope AND plan_hash=:pin",
                scope=scope,
                pin=item.plan_hash,
            )
            .scalars()
            .all()
        )
        if rows and rows != [item.counts]:
            reject()
        return bool(rows)

    def _run_pending(self, item):
        with self.retainer._transaction() as conn:
            receipt = self._receipt(conn, digest({"run_id": item.run_id}), item)
            exists = (
                execute(
                    conn, "SELECT 1 FROM execution.runs WHERE run_id=:run", run=item.run_id
                ).first()
                is not None
            )
        if receipt and not exists:
            return False
        if receipt or not exists:
            reject()
        actual = self.retainer.plan(item.run_id)
        if actual["plan_hash"] != item.plan_hash or actual["counts"] != item.counts:
            reject()
        return True

    def _cache_pending(self, item):
        if item is None:
            return False
        with self.retainer._transaction() as conn:
            receipt = self._receipt(conn, digest({"scope": CACHE_SCOPE}), item)
        actual = self.retainer.cache_retention()
        same = actual["plan_hash"] == item.plan_hash and actual["counts"] == item.counts
        if same == receipt:
            reject()
        return same

    def apply(self, plan, *, reviewed=False, confirm_hash=None):
        # Validate a fresh model from plain data to reject nested changes and unknown fields.
        if type(plan) is not dict:
            reject()
        preview = Preview.model_validate_json(json.dumps(plan, allow_nan=False))
        if (
            reviewed is not True
            or confirm_hash != preview.plan_hash
            or self.tenant_id != preview.tenant_id
        ):
            reject()
        with self._lease() as cell_pin:
            if cell_pin != preview.cell_sha256:
                reject()
            pending = [(item, self._run_pending(item)) for item in preview.runs]
            cache = self._cache_pending(preview.metric_cache)
            done = []
            try:
                for item, execute_item in pending:
                    if execute_item:
                        self.retainer.purge(item.run_id, reviewed=True, confirm_hash=item.plan_hash)
                        done.append(item.run_id)
                if cache:
                    self.retainer.cache_retention(
                        apply=True, reviewed=True, confirm_hash=preview.metric_cache.plan_hash
                    )
            except Exception as exc:
                raise ApplyStopped(done) from exc
            return {
                "status": "completed",
                "plan_hash": preview.plan_hash,
                "purged_runs": done,
                "already_purged_runs": [item.run_id for item, needed in pending if not needed],
                "metric_cache": (
                    "purged" if cache else "already_purged" if preview.metric_cache else "omitted"
                ),
            }


def read_plan(path):
    if path.is_symlink() or not path.is_file():
        raise ValueError("Read a regular private retention preview file")
    with path.open("rb") as stream:
        data = stream.read(PLAN_BYTES + 1)
    if len(data) > PLAN_BYTES:
        raise ValueError("Retention preview exceeds the private input bound")
    return Preview.model_validate_json(data)


def main():
    parser = argparse.ArgumentParser(description="Tenant retention under a maintenance identity")
    parser.add_argument("--tenant-id", required=True)
    commands = parser.add_subparsers(dest="action", required=True)
    preview = commands.add_parser("preview")
    preview.add_argument("--limit", type=int, default=32)
    preview.add_argument("--after-plan", type=Path)
    preview.add_argument("--include-cache", action="store_true")
    apply = commands.add_parser("apply")
    apply.add_argument("--plan", type=Path, required=True)
    apply.add_argument("--reviewed", action="store_true", required=True)
    apply.add_argument("--confirm-hash", required=True)
    args = parser.parse_args()
    try:
        url = os.environ["DATAPILOT_MAINTENANCE_DATABASE_URL"]
        lifecycle = Lifecycle(url, args.tenant_id)
        try:
            if args.action == "preview":
                after = None
                if args.after_plan:
                    previous = read_plan(args.after_plan)
                    with lifecycle.retainer._transaction() as conn:
                        if (
                            previous.tenant_id != lifecycle.tenant_id
                            or previous.cell_sha256 != lifecycle._cell_pin(conn)
                            or previous.next_cursor is None
                        ):
                            reject()
                    after = previous.next_cursor
                result = lifecycle.preview(
                    limit=args.limit, after=after, include_cache=args.include_cache
                )
            else:
                result = lifecycle.apply(
                    read_plan(args.plan).model_dump(),
                    reviewed=args.reviewed,
                    confirm_hash=args.confirm_hash,
                )
        finally:
            lifecycle.close()
    except ApplyStopped as exc:
        print(json.dumps({"status": "stopped", "confirmed_run_ids": exc.completed}))
        return 2
    except Exception:
        print(json.dumps({"status": "blocked", "code": "LIFECYCLE_REVIEW_OR_CONFIGURATION"}))
        return 2
    print(json.dumps(result, sort_keys=True))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
