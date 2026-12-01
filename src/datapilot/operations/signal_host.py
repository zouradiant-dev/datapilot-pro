"""Trusted local P13 entry point, using original Web grants and P3 MCP evidence."""

import argparse
import asyncio
import json
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import date
from hashlib import sha256
from pathlib import Path

import sqlalchemy as sa
from pydantic import TypeAdapter, ValidationError

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.datasets.contracts import DatasetBinding, DatasetQueryResult, DatasetScope
from datapilot.db.management import management_url
from datapilot.harness.metric_verification import verify_execution
from datapilot.ingestion.common import digest, read_file
from datapilot.ingestion.contracts import ParseFailure
from datapilot.operations.signals import (
    ALGORITHM,
    PARAMETERS,
    Detection,
    DetectorParams,
    EvidenceLink,
    Held,
    SignalEvent,
    SignalPolicy,
    WindowReference,
    compare,
    windows,
)
from datapilot.persistence.backend import execute, json_value
from datapilot.runtime.mcp_client import metric_session
from datapilot.semantics.contracts import MetricExecution, MetricRequest
from datapilot.web.config import load_policy
from datapilot.web.store import WebStore, dataset_payload


@dataclass(frozen=True)
class Snapshot:
    grant_hash: str
    generation: str
    requests: tuple[MetricRequest, ...]
    detector_params: DetectorParams = field(default_factory=DetectorParams)
    detector_version: int = 0


class SnapshotResolver:
    def __init__(self, settings: Settings, store: WebStore):
        if store.policy.tenant is not None:
            raise ValueError("P13 requires an unbound local host")
        self.settings, self.store = settings, store

    def _grant(self, conn, dataset_id):
        return (
            execute(
                conn,
                "SELECT * FROM execution.web_datasets WHERE owner=:owner AND dataset_id=:dataset "
                "AND enabled ORDER BY version DESC LIMIT 1 FOR SHARE",
                owner=self.store.policy.owner,
                dataset=dataset_id,
            )
            .mappings()
            .one_or_none()
        )

    @asynccontextmanager
    async def resolve(
        self,
        policy: SignalPolicy,
        end: date,
        *,
        params: DetectorParams | None = None,
        detector_version: int = 0,
    ):
        from datapilot.operations.evolution import load_active_signal_params

        with self.store.transaction() as conn:
            grant = self._grant(conn, policy.dataset_id)
            if grant is None:
                raise Held("unavailable", "source_not_authorized")
            payload = dataset_payload(grant)
            if (grant["version"], grant["source_sha256"]) != (
                policy.dataset_version,
                policy.source_sha256,
            ):
                raise Held("unavailable", "source_version_changed")
            metrics = [
                record for record in payload["metrics"] if record["metric_id"] == policy.metric_id
            ]
            if not metrics:
                raise Held("unavailable", "metric_unconfirmed")
            latest = max(metrics, key=lambda record: record["metric_version"])
            if not payload["semantics"]:
                raise Held("unavailable", "semantic_unconfirmed")
            semantic = max(payload["semantics"], key=lambda record: record["semantic_version"])
            if (
                semantic["semantic_version"],
                semantic["definition_sha256"],
                semantic["source_sha256"],
            ) != (latest["semantic_version"], latest["semantic_sha256"], policy.source_sha256):
                raise Held("unavailable", "definition_changed")
            if (
                latest["metric_version"],
                latest["definition_sha256"],
                latest["semantic_version"],
                latest["semantic_sha256"],
            ) != (
                policy.metric_version,
                policy.metric_sha256,
                policy.semantic_version,
                policy.semantic_sha256,
            ):
                raise Held("unavailable", "definition_changed")
            today = conn.exec_driver_sql(
                "SELECT (clock_timestamp() AT TIME ZONE 'UTC')::date"
            ).scalar_one()
            grant_hash, generation = grant["payload_hash"], str(grant["cache_generation"])
            if params is None:
                resolved_version, active_params = load_active_signal_params(
                    conn, self.store.policy.owner
                )
            else:
                resolved_version, active_params = detector_version, params
        requests = tuple(
            MetricRequest(
                goal_id=f"p13_{policy.metric_id}_{window.end_exclusive:%Y%m%d}",
                dataset_id=policy.dataset_id,
                dataset_version=policy.dataset_version,
                semantic_version=policy.semantic_version,
                metric_id=policy.metric_id,
                metric_version=policy.metric_version,
                window=window,
            )
            for window in windows(policy, end, today, params=active_params)
        )
        scope = DatasetScope(
            bindings=[DatasetBinding(dataset_id=policy.dataset_id, version=policy.dataset_version)]
        )
        async with metric_session(self.settings, scope) as tools:
            schema = await tools.schema(policy.dataset_id)
            if schema.model_dump(mode="json") != payload["schema"]:
                raise Held("unavailable", "source_scope_mismatch")
            context = await tools.context(requests[-1])
            if (
                context.source_sha256,
                context.metric_sha256,
                context.semantic_sha256,
            ) != (policy.source_sha256, policy.metric_sha256, policy.semantic_sha256):
                raise Held("unavailable", "definition_mismatch")
            if context.missing or not context.table or not context.entity:
                raise Held("unavailable", "metric_unavailable")
            if (
                context.entity.coverage_start is None
                or context.entity.coverage_end_exclusive is None
                or requests[0].window.start < context.entity.coverage_start
                or requests[-1].window.end_exclusive > context.entity.coverage_end_exclusive
            ):
                raise Held("insufficient", "incomplete_coverage")
            if (
                policy.amount_storage is not None
                and policy.amount_storage != context.entity.amount_storage
            ):
                raise Held("unavailable", "unit_mismatch")
            if not context.table.row_count:
                raise Held("insufficient", "empty_source")
            snapshot = Snapshot(
                grant_hash,
                generation,
                requests,
                detector_params=active_params,
                detector_version=resolved_version,
            )
            with self.store.transaction() as conn:
                self.recheck(conn, policy, snapshot)
            yield snapshot, context, tools

    def recheck(self, conn, policy, snapshot):
        grant = self._grant(conn, policy.dataset_id)
        if grant is None or (
            grant["version"],
            grant["source_sha256"],
            grant["payload_hash"],
            str(grant["cache_generation"]),
        ) != (
            policy.dataset_version,
            policy.source_sha256,
            snapshot.grant_hash,
            snapshot.generation,
        ):
            raise Held("unavailable", "authorization_changed")
        dataset_payload(grant)


