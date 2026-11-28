"""HTTP-only controls for reviewing invoice, payment and optional refund sources."""

import re

import streamlit as st

from datapilot.billing_columns import is_billing_currency_column
from datapilot.web.client import ClientError, creation_intent

BILLING_LABELS = {
    "billing_valid_invoiced": "有效开票金额（paid、open）",
    "billing_void_invoiced": "作废开票金额（void）",
    "billing_collected": "实际收款（succeeded）",
    "billing_refunded": "成功退款金额（按退款完成日）",
    "billing_retry_invoices": "重试发票数（按第二次支付尝试）",
    "billing_multiple_success_invoices": "多次成功付款发票数（按第二次成功）",
}
FIELDS = {
    "invoices": {
        "record_id": "invoice_id",
        "invoice_date": "invoice_date",
        "invoice_status": "invoice_status",
        "amount": "amount_due",
    },
    "payment_attempts": {
        "record_id": "payment_id",
        "invoice_id": "invoice_id",
        "attempted_at": "attempted_at",
        "payment_status": "payment_status",
        "amount": "amount",
    },
    "refund_events": {
        "record_id": "refund_id",
        "payment_id": "payment_id",
        "refund_date": "refund_date",
        "refund_status": "refund_status",
        "amount": "amount",
    },
}
TABLE_LABELS = {"invoices": "发票表", "payment_attempts": "支付尝试表", "refund_events": "退款表"}
CURRENCY_LABELS = {
    "invoices": "发票币种列",
    "payment_attempts": "支付币种列",
    "refund_events": "退款币种列",
}
ISSUE_LABELS = {
    "multiple_success": "同票有两笔以上独立成功付款，请核对是否为分次付款或重复扣款",
    "invoice_missing": "支付记录关联的发票未找到",
    "payment_currency_mismatch": "关联发票与支付的原币不同，请核对来源",
    "invoice_history_uncovered": "发票历史覆盖不足，无法判定支付关联是否缺失",
    "payment_missing": "退款记录关联的原支付未找到",
    "payment_history_uncovered": "支付历史覆盖不足，无法判定原支付是否缺失",
    "refund_history_uncovered": "退款历史未覆盖原支付日期",
    "refund_payment_failed": "成功退款关联到失败的支付尝试",
    "refund_before_payment": "退款完成日期早于原支付日期",
    "refund_invoice_conflict": "退款标注的发票与原支付的发票归属不一致",
    "refund_currency_unconfirmed": "原支付和退款的币种未确认，无法比较金额",
    "refund_currency_mismatch": "原支付与退款的币种不同，无法比较金额",
    "refund_exceeds_payment": "观察到的累计成功退款超过原支付金额",
}


def matched_tables(schema):
    choices = {}
    for role, fields in FIELDS.items():
        matches = []
        for table in schema.get("tables", []):
            names = {column["normalized_name"] for column in table["columns"]}
            if set(fields.values()) <= names:
                matches.append(table)
        if matches:
            choices[role] = matches
    return choices


