"""Closed local projection from monthly billing questions to non-identifying intent cues."""

import re
import unicodedata
from dataclasses import dataclass, replace
from datetime import date
from typing import Literal

from datapilot.reporting.billing import BILLING_NET_GOAL, BillingRefundDetail
from datapilot.semantics.contracts import BILLING_METRIC_IDS, BILLING_REFUND_ID, MetricWindow


@dataclass(frozen=True)
class IntentFeatures:
    cues: tuple[str, ...]
    metrics: tuple[str, ...]
    window: MetricWindow
    net: bool = False
    refund_detail: BillingRefundDetail | None = None


GoalMenuTopic = Literal["invoicing", "collections", "payment_quality"]
GOAL_MENU_METRICS = {
    "invoicing": ("billing_valid_invoiced", "billing_void_invoiced"),
    "collections": ("billing_collected", BILLING_REFUND_ID, "billing_valid_invoiced"),
    "payment_quality": ("billing_retry_invoices", "billing_multiple_success_invoices"),
}
GOAL_MENU_CUES = {
    "invoicing": "为开票情况选择有代表性的已核准指标",
    "collections": "为回款情况选择有代表性的已核准指标",
    "payment_quality": "为付款稳定性选择有代表性的已核准指标",
}


@dataclass(frozen=True)
class GoalMenuRequest:
    topic: GoalMenuTopic
    window: MetricWindow | None
    currency: Literal["USD", "CNY"] | None
    contextual: bool


@dataclass(frozen=True)
class GoalMenu:
    request: GoalMenuRequest
    metrics: tuple[str, ...]

    @property
    def cues(self):
        return (GOAL_MENU_CUES[self.request.topic],)


_CUES = {
    "billing_valid_invoiced": ("票面金额合计", "有效发票", "按开票日期归月"),
    "billing_void_invoiced": ("票面金额合计", "已作废发票", "按开票日期归月"),
    "billing_collected": ("支付金额合计", "成功支付事件", "按付款日期归月"),
    BILLING_REFUND_ID: ("实际退回金额", "成功退款事件", "按退款完成日期归月"),
    "billing_retry_invoices": ("按发票计数", "第二次支付尝试", "按达标日期归月"),
    "billing_multiple_success_invoices": ("按发票计数", "第二笔成功支付", "按达标日期归月"),
}
# Reword a few accepted expressions into approved cues. Two synonymous requests
# can preserve different emphases without exporting arbitrary spans of text.
_EXPRESSION_CUES = (
    (re.compile(r"开了多少(?:钱|金额)|开出多少"), "询问开具票据的总金额"),
    (re.compile(r"来源状态为作废|已作废"), "按票据失效状态筛选"),
    (re.compile(r"真正支付成功|付成的也"), "强调付款完成时点"),
    (re.compile(r"一张(?:发票|票)只算一次"), "强调逐票去重"),
    (re.compile(r"只要张数"), "只需要票据数量"),
    (re.compile(r"未收款但有效"), "有效票据包含尚未回款部分"),
    (re.compile(r"加起来|总额"), "询问各笔相加的规模"),
)
_DETAIL_CUE = "列出退款期内与上一付款期对应的成功退款"
SAFE_CUES = (
    frozenset(cue for cues in _CUES.values() for cue in cues)
    | frozenset(cue for _, cue in _EXPRESSION_CUES)
    | {"用成功收款减成功退款", _DETAIL_CUE}
)

PRIVACY_ISSUE = "含有单号、客户标识或联系信息，请使用本机单票查询或移除个人筛选。"
MONTH_ISSUE = "请写明一个完整年月，并确认提问与所选窗口是同一自然月。"
AMBIGUOUS_ISSUE = (
    "请确认要查的指标。开票金额与张数不同；首次出现多笔成功付款的发票数，也不能直接判定重复扣款。"
)
UNSUPPORTED_ISSUE = (
    "问题中有尚未登记的业务条件，请调整范围。可以分别查询有效开票额、作废票面额、实收、"
    "首次出现重试或多笔成功付款的发票张数。有已审阅退款流水时，还可查退款金额和净收款。"
)

