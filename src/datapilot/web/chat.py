"""Private interaction index on the existing Web store, not an execution engine."""

import re
from dataclasses import replace
from datetime import UTC, datetime, timedelta
from uuid import uuid4
from zoneinfo import ZoneInfo

from datapilot.contracts import AgentFailure
from datapilot.ingestion.common import digest
from datapilot.persistence.backend import execute, json_value
from datapilot.semantics.contracts import MetricWindow
from datapilot.web import tenant_access
from datapilot.web.billing_assist import interpret, valid_menu_metrics
from datapilot.web.billing_cues import (
    GOAL_MENU_METRICS,
    GoalMenu,
    goal_menu_request,
    is_goal_menu_followup,
)
from datapilot.web.billing_cues import features as billing_features
from datapilot.web.billing_intent import (
    BILLING_QUESTION,
    canonical_question,
    clarification_for,
    eligible_goal_menu,
    goal_menu_clarification,
    resolve_billing_chat,
    role_mapping,
)
from datapilot.web.cash_intent import CURRENCY_FOLLOWUP, resolve_chat
from datapilot.web.chat_contracts import (
    BillingMenuReceipt,
    ChatDraft,
    GoalContractView,
    MessageView,
)
from datapilot.web.contracts import CreateTask
from datapilot.web.conversation_memory import (
    DEFAULT_TIMEZONE,
    ProfileStore,
    is_followup,
    load_memory,
    month_followup_selection,
)
from datapilot.web.store import dataset_payload, deny


