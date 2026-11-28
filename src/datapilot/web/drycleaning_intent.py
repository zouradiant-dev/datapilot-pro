"""Opt-in DeepSeek interpretation for a bounded, locally filtered POS vocabulary."""

import json
import os
import re
from uuid import UUID, uuid5

import httpx
from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import SecretStr

from datapilot.config import Settings
from datapilot.contracts import AgentFailure
from datapilot.ingestion.common import digest
from datapilot.llm.provider import create_chat_model
from datapilot.operations.drycleaning import _window
from datapilot.orchestration.contracts import BudgetLimits
from datapilot.orchestration.model import Gateway, NativeTransport
from datapilot.persistence.backend import Backend, DurableArtifacts, DurableLedger
from datapilot.persistence.journal import Journal
from datapilot.persistence.session import PersistentCancellation

KEY_ENV = "DATAPILOT_P9_DEEPSEEK_API_KEY"
MODEL = "deepseek-flash"
BASE_URL = "https://api.deepseek.com"
VERSION = "drycleaning-intent-v1"
METRICS = {
    "订单金额": "订单金额",
    "订单总额": "订单金额",
    "卖了多少钱": "订单金额",
    "订单笔数": "订单笔数",
    "订单量": "订单笔数",
    "订单数": "订单笔数",
    "多少单": "订单笔数",
    "几单": "订单笔数",
    "笔数": "订单笔数",
    "实收": "实收",
    "收款": "实收",
    "收了多少钱": "实收",
    "充值": "充值",
    "储值": "充值",
    "会员消费": "会员消费",
    "余额消费": "会员消费",
    "消费": "会员消费",
    "退款": "退款",
    "退了多少": "退款",
    "收衣": "收衣",
    "取衣": "取衣",
}
MODIFIERS = {
    "按月",
    "按日",
    "按天",
    "每天",
    "每日",
    "普通订单",
    "会员订单",
    "部分",
    "跨月",
    "按支付方式",
    "支付方式",
    "现金",
    "微信",
    "支付宝",
    "原单类型",
    "原交易类型",
}
FILLERS = {
    "请问",
    "请",
    "给我",
    "帮我",
    "统计",
    "看看",
    "看一下",
    "看",
    "查询",
    "汇总",
    "普通",
    "订单",
    "会员",
    "多少",
    "有",
    "和",
    "及",
    "与",
    "分别",
    "的",
    "如何",
    "一共",
    "各月",
    "多少钱",
    "金额",
    "合计",
    "了",
    "是",
    "一下",
    "按",
}
VOCABULARY = re.compile(
    "|".join(
        re.escape(word)
        for word in sorted(set(METRICS) | MODIFIERS | FILLERS, key=lambda x: (-len(x), x))
    )
)
MONTH = re.compile(
    r"(?<!\d)(?:\d{4}年\s*)?(?:\d{1,2}|[一二三四五六七八九十]{1,2})\s*月"
    r"|(?<!\d)\d{4}[-/]\d{1,2}(?![\d/-])"
)
SYSTEM = (
    "Interpret the supplied fixed POS vocabulary. Return only a JSON object "
    'with key "metrics", whose value is a list of the applicable labels from '
    '"allowed". Include each distinct indicated metric once. No other keys or text.'
)


def enabled(settings):
    return bool(os.environ.get(KEY_ENV, "").strip() and settings.runtime_database_url)


def features(question):
    if any(term + "退款" in question for term in ("普通订单", "会员消费", "会员订单", "充值")):
        return None
    window = _window(question)
    if window is False:
        return None
    body = MONTH.sub("", question) if window else question
    body = re.sub(r"[\s，。？！、,.?!]+", "", body)
    if not body or len(body) > 80:
        return None
    words = []
    offset = 0
    while offset < len(body):
        match = VOCABULARY.match(body, offset)
        if not match:
            return None
        words.append(match[0])
        offset = match.end()
    cues = tuple(word for word in words if word in METRICS)
    if "消费" in cues and "会员" not in words:
        return None
    allowed = tuple(sorted({METRICS[word] for word in cues}))
    if not allowed:
        return None
    return cues, allowed, tuple(word for word in words if word in MODIFIERS), window


def canonical_reply(content, allowed, modifiers, window):
    try:
        data = json.loads(content)
        if not isinstance(data, dict) or set(data) != {"metrics"}:
            return None
        metrics = data["metrics"]
        if not isinstance(metrics, list) or not all(isinstance(item, str) for item in metrics):
            return None
        if sorted(metrics) != list(allowed):
            return None
    except (TypeError, ValueError):
        return None
    # Keep the original date and filters local. The model cannot override either.
    prefix = ""
    if window:
        year, month = window
        prefix = (f"{year}年" if year else "") + f"{month}月"
    return prefix + " ".join((*modifiers, *metrics))


async def interpret(question, settings, *, upload_id, owner, authorize):
    parsed = features(question)
    if parsed is None or not enabled(settings):
        return None
    cues, allowed, modifiers, window = parsed
    payload = {"cues": cues, "allowed": allowed}
    prompt = json.dumps(payload, ensure_ascii=False)
    limits = BudgetLimits(calls=1, tokens=1024)
    live = Settings(
        _env_file=None,
        llm_mode="live",
        model_provider="deepseek",
        api_key=SecretStr(os.environ[KEY_ENV]),
        model=MODEL,
        base_url=BASE_URL,
        max_model_calls=1,
        max_total_tokens=1024,
        max_output_tokens=96,
        max_context_tokens=1024,
        max_input_chars=2048,
        model_timeout_seconds=12,
    )
    manifest = {"purpose": VERSION, "model": MODEL, "payload_sha256": digest(payload)}
    run_id = str(uuid5(UUID(str(upload_id)), digest(manifest)))
    backend = Backend(settings.runtime_database_url.get_secret_value(), run_id, owner)
    try:
        with backend.lease():
            backend.register(manifest, limits)
            ledger = DurableLedger(backend, limits)
            journal = Journal(backend, ledger, DurableArtifacts(backend))
            journal.recover()
            async with httpx.AsyncClient(trust_env=False, follow_redirects=False) as client:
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
                reply = await gateway.invoke(
                    [SystemMessage(content=SYSTEM), HumanMessage(content=prompt)], [], "root"
                )
            if reply.tool_calls or reply.invalid_tool_calls:
                return None
            return canonical_reply(reply.content, allowed, modifiers, window)
    except (AgentFailure, ValueError):
        return None
    finally:
        backend.close()