_MONTH = re.compile(r"(?<!\d)([0-9]{4})(?:年([0-9]{1,2})月份?|-(\d{2})(?![-\d]))")
_MONTH_NAMES = ("一", "二", "三", "四", "五", "六", "七", "八", "九", "十", "十一", "十二")
_MONTH_LABEL = r"1[0-2]|[1-9]|十二|十一|十|[一二三四五六七八九]"
_DETAIL_CLAUSE = re.compile(
    rf"(?P<total>[^。？?；;]+)[。？?；;]+(?:再|并|另外)?(?:把|将)?"
    rf"(?:涉及|对应|来自|关联(?:到)?)(?P<payment>上个?月|前一个月|(?:[0-9]{{4}}年)?(?:{_MONTH_LABEL})月)"
    r"(?:完成的|成功)?(?:收款|付款|支付)的(?:成功)?退款(?:记录|明细|单)?"
    r"(?:列出来|列出|单列出来|单列)(?:[。！？?!])?"
)
_DETAIL_CURRENCY = re.compile(r"(美元|人民币|USD|CNY)(?=净收款)", re.I)
_PRIVACY = re.compile(
    r"@|https?://|(?:INV|PAY|CUST)[-_A-Z0-9]+|客户(?:编号|ID|姓名)|"
    r"手机号|身份证|银行卡|邮箱|(?<![0-9])[0-9]{7,}(?![0-9])",
    re.I,
)
_UNSUPPORTED = re.compile(
    r"到账|首次失败|第一次(?:付款|支付)?失败|后来才?成功|欠款|因果|为什么|"
    r"因为|环比|同比|增长|百分比|汇率|换算|折算|"
    r"重试(?:了)?多少次|(?:付款|支付|重试)次数"
)
_AMBIGUOUS = re.compile(r"开了(?:多少|几)票|重复(?:扣款|收款|收费)")
_MENU_CONTEXT = re.compile(r"^(?:那|继续)?(?:同月|同一个月|这个月|本月|当月)(?:的)?")
_MENU_PHRASE = re.compile(
    r"(?:(?:请|帮我|给我|想|了解|看看|看一看|看一下|看下|看|查一下|查|复盘|核对|分析|"
    r"梳理|总结|推荐|选|挑)[，,：:]*)*"
    r"(?:(?P<currency>美元|人民币|USD|CNY)(?:的)?)?"
    r"(?:(?P<invoicing>开票(?:情况|表现|概况|指标)|发票(?:情况|概况))|"
    r"(?P<collections>回款(?:情况|表现|概况|指标)|收款(?:情况|表现|概况|指标))|"
    r"(?P<payment_quality>付款稳定性|支付稳定性|付款质量|支付质量|付款(?:情况|表现)|支付(?:情况|表现)))"
    r"(?:[，,、：:]*(?:(?:怎么样|如何|呢)|"
    r"(?:给我|帮我)?(?:选|挑|推荐|看)?(?:出)?(?:几个|一组|一到三个)?"
    r"(?:关键|核心|合适|有代表性)?(?:的)?指标))?"
    r"[。！？?！]*",
    re.I,
)


def is_goal_menu_followup(text):
    return bool(_MENU_CONTEXT.match(re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))))


def goal_menu_request(text, selected_window=None):
    """Recognize the whole open-ended request without selecting one plan."""
    compact = re.sub(r"\s+", "", unicodedata.normalize("NFKC", text))
    if not 0 < len(compact) <= 2000 or _PRIVACY.search(compact):
        return None
    anchors = list(_MONTH.finditer(compact))
    contextual = _MENU_CONTEXT.match(compact)
    if len(anchors) > 1 or (anchors and contextual):
        return None
    window = selected_window
    if anchors:
        anchor = anchors[0]
        year, month = int(anchor[1]), int(anchor[2] or anchor[3])
        try:
            window = MetricWindow(
                start=date(year, month, 1),
                end_exclusive=date(year + (month == 12), month % 12 + 1, 1),
            )
        except ValueError:
            return None
        if selected_window is not None and window != selected_window:
            return None
        tail = compact[anchor.end() :].removeprefix("的")
        compact = compact[: anchor.start()] + "，" + tail
    if window is not None:
        start = window.start
        try:
            next_month = date(start.year + (start.month == 12), start.month % 12 + 1, 1)
        except ValueError:
            return None
        if start.day != 1 or window.end_exclusive != next_month:
            return None
    if contextual:
        compact = compact[contextual.end() :]
    match = _MENU_PHRASE.fullmatch(compact.strip("，,"))
    if not match:
        return None
    currency = None
    if label := match["currency"]:
        currency = "USD" if label.upper() in {"USD", "美元"} else "CNY"
    topic = next(name for name in GOAL_MENU_METRICS if match[name])
    return GoalMenuRequest(topic, window, currency, bool(contextual))