def guided_mapping(schema):
    choices = matched_tables(schema)
    if not choices:
        return
    with st.expander("按发票、支付或退款文件的列名准备业务映射"):
        st.caption("日期列须确认为 DATE，金额为来源主单位。请以这次导出的实际观察范围为准。")
        prefix = f"billing-mapping-{schema['dataset_id']}-{schema['version']}"
        selected = {
            role: st.selectbox(
                TABLE_LABELS[role],
                tables,
                format_func=lambda table: table["source_name"],
                key=f"{prefix}-{role}",
            )
            for role, tables in choices.items()
        }
        if "refund_events" in selected:
            st.caption(
                "每笔退款使用独立 refund_id，payment_id 指向原支付。成功退款须有正金额和完成日期。"
                "待处理和失败退款可留空完成日期。"
            )
        fields_by_role = {}
        for role, table in selected.items():
            fields = dict(FIELDS[role])
            names = [col["normalized_name"] for col in table["columns"]]
            known = [
                col["normalized_name"]
                for col in table["columns"]
                if is_billing_currency_column(col, entity=role)
            ]
            currency_col = st.selectbox(
                CURRENCY_LABELS[role],
                known if known else [None, *names],
                index=None if len(known) > 1 else 0,
                placeholder="请选择对应的来源币种列",
                format_func=lambda name: name or "来源没有币种列",
                key=f"{prefix}-{role}-currency",
            )
            if known and not currency_col:
                st.info("已发现多个可能的币种列，请按来源定义选择。")
                return None
            if currency_col:
                fields["currency"] = currency_col
            fields_by_role[role] = fields
            st.json(fields)
        constant_required = any("currency" not in f for f in fields_by_role.values())
        constant = st.selectbox(
            "无币种列时，确认整张表的金额单位",
            [None, "XXX", "USD", "CNY"],
            format_func=lambda v: {"XXX": "来源未标币种（XXX）", None: "请选择"}.get(v, v),
            key=prefix + "-unit",
            disabled=not constant_required,
        )
        start = st.date_input("覆盖起日（含）", value=None, key=prefix + "-start")
        end = st.date_input("覆盖截止日（不含）", value=None, key=prefix + "-end")
        history = "payment_attempts" in selected and st.checkbox(
            "支付文件含所选账套从首次尝试起的完整历史（用于识别第二次尝试及成功）",
            key=prefix + "-history",
        )
        if st.button("填入下方映射供审阅", key=prefix + "-apply"):
            if not start or not end or start >= end or (constant_required and not constant):
                st.warning("请确认金额单位和有效覆盖区间。")
                return None
            entities = []
            for role, table in selected.items():
                fields = fields_by_role[role]
                entities.append(
                    {
                        "entity": role,
                        "table_id": table["table_id"],
                        "fields": fields,
                        "grain": [fields["record_id"]],
                        "coverage_start": start.isoformat(),
                        "coverage_end_exclusive": end.isoformat(),
                        "history_complete": role == "payment_attempts" and history,
                        "amount_storage": "major",
                        "timezone": "SOURCE_LOCAL_DATE",
                        **({"currency_constant": constant} if "currency" not in fields else {}),
                    }
                )
            return {
                "dataset_id": schema["dataset_id"],
                "dataset_version": schema["version"],
                "entities": entities,
            }
    return None


def pair_picker(datasets):
    enabled = st.checkbox("发票与支付对账", value=False)
    if not enabled:
        return False, None
    pins = {}
    selected = dict(st.session_state.get("billing_source_selection", {}))
    for field, role, label in (
        ("invoices", "invoices", "发票快照"),
        ("payments", "payment_attempts", "支付尝试快照"),
        ("refunds", "refund_events", "退款快照（可选）"),
    ):
        choices = {}
        for dataset in datasets:
            schema = dataset["schema"]
            for semantic in dataset["semantics"]:
                if any(e["entity"] == role for e in semantic["definition"]["entities"]):
                    sem = semantic["semantic_version"]
                    name = (
                        f"{schema['name']} · {schema['dataset_id']} · v{schema['version']} "
                        f"· 语义 v{sem}"
                    )
                    choices[name] = {
                        "dataset_id": schema["dataset_id"],
                        "dataset_version": schema["version"],
                        "semantic_version": sem,
                    }
        previous = selected.get(field)
        if previous:
            choices.setdefault(previous[0], previous[1])
        options = [None, *choices]
        index = options.index(previous[0]) if previous else 0
        if field == "refunds":
            if not choices:
                continue
            choice = st.selectbox(
                label,
                options,
                index=index,
                key="billing-source-" + field,
                format_func=lambda v: v or "本次不加入退款",
            )
        else:
            choice = st.selectbox(
                label,
                options,
                index=index,
                key="billing-source-" + field,
                format_func=lambda v: v or "请选择",
            )
        if choice in choices:
            pins[field] = choices[choice]
            selected[field] = (choice, choices[choice])
        else:
            selected.pop(field, None)
    st.session_state.billing_source_selection = selected
    if "invoices" not in pins or "payments" not in pins:
        st.info("请选择发票和支付的授权快照及语义版本。可在数据管理中确认映射和指标。")
        return True, None
    currency = st.selectbox(
        "对账原币（混币来源）",
        [None, "USD", "CNY"],
        key="billing-native-currency",
        format_func=lambda value: value or "使用已确认的单一来源单位",
        help="同一组三表可按 USD 或 CNY 核对。先在数据管理登记各原币的对账指标。",
    )
    key = "-".join(
        str(p[k])
        for p in pins.values()
        for k in ("dataset_id", "dataset_version", "semantic_version")
    )
    if currency:
        pins["currency"] = currency
        key += "-" + currency
    review_label = (
        "我已核对三份快照属于同一账套" if "refunds" in pins else "我已核对两份快照属于同一账套"
    )
    if st.checkbox(review_label, key="review-ledger-" + key):
        return True, {**pins, "reviewed_same_ledger": True}
    return True, None


