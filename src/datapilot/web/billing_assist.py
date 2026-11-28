"""DeepSeek interpretation of allowlisted billing phrases, before task approval."""

import json
import os
from dataclasses import dataclass
from uuid import UUID, uuid5

import httpx
from langchain_core.messages import HumanMessage, SystemMessage
from langsmith import tracing_context
from pydantic import SecretStr

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.ingestion.common import digest
from datapilot.llm.provider import create_chat_model
from datapilot.orchestration.contracts import BudgetLimits
from datapilot.orchestration.model import Gateway, NativeTransport
from datapilot.persistence.backend import Backend, DurableArtifacts, DurableLedger, execute
from datapilot.persistence.journal import Journal
from datapilot.persistence.session import PersistentCancellation
from datapilot.semantics.contracts import BILLING_REFUND_ID
from datapilot.web.billing_cues import GOAL_MENU_CUES, GOAL_MENU_METRICS, SAFE_CUES, GoalMenu

VERSION = "billing-intent-v2"
RUN_NAMESPACE = "billing-intent-v1"
KEY_ENV = "DATAPILOT_BILLING_DEEPSEEK_API_KEY"
MODEL = "deepseek-flash"
BASE_URL = "https://api.deepseek.com"
LIMITS = BudgetLimits(calls=1, tokens=2048)
OUTPUT_TOKENS = 160
SYSTEM = (
    "Interpret the billing question cues for the one month selected locally. "
    "Map each requested measure: valid invoice total (billing_valid_invoiced), "
    "void invoice total (billing_void_invoiced), successful payments received "
    "(billing_collected), invoices reaching their second attempt "
    "(billing_retry_invoices), or invoices reaching their second success "
    "(billing_multiple_success_invoices). "
    "For invoice totals, select billing_valid_invoiced only when cues include 有效发票, "
    "and billing_void_invoiced only when cues include 已作废发票. "
    "Shared face-value, issue-date, or summation cues never imply a second invoice total. "
    "Return both invoice totals only when both status cues are present. "
    "Never infer a missing measure, date, "
    "filter, or amount. Reply with one JSON object. When clear, use "
    '{"action":"propose","metrics":["<measure>"],"month_slot":"selected"}. '
    'Otherwise use {"action":"clarify"}. No other keys, values, or prose.'
)
REFUND_RULES = (
    " When the cues request successful refund totals, include billing_refunded. "
    "For 用成功收款减成功退款, propose billing_collected and billing_refunded. "
    "The host derives the net after verifying both source totals."
)
REFUND_DETAIL_SYSTEM = (
    "Interpret these approved billing cues as a compound task. Only if the cues ask for both a "
    "net collections total and successful refunds related to the previous payment month, return "
    '{"action":"propose","metrics":["billing_collected","billing_refunded"],'
    '"month_slot":"selected","detail":"prior_payment_month_refunds"}. '
    'Otherwise return {"action":"clarify"}. The host resolves month windows, amount, currency, '
    "permissions, and evidence. Return one JSON object with no other fields, tools or prose."
)
GOAL_MENU_VERSION = "billing-goal-menu-v1"
GOAL_MENU_SYSTEM = (
    "Choose a useful small set of billing measures for the approved cue. "
    "allowed_metrics is a menu from the host. Propose between one and three distinct IDs "
    "from it. For collections always include billing_collected. Billing_collected is "
    "successful payments; billing_refunded is successful refunds; valid and void invoice "
    "totals describe their own statuses; retry and multiple-success are counts of invoices. "
    "Choose the amount or count measures relevant to the cue. The host binds the period, "
    "currency and sources. Return one JSON object "
    '{"action":"propose","metrics":["<allowed ID>"],"month_slot":"selected"}. '
    'If no appropriate proposal is possible return {"action":"clarify"}. No extra keys.'
)
UNAVAILABLE = "问法辅助暂时无法确认，请用完整年月和明确指标重新提问。"
CLARIFY = "请明确需要的对账指标和归属月份，再审阅任务。"
DAILY_LIMIT = "本机近 24 小时的 DeepSeek 草案调用额度已用完，请改用本机选择对账指标。"


@dataclass(frozen=True)
class GoalMenuChoice:
    metrics: tuple[str, ...] = ()
    issue: str | None = None


def enabled(product):
    return bool(
        product.policy.billing_intent_assist
        and not product.admission.enabled
        and product.settings.runtime_database_url
        and os.environ.get(KEY_ENV, "").strip()
        and (
            not getattr(product.policy, "billing_intent_default", False)
            or product.settings.llm_mode == "fake"
        )
    )