async def _verified_window(tools, context, request, link):
    evidence = await tools.evidence(request.dataset_id, link.evidence_id)
    record = await tools.verification(request.dataset_id, link.verification_id)
    if (
        evidence.request != request
        or evidence.context_sha256 != context.context_sha256
        or evidence.metric_sha256 != context.metric_sha256
        or evidence.semantic_sha256 != context.semantic_sha256
        or evidence.source_sha256 != context.source_sha256
        or record.evidence_id != evidence.evidence_id
        or record.request_sha256 != digest(request)
    ):
        raise Held("unavailable", "reference_mismatch")
    if record.verdict == "unavailable":
        if any(item.code == "zero_denominator" for item in evidence.missing):
            raise Held("insufficient", "zero_denominator")
        raise Held("unavailable", "metric_unavailable")
    if record.verdict != "verified" or evidence.value is None or evidence.result is None:
        raise Held("unavailable", "evidence_not_verified")
    if not evidence.query_sql or not evidence.query_sha256 or not evidence.result_sha256:
        raise Held("unavailable", "reference_mismatch")
    proof = await tools.recompute(request)
    reconstructed = MetricExecution(
        request=request,
        context=context,
        candidate_sql=evidence.query_sql,
        primary=DatasetQueryResult(
            dataset_id=request.dataset_id,
            version=request.dataset_version,
            source_sha256=evidence.source_sha256,
            query_sha256=evidence.query_sha256,
            result_sha256=evidence.result_sha256,
            result=evidence.result,
        ),
        proof=proof,
    )
    checked = verify_execution(reconstructed, evidence, evidence)
    if checked.verdict != "verified" or checked.checks != record.checks:
        raise Held("unavailable", "evidence_recheck_failed")
    return evidence.value, WindowReference(
        evidence_id=link.evidence_id,
        verification_id=link.verification_id,
        window=request.window,
        evidence_sha256=digest(evidence),
        verification_sha256=digest(record),
    )


def build_signal(owner, policy, snapshot, comparison, references, *, window_values=None):
    identity = {
        field: getattr(policy, field)
        for field in (
            "dataset_id",
            "dataset_version",
            "source_sha256",
            "metric_id",
            "metric_version",
            "metric_sha256",
            "semantic_version",
            "semantic_sha256",
        )
    }
    key = digest(
        {
            **identity,
            "owner": owner,
            "end": snapshot.requests[-1].window.end_exclusive.isoformat(),
            "detector": ALGORITHM,
            "parameters": PARAMETERS,
        }
    )
    return SignalEvent(
        **identity,
        signal_id=key,
        detector_version=snapshot.detector_version,
        policy_id=policy.policy_id,
        approval_sha256=digest(policy),
        watermark=policy.watermark,
        direction="increase" if not comparison.delta.startswith("-") else "decrease",
        severity=comparison.severity,
        comparison=comparison,
        references=references,
        window_values=window_values,
    )


