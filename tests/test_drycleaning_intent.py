import pytest

from datapilot.web.drycleaning_intent import canonical_reply, features


def test_provider_only_gets_allowed_cues_and_date_stays_local():
    cues, allowed, modifiers, window = features("2026年11月按支付方式看普通订单实收")
    assert (cues, allowed, window) == (("实收",), ("实收",), (2026, 11))
    assert canonical_reply('{"metrics":["实收"]}', allowed, modifiers, window) == (
        "2026年11月按支付方式 普通订单 实收"
    )
    assert canonical_reply('{"metrics":["利润"]}', allowed, modifiers, window) is None
    assert (
        canonical_reply('{"metrics":["实收"],"period":"2023-02"}', allowed, modifiers, window)
        is None
    )


@pytest.mark.parametrize(
    "question",
    [
        "会员账号ABC-001的实收",
        "退款金额100元",
        "11月5日实收",
        "净实收",
        "会员消费退款",
        "十月份实收列减退款列",
    ],
)
def test_ineligible_questions_stay_local(question):
    assert features(question) is None
