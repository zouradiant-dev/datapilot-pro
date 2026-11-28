"""HTTP-only projections shared by chat and the retained management workspace."""

import math

import streamlit as st

from datapilot.web.client import ClientError
from datapilot.web.ui_billing import BILLING_LABELS

# Display choices for the HTTP review form. The API validates all submitted values.
NATIVE_CASH_OPTIONS = {
    "native_usd_collections": ("USD", "原币分组 · 美元收款（按付款日）"),
    "native_usd_refunds": ("USD", "原币分组 · 美元退款（按退款日）"),
    "native_cny_collections": ("CNY", "原币分组 · 人民币收款（按付款日）"),
    "native_cny_refunds": ("CNY", "原币分组 · 人民币退款（按退款日）"),
}
METRIC_LABELS = {
    **BILLING_LABELS,
    "paid_invoice_revenue": "已支付账单收入（非 MRR）",
    "usd_collections": "美元收款总额（按付款日）",
    "usd_refunds": "美元退款总额（按退款日）",
    **{metric: label for metric, (_, label) in NATIVE_CASH_OPTIONS.items()},
    "customer_churn": "客户流失率",
    "subscription_churn": "订阅流失率",
    "active_subscriptions": "活跃订阅",
    "usage": "产品使用量",
    "pos_receipt_total": "实收列合计",
    "pos_refund_total": "退款列合计",
    "pos_receipt_less_refunds": "实收减退款（报表口径）",
    "pos_order_amount": "订单金额",
    "pos_order_count": "订单笔数",
    "pos_ordinary_receipt": "普通订单实收",
    "pos_member_recharge": "会员充值",
    "pos_member_spend": "会员消费",
    "pos_received_orders": "收衣订单数",
    "pos_picked_up_orders": "取衣订单数",
}


def metric_label(id_):
    return METRIC_LABELS.get(id_, id_)


def document_requirements(key):
    purpose = st.selectbox(
        "文档用途（需明确确认）",
        [None, "locate", "summary", "facts", "conclusion"],
        format_func=lambda p: {
            None: "请选择用途",
            "locate": "定位原文",
            "summary": "总结授权文档",
            "facts": "核验具体事实",
            "conclusion": "分析结论（可能无法验证）",
        }[p],
        key=key + "-purpose",
    )
    facts = []
    independent = False
    if purpose in {"facts", "conclusion"}:
        st.caption("待核验问题不是证明；请另填授权原文中的精确引述，宿主会核实来源、版本与Chunk。")
        text = st.text_area("必需事实（每行一项，最多 8 项，每项 256 字符）", key=key + "-facts")
        quotes = st.text_area(
            "逐项原文引述（与上一栏同序；没有引述时保持未验证）",
            key=key + "-quotes",
            help="只填授权原件中逐字出现的文本；不会把问题描述当作证明。",
        )
        independent = st.checkbox(
            "文档事实独立于指标（不要求文档证明指标）",
            key=key + "-independent",
            help="仅当文档事实与数字/因果目标并列时选择；不会清空整体指标请求。",
        )
        descriptions = [line.strip() for line in text.splitlines() if line.strip()]
        quotations = [line.strip() for line in quotes.splitlines() if line.strip()]
        facts = [
            {
                "fact_id": f"fact_{i}",
                "description": line,
                **({"quotation": quotations[i - 1]} if i <= len(quotations) else {}),
            }
            for i, line in enumerate(descriptions, 1)
        ]
    return {"purpose": purpose, "required_facts": facts, "independent": independent}


def time_label(request):
    window = request.get("window")
    return (
        (window["start"] + " 至 " + window["end_exclusive"] + "（结束不含）")
        if window
        else "截至 " + request["as_of"]
    )


def show_error(exc):
    if isinstance(exc, ClientError):
        error = exc.error
        st.error(f"{error.get('code')}: {error.get('message')}")
        if error.get("manual_action_required"):
            st.warning("需要人工对账；未知外部调用不会自动重发，也不要新建替代任务隐藏未知状态。")
    else:
        st.error("API 暂时不可用。请重新连接，再查看原任务；不要重复新建。")


def pos_period_comparison(requested_metrics, facts):
    if not requested_metrics or not all(
        request["metric_id"].startswith("pos_") and request.get("window")
        for request in requested_metrics
    ):
        return []
    periods = {}
    for request in requested_metrics:
        periods.setdefault(time_label(request), set()).add(request["metric_id"])
    if len(periods) != 2:
        return []
    first, second = periods.values()
    if first != second:
        return []
    fact_by_goal = {
        (time_label(fact["request"]), fact["request"]["metric_id"]): fact["value"] for fact in facts
    }
    metrics = dict.fromkeys(request["metric_id"] for request in requested_metrics)
    result = []
    for metric in metrics:
        values = {period: fact_by_goal.get((period, metric)) for period in periods}
        unit = next((value["unit"] for value in values.values() if value), "—")
        result.append(
            {
                "指标": metric_label(metric),
                "单位": unit,
                **{
                    period: value["value"] if value else "未验证"
                    for period, value in values.items()
                },
            }
        )
    return result


