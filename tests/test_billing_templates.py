"""Small checks for cross-page selection and reviewed monthly source contracts."""

from copy import deepcopy

import pytest
from streamlit.testing.v1 import AppTest
from test_billing_web import PAIR, catalog

from datapilot.contracts import AgentFailure
from datapilot.reporting.billing import BillingPair
from datapilot.web.billing_templates import MonthlySelection, monthly_binding, pin_key


def test_invoice_and_payment_pins_survive_different_dataset_pages():
    app = AppTest.from_string(
        "import streamlit as st\nfrom datapilot.web.ui_billing import pair_picker\n"
        "page=st.radio('Dataset 分页',[0,1])\n"
        "enabled,pair=pair_picker([st.session_state.datasets[page]])\n"
        "if pair: st.json(pair)\n"
    )
    app.session_state.datasets = catalog()
    for schema, name in zip(app.session_state.datasets, ("发票", "支付"), strict=True):
        schema["schema"]["name"] = name
    app.run()
    app.checkbox[0].check().run()
    app.selectbox[0].select(app.selectbox[0].options[-1]).run()
    app.radio[0].set_value(1).run()
    assert app.selectbox[0].value is not None
    app.selectbox[1].select(app.selectbox[1].options[-1]).run()
    app.checkbox[1].check().run()
    assert not app.exception
    assert BillingPair.model_validate_json(app.json[0].value) == PAIR


def test_template_workspace_previews_exact_pins_before_creating_run():
    app = AppTest.from_string("""
from datapilot.web.ui_billing import render_monthly_templates
import streamlit as st

class API:
    def get(self, path):
        return {'templates': [st.session_state.template]}

    def post(self, path, body, key=None):
        st.session_state.calls.append((path, body, key))
        if path.endswith('/preview'):
            return {
                'billing_pair': body['billing_pair'], 'question': '月结',
                'source_sha256': {'invoices': 'b'*64, 'payment_attempts': 'c'*64},
                'metrics': [], 'preview_sha256': 'a'*64,
            }
        return {'run_id': 'original-run'}

run = render_monthly_templates(API(), st.session_state.pair)
if run:
    st.text(run)
""")
    pair = PAIR.model_dump(mode="json")
    app.session_state.pair = pair
    app.session_state.template = {
        "template_id": "bound-template",
        "name": "账套",
        "billing_pair": pair,
    }
    app.session_state.calls = []
    app.run()
    app.checkbox[0].check().run()
    app.text_input[0].input("2025-06").run()
    app.selectbox[0].select(app.selectbox[0].options[1]).run()
    assert not app.session_state.calls
    app.button[0].click().run()
    root = "/billing/monthly-templates/bound-template"
    submitted = {"month": "2025-06", "billing_pair": pair}
    assert app.session_state.calls == [(root + "/preview", submitted, None)]
    app.button[1].click().run()
    assert app.session_state.calls[-1] == (
        root + "/runs",
        {**submitted, "reviewed": True, "preview_sha256": "a" * 64},
        "monthly-" + "a" * 64,
    )
    assert not app.exception and app.text[-1].value == "original-run"


def reviewed_sources():
    by_id = {d["schema"]["dataset_id"]: d for d in catalog()}
    rows = {}
    for pin, role in PAIR.roles():
        dataset = by_id[pin.dataset_id]
        version = dataset["semantics"][0]
        version["definition"]["domain_version"] = "saas-1"
        version["definition_sha256"] = "1" * 64
        mapping = version["definition"]["entities"][0]
        mapping.update(
            table_id="table_1",
            fields={"record_id": "id", "amount": "amount"},
            grain=["id"],
            coverage_start="2025-05-01",
            coverage_end_exclusive="2025-06-01",
        )
        dataset["schema"]["tables"] = [
            {
                "source_name": role,
                "table_id": "table_1",
                "primary_key": [],
                "columns": [
                    {
                        "normalized_name": name,
                        "source_column": name,
                        "original_name": name,
                        "logical_type": logical_type,
                    }
                    for name, logical_type in (("id", "TEXT"), ("amount", "NUMERIC"))
                ],
            }
        ]
        for metric in dataset["metrics"]:
            metric["definition_sha256"] = "2" * 64
        rows[pin_key(pin)] = dataset, {"source_sha256": "3" * 64, "cache_generation": "current"}
    return rows


def test_template_basis_keeps_column_currency_policy_and_requires_month_coverage():
    grants = reviewed_sources()
    metrics = ["billing_valid_invoiced", "billing_collected"]
    may = MonthlySelection(month="2025-05", billing_pair=PAIR)
    june = may.model_copy(update={"month": "2025-06"})
    task, initial = monthly_binding(grants, may, metrics, include_net=False)
    assert task.require_review and task.billing_pair == PAIR
    assert {m.metric_id for m in task.metrics} == set(metrics)
    with pytest.raises(AgentFailure) as exc:
        monthly_binding(grants, june, metrics, include_net=False)
    assert exc.value.error.code == "BILLING_TEMPLATE_COVERAGE"

    updated = deepcopy(grants)
    for data, pin in updated.values():
        mapping = data["semantics"][0]["definition"]["entities"][0]
        mapping.update(coverage_start="2025-06-01", coverage_end_exclusive="2025-07-01")
        data["schema"]["tables"][0]["source_name"] += "-june"
        pin["source_sha256"] = "4" * 64
    _, advanced = monthly_binding(updated, june, metrics, include_net=False)
    assert advanced["basis"] == initial["basis"]
    assert advanced["sources"] != initial["sources"]
    invoices = updated[pin_key(PAIR.invoices)][0]
    invoices["schema"]["tables"][0]["columns"][1]["logical_type"] = "INTEGER"
    _, changed = monthly_binding(updated, june, metrics, include_net=False)
    assert changed["basis"] != initial["basis"]
