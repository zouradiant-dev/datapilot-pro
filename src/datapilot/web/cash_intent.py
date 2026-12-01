"""Resolve original-currency cash totals against the host's confirmed catalog."""

import re

from pydantic import ValidationError

from datapilot.semantics.contracts import CASH_METRIC_IDS, NATIVE_CASH_CURRENCIES
from datapilot.web.chat_contracts import ChatDraft, ChatSelection
from datapilot.web.intent import parse_window, resolve

EVENT_PATTERNS = {
    "collections": r"实收|收款|回款|收了|收到|(?:native_)?(?:usd|cny)_collections|\bcollections?\b",
    "refunds": r"退款|退了|退回|(?:native_)?(?:usd|cny)_refunds|\brefunds?\b",
}
CURRENCIES = {
    "USD": r"美元|美金|(?<![a-z])usd(?![a-z])",
    "CNY": r"人民币|(?<![a-z])(?:cny|rmb)(?![a-z])",
}
GROUP = r"按原币(?:种)?|按币种|分币种|各币种"
SWITCH = r"(?:只看|仅看|切到|切换到|改看|改查)\s*"
CURRENCY_FOLLOWUP = re.compile(SWITCH + "(?:" + "|".join(CURRENCIES.values()) + ")", re.I)
FOLLOW = re.compile(r"那|继续|同样|换成|改成|改查|改为")
FX = re.compile(
    r"换汇|折合|折算|折成|换算|兑换|汇率|换成\s*(?:" + "|".join(CURRENCIES.values()) + ")", re.I
)

CASH_PERIOD = re.compile(
    r"\d{4}-\d{2}-\d{2}\s*(?:至|到|/)\s*\d{4}-\d{2}-\d{2}\s*(?:结束不含|右开|end_exclusive)"
    r"|(?<!\d)\d{4}-\d{2}(?![-\d])|(?:\d{4}\s*年\s*)?(?:\d{1,2}|[一二三四五六七八九十]+)\s*月份?"
    r"|上个月|本月|这个月",
    re.I,
)
_FILLER = re.compile(
    GROUP + "|" + SWITCH + r"|请问|请|帮我|计算|统计|汇总|查询|看看|一下|"
    r"分别|各自|各|一共|合计|总计|多少|总额|金额|实际|成功|这个期间|那|同样|继续|呢|"
    r"账单里|账单中|账单|改成|换成|改为|\b(?:total|and|how much|in|for|of)\b|"
    r"和|及|与|的|是|有|钱|了|"
    r"[\s，、,。！？?.!]",
    re.I,
)
_MONTHS = "一 二 三 四 五 六 七 八 九 十 十一 十二".split()


def _cash_window(period, today=None, previous=None):
    # Convert just a Chinese month so the existing parser keeps its explicit year.
    def month(match):
        value = match.group(1)
        return f"{_MONTHS.index(value) + 1}月" if value in _MONTHS else match.group()

    return parse_window(re.sub(r"([一二三四五六七八九十]+)月", month, period), today, previous)


def cash_window_issue(text, goals):
    windows = {(m.window.start.isoformat(), m.window.end_exclusive.isoformat()) for m in goals}
    periods = CASH_PERIOD.findall(text)
    if len(windows) != 1 or len(periods) > 1:
        return "请为收款、退款选择同一个来源日期窗口。"
    if periods:
        period = periods[0]
        if not re.search(r"\d{4}", period):
            return "请在问题中写明绝对年月或日期范围。"
        asked = _cash_window(period)
        if not asked or (asked["start"], asked["end_exclusive"]) not in windows:
            return "问题中的时间与所选指标的时间窗口不一致。"
    return None