# Recognize an entire measure phrase. Bare '发票', '金额' or '成功' carry no
# intent by themselves. Restrictions that follow a recognized measure must also parse.
_MEASURES = {
    BILLING_NET_GOAL: re.compile(r"净收款(?:额|金额|总额)?"),
    BILLING_REFUND_ID: re.compile(r"(?:成功|实际)?退款(?:金额|总额|额)"),
    "billing_void_invoiced": re.compile(
        r"(?:(?:来源)?状态(?:为|是))?(?:已)?作废(?:的)?(?:发票|票)?[,，]?(?:的)?"
        r"(?:票面|开票|发票)?(?:金额|总额|额)"
    ),
    "billing_valid_invoiced": re.compile(
        r"(?:有效(?:的)?发票(?:的)?(?:开票|票面)?|(?:有效)?开票)(?:金额|总额|额)"
        r"|有效(?:的)?(?:发票|票)(?:一共|总共|合计)?(?:开了|开出)(?:多少(?:钱|金额)|多少钱的票)"
        r"|开了多少(?:金额|钱)的票"
    ),
    "billing_collected": re.compile(
        r"(?:真正|实际)?(?:支付|付款)(?:已)?成功(?:的)?(?:收款)?(?:金额|总额|款项)"
        r"|(?:实际|成功)(?:收款|收了)(?:金额|总额|款项)?"
        r"|实收(?:款项|金额|总额|了多少钱)?|收款金额"
    ),
    "billing_retry_invoices": re.compile(
        r"(?:支付|付款)?重试(?:的)?发票(?:数量|数|张数)"
        r"|(?:有)?(?:多少|几)张(?:发票|票)(?:发生了?|出现了?|有过)(?:支付|付款)?重试"
    ),
    "billing_multiple_success_invoices": re.compile(
        r"(?:首次出现)?(?:多次|多笔)成功(?:收款|付款|支付)?(?:的)?发票(?:数量|数|张数)"
        r"|第(?:二|2)(?:笔|次)成功(?:收款|付款|支付)(?:出现|落)?在(?:当月|本月|这个月)"
        r"(?:的)?发票(?:共有|一共|有)?(?:几张|多少张|张数)"
    ),
}

# These phrases assert a specific business condition. Check their compatibility
# with all requested measures before returning cues. A neutral filler never
# consumes a negation, calendar basis, selection criterion or numeric threshold.
_INVOICE = frozenset(("billing_valid_invoiced", "billing_void_invoiced"))
_QUALIFIERS = (
    (re.compile(r"(?:都)?按(?:原)?开票(?:日期|日|月)(?:来)?(?:算|查|统计|归月)?"), _INVOICE),
    (re.compile(r"(?:那个月|这个月|当月)开的票里"), _INVOICE),
    (re.compile(r"未收款但有效的也(?:包括|算(?:进来)?)"), {"billing_valid_invoiced"}),
    (
        re.compile(
            r"上个?月开(?:出)?的票[,，]?(?:这个月|当月|本月)(?:付成|支付成功|付款成功)的也"
            r"(?:算进来|计入|包括)"
        ),
        {"billing_collected"},
    ),
    (
        re.compile(
            r"按第(?:二|2)次(?:支付|付款)?尝试(?:落在|发生在)(?:当月|本月|这个月)"
            r"(?:来)?(?:数|算|统计)?"
        ),
        {"billing_retry_invoices"},
    ),
    (
        re.compile(r"一张(?:发票|票)只算一次"),
        {"billing_retry_invoices", "billing_multiple_success_invoices"},
    ),
    (
        re.compile(r"(?:我想)?把这些(?:多次|多笔)成功的票挑出来核对[,，]?(?:这次)?只要张数"),
        {"billing_multiple_success_invoices"},
    ),
)
_FILLER = re.compile(
    r"帮我对一下|给我两个数就行|只想知道|我想知道|想知道|帮我|请问|核对|核算|查询|统计|计算|"
    r"看看|看一下|我在看|只看|只想看|请|查|对账|月结|的账|"
    r"这个月|那个月|当月|月度|分别|加起来|合计|共计|一共|总共|还有|以及|"
    r"又是多少|有多少|是多少|多少钱|多少|又|和|与|及|的|呢|吧|[，,。？?！!、；;：:]"
)