def native_cash_rows(requested_metrics, facts):
    if not requested_metrics or not all(
        m["metric_id"] in NATIVE_CASH_OPTIONS for m in requested_metrics
    ):
        return []
    values = {fact["request"]["goal_id"]: fact["value"] for fact in facts}
    rows = {}
    for m in requested_metrics:
        currency, _ = NATIVE_CASH_OPTIONS[m["metric_id"]]
        period = time_label(m)
        row = rows.setdefault((currency, period), {"原币": currency, "时间": period})
        label = "退款（按退款日）" if m["metric_id"].endswith("_refunds") else "收款（按付款日）"
        value = values.get(m["goal_id"])
        row[label] = value["value"] if value and value["unit"] == currency else "未验证"
    return list(rows.values())


def render_report(report, *, report_format="markdown", requested_metrics=()):
    completion = report["business_completion"]["status"]
    labels = {
        "completed": "必需目标已验证",
        "partial": "部分完成",
        "unavailable": "数据不足",
        "blocked": "已阻断",
    }
    label = labels.get(completion, completion)
    st.subheader("金额目标 · " + label if report.get("billing_refund_detail") else label)
    if completion != "completed":
        st.warning("当前结果并非完整业务分析；请查看缺失信息和局限。")
    if grouped := native_cash_rows(requested_metrics, report["facts"]):
        st.table(grouped)
    elif comparison := pos_period_comparison(requested_metrics, report["facts"]):
        st.table(comparison)
    elif report_format == "table" and report["facts"]:
        st.table(
            [
                {
                    "指标": metric_label(fact["request"]["metric_id"]),
                    "数值": fact["value"]["value"],
                    "单位": fact["value"]["unit"],
                    "时间": time_label(fact["request"]),
                }
                for fact in report["facts"]
            ]
        )
    else:
        for fact in report["facts"]:
            st.metric(
                metric_label(fact["request"]["metric_id"]),
                fact["value"]["value"] + " " + fact["value"]["unit"],
            )
            st.caption(time_label(fact["request"]))
    st.markdown(report["markdown"], unsafe_allow_html=False)
    for item in report.get("citations", []):
        if item.get("quotation"):
            st.text(item["quotation"])
            c = item["citation"]
            st.caption(
                f"授权原文引述 · 行 {c['line_start']}–{c['line_end']} · Chunk {c['chunk_id']}"
            )
    labels = {f["request"]["goal_id"]: time_label(f["request"]) for f in report["facts"]}
    for chart in report["charts"]:
        values = [float(p["value"]) for p in chart["points"]]
        if all(math.isfinite(v) for v in values):
            st.bar_chart(
                {
                    "目标": [labels.get(p["goal_id"], p["goal_id"]) for p in chart["points"]],
                    "展示值": values,
                },
                x="目标",
                y="展示值",
                y_label=chart["unit"],
            )
            st.caption(
                "图表只作展示；上方精确数值及原 Evidence 为准。两个窗口并列不代表已计算环比。"
            )
    with st.expander("来源、口径、时间和验证依据"):
        st.json(
            {
                "verified_facts": report["facts"],
                "document_citations": report["citations"],
                "missing_requirements": report["missing_requirements"],
            }
        )


def refund_detail_filter(goal):
    return (
        f"{goal['refund_window']['start'][:7]} 成功退款 · "
        f"原付款月 {goal['payment_window']['start'][:7]} · {goal['currency']}"
    )


def render_refund_detail(api, run_id):
    st.subheader("退款明细")
    try:
        detail = api.get(f"/tasks/{run_id}/billing-refund-detail")
    except ClientError:
        st.warning("当前不能读取退款明细，请核对授权或稍后刷新。")
        return
    st.caption(refund_detail_filter(detail["goal"]))
    status = detail["status"]
    if status != "complete":
        st.warning("退款明细未能完整核验，未列出的记录仍需检查来源。")
    elif not detail["links"]:
        st.info("已核验的窗口内没有符合条件的退款。")
    if detail["links"]:
        st.table(
            [
                {
                    "退款号": row["refund_id"],
                    "退款日": row["refund_date"],
                    "付款号": row["payment_id"],
                    "付款日": row["payment_date"],
                    "发票号": row["invoice_id"],
                    "退款金额": row["amount"],
                    "原币": row["currency"],
                }
                for row in detail["links"]
            ]
        )
    with st.expander("明细来源引用"):
        st.json({"sources": detail["sources"], "gaps": detail["gaps"]})


