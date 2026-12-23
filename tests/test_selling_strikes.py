import pytest
from pydantic import ValidationError

from app import selling_policy as policy
from test_selling_oi import quote, settings


def around_spot(bias):
    put = bias == "bullish"
    sign = 1 if put else -1
    kind = "PE" if put else "CE"
    ctx = dict(spot=25842.5, low=25720, high=25864.7, trend=bias, move=sign * 8)
    chain = {
        (25850 + sign * offset, kind): dict(
            quote(price, -sign * delta), change=25, prior_change=20, premium_change=-1
        )
        for offset, price, delta in [
            (50, 130, 0.61),
            (0, 98, 0.48),
            (-50, 77, 0.37),
            (-200, 40, 0.25),
            (-250, 22, 0.18),
        ]
    }
    return chain, ctx, kind


@pytest.mark.parametrize("bias", ["bullish", "bearish"])
@pytest.mark.parametrize("mode", ["atm", "itm", "atm_itm"])
def test_protected_opening_strikes_and_adjustments(bias, mode):
    chain, ctx, kind = around_spot(bias)
    s = settings(auto_strike_mode=mode)
    plans, audit = policy.choose(chain, ctx, bias, s)
    itm = 25900 if bias == "bullish" else 25800
    assert {p["strike"] for p in plans} == {"atm": {25850}, "itm": {itm}, "atm_itm": {25850, itm}}[mode]
    assert audit["strike_mode"] == mode
    for plan in plans:
        hedge, short = plan["legs"]
        assert hedge["option_type"] == short["option_type"] == kind
        assert hedge["strike"] - short["strike"] == (-1 if bias == "bullish" else 1) * plan["width"]
        assert plan["level"] == ctx["low" if bias == "bullish" else "high"]
        assert plan["risk"] <= 3000 and plan["quantity"] == 65
    assert not policy.choose(chain, ctx, bias, settings(auto_strike_mode=mode, auto_risk=200))[0]
    adjusted = policy.choose(chain, ctx, bias, s, adjustment=True)[0]
    assert adjusted and all(p["moneyness"] == "otm" for p in adjusted)


def test_automatic_itm_gated_by_trend_oi_and_premium():
    chain, ctx, kind = around_spot("bearish")
    s = settings(auto_strike_mode="atm_itm")

    def selected():
        return [p["strike"] for p in policy.choose(chain, ctx, "bearish", s)[0]]

    assert selected()[0] == 25800
    ctx["trend"] = None
    assert set(selected()) == {25850}
    ctx["trend"] = "bearish"
    itm = chain[25800, kind]
    itm["change"] = 0
    assert set(selected()) == {25850}
    itm.update(change=25, premium_change=1)
    assert set(selected()) == {25850}
    del chain[25850, kind]
    assert selected() == []


def test_grid_does_not_move_for_missing_quotes_and_structure_is_respected():
    assert policy.opening_strikes(25825, "bullish", "atm") == {25850: "atm"}
    chain, ctx, kind = around_spot("bullish")
    s = settings(auto_strike_mode="atm", structure_filter=True, selection_mode="delta")
    assert not policy.choose(chain, ctx, "bullish", s)[0]
    s.structure_filter = False
    chain[25850, kind]["greeks"]["delta"] = -0.82
    assert not policy.choose(chain, ctx, "bullish", s)[0]
    del chain[25850, kind]
    plans, audit = policy.choose(chain, ctx, "bullish", s)
    assert not plans and audit["rejected"]["missing requested short"] == 1
    assert settings().auto_strike_mode == "otm"
    with pytest.raises(ValidationError):
        settings(auto_strike_mode="naked")
