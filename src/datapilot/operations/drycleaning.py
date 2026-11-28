"""Deterministic questions over the confirmed local POS export layout."""

import re
from collections import defaultdict
from datetime import date, datetime

from datapilot.contracts import AgentFailure

DETAIL_SHEET = "干洗店数据"
HEADERS = (
    "日期",
    "单号",
    "交易类型",
    "支付方式",
    "会员账号",
    "订单金额",
    "实收",
    "充值",
    "会员消费",
    "退款",
    "收衣时间",
    "取衣时间",
)

(
    DATE,
    ORDER_ID,
    KIND,
    METHOD,
    _,
    ORDER_AMOUNT,
    RECEIPT,
    RECHARGE,
    SPEND,
    REFUND,
    RECEIVED,
    PICKED,
) = range(len(HEADERS))
ORDER_TYPES = {"普通订单", "会员消费"}
TRANSACTION_TYPES = ORDER_TYPES | {"充值", "退款"}
PAYMENT_METHODS = {"现金", "微信", "支付宝", "会员余额", "原路退回"}
EXTERNAL_METHODS = {"现金", "微信", "支付宝"}
MONTH_NAMES = (
    "一",
    "二",
    "三",
    "四",
    "五",
    "六",
    "七",
    "八",
    "九",
    "十",
    "十一",
    "十二",
)
COLUMN_DIFFERENCE = r"实收列\s*(?:合计\s*)?(?:减(?:去)?|扣除|[-－])\s*退款列(?:\s*合计)?"
MONTH_OR_GROUP = r"(?:(?:\d{4}年\s*)?[0-9一二三四五六七八九十]{1,2}\s*月份?|\d{4}[-/]\d{1,2}|按月)"
COLUMN_DIFFERENCE_QUESTION = re.compile(
    rf"(?:请\s*)?(?:计算(?:一下)?\s*)?{MONTH_OR_GROUP}\s*(?:的\s*)?"
    rf"{COLUMN_DIFFERENCE}\s*[？?。]?"
)


def _result(status, message, rows=None):
    return {"status": status, "message": message, "rows": rows or []}


def _malformed():
    return AgentFailure("DRYCLEANING_DATA_INVALID", "报表中的必要金额、时间或字段格式不正确。")


def _day(value):
    try:
        if value and re.fullmatch(r"\d{4}-\d{2}-\d{2}", value):
            return date.fromisoformat(value)
        if value and re.fullmatch(r"\d{4}-\d{2}-\d{2}[ T]\d{2}:\d{2}.*", value):
            # Calendar periods follow the exported POS date. A source offset must be
            # reviewed before it can be converted into another business date.
            moment = datetime.fromisoformat(value)
            if moment.utcoffset() is None:
                return moment.date()
    except ValueError:
        pass
    raise _malformed()


def _cents(value):
    if value is None or not re.fullmatch(r"[0-9]{1,13}(?:\.[0-9]{1,2})?", value):
        raise _malformed()
    whole, _, fraction = value.partition(".")
    return int(whole) * 100 + int(fraction.ljust(2, "0"))


def _window(question):
    mentions = re.findall(
        r"(?<!\d)(?:(\d{4})年\s*)?([0-9]{1,2}|[一二三四五六七八九十]{1,2})\s*月|"
        r"(?<!\d)(\d{4})[-/](\d{1,2})(?![\d/-])",
        question,
    )
    if mentions:
        if len(mentions) != 1:
            return False
        y_chinese, m_chinese, y_iso, m_iso = mentions[0]
        year, month_text = y_chinese or y_iso, m_chinese or m_iso
        if not month_text.isdecimal() and month_text not in MONTH_NAMES:
            return False
        month = int(month_text) if month_text.isdecimal() else MONTH_NAMES.index(month_text) + 1
        if not 1 <= month <= 12 or year == "0000":
            return False
        return (int(year) if year else None), month
    if any(word in question for word in ("上月", "本月", "上个月", "这个月", "近", "年", "季度")):
        return False
    return None


def _format_cents(value):
    absolute = abs(value)
    return f"{'-' if value < 0 else ''}{absolute // 100}.{absolute % 100:02d}"


def _questions(question):
    goals = set()
    if "订单金额" in question or "订单总额" in question:
        goals.add("订单金额")
    if any(term in question for term in ("笔数", "订单量", "订单数", "多少单", "几单")):
        goals.add("订单笔数")
    for label in ("实收", "充值", "退款", "收衣", "取衣"):
        if label in question:
            goals.add(label)
    if "会员消费" in question or ("会员" in question and "消费" in question):
        goals.add("会员消费")
    return goals


