"""Host resolution of explicit, monthly invoice/payment reconciliation requests."""

import re
import unicodedata
from datetime import date

from datapilot.reporting.billing import BILLING_NET_GOAL
from datapilot.semantics.contracts import BILLING_REFUND_ID, MetricRequest, MetricWindow
from datapilot.web.billing_cues import (
    AMBIGUOUS_ISSUE,
    GOAL_MENU_METRICS,
    MONTH_ISSUE,
    GoalMenu,
    features,
)
from datapilot.web.chat_contracts import (
    BillingClarification,
    BillingClarificationMeasure,
    ChatDraft,
)
from datapilot.web.contracts import CreateTask

MONTH = re.compile(r"(?<!\d)(\d{4})\s*(?:年\s*(\d{1,2})\s*月份?|-(\d{2})(?![-\d]))")
BILLING_QUESTION = re.compile(
    r"开票金额|开了多少票|有效开票|作废(?:开票|发票|金额)|重试发票|重复收款|多次成功|退款金额|净收款"
)
MEASURES = {
    BILLING_NET_GOAL: r"净收款(?:额|金额|总额)?",
    "billing_valid_invoiced": (
        r"(?:有效)?开票(?:金额|总额)|有效发票金额|开了多少(?:金额的票|钱的票)"
    ),
    "billing_void_invoiced": r"作废(?:开票|发票)?(?:金额|总额)",
    "billing_collected": (
        r"(?:实际|成功)(?:收款|收了)(?:金额|总额)?|实收(?:款项|金额|总额)?|收款金额"
    ),
    BILLING_REFUND_ID: r"(?:成功|实际)?退款(?:金额|总额|额)",
    "billing_retry_invoices": r"(?:支付|付款)?重试(?:的)?发票(?:数(?:量)?|张数)",
    "billing_multiple_success_invoices": (
        r"(?:首次出现)?多次成功(?:收款|付款|支付)?(?:的)?发票(?:数(?:量)?|张数)"
    ),
}
MEASURE_PHRASE = re.compile("|".join(f"(?P<{name}>{phrase})" for name, phrase in MEASURES.items()))
FILLER = re.compile(
    r"请问|帮我|请|核对|核算|查询|计算|统计|看看|一下|分别|合计|共计|一共|"
    r"是否|是多少钱|多少钱|是多少|多少|有|和|及|与|是|的|呢|[？?。.！!，,、；;\s]"
)

METRIC_QUESTION_LABELS = {
    "billing_valid_invoiced": "有效开票金额",
    "billing_void_invoiced": "作废开票金额",
    "billing_collected": "实际收款",
    BILLING_REFUND_ID: "退款金额",
    "billing_retry_invoices": "重试发票数",
    "billing_multiple_success_invoices": "多次成功付款发票数",
}


def canonical_question(metrics, window, *, net=False):
    words = "净收款" if net else "、".join(METRIC_QUESTION_LABELS[metric] for metric in metrics)
    return f"{window.start.year:04d}年{window.start.month}月{words}是多少？"


def clarification_for(text, pair, issue):
    """Only offer choices when the entire unresolved question is understood."""
    if issue not in (AMBIGUOUS_ISSUE, MONTH_ISSUE):
        return None
    compact = unicodedata.normalize("NFKC", text).strip()
    months = list(MONTH.finditer(compact))
    if issue == AMBIGUOUS_ISSUE and len(months) == 1:
        match = months[0]
        year, month = int(match[1]), int(match[2] or match[3])
        try:
            start = date(year, month, 1)
        except ValueError:
            return None
        body = compact[: match.start()] + compact[match.end() :]
        body = re.sub(r"[\s,，。.!！?？]+", "", body)
        prefix = r"(?:请问|请|帮我|查一下|查|我们|到底)*"
        if re.fullmatch(prefix + r"开了(?:多少|几)票", body):
            kind = "invoice_basis"
        elif re.fullmatch(prefix + r"(?:有无|有没有|是否有|有)?重复(?:收款|扣款|收费)", body):
            kind = "repeat_payment"
        else:
            return None
        return BillingClarification(
            kind=kind, billing_pair=pair, window_month=f"{start.year:04d}-{start.month:02d}"
        )
    if issue != MONTH_ISSUE or months:
        return None
    partial = re.match(r"^([0-9]{1,2}|十一|十二|[一二三四五六七八九十])\s*月(?:份)?", compact)
    month_hint = None
    if partial:
        names = ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二")
        label = partial[1]
        month_hint = int(label) if label.isdecimal() else names.index(label) + 1
        if not 1 <= month_hint <= 12:
            return None
        compact = compact[partial.end() :]
    projected, _ = features(f"2000年{month_hint or 1}月{compact}")
    if projected is None or projected.net:
        return None
    return BillingClarification(
        kind="missing_month",
        billing_pair=pair,
        month_hint=month_hint,
        measures=[
            BillingClarificationMeasure(id=metric, label=METRIC_QUESTION_LABELS[metric])
            for metric in projected.metrics
        ],
    )