MONTHLY_TEMPLATES = "/billing/monthly-templates"


def render_monthly_templates(api, pair):
    if not st.checkbox("保存或复用月结模板", key="enable-billing-templates"):
        return None
    st.caption("模板保存已审阅的账套来源和指标。换月时明确选定快照，任务仍须走原审批。")
    if pair and pair.get("currency"):
        st.caption(f"本次月结模板按 {pair['currency']} 原币核验。两种原币可复用同一批来源。")
    month = st.text_input("业务月份（YYYY-MM）", max_chars=7, key="billing-template-month")
    valid_month = bool(re.fullmatch(r"[12][0-9]{3}-(0[1-9]|1[0-2])", month))
    mode = st.radio("月结模板操作", ("复用已有模板", "保存当前配对"), horizontal=True)
    if mode == "保存当前配对":
        name = st.text_input("模板名称", max_chars=80)
        available = [
            m for m in BILLING_LABELS if m != "billing_refunded" or (pair and pair.get("refunds"))
        ]
        metrics = st.multiselect(
            "固定指标",
            available,
            default=["billing_valid_invoiced", "billing_collected"],
            format_func=BILLING_LABELS.__getitem__,
        )
        include_net = {"billing_collected", "billing_refunded"} == set(metrics) and st.checkbox(
            "同时核验净收款"
        )
        if st.button(
            "确认并保存当前月结模板",
            disabled=not (name.strip() and valid_month and pair and metrics),
        ):
            body = {
                "name": name,
                "month": month,
                "billing_pair": pair,
                "metrics": metrics,
                "include_net": include_net,
                "reviewed": True,
            }
            slot = "billing-template-save-intent"
            intent = creation_intent(st.session_state.get(slot), body)
            st.session_state[slot] = intent
            try:
                saved = api.post(MONTHLY_TEMPLATES, intent["body"], key=intent["key"])
            except ClientError as exc:
                code = exc.error.get("code", "")
                if code.startswith("BILLING_TEMPLATE_") or code in {
                    "WEB_FORBIDDEN",
                    "WEB_VALIDATION",
                    "WEB_IDEMPOTENCY_CONFLICT",
                }:
                    del st.session_state[slot]
                raise
            del st.session_state[slot]
            st.text(f"已保存模板「{saved['name']}」。")
        return None

    templates = {t["template_id"]: t for t in api.get(MONTHLY_TEMPLATES)["templates"]}
    if not templates:
        st.info("请先保存一份已审阅的账套模板。")
        return None
    choice = st.selectbox(
        "月结模板",
        [None, *templates],
        format_func=lambda id_: (
            f"{templates[id_]['name']} · "
            f"{templates[id_]['billing_pair'].get('currency') or '单一来源单位'} · {id_[:8]}"
            if id_
            else "请选择"
        ),
    )
    if choice is None:
        return None
    template = templates[choice]
    selection = st.radio("本月来源", ("上方已审阅的快照", "模板保存的原快照"), horizontal=True)
    current_pair = pair if selection == "上方已审阅的快照" else template["billing_pair"]
    body = {"month": month, "billing_pair": current_pair}
    path = f"{MONTHLY_TEMPLATES}/{choice}"
    slot = "billing-template-preview"
    if st.button("预览本月版本与指标", disabled=not (valid_month and current_pair)):
        preview = api.post(path + "/preview", body)
        st.session_state[slot] = (choice, body, preview)

    cached = st.session_state.get(slot)
    if not cached or cached[:2] != (choice, body):
        return None
    preview = cached[2]
    st.write(preview["question"])
    sources = preview["billing_pair"]
    if sources.get("currency"):
        st.caption(f"本次预览按 {sources['currency']} 原币核验。")
    st.table(
        [
            {
                "来源": label,
                "Dataset": sources[key]["dataset_id"],
                "快照": sources[key]["dataset_version"],
                "业务语义": sources[key]["semantic_version"],
                "SHA256": preview["source_sha256"][role],
            }
            for key, role, label in (
                ("invoices", "invoices", "发票"),
                ("payments", "payment_attempts", "支付尝试"),
                ("refunds", "refund_events", "退款"),
            )
            if key in sources
        ]
    )
    st.table(
        [
            {
                "指标": BILLING_LABELS[m["metric_id"]],
                "Dataset": m["dataset_id"],
                "快照": m["dataset_version"],
                "业务语义": m["semantic_version"],
                "指标版本": m["metric_version"],
            }
            for m in preview["metrics"]
        ]
    )
    sha = preview["preview_sha256"]
    if st.button("确认本月版本并创建待审批任务"):
        accepted = api.post(
            path + "/runs",
            {**body, "reviewed": True, "preview_sha256": sha},
            key="monthly-" + sha,
        )
        st.session_state["billing-template-run"] = (sha, accepted["run_id"])
    tracked = st.session_state.get("billing-template-run")
    return tracked[1] if tracked and tracked[0] == sha else None