def _refund_detail_features(match, selected_window):
    total = match["total"]
    currency = _DETAIL_CURRENCY.search(total)
    if not currency:
        return None, "请明确净收款使用美元还是人民币。"
    total = total[: currency.start()] + total[currency.end() :]
    if not _MONTH.search(total) and selected_window:
        start = selected_window.start
        total = re.sub(
            rf"^(?:{start.month}|{_MONTH_NAMES[start.month - 1]})月",
            f"{start.year}年{start.month}月",
            total,
        )
    projected, issue = features(total, selected_window)
    if not projected or not projected.net:
        return None, issue or UNSUPPORTED_ISSUE
    try:
        detail = BillingRefundDetail.preceding_month(
            "USD" if currency[0].upper() in {"USD", "美元"} else "CNY", projected.window
        )
    except ValueError:
        return None, MONTH_ISSUE
    payment = detail.payment_window.start
    month_labels = (f"{payment.month}月", f"{_MONTH_NAMES[payment.month - 1]}月")
    if match["payment"] not in {
        "上月",
        "上个月",
        "前一个月",
        *month_labels,
        *(f"{payment.year}年{label}" for label in month_labels),
    }:
        return None, "明细查询目前仅支持净收款期间的上一个自然月付款。"
    return replace(projected, cues=(*projected.cues, _DETAIL_CUE), refund_detail=detail), None


def features(question: str, selected_window: MetricWindow | None = None):
    """Consume the whole question locally. Only members of SAFE_CUES may leave the host."""
    if not isinstance(question, str) or not 0 < len(question) <= 2000:
        return None, UNSUPPORTED_ISSUE
    text = re.sub(r"\s+", "", unicodedata.normalize("NFKC", question))
    if _PRIVACY.search(text):
        return None, PRIVACY_ISSUE
    if detail := _DETAIL_CLAUSE.fullmatch(text):
        return _refund_detail_features(detail, selected_window)
    if _UNSUPPORTED.search(text):
        return None, UNSUPPORTED_ISSUE
    if re.search(r"还是.{0,5}月", text):
        return None, MONTH_ISSUE
    if _AMBIGUOUS.search(text):
        return None, AMBIGUOUS_ISSUE
    months = list(_MONTH.finditer(text))
    if len(months) != 1:
        return None, MONTH_ISSUE
    anchor = months[0]
    year, month = int(anchor[1]), int(anchor[2] or anchor[3])
    try:
        window = MetricWindow(
            start=date(year, month, 1),
            end_exclusive=date(year + (month == 12), month % 12 + 1, 1),
        )
    except ValueError:
        return None, MONTH_ISSUE
    if selected_window is not None and selected_window != window:
        return None, MONTH_ISSUE
    # Retain a separator where the explicit month stood. A fresh word cannot
    # be constructed by concatenating fragments on opposite sides of the date.
    text = text[: anchor.start()] + "，" + text[anchor.end() :]
    # "落在三月" may restate the anchor. A different month is left unconsumed.
    text = re.sub(
        rf"(?<=在)(?:{month}|{_MONTH_NAMES[month - 1]})月",
        "当月",
        text,
    )
    selected, constraints = set(), []
    index = 0
    while index < len(text):
        for pattern, allowed in _QUALIFIERS:
            if part := pattern.match(text, index):
                constraints.append(allowed)
                break
        else:
            for metric, pattern in _MEASURES.items():
                if part := pattern.match(text, index):
                    selected.add(metric)
                    break
            else:
                part = _FILLER.match(text, index)
        if not part:
            return None, UNSUPPORTED_ISSUE
        index = part.end()
    net = BILLING_NET_GOAL in selected
    if net:
        selected.remove(BILLING_NET_GOAL)
        if selected - {"billing_collected", BILLING_REFUND_ID}:
            return None, UNSUPPORTED_ISSUE
        selected.update(("billing_collected", BILLING_REFUND_ID))
    if (
        not selected
        or ("给我两个数就行" in text and len(selected) != 2)
        or any(not selected.issubset(allowed) for allowed in constraints)
    ):
        return None, UNSUPPORTED_ISSUE
    metrics = tuple(k for k in BILLING_METRIC_IDS if k in selected)
    base_cues = [cue for metric in metrics for cue in _CUES[metric]]
    base_cues.extend(cue for pattern, cue in _EXPRESSION_CUES if pattern.search(text))
    if net:
        base_cues.append("用成功收款减成功退款")
    cues = tuple(dict.fromkeys(base_cues))
    return IntentFeatures(cues=cues, metrics=metrics, window=window, net=net), None
