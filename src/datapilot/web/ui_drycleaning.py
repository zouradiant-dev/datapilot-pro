"""HTTP-only workspace for dry-cleaning Excel questions."""

import streamlit as st

from datapilot.web.client import ClientError, creation_intent
from datapilot.web.ui_components import render_run, show_error

XLSX_TYPE = "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet"
FIELD_GROUPS = (
    ("订单", ("日期", "单号", "订单金额")),
    ("交易与支付", ("交易类型", "支付方式", "实收", "退款")),
    ("会员", ("会员账号", "充值", "会员消费")),
    ("收衣与取衣", ("收衣时间", "取衣时间")),
)
QUESTIONS = (
    "十月份实收列减退款列",
    "对比九月份和十月份，普通订单实际收了多少钱，以及退款总额",
    "按月统计订单金额和笔数",
    "11月普通订单实收多少",
    "10月会员充值和消费",
    "按月看退款",
    "按月收衣和取衣多少",
)
ASK_INTENT = "drycleaning_ask_intent"
ASK_CLARIFICATION = "drycleaning_ask_clarification"


def clear_workbook():
    for key in (
        "drycleaning_upload",
        "drycleaning_dataset",
        "drycleaning_adoption",
        "drycleaning_run",
        ASK_CLARIFICATION,
    ):
        st.session_state.pop(key, None)


def select_question(question):
    st.session_state.pop(ASK_CLARIFICATION, None)
    st.session_state.drycleaning_question = question


def _submit_question(api, path, body):
    intent = creation_intent(st.session_state.get(ASK_INTENT), {"path": path, "question": body})
    st.session_state[ASK_INTENT] = intent
    st.session_state.pop(ASK_CLARIFICATION, None)
    try:
        accepted = api.post(path + "/ask", body, key=intent["key"])
    except ClientError as exc:
        code = exc.error.get("code", "")
        if code.startswith("P9_") or code in {
            "WEB_VALIDATION",
            "WEB_QUEUE_FULL",
            "WEB_SOURCE_CHANGED",
            "METRIC_CONFIRMATION_REQUIRED",
        }:
            del st.session_state[ASK_INTENT]
        if code == "P9_METRIC_AMBIGUOUS" and exc.error.get("choices"):
            st.session_state[ASK_CLARIFICATION] = exc.error
            return
        show_error(exc)
        return
    del st.session_state[ASK_INTENT]
    st.session_state.drycleaning_run = accepted["run_id"]