def _record(resolver, conn, policy, snapshot, comparison, references, *, window_values=None):
    owner = resolver.store.policy.owner
    event = build_signal(
        owner, policy, snapshot, comparison, references, window_values=window_values
    )
    key = event.signal_id
    body = event.model_dump(mode="json")
    inserted = execute(
        conn,
        "INSERT INTO execution.p13_signal_events (owner,signal_id,body,body_sha256) "
        "VALUES (:owner,:key,CAST(:body AS jsonb),:sha) ON CONFLICT DO NOTHING RETURNING signal_id",
        owner=owner,
        key=key,
        body=json_value(body),
        sha=digest(body),
    ).scalar_one_or_none()
    if inserted is None:
        return Detection(status="duplicate", signal_id=key)
    return Detection(status="signal", event=event, signal_id=key)


async def detect(resolver, policy, end, links):
    try:
        async with resolver.resolve(policy, end) as (snapshot, context, tools):
            if len(links) != 4 or len({link.evidence_id for link in links}) != 4:
                raise Held("insufficient", "missing_window")
            pairs = [
                await _verified_window(tools, context, request, link)
                for request, link in zip(snapshot.requests, links, strict=True)
            ]
        values, references = zip(*pairs, strict=True)
        comparison = compare(policy.metric_id, list(values), params=snapshot.detector_params)
        win_vals = [
            str(v.numerator) if policy.metric_id == "subscription_churn" else str(v.value)
            for v in values
        ]
        with resolver.store.transaction() as conn:
            resolver.recheck(conn, policy, snapshot)
            if comparison.severity is None:
                return Detection(status="normal", comparison=comparison)
            return _record(
                resolver,
                conn,
                policy,
                snapshot,
                comparison,
                list(references),
                window_values=win_vals,
            )
    except Held as exc:
        return Detection(status=exc.status, reason=exc.reason)
    except AgentFailure as exc:
        reason = {
            "WEB_FORBIDDEN": "source_not_authorized",
            "DATASET_NOT_AUTHORIZED": "source_not_authorized",
            "REFERENCE_NOT_FOUND": "reference_not_found",
            "METRIC_NOT_CONFIRMED": "metric_unconfirmed",
            "SEMANTIC_NOT_CONFIRMED": "semantic_unconfirmed",
        }.get(exc.error.code, "verification_unavailable")
        return Detection(status="unavailable", reason=reason)
    except (ValidationError, sa.exc.SQLAlchemyError):
        return Detection(status="unavailable", reason="verification_unavailable")


async def _run(args, policy, resolver):
    end = date.fromisoformat(args.end)
    if args.command == "prepare":
        async with resolver.resolve(policy, end) as (snapshot, _, _):
            return [request.model_dump(mode="json") for request in snapshot.requests]
    links = TypeAdapter(list[EvidenceLink]).validate_json(read_file(args.references, 8192))
    return (await detect(resolver, policy, end, links)).model_dump(mode="json", exclude_none=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--policy", type=Path, required=True)
    parser.add_argument("--approved-sha256", required=True)
    parser.add_argument("--host-file", type=Path)
    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("prepare").add_argument("--end", required=True)
    scan = sub.add_parser("scan")
    scan.add_argument("--end", required=True)
    scan.add_argument("--references", type=Path, required=True)
    args = parser.parse_args()
    try:
        if args.policy.is_symlink():
            raise ValueError("Use a trusted local policy file")
        body = read_file(args.policy, 32768)
        if sha256(body).hexdigest() != args.approved_sha256:
            raise ValueError("Policy hash differs from the reviewed file")
        policy = SignalPolicy.model_validate_json(body)
        host = load_policy(args.host_file)
        if host.tenant is not None:
            raise ValueError("Use a local single-user host")
        store = WebStore(management_url("web"), host)
        try:
            resolver = SnapshotResolver(Settings(llm_mode="fake", api_key=None), store)
            output = asyncio.run(_run(args, policy, resolver))
        finally:
            store.close()
    except Held as exc:
        output = {"status": exc.status, "reason": exc.reason}
    except (AgentFailure, ParseFailure, ValueError, OSError, sa.exc.SQLAlchemyError):
        output = {"status": "unavailable", "reason": "host_setup_or_verification_unavailable"}
    print(json.dumps(output, ensure_ascii=False))


if __name__ == "__main__":
    main()
