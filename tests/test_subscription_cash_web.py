from datetime import date

import pytest

from datapilot.web.cash_intent import resolve_chat as resolve
from datapilot.web.chat_contracts import ChatSelection
from datapilot.web.service import metric_scope_requirements
from datapilot.web.ui_components import native_cash_rows

TODAY = date(2025, 10, 15)
DATASET = "12345678-0000-0000-0000-000000000001"


def catalog(*metric_ids):
    return [
        {
            "schema": {"dataset_id": DATASET, "version": 2},
            "metrics": [
                {
                    "dataset_id": DATASET,
                    "dataset_version": 2,
                    "semantic_version": 1,
                    "metric_id": metric_id,
                    "metric_version": i,
                    "definition": {"currency": "CNY" if "_cny_" in metric_id else "USD"},
                }
                for i, metric_id in enumerate(metric_ids, start=1)
            ],
        }
    ]


def ask(text, selection=None, **kwargs):
    return resolve(
        text,
        selection or ChatSelection(),
        catalog("usd_collections", "usd_refunds"),
        today=TODAY,
        **kwargs,
    )


def test_chat_binds_both_verified_totals_and_individual_versions():
    draft = ask("2025年9月成功收了多少美元，退了多少美元？")
    assert draft.request.require_review
    receipts, refunds = draft.request.metrics
    assert [(m.metric_id, m.metric_version) for m in (receipts, refunds)] == [
        ("usd_collections", 1),
        ("usd_refunds", 2),
    ]
    assert receipts.window == refunds.window
    assert receipts.window.start == date(2025, 9, 1)
    assert receipts.window.end_exclusive == date(2025, 10, 1)
    assert metric_scope_requirements(draft.request) == (False, [])


@pytest.mark.parametrize(
    "question",
    [
        "2025年9月银行实际收到多少钱",
        "2025年9月净回款是多少",
        "2025年9月退了多少人民币",
        "2025年9月收了多少英镑",
        "2025年9月部分退款金额",
        "2025年9月收款和退款抵扣后有多少",
        "2025年9月只看客户A的美元收款",
        "列出2025年9月退款的账单",
        "2025年9月退款中有多少来自上个月的付款",
    ],
)
def test_uncovered_question_never_displays_a_total_as_full_answer(question):
    draft = ask(question)
    assert draft.request is None and draft.missing
    explicit = ask("2025年9月美元退款").request.model_copy(update={"question": question})
    assert metric_scope_requirements(explicit)[1]


def test_single_metric_selection_cannot_drop_second_metric_or_override_explicit_window():
    selected = ChatSelection(metric_id="usd_collections", metric_version=1)
    assert ask("2025-10美元收款和退款有多少", selected).request is None
    previous_window = ask("2025-10美元收款").request.metrics[0].window
    assert ask("2025-09美元收款", ChatSelection(window=previous_window)).request is None
    assert (
        ask("按付款日统计2025-10美元收款", selected).request.metrics[0].metric_id
        == "usd_collections"
    )


def test_chat_requires_both_reviewed_metric_versions_in_the_selected_dataset():
    text = "2025年9月美元收款和退款分别是多少？"
    for datasets in (
        catalog("usd_collections"),
        catalog("usd_collections", "usd_refunds", "usd_refunds"),
    ):
        draft = resolve(text, ChatSelection(), datasets, today=TODAY)
        assert draft.request is None and draft.missing


def test_direct_creation_checks_the_textual_window_against_every_cash_goal():
    october = ask("2024年10月美元收款和退款").request
    november = ask("2024年11月美元收款和退款").request
    for metrics in (november.metrics, [october.metrics[0], november.metrics[1]]):
        assert metric_scope_requirements(october.model_copy(update={"metrics": metrics}))[1]
    for text in ("2024年10月和11月美元收款和退款", "本月美元收款和退款"):
        assert metric_scope_requirements(october.model_copy(update={"question": text}))[1]


def test_relative_date_offers_host_month_explicit_chinese_year_survives_a_follow_up():
    relative = ask("上个月美元收款")
    assert relative.request is None and "2025-09" in relative.missing[0]
    previous = ask("2025-09美元收款").request.model_dump(mode="json")
    text = "那2024年十月收款呢"
    next_request = ask(text, previous=previous).request
    assert next_request.question == text and next_request.metrics[0].window.start == date(
        2024, 10, 1
    )
    assert metric_scope_requirements(next_request) == (False, [])


NATIVE_IDS = (
    "native_usd_collections",
    "native_usd_refunds",
    "native_cny_collections",
    "native_cny_refunds",
)