def cash_scope_issue(text, metric_ids):
    """Only all-invoice event totals; an unrecognized qualification needs clarification."""
    if FX.search(text):
        return "请指定“只看人民币”或“只看美元”来筛选原币流水。折算需要另行确认汇率口径。"
    ids = set(metric_ids)
    native = ids.intersection(NATIVE_CASH_CURRENCIES)
    if native and ids != native:
        return "请选择同一套已确认的原币收退款指标。"
    events = {m.rsplit("_", 1)[1] for m in ids}
    units = {NATIVE_CASH_CURRENCIES.get(m, "USD") for m in ids}
    currencies = {c for c, pattern in CURRENCIES.items() if re.search(pattern, text, re.I)}
    if re.search(GROUP, text):
        currencies = currencies or set(CURRENCIES)
    if not currencies and native and not FOLLOW.search(text):
        currencies = set(CURRENCIES)
    if (currencies and units != currencies) or (native and len(ids) != len(events) * len(units)):
        return "请确认所需的原币指标。美元和人民币分别列示，每种币种均须有对应的已确认指标。"
    remainder = CASH_PERIOD.sub("", text)
    if "collections" in events:
        remainder = re.sub(r"按(?:来源)?(?:付款|收款)日(?:期)?", "", remainder)
    if "refunds" in events:
        remainder = re.sub(r"按(?:来源)?退款日(?:期)?", "", remainder)
    mentioned = set()
    for kind, pattern in EVENT_PATTERNS.items():
        remainder, count = re.subn(pattern, "", remainder, flags=re.I)
        if count:
            mentioned.add(kind)
    if mentioned and mentioned != events:
        return "提问与所选的收款、退款指标不一致，请分别确认。"
    if len(units) > 1 and len(mentioned) > 1:
        # Different measures qualified separately (USD receipts, CNY refunds) do not
        # authorize the Cartesian product. Ask for a separate query for each.
        parts = re.split(r"[，,、；;]|和|与|及", text)
        qualified = [
            part
            for part in parts
            if any(re.search(p, part, re.I) for p in CURRENCIES.values())
            and any(re.search(p, part, re.I) for p in EVENT_PATTERNS.values())
        ]
        if len(qualified) > 1:
            return "请分别查询各币种的不同项目，或明确按原币分别统计收款和退款。"
    for pattern in CURRENCIES.values():
        remainder = re.sub(pattern, "", remainder, flags=re.I)
    if _FILLER.sub("", remainder):
        return (
            "请确认是否按原币查询收款或退款总额。"
            "当前按来源事件日分别汇总，未启用换汇、银行结算或明细筛选。"
        )
    return None


