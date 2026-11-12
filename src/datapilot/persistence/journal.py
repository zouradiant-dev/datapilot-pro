"""Domain external-call boundaries, not a graph replay engine. Unknown means stop."""

import json

from langchain_core.messages import messages_from_dict, messages_to_dict

from datapilot.contracts import AgentFailure
from datapilot.ingestion.common import digest
from datapilot.llm.routing import RouteRequest, verify_response_model
from datapilot.orchestration.budget import BudgetLedger
from datapilot.orchestration.contracts import EvidenceRef
from datapilot.persistence.backend import execute, json_value


class Journal:
    def __init__(self, backend, ledger, store, *, routing=None):
        self.backend, self.ledger, self.store = backend, ledger, store
        self.routing = routing

    def model_identity(self, account, messages, tools):
        fingerprint = digest({"messages": messages_to_dict(messages), "tools": tools})
        return "model:" + account + ":" + fingerprint, fingerprint

    def require_known_execution(self, conn):
        if execute(
            conn,
            "SELECT 1 FROM execution.calls WHERE run_id=:run AND status='uncertain' LIMIT 1",
            run=self.backend.run_id,
        ).first():
            raise AgentFailure("RECOVERY_UNCERTAIN", "Unconfirmed execution blocks new requests")

    def can_plan_without_model(self):
        self.backend.assert_lease()
        with self.backend.transaction() as conn:
            return not execute(
                conn,
                "SELECT 1 FROM execution.calls WHERE run_id=:run "
                "AND (kind='model' OR status IN ('issued','uncertain')) LIMIT 1",
                run=self.backend.run_id,
            ).first()

    def cached_model(self, account, messages, tools):
        key, _ = self.model_identity(account, messages, tools)
        with self.backend.transaction() as conn:
            self.require_known_execution(conn)
            row = self._row(conn, key)
            if row and row["status"] == "complete":
                return self._restore_model(row)
            if row and row["status"] == "rejected":
                retry = self._row(conn, key + ":retry:2")
                if retry:
                    self.validate_attempt_chain(retry, {key: row})
                    if retry["status"] == "complete":
                        return self._restore_model(retry)
                    if retry["status"] != "rejected":
                        raise AgentFailure("RECOVERY_UNCERTAIN", "Replacement result is uncertain")
                raise AgentFailure("MODEL_ROUTE_REJECTED", "Original request ended in rejection")
            if row and self.routing and self.routing.failover:
                raise AgentFailure("RECOVERY_UNCERTAIN", "Original model result is uncertain")
        return None

    def _restore_model(self, row):
        try:
            response = messages_from_dict([row["payload"]])[0]
            if response.type != "ai":
                raise ValueError("Recorded response is not an assistant message")
        except (ValueError, TypeError, KeyError, IndexError) as exc:
            raise AgentFailure(
                "RECOVERY_CORRUPT", "Recorded model response cannot be safely decoded"
            ) from exc
        if self.routing is not None:
            verify_response_model(response, row["model_route"]["model"])
        return response

    def validate_model_route(self, row):
        route = row.get("model_route")
        route_hash = row.get("model_route_sha256")
        expected = row["kind"] == "model" and self.routing is not None
        if not expected and route is None and route_hash is None:
            return
        try:
            if not expected or not isinstance(route, dict) or digest(route) != route_hash:
                raise ValueError("Model route hash differs")
            key = row["call_key"]
            logical = key.removesuffix(":retry:2") if route.get("attempt_number") == 2 else key
            profile, bound = self.routing.decision(
                RouteRequest.model_validate(route["request"]),
                self.backend.run_id,
                logical,
                bypassed=route.get("bypassed"),
                prior_rejection=route.get("prior_rejection"),
            )
            if digest(bound) != route_hash or (logical != key) != (
                route.get("attempt_number") == 2
            ):
                raise ValueError("Model route identity differs")
            if row.get("status") == "rejected" and (
                self.routing.failover is None
                or profile.rejection is None
                or not profile.rejection.verifies(row["payload"], route["attempt_id"])
                or row["usage"] != {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
            ):
                raise ValueError("Unverified rejection receipt")
        except (ValueError, KeyError, TypeError, AgentFailure):
            raise AgentFailure("RECOVERY_CORRUPT", "Persisted model route is invalid") from None

    def validate_attempt_chain(self, row, rows):
        route = row.get("model_route") or {}
        if route.get("attempt_number") != 2:
            return
        prior = rows.get(row["call_key"].removesuffix(":retry:2")) or {}
        original = prior.get("model_route") or {}
        profiles = {p.profile_id: p for p in self.routing.profiles}
        source = profiles.get(original.get("profile_id"))
        target = profiles.get(route.get("profile_id"))
        if (
            prior.get("status") != "rejected"
            or original.get("attempt_number") != 1
            or original.get("attempt_id") != route["prior_rejection"]
            or original.get("request") != route["request"]
            or source is None
            or target is None
            or route["bypassed"].get(source.profile_id) != "rejected"
            or source.endpoint == target.endpoint
        ):
            raise AgentFailure("RECOVERY_CORRUPT", "Replacement lacks its original rejection")

    def _row(self, conn, key):
        row = (
            execute(
                conn,
                "SELECT * FROM execution.calls WHERE run_id=:run AND call_key=:key FOR UPDATE",
                run=self.backend.run_id,
                key=key,
            )
            .mappings()
            .one_or_none()
        )
        if (
            row
            and row["status"] in {"complete", "rejected"}
            and (row["payload"] is None or digest(row["payload"]) != row["payload_hash"])
        ):
            raise AgentFailure("RECOVERY_CORRUPT", "Persisted external result hash differs")
        if row:
            self.validate_model_route(row)
        return row

    def begin_model(
        self,
        account,
        messages,
        tools,
        text,
        output_tokens,
        reservation,
        *,
        identity=None,
        route=None,
    ):
        self.backend.assert_lease()
        key, fingerprint = identity or self.model_identity(account, messages, tools)
        original = key
        if route and route.get("attempt_number") == 2:
            key += ":retry:2"
        with self.backend.transaction() as conn:
            self.require_known_execution(conn)
            if key != original:
                self.validate_attempt_chain(
                    {"call_key": key, "model_route": route}, {original: self._row(conn, original)}
                )
            row = self._row(conn, key)
            if row:
                if row["fingerprint"] != fingerprint or row["status"] != "complete":
                    raise AgentFailure("RECOVERY_UNCERTAIN", "External model result is uncertain")
                response = self._restore_model(row)
                if reservation:
                    self.ledger.mutate(
                        lambda: self.ledger.record_settlement(reservation, None, released=True),
                        conn,
                    )
                return key, None, response

            def reserve():
                if reservation:
                    BudgetLedger.check_ticket(
                        self.ledger, reservation, account, len(text.encode()) + 128 + output_tokens
                    )
                    return reservation
                return BudgetLedger.reserve_batch(
                    self.ledger, account, [(len(text.encode()) + 128, output_tokens)]
                )[0]

            route_hash = digest(route) if route is not None else None
            self.validate_model_route(
                {
                    "kind": "model",
                    "call_key": key,
                    "model_route": route,
                    "model_route_sha256": route_hash,
                }
            )
            ticket = self.ledger.mutate(reserve, conn)
            values = dict(
                run=self.backend.run_id,
                key=key,
                fingerprint=fingerprint,
                account=account,
                ticket=ticket,
            )
            if route is None:
                execute(
                    conn,
                    """INSERT INTO execution.calls
                    (run_id,call_key,fingerprint,kind,account,status,ticket)
                    VALUES (:run,:key,:fingerprint,'model',:account,'issued',:ticket)""",
                    **values,
                )
            else:
                execute(
                    conn,
                    """INSERT INTO execution.calls
                    (run_id,call_key,fingerprint,kind,account,status,ticket,model_route,model_route_sha256)
                    VALUES (:run,:key,:fingerprint,'model',:account,'issued',:ticket,
                            CAST(:route AS jsonb),:route_hash)""",
                    route=json_value(route),
                    route_hash=route_hash,
                    **values,
                )
        self.backend.hit("model_issued")
        return key, ticket, None

    def finish_model(self, key, ticket, response, actual, elapsed_ms, *, rejection=None):
        self.backend.assert_lease()
        error = None
        with self.backend.transaction() as conn:
            row = self._row(conn, key)
            if row["status"] in {"complete", "rejected"}:
                return
            payload = messages_to_dict([response])[0] if response is not None else rejection
            status = "complete" if response is not None else "uncertain"
            usage = response.usage_metadata if response is not None else None
            if rejection is not None:
                actual = 0
                status = "rejected"
                usage = {"input_tokens": 0, "output_tokens": 0, "total_tokens": 0}
                self.validate_model_route(dict(row, status=status, payload=payload, usage=usage))

            def settle():
                self.ledger.record_settlement(ticket, actual)

            # An overage must remain charged even though it raises a budget error.
            _, error = self.ledger._apply(settle, conn)
            execute(
                conn,
                """UPDATE execution.calls SET status=:status,
                payload=CAST(:payload AS jsonb),payload_hash=:hash,
                usage=CAST(:usage AS jsonb),elapsed_ms=:ms WHERE run_id=:run AND call_key=:key""",
                run=self.backend.run_id,
                key=key,
                status=status,
                payload=json_value(payload),
                hash=digest(payload) if payload else None,
                usage=json_value(usage),
                ms=elapsed_ms,
            )
        if error:
            raise error
        self.backend.hit("model_rejected_committed" if rejection is not None else "model_committed")

    def begin_tool(self, envelope, name, arguments, call_id):
        self.backend.assert_lease()
        account = f"{envelope.plan_version}:{envelope.task.task_id}"
        key = "tool:" + account + ":" + (call_id or "bootstrap-" + name)
        fingerprint = digest({"name": name, "arguments": arguments})
        with self.backend.transaction() as conn:
            self.require_known_execution(conn)
            row = self._row(conn, key)
            if row:
                if row["fingerprint"] != fingerprint:
                    raise AgentFailure(
                        "RECOVERY_CONFLICT", "Tool call ID was rebound to other arguments"
                    )
                if row["status"] != "complete":
                    raise AgentFailure("RECOVERY_UNCERTAIN", "External tool result is uncertain")
                cached = (
                    json.loads(row["payload"]["ordered_json"])
                    if "ordered_json" in row["payload"]
                    else row["payload"]
                )
            else:
                cached = None
                execute(
                    conn,
                    """INSERT INTO execution.calls
                    (run_id,call_key,fingerprint,kind,account,status,tool_name)
                    VALUES (:run,:key,:fingerprint,'tool',:account,'issued',:name)""",
                    run=self.backend.run_id,
                    key=key,
                    fingerprint=fingerprint,
                    account=account,
                    name=name,
                )
        if cached is not None:
            self._validate_payload(cached)
            return key, cached
        self.backend.hit("tool_issued")
        return key, None

    def _validate_payload(self, payload):
        for raw in payload.get("artifact_refs", []) + payload.get("context_refs", []):
            self.store.get(EvidenceRef.model_validate(raw))

    def finish_tool(self, key, payload, elapsed_ms, *, uncertain=False):
        self.backend.assert_lease()
        if not uncertain:
            self._validate_payload(payload)
        # JSONB reorders object keys. Preserve the exact original feedback rendering
        # so graph replay cannot create a new model request merely from key order.
        persisted = {"ordered_json": json.dumps(payload, ensure_ascii=False)}
        with self.backend.transaction() as conn:
            execute(
                conn,
                """UPDATE execution.calls SET status=:status,
                payload=CAST(:payload AS jsonb),payload_hash=:hash,
                elapsed_ms=:ms WHERE run_id=:run AND call_key=:key AND status='issued'""",
                run=self.backend.run_id,
                key=key,
                status="uncertain" if uncertain else "complete",
                payload=json_value(persisted),
                hash=digest(persisted),
                ms=elapsed_ms,
            )
        self.backend.hit("tool_committed")

    def hydrate_tools(self, registry):
        for id_, item in self.store.export().items():
            if (item.task_id, item.plan_version) != (
                registry.envelope.task.task_id,
                registry.envelope.plan_version,
            ):
                continue
            ref = EvidenceRef(artifact_id=id_, sha256=id_, kind=item.kind)
            if item.kind in {"schema", "context"}:
                registry.context_refs.append(ref)
        with self.backend.transaction() as conn:
            rows = execute(
                conn,
                "SELECT tool_name FROM execution.calls "
                "WHERE run_id=:run AND kind='tool' AND account=:account",
                run=self.backend.run_id,
                account=f"{registry.envelope.plan_version}:{registry.envelope.task.task_id}",
            ).all()
        # Attempts are durable call IDs, including known compiler failures.
        registry.sql_attempts = sum(name == "query_database" for (name,) in rows)
        registry.search_attempts = sum(name == "search_documents" for (name,) in rows)

    def adopt_payload(self, registry, payload):
        for raw in payload.get("artifact_refs", []) + payload.get("context_refs", []):
            ref = EvidenceRef.model_validate(raw)
            item = self.store.get(ref)
            if (item.task_id, item.plan_version) != (
                registry.envelope.task.task_id,
                registry.envelope.plan_version,
            ):
                raise AgentFailure("RECOVERY_FORBIDDEN", "Tool result belongs to another worker")
            target = registry.context_refs if item.kind in {"schema", "context"} else registry.refs
            if ref not in target:
                target.append(ref)
        if payload.get("rag_completion") is not None:
            from datapilot.orchestration.contracts import RagCompletionReceipt

            self.validate_rag_receipt(
                registry.envelope, RagCompletionReceipt.model_validate(payload["rag_completion"])
            )
            registry.adopt_completion(payload["rag_completion"])

    def rag_correction(self, envelope, notice):
        # Pure host bookkeeping: atomic complete, no external side effect or extra ledger.
        self.backend.assert_lease()
        account = f"{envelope.plan_version}:{envelope.task.task_id}"
        key = "control:" + account + ":rag-correction"
        fingerprint = digest(notice)
        payload = {"ordered_json": json.dumps(notice, ensure_ascii=False)}
        with self.backend.transaction() as conn:
            self.require_known_execution(conn)
            row = self._row(conn, key)
            if row:
                if row["fingerprint"] != fingerprint:
                    raise AgentFailure(
                        "RAG_COMPLETION_REPAIR_EXHAUSTED",
                        "One completion correction was already used",
                    )
                return json.loads(row["payload"]["ordered_json"])
            execute(
                conn,
                "INSERT INTO execution.calls "
                "(run_id,call_key,fingerprint,kind,account,status,tool_name,payload,payload_hash) "
                "VALUES (:run,:key,:fp,'tool',:account,'complete',"
                "'rag_completion_correction',CAST(:payload AS jsonb),:hash)",
                run=self.backend.run_id,
                key=key,
                fp=fingerprint,
                account=account,
                payload=json_value(payload),
                hash=digest(payload),
            )
        self.backend.hit("rag_correction_committed")
        return notice

    def validate_rag_receipt(self, envelope, receipt):
        with self.backend.transaction() as conn:
            row = self._row(
                conn, f"tool:{envelope.plan_version}:{envelope.task.task_id}:{receipt.call_id}"
            )
            if (
                row is None
                or row["status"] != "complete"
                or row["tool_name"] != "submit_rag_result"
            ):
                raise AgentFailure("RECOVERY_CORRUPT", "Completion has no committed tool record")
            payload = json.loads(row["payload"]["ordered_json"])
            if payload.get("rag_completion") != receipt.model_dump(mode="json"):
                raise AgentFailure("RECOVERY_CONFLICT", "Completion differs from committed receipt")
            if row["fingerprint"] != digest(
                {
                    "name": "submit_rag_result",
                    "arguments": receipt.submission.model_dump(mode="json"),
                }
            ):
                raise AgentFailure("RECOVERY_CONFLICT", "Submission arguments differ from receipt")
            model = execute(
                conn,
                "SELECT call_key FROM execution.calls WHERE run_id=:run "
                "AND kind='model' AND account=:account AND status='complete' "
                "AND payload_hash=:hash",
                run=self.backend.run_id,
                account=f"{envelope.plan_version}:{envelope.task.task_id}",
                hash=receipt.model_response_sha256,
            ).scalar_one_or_none()
            response = self._row(conn, model) if model else None
            calls = response["payload"]["data"]["tool_calls"] if response else []
            if not any(
                c["id"] == receipt.call_id
                and c["name"] == "submit_rag_result"
                and c["args"] == receipt.submission.model_dump(mode="json")
                for c in calls
            ):
                raise AgentFailure(
                    "RECOVERY_CORRUPT", "Submission has no matching committed model call"
                )

    def align_tools(self, registry, messages):
        # Only observations present at THIS child checkpoint are active evidence.
        # A later committed call may exist ahead of the graph checkpoint after a crash.
        registry.refs = []
        if registry.rag_control:
            registry.accepted = None
        for message in messages:
            if message.type == "tool":
                self.adopt_payload(registry, json.loads(message.content))

    def recover(self, *, collect_proof=False):
        uncertain = False
        with self.backend.transaction() as conn:
            rows = (
                execute(
                    conn,
                    "SELECT * FROM execution.calls WHERE run_id=:run FOR UPDATE",
                    run=self.backend.run_id,
                )
                .mappings()
                .all()
            )
            issued = {r["ticket"] for r in rows if r["ticket"]}
            by_key = {row["call_key"]: row for row in rows}

            def reconcile():
                nonlocal uncertain
                for row in rows:
                    self._row(conn, row["call_key"])
                    self.validate_attempt_chain(row, by_key)
                    if row["kind"] == "model" and row["status"] in {"complete", "rejected"}:
                        receipt = self.ledger.receipts.get(row["ticket"])
                        actual = (row["usage"] or {}).get("total_tokens")
                        actual = actual if type(actual) is int and actual >= 0 else None
                        if not receipt or receipt[:2] != ["settled", actual]:
                            raise AgentFailure(
                                "BUDGET_INVALID", "Call settlement differs from ledger"
                            )
                    if row["status"] in {"issued", "uncertain"}:
                        uncertain = True
                        if row["ticket"] in self.ledger.pending:
                            self.ledger.record_settlement(row["ticket"], None)
                for ticket in list(self.ledger.pending):
                    if ticket not in issued:
                        self.ledger.record_settlement(ticket, None, released=True)
                models = [row for row in rows if row["kind"] == "model"]
                for account, item in self.ledger.accounts.items():
                    relevant = []
                    for row in models:
                        at = row["account"]
                        while at is not None:
                            if at not in self.ledger.accounts:
                                raise AgentFailure("BUDGET_INVALID", "Missing call budget account")
                            if at == account:
                                relevant.append(row)
                                break
                            at = self.ledger.accounts[at].parent
                    known = sum(
                        (row["usage"] or {}).get("total_tokens", 0)
                        for row in relevant
                        if type((row["usage"] or {}).get("total_tokens")) is int
                        and (row["usage"] or {})["total_tokens"] >= 0
                    )
                    if item.usage.calls != len(relevant) or item.usage.reported_tokens != known:
                        raise AgentFailure(
                            "BUDGET_INVALID", "Call count or known usage differs from ledger"
                        )
                    receipts = [self.ledger.receipts.get(row["ticket"]) for row in relevant]
                    if all(r and len(r) == 3 for r in receipts):
                        charged = sum(r[1] if r[1] is not None else r[2] for r in receipts)
                        if item.usage.total_tokens != charged:
                            raise AgentFailure(
                                "BUDGET_INVALID", "Conservative charge differs from calls"
                            )
                    if (
                        item.usage.calls > item.limits.calls
                        or item.usage.total_tokens > item.limits.tokens
                    ):
                        raise AgentFailure(
                            "BUDGET_EXCEEDED", "Persisted provider usage exceeded policy"
                        )

            self.ledger.mutate(reconcile, conn)
            execute(
                conn,
                "UPDATE execution.calls SET status='uncertain' "
                "WHERE run_id=:run AND status='issued'",
                run=self.backend.run_id,
            )
        if uncertain:
            raise AgentFailure(
                "RECOVERY_UNCERTAIN",
                "Unconfirmed external execution retained; automatic retry denied",
            )
        if collect_proof:
            return digest(
                [
                    [
                        row["call_key"],
                        row["status"],
                        row["payload_hash"],
                        row["model_route"],
                        row["usage"],
                    ]
                    for row in sorted(rows, key=lambda row: row["call_key"])
                ]
            )
