"""HTTP-only workspace for the monthly revenue revision pilot."""

import streamlit as st

from datapilot.web.client import ClientError
from datapilot.web.ui_chat import send_intent
from datapilot.web.ui_components import render_run

PATH = "/tasks/revenue-revisions"


def snapshot_table(preview):
    st.caption(f"流程版本 {preview['procedure']['id']} v{preview['procedure']['version']}")
    st.table(
        [
            {
                "截点": label,
                "知识截点": preview[side]["known_at"],
                "快照版本": preview[side]["version"],
                "发布记录时间": preview[side]["recorded_at"],
                "指标版本": preview[side]["request"]["metric_version"],
            }
            for side, label in (("before", "较早"), ("after", "较晚"))
        ]
    )


def render_revision(api, datasets):
    st.title("月度收入修订核对")
    revision_id = st.query_params.get("revenue_revision")
    if revision_id:
        result = api.get(f"{PATH}/{revision_id}")
        snapshot_table(result["revision"]["preview"])
        if result["delta_cny"] is not None:
            st.metric("已验证差额（较晚减较早，CNY）", result["delta_cny"])
        else:
            st.write("核对状态", result["status"])
        for side, label in (("before", "较早截点"), ("after", "较晚截点")):
            item = result[side]
            st.write(label, item["status"])
            if fact := item["fact"]:
                st.text(f"{fact['value']['value']} CNY  ·  Evidence {fact['evidence_id']}")
            for missing in item["missing_requirements"]:
                st.write(missing["message"])
        side = st.radio(
            "打开审批与报告",
            ("before", "after"),
            format_func=lambda s: {"before": "较早截点", "after": "较晚截点"}[s],
            horizontal=True,
        )
        render_run(api, result[side]["run_id"], prefix="revenue-" + side)
        if st.button("新建核对"):
            del st.query_params["revenue_revision"]
            st.rerun()
        return

    choices = {item["schema"]["dataset_id"]: item["schema"]["name"] for item in datasets}
    if not choices:
        st.info("请先导入并授权账单数据。")
        return
    with st.form("revenue-revision-preview"):
        dataset = st.selectbox("账单数据集", list(choices), format_func=choices.__getitem__)
        month = st.text_input("业务月份", placeholder="2025-10")
        before = st.text_input("较早知识截点", placeholder="2025-10-31T18:00:00+08:00")
        after = st.text_input("较晚知识截点", placeholder="2025-11-05T18:00:00+08:00")
        if st.form_submit_button(
            "预览快照", disabled=bool(st.session_state.get("revenue_revision_intent"))
        ):
            body = {
                "dataset_id": dataset,
                "month": month,
                "before_known_at": before,
                "after_known_at": after,
            }
            st.session_state.revenue_preview = (body, api.post(PATH + "/preview", body))
    if review := st.session_state.get("revenue_preview"):
        body, preview = review
        st.write("审阅月份", body["month"])
        snapshot_table(preview)
        if st.button("确认快照并创建两个待审批任务"):
            try:
                result = send_intent(
                    api,
                    "revenue_revision_intent",
                    PATH,
                    {**body, "reviewed": True, "preview_sha256": preview["preview_sha256"]},
                )
            except ClientError as exc:
                if exc.error["code"] in {
                    "REVISION_REVIEW_CHANGED",
                    "REVISION_SNAPSHOT_UNAVAILABLE",
                    "REVISION_INCOMPARABLE",
                    "METRIC_CONFIRMATION_REQUIRED",
                    "WEB_QUEUE_FULL",
                    "WEB_VALIDATION",
                }:
                    del st.session_state["revenue_revision_intent"]
                    del st.session_state["revenue_preview"]
                raise
            del st.session_state["revenue_preview"]
            st.query_params["revenue_revision"] = result["revision_id"]
            st.rerun()