def render_drycleaning(api):
    st.title("干洗店问答")
    model = api.get("/drycleaning/model")
    deepseek_enabled = model["deepseek_enabled"]
    live_planner = model.get("planner_mode") == "deepseek"
    if live_planner:
        if deepseek_enabled:
            st.success("DeepSeek 已接入，用于原 Agent 的 Planner。")
        else:
            st.warning("已选择 DeepSeek Planner，请先配置本机 API 密钥。")
        st.caption(
            "DeepSeek 接收匿名任务编号及本机生成的脱敏问法线索。原问题、报表、金额和证据留在本机。"
        )
    else:
        if deepseek_enabled:
            st.success("DeepSeek 已接入，可选核对问法线索。")
        st.caption("由原 Agent 在本机执行，使用本地演示模型编排并通过 P3 验证后发布报告。")
    st.write("上传已获授权的干洗店 Excel 导出，核对报表字段和完整覆盖日期。")
    pending = st.session_state.get(ASK_INTENT)
    workbook = st.file_uploader(
        "选择干洗店 Excel（最多 10 MiB）",
        type=["xlsx"],
        max_upload_size=10,
        key="drycleaning_workbook",
        on_change=clear_workbook,
        disabled=bool(pending),
    )
    if st.button("读取报表", disabled=workbook is None or bool(pending), key="drycleaning_read"):
        clear_workbook()
        st.session_state.drycleaning_upload = api.post(
            "/uploads",
            files={"file": (workbook.name, workbook.getvalue(), XLSX_TYPE)},
            data={"options": '{"header":"present"}', "purpose": "drycleaning"},
        )
    preview = st.session_state.get("drycleaning_upload")
    if not preview:
        return

    st.subheader("核对报表字段")
    st.text(preview["upload"]["filename"])
    names = {
        column["column"]["original_name"]
        for table in preview["tables"]
        for column in table["columns"]
    }
    st.table(
        [
            {
                "用途": group,
                "已识别列": "、".join(field for field in fields if field in names) or "—",
                "未识别列": "、".join(field for field in fields if field not in names) or "—",
            }
            for group, fields in FIELD_GROUPS
        ]
    )
    upload_id = preview["upload_id"]
    path = f"/drycleaning/uploads/{upload_id}"
    dataset = st.session_state.get("drycleaning_dataset")
    if not dataset:
        reviewed = st.checkbox(
            "我已核对字段和业务含义，并确认此报表获准用于本机分析",
            key=f"drycleaning_review_{upload_id}",
        )
        if st.button("确认并导入报表", disabled=not reviewed, key="drycleaning_prepare"):
            dataset = api.post(
                f"{path}/prepare",
                {"proposal_sha256": preview["proposal_sha256"], "reviewed": True},
            )
            st.session_state.drycleaning_dataset = dataset
    if not dataset:
        return

    if "drycleaning_adoption" not in st.session_state:
        with st.form(f"drycleaning_adoption_{upload_id}"):
            st.subheader("确认报表覆盖和指标口径")
            st.caption("填写可完整对账的实际期间。例如 10 月整月填 10 月 1 日至 11 月 1 日。")
            start = st.date_input("覆盖起日", value=None)
            end = st.date_input("覆盖止日（不含当天）", value=None)
            st.markdown(
                "- 金额以人民币计。普通订单和会员消费的订单金额、笔数按单号去重。\n"
                "- 普通订单实收、会员充值和会员消费分别汇总。\n"
                "- 实收列、退款列及差额按流水日期汇总，可能含充值与会员余额退款。\n"
                "- 收衣和取衣分别按各自日期归属，按单号去重。"
            )
            adopted = st.checkbox("我已核对完整覆盖期间、币种和报表口径，同意采用以上指标")
            if st.form_submit_button("采用指标口径"):
                if start is None or end is None or start >= end or not adopted:
                    st.warning("请填写有效的完整覆盖期间，并确认指标口径。")
                else:
                    st.session_state.drycleaning_adoption = api.post(
                        f"{path}/adopt",
                        {
                            "proposal_sha256": preview["proposal_sha256"],
                            "reviewed": True,
                            "coverage_start": start.isoformat(),
                            "coverage_end_exclusive": end.isoformat(),
                        },
                    )
    if not (adoption := st.session_state.get("drycleaning_adoption")):
        return

    coverage = adoption["review"]
    st.success(
        f"已采用报表 v{dataset['version']}，覆盖 "
        f"{coverage['coverage_start']} 至 {coverage['coverage_end_exclusive']}（不含止日）。"
    )
    st.subheader("向报表提问")
    if pending:
        st.warning("上次提问的提交结果待确认。")
        if st.button("重试原提交"):
            _submit_question(api, pending["body"]["path"], pending["body"]["question"])
            st.rerun()
    else:
        for example in QUESTIONS:
            st.button(example, on_click=select_question, args=(example,))
        with st.form("drycleaning_ask"):
            question = st.text_input("输入问题", key="drycleaning_question", max_chars=200).strip()
            use_deepseek = (
                deepseek_enabled
                and not live_planner
                and st.checkbox(
                    "用 DeepSeek 核对问法线索", value=False, key="drycleaning_use_deepseek"
                )
            )
            if deepseek_enabled and not live_planner:
                st.caption("DeepSeek 可接收固定词表中的问法线索。报表和 Agent 执行都留在本机。")
            if st.form_submit_button("提问"):
                if question:
                    _submit_question(
                        api, path, {"question": question, "use_deepseek": use_deepseek}
                    )
                else:
                    st.info("请输入问题，或选择上方示例。")
    if clarification := st.session_state.get(ASK_CLARIFICATION):
        st.info(clarification["message"])
        for index, choice in enumerate(clarification["choices"]):
            st.button(
                choice["label"],
                key=f"drycleaning_choice_{index}",
                on_click=select_question,
                args=(choice["question"],),
            )
    if run_id := st.session_state.get("drycleaning_run"):
        st.button("刷新任务状态", key="drycleaning_refresh")
        render_run(api, run_id, prefix="drycleaning-" + run_id)
