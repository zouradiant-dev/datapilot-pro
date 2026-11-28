"""The only model view for a private, host-bound POS report plan."""

import json
from typing import Literal

from langchain_core.messages import HumanMessage, SystemMessage
from pydantic import Field, ValidationError, model_validator

from datapilot.contracts import AgentFailure, Contract
from datapilot.operations.drycleaning_natural import SAFE_CUES, SAFE_INTENTS

POLICY = "p9-opaque-planner-v1"
NATURAL_POLICY = "p9-natural-planner-v1"
MODEL = "deepseek-flash"
SYSTEM = (
    "Plan independent SQL tasks before a local reporting task. Return JSON with exactly one "
    'key, "order", containing all supplied slot IDs once each. For example, '
    '{"order":["g2","g1"]} for slots g1 and g2. Do not add tasks, tools or other fields.'
)
NATURAL_SYSTEM = (
    "Interpret the reconstructed Chinese POS question cues and return JSON only: "
    '{"intents":["pos_ordinary_receipt"],"order":["g1"]}. The period placeholder is '
    "resolved locally. Identify all requested intents from this glossary: "
    "pos_ordinary_receipt=普通订单实际收到的钱, pos_receipt_total=报表实收列合计, "
    "pos_refund_total=退款合计, pos_receipt_less_refunds=实收列减退款列（一个意图）, "
    "pos_order_amount=订单金额, pos_order_count=订单笔数, pos_member_recharge=会员充值, "
    "pos_member_spend=会员余额消费, pos_received_orders=收衣订单数, "
    "pos_picked_up_orders=取衣订单数. List all supplied slot IDs once each in order. "
    "Use no other fields, tools or new slots. If the intent is unclear, return empty intents."
)


class NaturalPlannerBinding(Contract):
    cues: list[str] = Field(min_length=1, max_length=24)
    intents: list[str] = Field(min_length=1, max_length=6)

    @model_validator(mode="after")
    def fixed_projection(self):
        if (
            not set(self.cues) <= SAFE_CUES
            or not set(self.intents) <= SAFE_INTENTS
            or len(self.intents) != len(set(self.intents))
        ):
            raise ValueError("Natural Planner binding requires fixed approved cues and intents")
        return self


def wire_messages(count: int, cues=None) -> list[dict[str, str]]:
    if type(count) is not int or not 1 <= count <= 6:
        raise AgentFailure("P9_PLANNER_SCOPE", "Expected one to six approved private goals")
    payload = {"slots": [f"g{i}" for i in range(1, count + 1)]}
    if cues is not None:
        if not 1 <= len(cues) <= 24 or any(cue not in SAFE_CUES for cue in cues):
            raise AgentFailure("P9_PLANNER_EGRESS", "Natural Planner cue exceeded its allowlist")
        payload["cues"] = list(cues)
    return [
        {"role": "system", "content": NATURAL_SYSTEM if cues is not None else SYSTEM},
        {"role": "user", "content": json.dumps(payload, ensure_ascii=False, separators=(",", ":"))},
    ]


def model_messages(count, cues=None):
    system, user = wire_messages(count, cues)
    return [SystemMessage(content=system["content"]), HumanMessage(content=user["content"])]


class Order(Contract):
    order: list[Literal["g1", "g2", "g3", "g4", "g5", "g6"]] = Field(min_length=1, max_length=6)


class NaturalOrder(Order):
    intents: list[str] = Field(max_length=6)


def ordered_menu(menu, reply, *, intents=None):
    if reply.tool_calls or reply.invalid_tool_calls or not isinstance(reply.content, str):
        raise AgentFailure("PLAN_INVALID", "Private Planner must return only a JSON ordering")
    if reply.response_metadata.get("model_name") != MODEL:
        raise AgentFailure("MODEL_ROUTE_RESPONSE", "Private Planner response model differs")
    usage = reply.usage_metadata or {}
    counts = [usage.get(key) for key in ("input_tokens", "output_tokens", "total_tokens")]
    if any(type(count) is not int or count <= 0 for count in counts) or (
        counts[0] + counts[1] != counts[2]
    ):
        raise AgentFailure("P9_PLANNER_USAGE", "Private Planner did not report consistent usage")
    try:
        decision = (NaturalOrder if intents is not None else Order).model_validate_json(
            reply.content
        )
    except ValidationError:
        raise AgentFailure("PLAN_INVALID", "Private Planner returned an invalid ordering") from None
    if intents is not None and sorted(decision.intents) != sorted(intents):
        raise AgentFailure(
            "P9_PLANNER_INTENT",
            "DeepSeek 未能确认完整口径，请使用明确的报表问法后再提交。",
        )
    order = decision.order
    approved = {f"g{i}": item for i, item in enumerate(menu, 1)}
    if len(order) != len(approved) or set(order) != set(approved):
        raise AgentFailure("PLAN_COVERAGE", "Private Planner must cover all approved slots once")
    return [approved[slot] for slot in order]