def billing_question(text, selected_window=None):
    """Return fixed measures/window or one clarification; never ignore an extra qualifier."""
    months = list(MONTH.finditer(text))
    if len(months) != 1:
        return [], None, "请写明一个完整年月，例如“2025年5月有效开票金额和实际收款是多少？”"
    match = months[0]
    year, month = int(match[1]), int(match[2] or match[3])
    try:
        window = MetricWindow(
            start=date(year, month, 1), end_exclusive=date(year + (month == 12), month % 12 + 1, 1)
        )
    except ValueError:
        return [], None, "请确认有效的年月。"
    if selected_window and window != selected_window:
        return [], None, "提问的年月与所选窗口不同，请确认同一自然月。"
    remaining = text[: match.start()] + text[match.end() :]
    if "开了多少票" in remaining:
        return (
            [],
            None,
            "“开了多少票”指开票金额还是发票张数？查询金额请写“有效开票金额”；当前未登记开票张数。",
        )
    if "重复收款" in remaining:
        return (
            [],
            None,
            (
                "请确认要查“首次出现多次成功付款的发票数”，还是核对某张发票的付款明细。"
                "月度指标只在第二次成功付款的月份计一次，以后月份发生的第三笔成功付款不会再次计数。"
            ),
        )
    # Match full phrases in source order so “开票金额” inside “作废开票金额” cannot
    # acquire a second meaning. Keep goal order stable for review and replay.
    matches = {m.lastgroup for m in MEASURE_PHRASE.finditer(remaining)}
    if BILLING_NET_GOAL in matches:
        matches.remove(BILLING_NET_GOAL)
        if matches - {"billing_collected", BILLING_REFUND_ID}:
            return [], None, "请单独查询该月净收款，再查询其他指标。"
        matches.update(("billing_collected", BILLING_REFUND_ID))
    metrics = [metric for metric in MEASURES if metric in matches]
    if not metrics or FILLER.sub("", MEASURE_PHRASE.sub("", remaining)):
        return (
            [],
            None,
            "请明确需要的已登记指标：有效开票金额、作废开票金额、实际收款、重试发票数或多次成功付款发票数。",
        )
    return metrics, window, None


def role_mapping(dataset, pin, role):
    if (dataset["schema"]["dataset_id"], dataset["schema"]["version"]) != (
        pin.dataset_id,
        pin.dataset_version,
    ):
        return None
    return next(
        (
            entity
            for s in dataset["semantics"]
            if s["semantic_version"] == pin.semantic_version
            for entity in s["definition"]["entities"]
            if entity["entity"] == role
        ),
        None,
    )


def _registered_billing_metric(dataset, pin, role, metric_id, pair):
    mapping = role_mapping(dataset, pin, role) if dataset else None
    if not mapping:
        return None, None, "所选快照缺少相应的已确认业务映射。"
    if pair.currency is not None and "currency" not in mapping["fields"]:
        return None, None, "按原币对账需要映射来源中的逐行币种列。"
    versions = [
        m
        for m in dataset["metrics"]
        if m["metric_id"] == metric_id
        and m["semantic_version"] == pin.semantic_version
        and pair.allows_metric(m["definition"]["policy"], m["definition"]["currency"])
        and (
            not mapping.get("currency_constant")
            or m["definition"]["currency"] == mapping["currency_constant"]
        )
    ]
    if not versions:
        return None, None, f"请先为所选语义版本登记并确认指标 {metric_id}。"
    if len({m["definition"]["currency"] for m in versions}) != 1:
        return None, None, "此映射存在多个已登记币种，请选择已确认单一币种的语义版本。"
    # Registry versions are monotonically allocated. Review pins the selected version.
    return mapping, max(versions, key=lambda m: m["metric_version"]), None


