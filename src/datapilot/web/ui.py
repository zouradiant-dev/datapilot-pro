"""Chat-first entry; all business and execution access stays behind HTTP."""

import os

import httpx
import streamlit as st

from datapilot.web.client import TENANT_UI_ORIGIN, APIClient, ClientError
from datapilot.web.ui_chat import new_conversation, render_chat, render_profile
from datapilot.web.ui_components import render_run, show_error
from datapilot.web.ui_delivery import render_delivery
from datapilot.web.ui_drycleaning import render_drycleaning
from datapilot.web.ui_management import render_management
from datapilot.web.ui_revenue_revision import render_revision

st.set_page_config(page_title="DataPilot Pro", page_icon="📊", layout="wide")


def clear_tenant_ui():
    if old := st.session_state.get("api"):
        old.close()
    st.session_state.clear()
    st.query_params.clear()


tenant_pilot = TENANT_UI_ORIGIN in os.environ
identity_checked = False
try:
    if "api" not in st.session_state:
        if tenant_pilot:
            st.title("DataPilot Pro · 租户试点登录")
            with st.form("tenant-login", clear_on_submit=True):
                bearer = st.text_input("试点登录凭据", type="password", max_chars=2041)
                submitted = st.form_submit_button("登录")
            if not submitted:
                st.stop()
            session = APIClient(tenant_bearer=bearer.strip())
            clear_tenant_ui()
            st.session_state.api = session
            st.rerun()
        else:
            st.session_state.api = APIClient()
    api = st.session_state.api
    identity = api.identity() if tenant_pilot else None
    health = api.get("/health")
    identity_checked = identity is not None
    if notice := st.session_state.pop("notice", None):
        st.success(notice)
    with st.sidebar:
        st.header("DataPilot Pro")
        if identity:
            st.text(
                f"{identity['subject']} · {'分析员' if identity['role'] == 'analyst' else '审阅员'}"
            )
            if st.button("退出登录"):
                try:
                    api.logout()
                except (ClientError, httpx.HTTPError):
                    clear_tenant_ui()
                    st.warning("已清除本页会话。当前无法确认 API 退出结果，请刷新后重新登录。")
                    st.stop()
                clear_tenant_ui()
                st.rerun()
        workspaces = [
            "对话工作台",
            "数据管理",
            "设置与诊断",
            "站内通知",
            "月度收入修订核对",
            "干洗店问答",
        ]
        if identity:
            workspaces.remove("干洗店问答")
            if identity["role"] == "analyst":
                workspaces.remove("数据管理")
        default_view = (
            "干洗店问答"
            if not identity and st.query_params.get("workspace") == "drycleaning"
            else "对话工作台"
        )
        view = st.radio("工作区", workspaces, index=workspaces.index(default_view), key="workspace")
        if st.button("新建对话", disabled=bool(st.session_state.get("message_intent"))):
            new_conversation(api)
            st.rerun()
        history = api.get("/conversations")["conversations"]
        st.caption("历史对话（最多 30 个，按宿主 TTL 保留）")
        for i, c in enumerate(history):
            label = c["created_at"].replace("T", " ")[:16] + " · 对话 " + str(len(history) - i)
            if st.button(label, key="history-" + c["conversation_id"]):
                st.session_state.conversation_id = c["conversation_id"]
                st.query_params["conversation"] = c["conversation_id"]
                st.session_state.messages_before = 201
                st.rerun()
        offset = st.session_state.get("sidebar_dataset_offset", 0)
        page = api.get(f"/datasets?offset={offset}")
        datasets = page["datasets"]
        with st.expander("已授权数据集"):
            for ds in datasets:
                st.text(ds["schema"]["name"] + " · v" + str(ds["schema"]["version"]))
            if offset and st.button("上一页快照"):
                st.session_state.sidebar_dataset_offset = max(0, offset - 100)
                st.rerun()
            if page.get("next_offset") is not None and st.button("下一页快照"):
                st.session_state.sidebar_dataset_offset = page["next_offset"]
                st.rerun()
        report_id = st.selectbox(
            "历史任务 / 报告",
            [None] + api.get("/tasks")["run_ids"],
            format_func=lambda v: "在对话中查看" if v is None else "任务 " + v[:8],
        )
    if view == "数据管理":
        st.title("数据管理")
        render_management(api)
    elif view == "设置与诊断":
        st.title("设置与诊断")
        render_profile(api)
        st.json(health)
        st.caption("身份、模型与预算由可信宿主配置；聊天不能改变。")
    elif view == "站内通知":
        st.title("站内通知")
        render_delivery(api)
    elif view == "月度收入修订核对":
        render_revision(api, datasets)
    elif view == "干洗店问答":
        render_drycleaning(api)
    elif report_id:
        st.title("历史任务与报告")
        render_run(api, report_id, prefix="historical-" + report_id)
    else:
        billing_assist_enabled = health.get("billing_intent_assist") is True
        billing_assist_default = (
            billing_assist_enabled and health.get("billing_intent_default") is True
        )
        if health["mode"] == "fake":
            if billing_assist_default:
                st.info(
                    "符合条件的账单问法默认由 DeepSeek 生成待审草案。"
                    "确认后由本机 Agent 通过真实数据库和 MCP 对账。"
                )
            else:
                st.info("任务执行使用 Fake 演示模型，数据库和 MCP 使用真实服务。")
        else:
            st.warning("通用对话工作台使用宿主模型配置，执行可能产生 API 费用。")
        render_chat(
            api,
            datasets,
            billing_assist_enabled=billing_assist_enabled,
            billing_assist_default=billing_assist_default,
        )
except (ClientError, httpx.HTTPError) as exc:
    show_error(exc)
    if tenant_pilot:
        if "api" in st.session_state and not identity_checked:
            clear_tenant_ui()
        if st.button("返回登录"):
            clear_tenant_ui()
            st.rerun()
    elif st.button("重新连接本地 API"):
        if "api" in st.session_state:
            st.session_state.api.close()
            del st.session_state["api"]
        st.rerun()
except (ValueError, KeyError):
    st.error("输入或响应格式无效。请检查确认条件；不会自动执行或重试。")
except Exception:
    st.error("界面暂时无法处理响应。内部详情不公开，请查看原任务或重新连接。")