def is_trace_question(text):
    return bool(re.search(r"(?<![A-Z0-9])INV[A-Z0-9_-]+(?![A-Z0-9])", text, re.I))


def trace_lookup_form(api, pair):
    with st.form("billing-invoice-id"):
        invoice_id = st.text_input(
            "按完整发票编号核对明细", max_chars=64, placeholder="例如 A-2025_007"
        )
        if st.form_submit_button("查发票及支付记录", disabled=not pair):
            if invoice_id.strip():
                render_trace(api, pair, invoice_id=invoice_id.strip())
            else:
                st.warning("请输入完整发票编号。")
    with st.expander("按月检查对账差异"):
        with st.form("billing-reconciliation-month"):
            month_col, page_col = st.columns([3, 1])
            month = month_col.text_input("对账月份", max_chars=7, placeholder="2025-05")
            page = page_col.number_input("明细页码", min_value=1, value=1, step=1)
            if st.form_submit_button("查当月差异", disabled=not pair):
                if re.fullmatch(r"[0-9]{4}-(?:0[1-9]|1[0-2])", month.strip()):
                    sections = (
                        zip(("USD", "CNY"), st.tabs(["USD", "CNY"]), strict=True)
                        if pair.get("currency")
                        else [(None, st.container())]
                    )
                    for currency, section in sections:
                        selection = {**pair, "currency": currency} if currency else pair
                        with section:
                            try:
                                render_month(api, selection, month.strip(), page=page)
                            except ClientError as error:
                                st.warning(str(error))
                else:
                    st.warning("请输入 YYYY-MM 格式的月份。")


def render_issues(issues):
    if not issues:
        return
    st.table(
        [
            {
                "核对项": ISSUE_LABELS.get(item["code"], item["code"]),
                "发票编号": item.get("invoice_id") or "—",
                "支付编号": item.get("payment_id") or "—",
                "退款编号": item.get("refund_id") or "—",
            }
            for item in issues
        ]
    )