def _admit_daily(conn, backend, cap):
    # Hold the owner lock until the new interpretation Run is registered.
    execute(
        conn, "SELECT pg_advisory_xact_lock(hashtextextended(:owner, 19473))", owner=backend.owner
    )
    used, same = execute(
        conn,
        """SELECT count(*) FILTER (WHERE created_at > clock_timestamp() - INTERVAL '24 hours'),
                  COALESCE(bool_or(run_id=:run),false)
           FROM execution.runs WHERE owner=:owner AND manifest->>'purpose' IN
               ('billing-intent-v2','billing-intent-refunds-v1',
                'billing-intent-refund-detail-v1','billing-goal-menu-v1')""",
        owner=backend.owner,
        run=backend.run_id,
    ).one()
    if not same and used >= cap:
        raise AgentFailure("BILLING_DAILY_LIMIT", DAILY_LIMIT)


def _unique_keys(items):
    data = dict(items)
    if len(data) != len(items):
        raise ValueError("Repeated JSON keys")
    return data


def _reply_data(reply):
    if reply.tool_calls or reply.invalid_tool_calls:
        return None
    if reply.response_metadata.get("finish_reason") != "stop":
        return None
    try:
        return json.loads(reply.content, object_pairs_hook=_unique_keys)
    except (TypeError, ValueError):
        return None


def response_issue(reply, metrics, *, detail=None):
    data = _reply_data(reply)
    if data == {"action": "clarify"}:
        return CLARIFY
    keys = {"action", "metrics", "month_slot"}
    if detail is not None:
        keys.add("detail")
    if (
        not isinstance(data, dict)
        or set(data) != keys
        or data["action"] != "propose"
        or data["month_slot"] != "selected"
        or data.get("detail") != detail
        or not isinstance(data["metrics"], list)
        or not all(isinstance(metric, str) for metric in data["metrics"])
        or sorted(data["metrics"]) != sorted(metrics)
    ):
        return UNAVAILABLE
    return None


def valid_menu_metrics(metrics, menu):
    return (
        1 <= len(metrics) <= 3
        and len(set(metrics)) == len(metrics)
        and set(metrics) <= set(menu.metrics)
        and (menu.request.topic != "collections" or "billing_collected" in metrics)
    )


def goal_menu_choice(reply, menu):
    data = _reply_data(reply)
    if data == {"action": "clarify"}:
        return GoalMenuChoice(issue=CLARIFY)
    if (
        not isinstance(data, dict)
        or set(data) != {"action", "metrics", "month_slot"}
        or data["action"] != "propose"
        or data["month_slot"] != "selected"
        or not isinstance(data["metrics"], list)
        or not all(isinstance(metric, str) for metric in data["metrics"])
        or not valid_menu_metrics(data["metrics"], menu)
    ):
        return GoalMenuChoice(issue=UNAVAILABLE)
    return GoalMenuChoice(tuple(metric for metric in menu.metrics if metric in data["metrics"]))


def _upstream():
    return httpx.AsyncHTTPTransport(trust_env=False)


class _ScopedTransport(httpx.AsyncBaseTransport):
    def __init__(self, upstream, verify):
        self.upstream = upstream
        self.verify = verify

    async def handle_async_request(self, request):
        return await self.upstream.handle_async_request(self.verify(request))

    async def __aenter__(self):
        await self.upstream.__aenter__()
        return self

    async def __aexit__(self, *exc):
        await self.upstream.__aexit__(*exc)

    async def aclose(self):
        await self.upstream.aclose()


def _verify_request(request, expected, secret):
    try:
        body = json.loads(request.content, object_pairs_hook=_unique_keys)
    except (ValueError, TypeError, httpx.RequestNotRead):
        body = None
    if (
        request.method != "POST"
        or request.url != httpx.URL(BASE_URL + "/chat/completions")
        or body != expected
    ):
        raise AgentFailure("BILLING_INTENT_EGRESS", "Billing intent request exceeded its scope")
    # Keep SDK metadata on the local request object. Send only the dedicated
    # credential and HTTP framing, discarding any inherited SDK headers.
    return httpx.Request(
        request.method,
        request.url,
        headers={
            "Host": request.url.host,
            "Content-Type": "application/json",
            "Authorization": f"Bearer {secret}",
        },
        content=request.content,
        extensions={"timeout": request.extensions.get("timeout", {})},
    )