class ChatService:
    def __init__(self, product):
        self.product = product
        self.store = product.store
        self.profiles = ProfileStore(self.store)

    def profile(self, actor, update=None):
        with self.store.transaction() as conn:
            self.store.active_session(conn, actor)
            if update is not None:
                return self.profiles.update(conn, update)
            return self.profiles.read(conn)

    def _lock(self, conn):
        if self.store.quota:
            self.store.quota.lock(conn)
        # Same owner lock/order as WebStore.command; quotas and Run linking are atomic.
        execute(
            conn,
            "SELECT pg_advisory_xact_lock(hashtextextended(:o,6153))",
            o=self.store.policy.owner,
        )

    def _key(self, key):
        if not re.fullmatch(r"[A-Za-z0-9_-]{8,128}", key):
            deny("WEB_IDEMPOTENCY", "Use a stable bounded request key")

    def _conversation(self, conn, id_):
        row = (
            execute(
                conn,
                "SELECT * FROM execution.web_conversations WHERE conversation_id=:id "
                "AND owner=:o AND expires_at>now()",
                id=id_,
                o=self.store.policy.owner,
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            deny("CHAT_UNAVAILABLE", "Conversation is unavailable or expired")
        policy = self.store.policy.tenant
        if policy:
            bound = (
                execute(
                    conn,
                    "SELECT subject,epoch FROM execution.p10a_conversation_authority "
                    "WHERE conversation_id=:id",
                    id=id_,
                )
                .mappings()
                .one_or_none()
            )
            principal = tenant_access.actor(policy)
            if bound is None or (
                principal and principal.subject != bound["subject"] and principal.role != "reviewer"
            ):
                tenant_access.reject()
            if (
                principal
                and tenant_access.membership(conn, policy, principal.subject, principal.epoch).role
                != principal.role
            ):
                tenant_access.reject()
            tenant_access.membership(conn, policy, bound["subject"], bound["epoch"])
        return row

    def _payload(self, row):
        if digest(row["payload"]) != row["payload_hash"]:
            deny("CHAT_CORRUPT", "Message hash differs")
        return row["payload"]

    def _message(self, conn, cid, mid):
        self._conversation(conn, cid)
        row = (
            execute(
                conn,
                "SELECT * FROM execution.web_messages WHERE conversation_id=:c AND message_id=:m",
                c=cid,
                m=mid,
            )
            .mappings()
            .one_or_none()
        )
        if not row:
            deny("CHAT_UNAVAILABLE")
        self._payload(row)
        return row

    def _goal_state(self, conn, row):
        p = self._payload(row)
        snapshot = p.get("goal_contract")
        if not snapshot:
            deny("GOAL_CONFIRMATION_REQUIRED", "请重新创建并审阅当前有限合同")
        if datetime.fromisoformat(snapshot["expires_at"]) <= datetime.now(UTC):
            return "expired", None
        newer = (
            execute(
                conn,
                "SELECT * FROM execution.web_messages WHERE conversation_id=:c "
                "AND payload->>'supersedes'=:m ORDER BY sequence DESC LIMIT 1",
                c=row["conversation_id"],
                m=row["message_id"],
            )
            .mappings()
            .one_or_none()
        )
        if newer:
            self._payload(newer)
            return "superseded", None
        event = (
            execute(
                conn,
                "SELECT * FROM execution.web_messages WHERE conversation_id=:c "
                "AND payload->'goal_event'->>'message_id'=:m ORDER BY sequence DESC LIMIT 1",
                c=row["conversation_id"],
                m=row["message_id"],
            )
            .mappings()
            .one_or_none()
        )
        if not event:
            return "pending_confirmation", None
        e = self._payload(event)["goal_event"]
        if (
            e["event_id"],
            e["conversation_id"],
            e["message_id"],
            e["version"],
            e["contract_sha256"],
        ) != (
            event["message_id"],
            row["conversation_id"],
            row["message_id"],
            row["sequence"],
            digest(snapshot),
        ):
            deny("CHAT_CORRUPT", "Confirmation identity differs")
        return e["action"], e

    def _goal_view(self, row, state):
        s = self._payload(row)["goal_contract"]
        return GoalContractView.model_validate_json(
            json_value(
                {
                    "contract_id": row["message_id"],
                    "version": row["sequence"],
                    "contract_sha256": digest(s),
                    "original_question": self._payload(row)["text"],
                    "status": state,
                    **{
                        k: s[k]
                        for k in (
                            "expires_at",
                            "review",
                            "datasets",
                            "sources",
                            "unresolved",
                            "limitations",
                        )
                    },
                    "can_confirm": s["can_confirm"] and state == "pending_confirmation",
                }
            )
        )

    async def goal(self, cid, mid):
        with self.store.transaction() as conn:
            row = self._message(conn, cid, mid)
            state, _ = self._goal_state(conn, row)
        from datapilot.web.goal_confirmation import base_payload

        request = CreateTask.model_validate_json(json_value(self._payload(row)["draft"]["request"]))
        fresh = await self.product.task_payload(request)
        if fresh != base_payload(self._payload(row)["goal_contract"]):
            deny("RECOVERY_VERSION", "合同的数据、定义或宿主配置已变化，请重新确认")
        if self.store.policy.tenant:
            with self.store.transaction() as conn:
                row = self._message(conn, cid, mid)
                state, _ = self._goal_state(conn, row)
        return self._goal_view(row, state)

    def _actor(self, conn, actor):
        if self.store.policy.tenant:
            self.store.active_session(conn, actor)
            return
        if (
            not actor
            or not execute(
                conn,
                "SELECT 1 FROM execution.web_sessions "
                "WHERE session_hash=:s AND owner=:o AND expires_at>now()",
                s=actor,
                o=self.store.policy.owner,
            ).first()
        ):
            deny("WEB_FORBIDDEN", "Confirmation requires a current authenticated session")

    def _event(self, conn, row, action, actor):
        self._actor(conn, actor)
        count = execute(
            conn,
            "SELECT count(*) FROM execution.web_messages WHERE conversation_id=:c",
            c=row["conversation_id"],
        ).scalar_one()
        if count >= 200:
            deny("CHAT_QUOTA", "Confirmation needs space in the bounded history")
        s = self._payload(row)["goal_contract"]
        e = {
            "action": action,
            "event_id": str(uuid4()),
            "conversation_id": row["conversation_id"],
            "message_id": row["message_id"],
            "version": row["sequence"],
            "contract_sha256": digest(s),
            "actor_session_hash": actor,
            "confirmed_at": datetime.now(UTC).isoformat(),
            "expires_at": s["expires_at"],
        }
        if action == "confirmed":
            e["reviewed_contract"] = True
            e["covers_original_goal"] = True
            e["prerequisites_resolved"] = True
        payload = {
            "text": "有限合同已确认" if action == "confirmed" else "有限合同已拒绝或撤回",
            "upload_id": None,
            "draft": None,
            "goal_event": e,
        }
        execute(
            conn,
            "INSERT INTO execution.web_messages(message_id,conversation_id,sequence,request_key,"
            "request_hash,payload,payload_hash) VALUES(:m,:c,:s,:k,:h,CAST(:p AS jsonb),:ph)",
            m=e["event_id"],
            c=row["conversation_id"],
            s=count + 1,
            k="goal-" + action + "-" + row["message_id"],
            h=digest({"action": action, "target": row["message_id"]}),
            p=json_value(payload),
            ph=digest(payload),
        )
        return e

    async def reject(self, cid, mid, decision, actor):
        with self.store.transaction() as conn:
            self._lock(conn)
            self._actor(conn, actor)
            row = self._message(conn, cid, mid)
            self._check_goal_version(row, decision)
            state, _ = self._goal_state(conn, row)
            if state not in {"rejected", "superseded", "expired"}:
                self._event(conn, row, "rejected", actor)
                if row["run_id"]:
                    self.store.command(
                        "goal-cancel-" + mid, "cancel", {}, run_id=row["run_id"], conn=conn
                    )
        if row["run_id"]:
            await self.product.cancel_runtime(row["run_id"])
        return await self._view(row)

    def _check_goal_version(self, row, decision):
        snapshot = self._payload(row).get("goal_contract")
        if not snapshot or (decision.expected_version, decision.expected_contract_sha256) != (
            row["sequence"],
            digest(snapshot),
        ):
            deny("GOAL_STALE", "请重新读取当前完整合同；旧确认不能复用")

    def confirmed_run_goal(self, payload, run_id, *, conn=None):
        from datapilot.web.goal_confirmation import bind_payload

        if conn is None:
            with self.store.transaction() as current:
                return self.confirmed_run_goal(payload, run_id, conn=current)
        ref = payload["goal_confirmation"]
        row = self._message(conn, ref["conversation_id"], ref["message_id"])
        state, event = self._goal_state(conn, row)
        if row["run_id"] != run_id:
            deny("RECOVERY_IDENTITY", "确认仅绑定原业务Run")
        if state != "confirmed" or not event or event["event_id"] != ref["event_id"]:
            deny("GOAL_REVOKED", "确认已撤回、替换或过期")
        snapshot = self._payload(row)["goal_contract"]
        if bind_payload(snapshot, event) != payload:
            deny("RECOVERY_IDENTITY", "确认记录与运行载荷不一致")
        return snapshot

    async def authorized_goal_payload(self, payload, run_id):
        from datapilot.web.goal_confirmation import base_payload

        snapshot = self.confirmed_run_goal(payload, run_id)
        request = CreateTask.model_validate_json(json_value(snapshot["review"]["request"]))
        if await self.product.task_payload(request) != base_payload(snapshot):
            deny("RECOVERY_VERSION", "确认的数据、权限或定义已变化")
        return payload

    def create(self, key, body):
        self._key(key)
        policy = self.store.policy.tenant
        principal = tenant_access.actor(policy, required=True)
        key = self.store._tenant_request_key(key)
        hashed = digest(body.model_dump(mode="json"))
        with self.store.transaction() as conn:
            self._lock(conn)
            old = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_conversations WHERE owner=:o AND create_key=:k",
                    o=self.store.policy.owner,
                    k=key,
                )
                .mappings()
                .one_or_none()
            )
            if old:
                if old["request_hash"] != hashed:
                    deny("WEB_IDEMPOTENCY_CONFLICT")
                return dict(self._conversation(conn, old["conversation_id"]))
            count = execute(
                conn,
                "SELECT count(*) FROM execution.web_conversations "
                "WHERE owner=:o AND expires_at>now()",
                o=self.store.policy.owner,
            ).scalar_one()
            if count >= 30:
                deny("CHAT_QUOTA", "At most 30 active conversations")
            row = dict(
                execute(
                    conn,
                    "INSERT INTO execution.web_conversations "
                    "(conversation_id,owner,create_key,request_hash,expires_at) "
                    "VALUES(:id,:o,:k,:h,:e) RETURNING *",
                    id=str(uuid4()),
                    o=self.store.policy.owner,
                    k=key,
                    h=hashed,
                    e=datetime.now(UTC) + timedelta(seconds=self.store.policy.ttl_seconds),
                )
                .mappings()
                .one()
            )
            if principal:
                if (
                    tenant_access.membership(conn, policy, principal.subject, principal.epoch).role
                    != principal.role
                ):
                    tenant_access.reject()
                execute(
                    conn,
                    "INSERT INTO execution.p10a_conversation_authority"
                    "(conversation_id,subject,epoch) VALUES (:id,:subject,:epoch)",
                    id=row["conversation_id"],
                    subject=principal.subject,
                    epoch=principal.epoch,
                )
            return row

    def conversations(self):
        principal = tenant_access.actor(self.store.policy.tenant)
        by_subject = principal and principal.role != "reviewer"
        subject_filter = (
            "AND EXISTS (SELECT 1 FROM execution.p10a_conversation_authority a "
            "WHERE a.conversation_id=web_conversations.conversation_id "
            "AND a.subject=:subject AND a.epoch=:epoch) "
            if by_subject
            else ""
        )
        with self.store.transaction() as conn:
            return (
                execute(
                    conn,
                    "SELECT conversation_id,created_at,expires_at FROM execution.web_conversations "
                    f"WHERE owner=:o AND expires_at>now() {subject_filter}"
                    "ORDER BY created_at DESC,conversation_id LIMIT 30",
                    o=self.store.policy.owner,
                    **(
                        {"subject": principal.subject, "epoch": principal.epoch}
                        if by_subject
                        else {}
                    ),
                )
                .mappings()
                .all()
            )

    async def _view(self, row, *, verified_billing_grants=None, actor=None):
        p = self._payload(row)
        if p.get("goal_event"):
            return MessageView(
                message_id=row["message_id"],
                sequence=row["sequence"],
                created_at=row["created_at"],
                text=p["text"],
                goal_event=p["goal_event"]["action"],
            )
        view = MessageView(
            message_id=row["message_id"],
            sequence=row["sequence"],
            created_at=row["created_at"],
            text=p["text"],
            upload_id=p.get("upload_id"),
            draft=ChatDraft.model_validate_json(json_value(p["draft"])) if p.get("draft") else None,
            run_id=row["run_id"],
        )
        try:
            if p.get("goal_contract"):
                view.goal_contract = await self.goal(row["conversation_id"], row["message_id"])
                if view.goal_contract.status in {"rejected", "superseded", "expired"}:
                    return view
            if view.upload_id:
                self.store.upload(view.upload_id)
            if view.run_id:
                await self.product.authorize_run(view.run_id)
            elif view.draft and view.draft.request and not p.get("goal_contract"):
                if verified_billing_grants is not None:
                    # Only a row created by this request may reuse its MCP snapshot.
                    with self.store.transaction() as conn:
                        current = self._billing_grants(
                            conn, row["conversation_id"], actor, view.draft.request.billing_pair
                        )
                        if digest(current) != verified_billing_grants:
                            deny("WEB_SOURCE_CHANGED", "对账来源授权已变化，请重新检查。")
                else:
                    fresh = await self.product.task_payload(view.draft.request)
                    if digest(fresh) != view.draft.authorization_sha256:
                        deny("RECOVERY_VERSION", "Candidate policy or source changed")
        except AgentFailure:
            return MessageView(
                message_id=view.message_id,
                sequence=view.sequence,
                created_at=view.created_at,
                unavailable=True,
            )
        return view

    async def messages(self, id_, before=201):
        with self.store.transaction() as conn:
            self._conversation(conn, id_)
            rows = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_messages "
                    "WHERE conversation_id=:id AND sequence<:b "
                    "ORDER BY sequence DESC LIMIT 21",
                    id=id_,
                    b=before,
                )
                .mappings()
                .all()
            )
        selected = rows[:20]
        messages = [await self._view(r) for r in reversed(selected)]
        if self.store.policy.tenant:
            with self.store.transaction() as conn:
                self._conversation(conn, id_)
        return {
            "messages": messages,
            "next_before": selected[-1]["sequence"] if len(rows) > 20 else None,
        }

    def _existing(self, conn, id_, key, hashed):
        row = (
            execute(
                conn,
                "SELECT * FROM execution.web_messages WHERE conversation_id=:id AND request_key=:k",
                id=id_,
                k=key,
            )
            .mappings()
            .one_or_none()
        )
        if row and row["request_hash"] != hashed:
            deny("WEB_IDEMPOTENCY_CONFLICT")
        return row

    def _billing_grants(self, conn, id_, actor, pair):
        self.store.active_session(conn, actor)
        self._conversation(conn, id_)
        self.store.check_host_settings(self.product.settings, conn=conn)
        versions = []
        for pin, role in sorted(
            pair.roles(),
            key=lambda item: (item[0].dataset_id, item[0].dataset_version),
        ):
            grant = self.store.dataset_grant(conn, pin.dataset_id, pin.dataset_version)
            if not role_mapping(dataset_payload(grant), pin, role):
                deny("METRIC_CONFIRMATION_REQUIRED", "对账来源的语义版本未获授权。")
            versions.append((role, grant["payload_hash"], str(grant["cache_generation"])))
        return versions

    async def _billing_interpretation(self, id_, key, hashed, features, pair, actor, grant_hash):
        with self.store.transaction() as conn:
            count = execute(
                conn,
                "SELECT count(*) FROM execution.web_messages WHERE conversation_id=:id",
                id=id_,
            ).scalar_one()
            if count >= 200:
                deny("CHAT_QUOTA", "At most 200 messages per conversation")

        def authorize():
            with self.store.transaction() as conn:
                if digest(self._billing_grants(conn, id_, actor, pair)) != grant_hash:
                    deny("WEB_SOURCE_CHANGED", "对账来源授权已变化，请重新检查。")

        return await interpret(
            self.product,
            features,
            conversation=id_,
            key=key,
            request_hash=hashed,
            grant_hash=grant_hash,
            authorize=authorize,
        )

    async def _assisted_billing(
        self, id_, key, hashed, features, candidate, pair, actor, grant_hash
    ):
        issue = await self._billing_interpretation(
            id_, key, hashed, features, pair, actor, grant_hash
        )
        if issue:
            return ChatDraft(missing=[issue])
        candidate.billing_intent_assisted = True
        return candidate

    @staticmethod
    def _billing_prior_window(previous, pair):
        if (
            not previous
            or previous.get("billing_pair") != pair.model_dump(mode="json")
            or not previous["metrics"]
        ):
            return None
        window = previous["metrics"][0].get("window")
        if not window or any(metric.get("window") != window for metric in previous["metrics"]):
            return None
        return MetricWindow.model_validate_json(json_value(window))

    async def append(self, id_, key, request, *, actor=None):
        self._key(key)
        hashed = digest(request.model_dump(mode="json"))
        memory, timezone = None, DEFAULT_TIMEZONE
        with self.store.transaction() as conn:
            conversation = self._conversation(conn, id_)
            old = self._existing(conn, id_, key, hashed)
            if not old and not request.upload_id:
                profile = self.profiles.read(conn).profile
                if profile:
                    timezone = profile.timezone
                if (
                    is_followup(request.text)
                    or CURRENCY_FOLLOWUP.search(request.text)
                    or (request.selection.billing_pair and is_goal_menu_followup(request.text))
                ):
                    memory = load_memory(conn, conversation, self._payload)
        if old:
            # An edit can commit before its cancellation acknowledgement is lost.
            # Reuse the old message AND the original cancellation, never a new Run.
            if request.supersedes:
                with self.store.transaction() as conn:
                    parent = self._message(conn, id_, request.supersedes)
                if parent["run_id"]:
                    await self.product.cancel_runtime(parent["run_id"])
            return await self._view(old)
        if request.supersedes:
            with self.store.transaction() as conn:
                parent = self._message(conn, id_, request.supersedes)
            if parent["run_id"]:
                self.product.ensure_no_unknown(parent["run_id"])
        # Never hold an owner/advisory/row lock across MCP or network I/O.
        draft, prior_request = None, None
        billing_sources, billing_grant_hash = None, None
        billing_menu_receipt = None
        if request.upload_id:
            self.store.upload(request.upload_id)
        else:
            if memory and memory.latest_candidate:
                with self.store.transaction() as conn:
                    previous = self._message(conn, id_, memory.latest_candidate.message_id)
                prior_request = await self._prior_request(previous)
            today = datetime.now(ZoneInfo(timezone)).date()
            selection = request.selection
            if not selection.billing_pair:
                selection = month_followup_selection(request.text, selection, today, prior_request)
            if pair := selection.billing_pair:
                with self.store.transaction() as conn:
                    grants = self._billing_grants(conn, id_, actor, pair)
                billing_grant_hash = digest(grants)
                projected, issue = billing_features(request.text, selection.window)
                menu_request = (
                    goal_menu_request(request.text, selection.window) if not projected else None
                )
                if menu_request and menu_request.contextual:
                    prior_window = self._billing_prior_window(prior_request, pair)
                    if selection.window is not None and selection.window != prior_window:
                        prior_window = None
                    menu_request = replace(menu_request, window=prior_window)
                if menu_request and menu_request.window is None:
                    draft = ChatDraft(
                        missing=["请写明完整年月，或在确认同一账套的月度任务后使用“同月”。"]
                    )
                elif projected is None and menu_request is None:
                    draft = ChatDraft(
                        missing=[issue],
                        billing_clarification=clarification_for(request.text, pair, issue),
                    )
                else:
                    billing_sources = await self.product.billing_sources(pair)
                    datasets = list(billing_sources.values())
                    if {item[1] for item in grants} != {digest(dataset) for dataset in datasets}:
                        deny("WEB_SOURCE_CHANGED", "对账来源授权已变化，请重新检查。")
                    if menu_request:
                        menu = eligible_goal_menu(menu_request, pair, datasets)
                        if not menu.metrics:
                            draft = ChatDraft(
                                missing=["所选期间、原币或授权来源缺少可核验的已批准指标。"]
                            )
                        elif not selection.billing_intent_assist or len(menu.metrics) < 2:
                            draft = goal_menu_clarification(
                                menu, pair, "请选择要核对的指标，再审阅任务。"
                            )
                        else:
                            choice = await self._billing_interpretation(
                                id_, key, hashed, menu, pair, actor, billing_grant_hash
                            )
                            if choice.issue:
                                draft = goal_menu_clarification(menu, pair, choice.issue)
                            else:
                                question = canonical_question(choice.metrics, menu_request.window)
                                draft = resolve_billing_chat(question, selection, datasets)
                                if draft.request:
                                    draft.billing_intent_assisted = True
                                    draft.notes.append("请确认模型从获准指标中提议的本月组合。")
                                    if menu_request.currency:
                                        draft.notes.append(f"原币要求 {menu_request.currency}。")
                                    billing_menu_receipt = BillingMenuReceipt(
                                        topic=menu_request.topic,
                                        offered=menu.metrics,
                                        context_message_id=(
                                            previous["message_id"]
                                            if menu_request.contextual
                                            else None
                                        ),
                                    )
                    else:
                        question = canonical_question(
                            projected.metrics, projected.window, net=projected.net
                        )
                        draft = resolve_billing_chat(
                            question, selection, datasets, refund_detail=projected.refund_detail
                        )
                        if draft.request:
                            if selection.billing_intent_assist:
                                draft = await self._assisted_billing(
                                    id_,
                                    key,
                                    hashed,
                                    projected,
                                    draft,
                                    pair,
                                    actor,
                                    billing_grant_hash,
                                )
                            elif projected.refund_detail:
                                draft.billing_intent_normalized = True
                            else:
                                literal = resolve_billing_chat(request.text, selection, datasets)
                                if (
                                    literal.request
                                    and literal.request.metrics == draft.request.metrics
                                ):
                                    draft = literal
                                else:
                                    draft.billing_intent_normalized = question != request.text
            elif selection.dataset_id:
                datasets = [
                    await self.product.dataset(selection.dataset_id, selection.dataset_version)
                ]
            elif prior_request and prior_request["metrics"]:
                m = prior_request["metrics"][0]
                datasets = [await self.product.dataset(m["dataset_id"], m["dataset_version"])]
            else:
                datasets = self.store.datasets()
            if draft is None:
                if (BILLING_QUESTION.search(request.text) and not selection.corpus_ids) or (
                    selection.metric_id or ""
                ).startswith("billing_"):
                    draft = resolve_billing_chat(request.text, selection, datasets)
                else:
                    draft = resolve_chat(
                        request.text, selection, datasets, today=today, previous=prior_request
                    )
            if draft.request and draft.request.documents:
                if selection.document_purpose is None:
                    draft = ChatDraft(
                        missing=["请确认文档用途：定位、总结、事实提取或结论。"], notes=draft.notes
                    )
                elif selection.document_purpose == "facts" and not selection.required_facts:
                    draft = ChatDraft(missing=["请列出需要核验的事实；描述本身不是证明。"])
                else:
                    body = draft.request.model_dump(mode="json")
                    body["documents"].update(
                        purpose=selection.document_purpose,
                        required_facts=[f.model_dump() for f in selection.required_facts],
                    )
                    if selection.document_facts_independent:
                        descriptions = "；".join(
                            f.description.strip() for f in selection.required_facts
                        )
                        doc_question = "请依据授权文档核验以下事实：" + descriptions
                        if len(doc_question) > 512:
                            raise AgentFailure(
                                "WEB_SCOPE",
                                "独立文档事实过多，请拆分为更小的合同",
                            )
                        body["documents"]["question"] = doc_question
                        body["documents"]["independent_facts"] = True
                    draft.request = CreateTask.model_validate_json(json_value(body))
            if draft.request:
                try:
                    fresh = await self.product.task_payload(
                        draft.request,
                        **(
                            {"verified_billing_sources": billing_sources}
                            if billing_sources is not None
                            else {}
                        ),
                    )
                except AgentFailure as exc:
                    if exc.error.code != "DOCUMENT_SCOPE_REQUIRED":
                        raise
                    draft = ChatDraft(missing=[exc.error.message], notes=draft.notes)
                else:
                    if (
                        selection.dataset_id
                        and not draft.request.metrics
                        and any(
                            (b["dataset_id"], b["version"])
                            != (selection.dataset_id, selection.dataset_version)
                            for b in fresh["report_scope"]["datasets"]["bindings"]
                        )
                    ):
                        deny(
                            "WEB_SCOPE", "Selected document source differs from the chosen snapshot"
                        )
                    draft = draft.model_copy(update={"authorization_sha256": digest(fresh)})
        payload = {
            "schema_version": "chat-v1",
            "text": request.text,
            "upload_id": request.upload_id,
            "draft": draft.model_dump(mode="json") if draft else None,
        }
        if request.supersedes:
            payload["supersedes"] = request.supersedes
        if billing_menu_receipt:
            payload["billing_goal_menu"] = billing_menu_receipt.model_dump(mode="json")
        if draft and draft.request and draft.request.documents:
            from datapilot.web.goal_confirmation import proposal

            snapshot = await proposal(self.product, draft.request, fresh, request.selection)
            snapshot["expires_at"] = min(
                conversation["expires_at"],
                datetime.now(UTC) + timedelta(seconds=self.store.policy.ttl_seconds),
            ).isoformat()
            payload["goal_contract"] = snapshot
        if len(json_value(payload).encode()) > 24576:
            deny("GOAL_SIZE", "合同过大，请缩小数据与文档范围")
        response_grants = None
        with self.store.transaction() as conn:
            self._lock(conn)
            self._conversation(conn, id_)
            row = self._existing(conn, id_, key, hashed)
            if not row:
                if billing_grant_hash is not None and billing_grant_hash != digest(
                    self._billing_grants(conn, id_, actor, request.selection.billing_pair)
                ):
                    deny("WEB_SOURCE_CHANGED", "对账来源授权已变化，请重新检查。")
                if request.supersedes:
                    parent = self._message(conn, id_, request.supersedes)
                    if parent["run_id"]:
                        self.store.command(
                            "goal-edit-" + request.supersedes,
                            "cancel",
                            {},
                            run_id=parent["run_id"],
                            conn=conn,
                        )
                count = execute(
                    conn,
                    "SELECT count(*) FROM execution.web_messages WHERE conversation_id=:id",
                    id=id_,
                ).scalar_one()
                if count >= 200:
                    deny("CHAT_QUOTA", "At most 200 messages per conversation")
                if memory and count != memory.metadata.last_sequence:
                    deny("CHAT_MEMORY_CONFLICT", "会话已有新消息，请根据最新上下文重试。")
                row = (
                    execute(
                        conn,
                        "INSERT INTO execution.web_messages "
                        "(message_id,conversation_id,sequence,request_key,request_hash,"
                        "payload,payload_hash) "
                        "VALUES(:m,:c,:s,:k,:h,CAST(:p AS jsonb),:ph) RETURNING *",
                        m=str(uuid4()),
                        c=id_,
                        s=count + 1,
                        k=key,
                        h=hashed,
                        p=json_value(payload),
                        ph=digest(payload),
                    )
                    .mappings()
                    .one()
                )
                response_grants = billing_grant_hash
        if request.supersedes and parent["run_id"]:
            await self.product.cancel_runtime(parent["run_id"])
        return await self._view(row, verified_billing_grants=response_grants, actor=actor)

    async def _prior_request(self, row):
        if row["run_id"]:
            try:
                prior = await self.product.authorize_run(row["run_id"])
            except AgentFailure:
                return None  # A revoked Run cannot supply a follow-up candidate.
            scope = prior["payload"]["report_scope"]
            result = {"metrics": scope["metrics"]}
            if scope.get("billing_pair") and not prior.get("cancel_requested"):
                result["billing_pair"] = scope["billing_pair"]
            return result
        payload = self._payload(row)
        if payload.get("goal_contract"):
            return None  # A pending document contract needs its own explicit review.
        view = await self._view(row)
        if view.draft and view.draft.request and not view.draft.request.billing_pair:
            return {"metrics": [m.model_dump(mode="json") for m in view.draft.request.metrics]}
        return None

    async def launch(self, conversation_id, message_id, confirmed, *, decision=None, actor=None):
        if not confirmed:
            deny("CHAT_CONFIRMATION_REQUIRED", "Review the candidate before submitting")
        with self.store.transaction() as conn:
            self._conversation(conn, conversation_id)
            row = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_messages "
                    "WHERE conversation_id=:c AND message_id=:m",
                    c=conversation_id,
                    m=message_id,
                )
                .mappings()
                .one_or_none()
            )
            if not row:
                deny()
            p = self._payload(row)
        if p.get("supersedes"):
            with self.store.transaction() as conn:
                parent = self._message(conn, conversation_id, p["supersedes"])
            if parent["run_id"]:
                self.product.ensure_no_unknown(parent["run_id"])
        if p.get("goal_contract"):
            return await self._launch_goal(row, decision, actor)
        if row["run_id"]:
            await self.product.authorize_run(row["run_id"])
            return {"schema_version": "api-v1", "run_id": row["run_id"], "accepted": True}
        if not p.get("draft") or not p["draft"].get("request"):
            deny("CHAT_CLARIFICATION_REQUIRED", "Resolve missing definitions first")
        request = CreateTask.model_validate_json(json_value(p["draft"]["request"]))
        if request.documents:
            deny("GOAL_CONFIRMATION_REQUIRED", "旧候选须重新审阅当前有限合同")
        question = p["text"]
        projected = p["draft"].get("billing_intent_assisted") or p["draft"].get(
            "billing_intent_normalized"
        )
        if receipt := p.get("billing_goal_menu"):
            receipt = BillingMenuReceipt.model_validate_json(json_value(receipt))
            pair = request.billing_pair
            if (
                not p["draft"].get("billing_intent_assisted")
                or not pair
                or not request.metrics
                or request.billing_refund_detail
            ):
                deny("CHAT_CORRUPT")
            window = request.metrics[0].window
            menu_request = goal_menu_request(question, window)
            ids = tuple(metric.metric_id for metric in request.metrics)
            if (
                not window
                or any(metric.window != window for metric in request.metrics)
                or not menu_request
                or menu_request.topic != receipt.topic
                or menu_request.contextual != bool(receipt.context_message_id)
                or len(set(receipt.offered)) != len(receipt.offered)
                or not set(receipt.offered) <= set(GOAL_MENU_METRICS[receipt.topic])
                or not valid_menu_metrics(ids, GoalMenu(menu_request, receipt.offered))
            ):
                deny("CHAT_CORRUPT")
            if receipt.context_message_id:
                with self.store.transaction() as conn:
                    anchor = self._message(conn, conversation_id, receipt.context_message_id)
                if anchor["sequence"] >= row["sequence"]:
                    deny("CHAT_CORRUPT")
                previous = await self._prior_request(anchor)
                if self._billing_prior_window(previous, pair) != window:
                    deny("RECOVERY_VERSION", "追问绑定的原对账月份或账套授权已变化。")
            question = canonical_question(ids, window)
        elif projected:
            selected = request.billing_refund_detail
            features, issue = billing_features(
                question, selected.refund_window if selected else None
            )
            if issue or not request.billing_pair or features.refund_detail != selected:
                deny("CHAT_CORRUPT")
            question = canonical_question(features.metrics, features.window, net=features.net)
        if request.question != question or not request.require_review:
            deny("CHAT_CORRUPT")
        payload = await self.product.task_payload(request)
        if digest(payload) != p["draft"].get("authorization_sha256"):
            deny("RECOVERY_VERSION", "Reconfirm changed host policy or source")
        with self.store.transaction() as conn:
            self._lock(conn)
            self._conversation(conn, conversation_id)
            if projected:
                self.store.active_session(conn, actor)
            current = (
                execute(
                    conn,
                    "SELECT * FROM execution.web_messages "
                    "WHERE conversation_id=:c AND message_id=:m FOR UPDATE",
                    c=conversation_id,
                    m=message_id,
                )
                .mappings()
                .one()
            )
            if self._payload(current) != p:
                deny("CHAT_CORRUPT")
            if current["run_id"]:
                original = self.store.run(current["run_id"], conn)
                if original["payload_hash"] != digest(payload):
                    deny("RECOVERY_VERSION")
                return {"schema_version": "api-v1", "run_id": current["run_id"], "accepted": True}
            existing, case, _ = self.product.admission.reserve(conn, payload, message_id)
            if existing:
                return {"schema_version": "api-v1", "run_id": existing, "accepted": True}
            ack = self.store.command(
                "chat-run-" + message_id, "create", payload, payload=payload, conn=conn
            )
            if case is not None:
                self.product.admission.attach(conn, case["case_id"], ack["run_id"])
            execute(
                conn,
                "UPDATE execution.web_messages SET run_id=:r "
                "WHERE message_id=:m AND run_id IS NULL",
                r=ack["run_id"],
                m=message_id,
            )
            return ack

    async def _launch_goal(self, row, decision, actor):
        from datapilot.web.goal_confirmation import base_payload, bind_payload

        if decision is None or not (
            decision.reviewed_contract
            and decision.covers_original_goal
            and decision.prerequisites_resolved
        ):
            deny("GOAL_CONFIRMATION_REQUIRED", "请明确审阅完整目标、有限范围及所有前置条件")
        self._check_goal_version(row, decision)
        p = self._payload(row)
        s = p["goal_contract"]
        if not s["can_confirm"]:
            deny("GOAL_UNSUPPORTED", "当前前提或能力不支持此合同，请修改问题")
        request = CreateTask.model_validate_json(json_value(s["review"]["request"]))
        if request.question != p["text"] or not request.require_review:
            deny("CHAT_CORRUPT")
        fresh = await self.product.task_payload(request)
        if fresh != base_payload(s):
            deny("RECOVERY_VERSION", "合同范围或宿主策略发生变化")
        with self.store.transaction() as conn:
            self._lock(conn)
            current = self._message(conn, row["conversation_id"], row["message_id"])
            self._actor(conn, actor)
            if self._payload(current) != p:
                deny("CHAT_CORRUPT")
            state, event = self._goal_state(conn, current)
            if state == "confirmed" and current["run_id"]:
                saved = self.store.run(current["run_id"], conn)
                if saved["payload_hash"] != digest(bind_payload(s, event)):
                    deny("RECOVERY_IDENTITY")
                return {"schema_version": "api-v1", "run_id": current["run_id"], "accepted": True}
            if state != "pending_confirmation" or current["run_id"]:
                deny("GOAL_STALE", "合同已替换、拒绝或过期")
            event = self._event(conn, current, "confirmed", actor)
            bound = bind_payload(s, event)
            existing, case, _ = self.product.admission.reserve(
                conn, bound, current["message_id"], digest(s)
            )
            if existing:
                return {"schema_version": "api-v1", "run_id": existing, "accepted": True}
            ack = self.store.command(
                "chat-run-" + current["message_id"], "create", bound, payload=bound, conn=conn
            )
            if case is not None:
                self.product.admission.attach(conn, case["case_id"], ack["run_id"])
            execute(
                conn,
                "UPDATE execution.web_messages SET run_id=:r "
                "WHERE message_id=:m AND run_id IS NULL",
                r=ack["run_id"],
                m=current["message_id"],
            )
            return ack