def resolve_chat(text, selection, datasets, *, today, previous=None):
    if (
        selection.document_facts_independent
        and selection.metric_id is not None
        and selection.metric_id not in CASH_METRIC_IDS
    ):
        # Independent document facts can mention cash events unrelated to the selected metric.
        return resolve(text, selection, datasets, today=today, previous=previous)

    events = [e for e, pattern in EVENT_PATTERNS.items() if re.search(pattern, text, re.I)]
    follow = bool(CURRENCY_FOLLOWUP.search(text) or FOLLOW.search(text))
    prior = previous.get("metrics", []) if follow and previous else []
    if any(m["metric_id"] not in CASH_METRIC_IDS for m in prior):
        prior = []
    if (
        prior
        and selection.dataset_id
        and any(
            (m["dataset_id"], m["dataset_version"])
            != (selection.dataset_id, selection.dataset_version)
            for m in prior
        )
    ):
        prior = []
    if not events and prior:
        events = list(dict.fromkeys(m["metric_id"].rsplit("_", 1)[1] for m in prior))
    if not events and selection.metric_id not in CASH_METRIC_IDS:
        if FX.search(text) and not re.search(r"文档|资料|\.(?:md|txt)\b", text, re.I):
            return ChatDraft(missing=["请明确是否要筛选原币流水。折算需要另行确认汇率口径。"])
        return resolve(text, selection, datasets, today=today, previous=previous)
    if selection.metric_id is None and re.search(r"文档|资料|\.(?:md|txt)\b", text, re.I):
        doc = resolve(text, selection, datasets, today=today, previous=previous)
        if doc.request and not doc.request.metrics:
            return doc
    if selection.metric_id is not None and selection.metric_id not in CASH_METRIC_IDS:
        return ChatDraft(missing=["提问与所选指标不一致，请确认所需的收退款指标。"])
    chosen = selection.dataset_id, selection.dataset_version
    if chosen[0] is None and prior:
        chosen = prior[0]["dataset_id"], prior[0]["dataset_version"]
        selection = selection.model_copy(
            update={"dataset_id": chosen[0], "dataset_version": chosen[1]}
        )
    eligible = [
        d
        for d in datasets
        if chosen[0] is None or (d["schema"]["dataset_id"], d["schema"]["version"]) == chosen
    ]
    if len(eligible) != 1:
        return ChatDraft(missing=["请选择当前已授权的账单 Dataset 和版本。"])
    prior_ids = [m["metric_id"] for m in prior]
    currencies = {c for c, p in CURRENCIES.items() if re.search(p, text, re.I)}
    uses_native = any(m["metric_id"] in NATIVE_CASH_CURRENCIES for m in eligible[0]["metrics"])
    if prior_ids and not currencies and not re.search(GROUP, text):
        uses_native = any(m in NATIVE_CASH_CURRENCIES for m in prior_ids)
        currencies = {NATIVE_CASH_CURRENCIES.get(m, "USD") for m in prior_ids}
    if selection.metric_id:
        requested = [selection.metric_id]
    elif uses_native:
        requested = [
            m
            for m, c in NATIVE_CASH_CURRENCIES.items()
            if (not currencies or c in currencies) and m.rsplit("_", 1)[1] in events
        ]
    else:
        requested = [f"usd_{e}" for e in events]
    if issue := cash_scope_issue(text, requested):
        return ChatDraft(missing=[issue])
    periods = CASH_PERIOD.findall(text)
    if periods:
        if len(periods) != 1:
            return ChatDraft(missing=["请确认一个日期窗口；收款与退款可以在同一窗口内分别核验。"])
        asked_window = _cash_window(periods[0], today, prior[0] if prior else None)
        if not asked_window:
            return ChatDraft(missing=["请写明绝对年月或完整的右开日期范围。"])
        if not re.search(r"\d{4}", periods[0]):
            return ChatDraft(
                missing=[f"请用明确年月 {asked_window['start'][:7]} 提问，以固定报告窗口。"]
            )
        if selection.window and asked_window != selection.window.model_dump(mode="json"):
            return ChatDraft(missing=["问题中的时间与选择窗口不一致，请确认一个完整时间范围。"])
    elif prior and not selection.window:
        asked_window = prior[0]["window"]
        if any(m["window"] != asked_window for m in prior):
            return ChatDraft(missing=["上次问题含多个窗口，请指定这次的年月。"])
    else:
        asked_window = None
    if asked_window:
        try:
            selection = ChatSelection.model_validate(
                {**selection.model_dump(), "window": asked_window}
            )
        except ValidationError:
            return ChatDraft(missing=["请确认有效的日期和右开边界。"])
    goals = []
    versions = {m["metric_id"]: m["metric_version"] for m in prior}
    for metric_id in requested:
        selected = selection.model_copy(
            update={
                "metric_id": metric_id,
                "metric_version": selection.metric_version or versions.get(metric_id),
            }
        )
        draft = resolve(text, selected, eligible, today=today)
        if not draft.request:
            return draft
        goal = draft.request.metrics[0].model_copy(update={"goal_id": f"metric_{len(goals) + 1}"})
        goals.append(goal)
    mapping_versions = {g.semantic_version for g in goals}
    if (
        prior
        and selection.metric_id is None
        and any(m in NATIVE_CASH_CURRENCIES for m in requested)
    ):
        mapping_versions.update(m["semantic_version"] for m in prior)
    if len(mapping_versions) != 1:
        return ChatDraft(missing=["请为同一份账单选择同一已确认字段映射版本下的原币指标。"])
    # The original rule bound each goal against this authorized catalog and window.
    # Rebuild document associations across all requested original-currency totals.
    documents = draft.request.documents
    if documents:
        documents = documents.model_copy(update={"metric_goals": [goal.goal_id for goal in goals]})
    request = draft.request.model_copy(update={"metrics": goals, "documents": documents})
    return ChatDraft(request=request, notes=draft.notes)
