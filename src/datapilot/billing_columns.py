"""Recognize source currency headers before projecting a reviewed billing table."""

import re
import unicodedata
from collections.abc import Mapping
from typing import Protocol


class _Column(Protocol):
    original_name: str | None
    normalized_name: str


def is_billing_currency_column(
    column: _Column | Mapping[str, object],
    *,
    entity: str | None = None,
) -> bool:
    if isinstance(column, Mapping):
        names = column.get("original_name"), column.get("normalized_name")
    else:
        names = column.original_name, column.normalized_name
    for name in names:
        if not isinstance(name, str):
            continue
        label = re.sub(r"[\s_-]+", "", unicodedata.normalize("NFKC", name).casefold())
        if entity == "refund_events" and label in {"refundcurrency", "退款币种", "退款幣種"}:
            return True
        if label in {
            "currency",
            "currencycode",
            "invoicecurrency",
            "paymentcurrency",
            "ccy",
            "settlementcurrency",
            "transactioncurrency",
            "isocurrencycode",
            "币种",
            "幣種",
            "货币",
            "貨幣",
            "货币代码",
            "貨幣代碼",
            "币种代码",
            "幣種代碼",
            "交易币种",
            "支付币种",
            "结算币种",
            "发票币种",
            "开票币种",
            "收款币种",
        }:
            return True
    return False
