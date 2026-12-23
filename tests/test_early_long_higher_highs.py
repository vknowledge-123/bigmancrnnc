import pytest
from app.early_low_context import last_two_hours
from app.stock_models import StockSettings,stock_defaults
from test_early_long_expanded import prior


def test_lower_lows_do_not_veto_net_rise_and_higher_highs():
    p,rows=prior();rows[-8].low=900
    old=last_two_hours(p,rows,'structure');new=last_two_hours(p,rows,'higher_highs')
    assert old['net_rise'] and old['higher_highs'] and not old['higher_lows'] and not old['uptrend']
    assert new['uptrend'] and not new['higher_lows_required']
    assert old['swing_lows']==new['swing_lows'] and len(new['swing_lows'])==2


def test_net_rise_and_higher_highs_are_still_required():
    p,rows=prior();rows[-1].close=990;rows[-1].low=989
    assert not last_two_hours(p,rows,'higher_highs')['uptrend']
    p,rows=prior();rows[-18].high=2000
    ctx=last_two_hours(p,rows,'higher_highs')
    assert ctx['net_rise'] and not ctx['higher_highs'] and not ctx['uptrend']


def test_new_defaults_and_legacy_snapshots_are_distinct():
    assert stock_defaults('nifty50').early_low_trend_rule=='higher_highs'
    assert stock_defaults('stock_options').early_low_trend_rule=='higher_highs'
    assert StockSettings.from_snapshot({}).early_low_trend_rule=='structure'
    assert StockSettings.from_snapshot({'early_low_trend_rule':'structure'}).early_low_trend_rule=='structure'
    with pytest.raises(ValueError):last_two_hours(*prior(),'unknown')