def render_month(api, pair, month, *, page=1):
    request = {"billing_pair": pair, "month": month}
    snapshots = st.session_state.get("billing-month-snapshots", {})
    group = pair.get("currency", "source")
    if page > 1:
        request["page"] = page
        previous = snapshots.get(group)
        if previous and previous[:2] == (pair, month):
            request["snapshot_sha256"] = previous[2]
    result = api.post("/billing/reconciliation-month", request)
    if snapshot := result.get("snapshot_sha256"):
        snapshots[group] = (pair, month, snapshot)
        st.session_state["billing-month-snapshots"] = snapshots
    total_invoices = result.get("total_invoice_count", len(result["observed_invoice_ids"]))
    total_issues = result.get("total_issue_count", len(result["issues"]))
    total_pages = result.get("total_pages", 1)
    st.caption("按当月发生的事件定位相关发票。差异核对会按已审阅来源追溯跨月记录。")
    st.write(
        f"涉及发票 {total_invoices} 张，"
        f"成功支付 {result['successful_payments']} 笔，失败支付 {result['failed_payments']} 笔。"
    )
    if result["successful_refunds"] is not None:
        st.write(f"当月成功退款 {result['successful_refunds']} 笔。")
    else:
        st.caption("选择已审阅的退款快照后，可检查当月退款及原支付。")
    if result["uncovered_sources"]:
        labels = "、".join(TABLE_LABELS[role] for role in result["uncovered_sources"])
        st.warning(f"{labels}未覆盖整月。下面只显示可观察的记录。")
    if total_pages > 1:
        st.caption(f"第 {result['page']} / {total_pages} 页。修改明细页码后点击「查当月差异」。")
    render_issues(result["issues"])
    if not total_issues:
        st.write("在已核对的记录中未发现差异。")
    elif not result["issues"]:
        st.write(f"本页无差异，整月共 {total_issues} 项差异。")
    if result["observed_invoice_ids"]:
        st.caption("将一个发票编号填入上方单号查询，可追溯其付款和退款。")
        st.write("、".join(result["observed_invoice_ids"]))
    with st.expander("查看授权来源版本及查询校验值"):
        st.json(result["sources"])


def render_trace(api, pair, *, question=None, invoice_id=None):
    target = {"invoice_id": invoice_id} if invoice_id is not None else {"question": question}
    result = api.post("/billing/invoice-trace", {"billing_pair": pair, **target})
    st.subheader("发票与付款归月")
    st.write("发票编号", result["invoice_id"])
    st.caption(
        "金额单位：" + ("来源未标币种" if result["currency"] == "XXX" else result["currency"])
    )
    invoice = result["invoice"]
    st.table(
        [
            {
                "开票日期": invoice["date"],
                "开票月份": invoice["month"],
                "状态": invoice["status"],
                "金额": invoice["amount"],
            }
        ]
    )
    if result["attempts"]:
        st.table(
            [
                {
                    "尝试编号": a["payment_id"],
                    "尝试日期": a["date"],
                    "月份": a["month"],
                    "支付状态": a["status"],
                    "金额": a["amount"],
                }
                for a in result["attempts"]
            ]
        )
    else:
        st.write("此快照没有该发票的支付尝试。")
    if refunds := result.get("refunds"):
        st.table(
            [
                {
                    "退款编号": refund["refund_id"],
                    "原支付编号": refund["payment_id"],
                    "完成日期": refund["date"] or "—",
                    "月份": refund["month"] or "—",
                    "退款状态": refund["status"],
                    "金额": refund["amount"],
                    "币种": refund["currency"],
                }
                for refund in refunds
            ]
        )
    elif result.get("refunds") == []:
        st.write("已审阅退款快照中没有找到该发票关联的退款事件。")
    if issues := result.get("issues"):
        render_issues(issues)
    elif result["multiple_success"]:
        st.warning("当前快照中存在多次成功付款，请按支付尝试逐笔核对。")
    with st.expander("查看授权来源版本及查询校验值"):
        st.json(result["sources"])