def _linked_refund_events(originals, refunds, question, original_types):
    totals = defaultdict(int)
    events = []
    partial = "部分" in question
    cross_month = "跨月" in question
    by_original_day = "原单日期" in question or "原交易日期" in question
    for order, posted, day, amount in refunds:
        matches = originals[order]
        if len(matches) != 1:
            return None
        original = matches[0]
        original_day = _day(original[DATE])
        original_kind = original[KIND]
        original_amount = _cents(
            original[{"普通订单": RECEIPT, "会员消费": SPEND, "充值": RECHARGE}[original_kind]]
        )
        totals[order] += amount
        if original_day > day or totals[order] > original_amount:
            return None
        if len(original[DATE]) > 10 and len(posted) > 10:
            if datetime.fromisoformat(original[DATE]) > datetime.fromisoformat(posted):
                return None
        if original_types and original_kind not in original_types:
            continue
        if partial and amount >= original_amount:
            continue
        if cross_month and (day.year, day.month) == (original_day.year, original_day.month):
            continue
        events.append(("退款", original_day if by_original_day else day, original_kind, amount))
    return events


def answer(question: str, rows: list) -> dict:
    """Answer only supported questions. The caller pins and authorizes the source."""
    column_difference = COLUMN_DIFFERENCE_QUESTION.fullmatch(question.strip()) is not None
    if not column_difference and re.search(
        r"实收(?:列)?\s*(?:合计\s*)?(?:减|扣除|[-－])", question
    ):
        return _result("unsupported", "请写明月份和报表列，例如「十月份实收列减退款列」。")
    if "退款" in question and any(word in question for word in ("营收", "收入")):
        return _result(
            "unavailable",
            "「总收入」需要先确认口径。若想按报表做减法，请问「十月份实收列减退款列」。"
            "实收列可能含会员充值，退款列可能含退回会员余额。",
        )
    if any(
        word in question for word in ("利润", "超时", "净实收", "外部实收", "净收", "营收", "收入")
    ):
        return _result("unavailable", "当前报表缺少核算该指标所需的口径或字段。")
    if any(word in question for word in ("为什么", "原因", "客单价", "未取衣", "单号", "会员账号")):
        return _result("unsupported", "当前可提供已确认口径的汇总。")
    original_types = {kind for kind in TRANSACTION_TYPES - {"退款"} if kind + "退款" in question}
    goal_text = question
    for kind in original_types:
        goal_text = goal_text.replace(kind + "退款", "退款")
    goals = _questions(goal_text)
    if not goals:
        return _result(
            "unsupported", "可查询订单金额和笔数、普通订单实收、充值、会员消费、退款和收取衣。"
        )
    window = _window(question)
    if window is False or re.search(
        r"月\s*(?:\d{1,2}\s*[日号]|[上中下]旬)|\d{4}[-/]\d{1,2}[-/]\d{1,2}", question
    ):
        return _result("unsupported", "请提供一个月份，例如 2026-11，或选择按月、按日汇总。")
    if "实收" in goals and any(
        word in question for word in ("会员实收", "余额实收", "总实收", "全部实收")
    ):
        return _result("unavailable", "当前只支持普通订单实收。")
    linked_refunds = "退款" in goals and (
        original_types
        or any(word in question for word in ("原单", "原订单", "原交易", "原类型", "部分", "跨月"))
    )
    by_day = any(word in question for word in ("按日", "每天", "每日", "按天"))
    method_filter = {method for method in EXTERNAL_METHODS if method in question}
    group_methods = bool(method_filter) or any(term in question for term in ("支付方式", "按方式"))
    if "退款" in goals and group_methods:
        return _result("unavailable", "退款记录未确认实际退款渠道。")
    if goals & {"订单金额", "订单笔数"} and "实收" not in goals and group_methods:
        return _result("unavailable", "订单可能采用多种支付方式，无法按该方式归属订单。")
    order_types = {
        kind
        for kind, phrase in (("普通订单", "普通订单"), ("会员消费", "会员订单"))
        if phrase in goal_text
    } or ORDER_TYPES
    order_values, order_events, postings = {}, {}, {}
    originals, refunds = defaultdict(list), []
    observed_years = set()
    events = []
    for row in rows:
        if not isinstance(row, (tuple, list)) or len(row) != len(HEADERS):
            raise _malformed()
        if any(value is not None and not isinstance(value, str) for value in row):
            raise _malformed()
        row = tuple(value.strip() or None if value else None for value in row)
        kind, order = row[KIND], row[ORDER_ID]
        if kind not in TRANSACTION_TYPES or (row[METHOD] and row[METHOD] not in PAYMENT_METHODS):
            raise _malformed()
        if column_difference:
            day = _day(row[DATE])
            if window and (day.month != window[1] or window[0] not in (None, day.year)):
                continue
            received = _cents(row[RECEIPT]) if row[RECEIPT] or kind in {"普通订单", "充值"} else 0
            refunded = _cents(row[REFUND]) if row[REFUND] or kind == "退款" else 0
            if received or refunded:
                if not order:
                    raise _malformed()
                key = kind, order, row[DATE], row[METHOD]
                if key in postings:
                    return _result("unavailable", "发现无法唯一识别的重复流水，需要核对交易记录。")
                postings[key] = received - refunded
            events.extend(
                (
                    ("实收列合计", day, "", received),
                    ("退款列合计", day, "", refunded),
                    ("实收减退款（报表口径）", day, "", received - refunded),
                )
            )
            continue
        if window and window[0] is None and row[DATE]:
            day = _day(row[DATE])
            if day.month == window[1]:
                observed_years.add(day.year)
        if linked_refunds and kind != "退款" and order:
            originals[order].append(row)
        if kind in order_types and goals & {"订单金额", "订单笔数"}:
            if not order:
                raise _malformed()
            day = _day(row[DATE])
            amount = _cents(row[ORDER_AMOUNT]) if "订单金额" in goals else 0
            fact = day, amount
            if order in order_values and order_values[order] != fact:
                return _result("unavailable", "同一订单的日期或金额存在冲突，需要确认原始记录。")
            order_values[order] = fact
        if goals & {"收衣", "取衣"} and row[RECEIVED] and row[PICKED]:
            if _day(row[RECEIVED]) > _day(row[PICKED]) or (
                len(row[RECEIVED]) > 10
                and len(row[PICKED]) > 10
                and datetime.fromisoformat(row[RECEIVED]) > datetime.fromisoformat(row[PICKED])
            ):
                return _result("unavailable", "收衣与取衣时间顺序存在冲突。")
        for label, column in (("收衣", RECEIVED), ("取衣", PICKED)):
            if label not in goals or row[column] is None:
                continue
            if not order:
                raise _malformed()
            day = _day(row[column])
            key = label, order
            if key in order_events and order_events[key] != day:
                return _result("unavailable", "同一订单存在多个收取衣日期，需要确认原始记录。")
            order_events[key] = day
        for label, column, required_kind in (
            ("实收", RECEIPT, "普通订单"),
            ("充值", RECHARGE, "充值"),
            ("会员消费", SPEND, "会员消费"),
            ("退款", REFUND, "退款"),
        ):
            if label not in goals or kind != required_kind:
                continue
            amount = _cents(row[column])
            if label == "退款" and amount == 0:
                continue
            if not order:
                raise _malformed()
            if label == "实收":
                method = row[METHOD]
                if method not in EXTERNAL_METHODS:
                    return _result("unavailable", "报表中有无法确认的实收支付方式。")
                if method_filter and method not in method_filter:
                    continue
                category = method if group_methods else ""
            elif label == "退款":
                category = kind
            else:
                category = ""
            day = _day(row[DATE])
            key = label, order, row[DATE], row[METHOD]
            if key in postings:
                return _result("unavailable", "发现无法唯一识别的重复流水，需要核对交易记录。")
            postings[key] = amount
            if label == "退款" and linked_refunds:
                refunds.append((order, row[DATE], day, amount))
            else:
                events.append((label, day, category, amount))
    if linked_refunds:
        linked_events = _linked_refund_events(originals, refunds, question, original_types)
        if linked_events is None:
            return _result("unavailable", "退款无法唯一关联原交易，或退款金额和日期与原交易不符。")
        events.extend(linked_events)
    for day, amount in order_values.values():
        if "订单金额" in goals:
            events.append(("订单金额", day, "", amount))
        if "订单笔数" in goals:
            events.append(("订单笔数", day, "", 1))
    for (label, _order), day in order_events.items():
        events.append((label, day, "", 1))
    if window:
        year, month = window
        years = observed_years | {day.year for _, day, _, _ in events if day.month == month}
        if year is None and len(years) > 1:
            return _result("unavailable", "该月份在报表中涉及多个年份，请指定年份。")
        events = [
            event for event in events if event[1].month == month and year in (None, event[1].year)
        ]
    if not events:
        return _result("unavailable", "所选期间没有可确认的报表记录。")
    grouped = defaultdict(int)
    for label, day, category, value in events:
        period = day.isoformat() if by_day else day.isoformat()[:7]
        grouped[period, label, category] += value
    records = []
    counts = {"订单笔数", "收衣", "取衣"}
    for (period, label, category), value in sorted(grouped.items()):
        records.append(
            {
                "期间": period,
                "指标": label,
                "分类": category,
                "数值": value if label in counts else _format_cents(value),
                "单位": "笔" if label in counts else "元",
            }
        )
    if column_difference:
        return _result(
            "answered",
            "按 POS 流水日期汇总实收列和退款列。实收列可能含会员充值，"
            "退款列可能含退回会员余额。差额仅用于报表对账。",
            records,
        )
    missing = goals - {label for label, _, _, _ in events}
    message = "按导入报表所见记录汇总。期间完整性及缺项需结合原报表确认。"
    if missing:
        message += "所选期间未见可确认的" + "、".join(sorted(missing)) + "记录。"
    return _result("answered", message, records)
