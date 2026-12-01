"""Local inbox and P17 controlled evolution controls through the existing HTTP client."""

from uuid import uuid4

import streamlit as st

_FEEDBACK_LABELS = {
    "useful_incident": "有效异常",
    "false_positive_threshold": "阈值误报",
    "false_positive_calendar": "周期/节日误报",
    "missed_drift": "慢漂移漏检",
    "insufficient_context": "调查背景不足",
}


def render_delivery(api):
    preference = api.get("/proactive/preferences")
    if not preference["enabled"]:
        st.info("站内通知尚未由宿主启用。")
        return
    st.caption("已投递、确认或忽略，以及提案审批是分别记录的状态。审批只保存决定。")
    with st.expander("站内通知偏好"):
        st.text("当前订阅：" + ("开启" if preference["subscribed"] else "关闭"))
        if preference["muted_until"]:
            st.text("静默至 " + preference["muted_until"])
        with st.form("delivery-preferences"):
            subscribed = st.checkbox("订阅站内通知", value=preference["subscribed"])
            minutes = st.number_input("本次设置的静默分钟数", min_value=0, max_value=1440, step=15)
            if st.form_submit_button("保存通知偏好"):
                api.post(
                    "/proactive/preferences",
                    {
                        "expected_version": preference["version"],
                        "subscribed": subscribed,
                        "mute_seconds": int(minutes) * 60,
                    },
                )
                st.rerun()
    items = api.get("/proactive/inbox")["items"]
    if not items:
        st.info("暂无当前授权范围内的通知。")
    names = {
        "paid_invoice_revenue": "已付账单收入",
        "subscription_churn": "期初订阅流失率",
        "pos_receipt_total": "干洗实收合计",
        "pos_refund_total": "干洗退款合计",
        "pos_receipt_less_refunds": "干洗净实收（实收减退款）",
        "pos_member_recharge": "干洗会员充值",
        "pos_member_spend": "干洗会员消费",
        "billing_collected": "账单对账实收",
        "billing_refunded": "账单对账退款",
        "billing_valid_invoiced": "账单有效开票",
    }
    for item in items:
        id_ = item["id"]
        label_name = names.get(item["metric_id"], item["metric_id"])
        st.subheader(label_name + " · " + item["window_end"])
        st.text(f"{item['severity']} · {item['completion']} · {item['verified_goals']} 项已验证")
        st.caption(f"Run {item['run_id']} · {item['state']}")
        left, right = st.columns(2)
        for button, label, state in ((left, "确认", "acknowledged"), (right, "忽略", "ignored")):
            if button.button(label, key=f"{id_}-{state}", disabled=item["state"] == state):
                api.post(f"/proactive/inbox/{id_}/feedback", {"state": state})
                st.rerun()
        with st.expander("复核提案"):
            st.caption("批准或拒绝仅记录你的决定。")
            if item["decision"]:
                st.text(item["decision"])
            else:
                for label, decision in (("明确批准", "approved"), ("拒绝", "rejected")):
                    if st.button(label, key=f"{id_}-{decision}"):
                        api.post(f"/proactive/proposals/{id_}/decision", {"decision": decision})
                        st.rerun()
        with st.expander("信号质量标注（供策略自进化复盘）"):
            with st.form(f"label-{id_}"):
                chosen = st.selectbox(
                    "归因标签",
                    list(_FEEDBACK_LABELS),
                    format_func=lambda k: _FEEDBACK_LABELS[k],
                )
                note = st.text_input("备注（可选，最多 256 字）", max_chars=256)
                if st.form_submit_button("提交质量标注"):
                    api.post(f"/proactive/inbox/{id_}/label", {"label": chosen, "note": note})
                    st.rerun()

    evo = api.get("/proactive/evolution/proposals")
    if isinstance(evo, dict) and "proposals" in evo and "active_versions" in evo:
        st.divider()
        st.subheader("受控策略自进化审阅")
        st.caption("提案必须先通过离线回放门禁，再由人工批准晋升；所有版本均可一键回滚。")
        active = evo["active_versions"]
        row1 = st.columns(2)
        row2 = st.columns(2)
        for col, kind, title in (
            (row1[0], "signal_policy", "信号检测策略"),
            (row1[1], "investigation_playbook", "调查剧本"),
            (row2[0], "delivery_policy", "通知限流与汇总策略"),
            (row2[1], "metric_alias_ranking", "问法候选排序"),
        ):
            v = active.get(kind, {"version": 0})["version"]
            col.text(f"{title}：当前 v{v}")
            if col.button(f"基于反馈反思{title}", key=f"propose-{kind}-{v}"):
                api.post(
                    "/proactive/evolution/propose",
                    {"kind": kind},
                    key=f"evo-{kind}-{uuid4().hex[:16]}",
                )
                st.rerun()
            if v > 0 and col.button(f"回滚{title}上一版本", key=f"rollback-{kind}-{v}"):
                api.post(
                    "/proactive/evolution/rollback",
                    {"kind": kind, "expected_active_version": v},
                )
                st.rerun()
        for prop in evo["proposals"]:
            pid = prop["proposal_id"]
            rep = prop["replay_report"]
            base, cand = rep["baseline"], rep["candidate"]
            st.markdown(
                f"**{prop['kind']}** · `{prop['status']}` · 门禁："
                f"{'通过' if prop['gate_passed'] else '拦截'}"
            )
            st.caption(prop["proposal"].get("rationale", ""))
            st.text(
                f"回放基线 F1={base['f1']} (FP={base['fp']}, FN={base['fn']}) → "
                f"候选 F1={cand['f1']} (FP={cand['fp']}, FN={cand['fn']})"
            )
            if prop["status"] == "pending_review" and prop["gate_passed"]:
                body = {
                    "expected_active_version": active[prop["kind"]]["version"],
                    "expected_proposal_sha256": prop["proposal_sha256"],
                    "expected_replay_sha256": prop["replay_sha256"],
                }
                c1, c2 = st.columns(2)
                if c1.button("批准晋升", key=f"promote-{pid}"):
                    api.post(f"/proactive/evolution/proposals/{pid}/promote", body)
                    st.rerun()
                if c2.button("拒绝提案", key=f"reject-{pid}"):
                    api.post(f"/proactive/evolution/proposals/{pid}/reject", body)
                    st.rerun()