async def interpret(product, features, *, conversation, key, request_hash, grant_hash, authorize):
    secret = os.environ.get(KEY_ENV, "").strip()
    menu_mode = isinstance(features, GoalMenu)
    unavailable = GoalMenuChoice(issue=UNAVAILABLE) if menu_mode else UNAVAILABLE
    if not secret or not enabled(product) or not features.cues:
        return unavailable
    projected = {"cues": features.cues, "month_slot": "selected"}
    detail = None
    if menu_mode:
        topic = features.request.topic
        if (
            features.request.window is None
            or len(features.metrics) < 2
            or not set(features.metrics) <= set(GOAL_MENU_METRICS[topic])
            or not valid_menu_metrics(features.metrics, features)
            or features.cues != (GOAL_MENU_CUES[topic],)
        ):
            return unavailable
        projected["allowed_metrics"] = features.metrics
        system, purpose = GOAL_MENU_SYSTEM, GOAL_MENU_VERSION
    else:
        if not set(features.cues) <= SAFE_CUES:
            return unavailable
        refund_scope = BILLING_REFUND_ID in features.metrics
        system = SYSTEM + REFUND_RULES if refund_scope else SYSTEM
        purpose = "billing-intent-refunds-v1" if refund_scope else VERSION
        detail = features.refund_detail.goal if features.refund_detail else None
        if detail:
            system = REFUND_DETAIL_SYSTEM
            purpose = "billing-intent-refund-detail-v1"
    prompt = json.dumps(
        projected,
        ensure_ascii=False,
        separators=(",", ":"),
    )
    messages = [SystemMessage(content=system), HumanMessage(content=prompt)]
    expected = {
        "messages": [{"role": "system", "content": system}, {"role": "user", "content": prompt}],
        "model": MODEL,
        "max_tokens": OUTPUT_TOKENS,
        "response_format": {"type": "json_object"},
        "stream": False,
        "temperature": 0,
        "thinking": {"type": "disabled"},
    }

    def verify(request):
        authorize()
        return _verify_request(request, expected, secret)

    live = Settings(
        _env_file=None,
        llm_mode="live",
        model_provider="deepseek",
        api_key=SecretStr(secret),
        model=MODEL,
        base_url=BASE_URL,
        model_routing=None,
        max_model_calls=LIMITS.calls,
        max_total_tokens=LIMITS.tokens,
        max_output_tokens=OUTPUT_TOKENS,
        max_context_tokens=LIMITS.tokens,
        max_input_chars=3072,
        model_timeout_seconds=12,
    )
    manifest = {
        "purpose": purpose,
        "model": MODEL,
        "prompt_sha256": digest(expected),
        "request_sha256": request_hash,
        "grant_sha256": grant_hash,
    }
    if menu_mode:
        manifest["menu_scope_sha256"] = digest(
            {
                "topic": features.request.topic,
                "window": features.request.window.model_dump(mode="json"),
                "currency": features.request.currency,
                "allowed_metrics": features.metrics,
            }
        )
    # Stable across retries, including a process loss between the reply and message insert.
    run_id = str(uuid5(UUID(conversation), RUN_NAMESPACE + "/" + key))
    backend = Backend(
        product.settings.runtime_database_url.get_secret_value(), run_id, product.policy.owner
    )
    try:
        with backend.lease():
            authorize()
            cap = getattr(product.policy, "billing_intent_daily_calls", None)
            backend.register(
                manifest,
                LIMITS,
                ttl_seconds=product.policy.ttl_seconds,
                admit=(lambda conn: _admit_daily(conn, backend, cap)) if cap is not None else None,
            )
            ledger = DurableLedger(backend, LIMITS)
            journal = Journal(backend, ledger, DurableArtifacts(backend))
            journal.recover()
            with tracing_context(enabled=False):
                async with httpx.AsyncClient(
                    transport=_ScopedTransport(_upstream(), verify),
                    trust_env=False,
                    follow_redirects=False,
                ) as client:
                    chat = create_chat_model(live, http_async_client=client).bind(
                        response_format={"type": "json_object"}
                    )
                    gateway = Gateway(
                        NativeTransport(chat),
                        live,
                        ledger,
                        PersistentCancellation(backend, authorize_dispatch=authorize),
                    )
                    gateway.durability = journal
                    reply = await gateway.invoke(messages, [], "root")
            return (
                goal_menu_choice(reply, features)
                if menu_mode
                else response_issue(reply, features.metrics, detail=detail)
            )
    except AgentFailure as exc:
        if exc.error.code == "BILLING_DAILY_LIMIT":
            return GoalMenuChoice(issue=DAILY_LIMIT) if menu_mode else DAILY_LIMIT
        if exc.error.code == "RECOVERY_BUSY":
            raise AgentFailure("WEB_BUSY", "Another request is interpreting this message") from None
        if exc.error.code == "RECOVERY_IDENTITY":
            raise AgentFailure(
                "WEB_IDEMPOTENCY_CONFLICT", "The interpretation inputs for this key changed"
            ) from None
        return unavailable
    finally:
        backend.close()
