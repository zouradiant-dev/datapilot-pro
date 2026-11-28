"""Local inbox controls through the existing HTTP client."""

import streamlit as st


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
    names = {"paid_invoice_revenue": "已付账单收入", "subscription_churn": "期初订阅流失率"}
    for item in items:
        id_ = item["id"]
        st.subheader(names[item["metric_id"]] + " · " + item["window_end"])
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