def eligible_goal_menu(request, pair, datasets):
    """Offer only already confirmed measures that can bind to the selected month."""
    if request.window is None:
        return GoalMenu(request, ())
    by_id = {d["schema"]["dataset_id"]: d for d in datasets}
    metrics = []
    start = request.window.start.isoformat()
    end = request.window.end_exclusive.isoformat()
    for metric_id in GOAL_MENU_METRICS[request.topic]:
        pin, role = pair.metric_source(metric_id)
        if pin is None:
            continue
        mapping, metric, _ = _registered_billing_metric(
            by_id.get(pin.dataset_id), pin, role, metric_id, pair
        )
        if (
            metric
            and mapping["coverage_start"] <= start < end <= mapping["coverage_end_exclusive"]
            and (not request.currency or metric["definition"]["currency"] == request.currency)
            and (
                metric_id not in {"billing_retry_invoices", "billing_multiple_success_invoices"}
                or mapping["history_complete"]
            )
        ):
            metrics.append(metric_id)
    if request.topic == "collections" and "billing_collected" not in metrics:
        return GoalMenu(request, ())
    return GoalMenu(request, tuple(metrics))


def goal_menu_clarification(menu, pair, issue):
    if not menu.metrics:
        return ChatDraft(missing=[issue])
    return ChatDraft(
        missing=[issue],
        billing_clarification=BillingClarification(
            kind="choose_measures",
            billing_pair=pair,
            window_month=menu.request.window.start.strftime("%Y-%m"),
            measures=[
                BillingClarificationMeasure(id=metric, label=METRIC_QUESTION_LABELS[metric])
                for metric in menu.metrics
            ],
        ),
    )


def resolve_billing_chat(text, selection, datasets, *, refund_detail=None):
    pair = selection.billing_pair
    if not pair:
        return ChatDraft(
            missing=["请在“发票与支付对账”内分别选择已授权的发票与支付快照，确认同一账套。"]
        )
    ids, window, issue = billing_question(text, selection.window)
    if issue:
        return ChatDraft(missing=[issue])
    by_id = {d["schema"]["dataset_id"]: d for d in datasets}
    goals = []
    for metric_id in ids:
        pin, role = pair.metric_source(metric_id)
        if pin is None:
            return ChatDraft(missing=["请先选择已审阅的独立退款流水快照。"])
        _, m, issue = _registered_billing_metric(
            by_id.get(pin.dataset_id), pin, role, metric_id, pair
        )
        if issue:
            return ChatDraft(missing=[issue])
        if refund_detail and m["definition"]["currency"] != refund_detail.currency:
            return ChatDraft(missing=["所选收款和退款来源与问题中的币种不同，请核对原币版本。"])
        goals.append(
            MetricRequest(
                **pin.model_dump(),
                goal_id=f"metric_{len(goals) + 1}",
                metric_id=metric_id,
                metric_version=m["metric_version"],
                window=window,
            )
        )
    notes = [
        "有效开票按开票日，实收按成功付款日。各项分别保留来源单位；失败尝试不计入实收。",
        "重试和多次成功分别归于第二次尝试与第二次成功的月份。多次成功需要逐单核对。",
    ]
    if refund_detail:
        notes.append(
            f"退款清单取 {refund_detail.refund_window.start:%Y-%m} 内成功退款，"
            f"只列原付款发生于 {refund_detail.payment_window.start:%Y-%m} 的 "
            f"{refund_detail.currency} 记录。"
        )
    return ChatDraft(
        request=CreateTask(
            question=text, billing_pair=pair, metrics=goals, billing_refund_detail=refund_detail
        ),
        notes=notes,
    )