def render_run(api, run_id, *, prefix):
    state = api.get("/tasks/" + run_id)
    status = state["status"]
    st.write(
        "任务 / 审批状态：",
        status,
        " · 执行状态：",
        state.get("execution_status") or "尚未执行",
        " · 业务完成：",
        (state.get("business_completion") or {}).get("status", "尚未判定"),
    )
    if state.get("error"):
        show_error(ClientError(state["error"]))
    if state["tasks"]:
        workers = {
            "sql": "指标查询",
            "rag": "文档检索",
            "analysis": "确定性分析",
            "report": "证据验证与报告",
        }
        for task in state["tasks"]:
            st.caption(workers.get(task["worker"], task["worker"]) + "：" + task["status"])
        with st.expander("节点执行明细"):
            st.dataframe(state["tasks"], hide_index=True)
    if status == "awaiting_review":
        review = api.get(f"/tasks/{run_id}/review")
        st.subheader("执行前人工审批")
        st.text(review["request"]["question"])
        for i, req in enumerate(review["request"]["metrics"]):
            definition = review["definitions"][i]
            st.write(
                metric_label(req["metric_id"]),
                " · " + review["dataset_names"][i] + " v",
                req["dataset_version"],
                " · Metric v",
                req["metric_version"],
            )
            st.write("时间（右开）：", req.get("window") or {"as_of": req.get("as_of")})
            st.write(
                "单位/状态口径：",
                definition["definition"].get("currency"),
                definition["definition"].get("paid_values"),
            )
        if detail := review["request"].get("billing_refund_detail"):
            st.caption("退款明细 · " + refund_detail_filter(detail))
        st.write(
            "模型：",
            review["model_mode"],
            " · 调用上限：",
            review["max_model_calls"],
            " · Token 上限：",
            review["max_tokens"],
        )
        st.caption(review["cost"])
        st.write("文档范围：", review["document_scope"] or "未绑定文档")
        with st.expander("审批配置与版本引用"):
            st.json(review)
        if getattr(api, "tenant_role", None) == "analyst":
            st.caption("请由有审批权限的租户审阅员核对并批准。")
        else:
            approved = st.checkbox(
                "我已核对目标、数据版本、口径、时间及费用，批准执行", key=prefix + "-review"
            )
            if st.button("批准执行", key=prefix + "-approve", disabled=not approved):
                api.post(f"/tasks/{run_id}/approve", {"confirmed": True}, key="approve-" + run_id)
                st.rerun()
        if review["request"].get("documents"):
            st.caption("修改文档任务请使用原对话的合同卡，新版本会使旧确认失效。")
        elif st.button("返回修改（先取消原任务）", key=prefix + "-edit"):
            api.post(f"/tasks/{run_id}/cancel", {}, key="cancel-" + run_id)
            st.session_state.edit_question = state["question"]
            st.rerun()
    if status in {"pending", "running", "paused", "awaiting_review"}:
        if st.button("取消任务", key=prefix + "-cancel"):
            api.post(f"/tasks/{run_id}/cancel", {}, key="cancel-" + run_id)
            st.rerun()
    if status in {"paused", "failed"} and not (state.get("error") or {}).get(
        "manual_action_required"
    ):
        if st.button("请求安全恢复", key=prefix + "-resume"):
            # The existing backend rechecks the Manifest and Journal. No implicit resume.
            api.post(f"/tasks/{run_id}/resume", {})
            st.rerun()
    if state["report_available"]:
        report = api.get(f"/tasks/{run_id}/report")
        profile = api.get("/conversations/profile")["profile"] if report["facts"] else None
        render_report(
            report,
            report_format=profile["report_format"] if profile else "markdown",
            requested_metrics=state.get("requested_metrics", ()),
        )
        if report.get("billing_refund_detail"):
            render_refund_detail(api, run_id)
        if report["facts"] or report["business_completion"].get("missing_evidence"):
            if getattr(api, "tenant_pilot", False):
                st.caption("租户试点的核验 CSV 通过具备访问权限的 API 会话导出。")
            else:
                st.download_button(
                    "下载已核验报告 CSV",
                    data=lambda: api.report_csv(run_id),
                    file_name=f"datapilot-{run_id}.csv",
                    mime="text/csv",
                    key=prefix + "-download-report",
                    on_click="ignore",
                )
    with st.expander("技术诊断与脱敏用量"):
        st.caption("Run：" + run_id)
        if st.button("读取 Trace", key=prefix + "-trace"):
            st.json(api.get(f"/tasks/{run_id}/trace"))
    return status