def native_ask(text, *, previous=None, selection=None, datasets=None):
    return resolve(
        text,
        selection or ChatSelection(),
        datasets if datasets is not None else catalog(*NATIVE_IDS),
        today=TODAY,
        previous=previous.model_dump(mode="json") if previous else None,
    )


def test_native_monthly_question_groups_both_currencies_and_keeps_context_on_switch():
    entire = native_ask("2024年10月收款和退款分别是多少？").request
    assert [m.metric_id for m in entire.metrics] == list(NATIVE_IDS)
    assert metric_scope_requirements(entire) == (False, [])
    cny = native_ask("只看人民币", previous=entire).request
    assert [m.metric_id for m in cny.metrics] == list(NATIVE_IDS[2:])
    assert metric_scope_requirements(cny) == (False, [])
    nov = native_ask("那2024年11月呢？", previous=cny).request
    assert [m.metric_id for m in nov.metrics] == list(NATIVE_IDS[2:])
    assert all(m.window.start == date(2024, 11, 1) for m in nov.metrics)
    assert metric_scope_requirements(nov) == (False, [])
    usd = native_ask("切到美元", previous=nov).request
    assert [m.metric_id for m in usd.metrics] == list(NATIVE_IDS[:2])
    assert all(m.window == nov.metrics[0].window for m in usd.metrics)
    assert metric_scope_requirements(usd) == (False, [])


def test_filter_by_currency_and_event_does_not_resurrect_unrequested_measures():
    cny = native_ask("2024年10月人民币退款").request
    assert [m.metric_id for m in cny.metrics] == ["native_cny_refunds"]
    assert [m.metric_id for m in native_ask("只看USD", previous=cny).request.metrics] == [
        "native_usd_refunds"
    ]
    for text in ("2024年10月按原币分别查询收款", "2024年10月美元和人民币的收款"):
        grouped = native_ask(text).request
        assert [m.metric_id for m in grouped.metrics] == [NATIVE_IDS[0], NATIVE_IDS[2]]
        assert metric_scope_requirements(grouped) == (False, [])


@pytest.mark.parametrize(
    "text",
    [
        "全部折合人民币是多少",
        "换成人民币",
        "把美元收款统一折算成人民币",
        "2024年10月美元收款和人民币退款",
    ],
)
def test_unclear_fx_and_crossed_currency_qualifiers_cannot_expand_the_approved_scope(text):
    entire = native_ask("2024年10月收款和退款").request
    assert native_ask(text, previous=entire).request is None
    assert metric_scope_requirements(entire.model_copy(update={"question": text}))[1]


def test_partial_catalog_or_selection_cannot_silently_answer_a_grouped_question():
    text = "2024年10月按原币分别统计收款和退款"
    for datasets in (catalog(*NATIVE_IDS[:3]), catalog("usd_collections", "usd_refunds")):
        assert native_ask(text, datasets=datasets).request is None
    assert native_ask(text, selection=ChatSelection(metric_id=NATIVE_IDS[0])).request is None
    entire = native_ask(text).request
    assert metric_scope_requirements(entire.model_copy(update={"metrics": entire.metrics[:-1]}))[1]
    other = entire.metrics[-1].model_copy(update={"semantic_version": 2})
    assert metric_scope_requirements(
        entire.model_copy(update={"metrics": [*entire.metrics[:-1], other]})
    )[1]


def test_currency_switch_requires_the_prior_mapping_and_rechecks_available_versions():
    cny = native_ask("2024年10月人民币收款").request
    datasets = catalog(*NATIVE_IDS)
    datasets[0]["metrics"][0]["semantic_version"] = 2
    assert native_ask("只看美元", previous=cny, datasets=datasets).request is None
    datasets = catalog(*NATIVE_IDS[1:])
    assert native_ask("只看美元", previous=cny, datasets=datasets).request is None


def test_report_has_one_row_per_original_currency_and_preserves_unavailable_values():
    metrics = native_ask("2024年10月收款和退款").request.model_dump(mode="json")["metrics"]
    facts = [
        {"request": m, "value": {"unit": unit, "value": value}}
        for m, unit, value in zip(
            metrics[:3], ["USD", "USD", "CNY"], ["100.00", "20.00", "500.00"], strict=True
        )
    ]
    usd, cny = native_cash_rows(metrics, facts)
    assert (usd["原币"], usd["收款（按付款日）"], usd["退款（按退款日）"]) == (
        "USD",
        "100.00",
        "20.00",
    )
    assert (cny["原币"], cny["收款（按付款日）"], cny["退款（按退款日）"]) == (
        "CNY",
        "500.00",
        "未验证",
    )
