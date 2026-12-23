"""Nifty put risk on rejection of the previous day's high."""
from datetime import timedelta

import pytest

from app.models import Bar, Dataset, OptionBar
from app.nifty_buy_backtest import run
from app.nifty_buy_minutes import BuyMinutes
from app.nifty_buy_risk import MINUTE, sweep_extreme
from app.price_action import MissingPatternData
from test_nifty_buy import env, settings
from test_nifty_buy_trailing import OPEN


def pdh_case():
    # 3 December opening pattern. The 09:17 high has only one closed
    # candle to its right when the 09:18 red candle confirms rejection.
    daily = [Bar(timestamp=OPEN-timedelta(days=i), open=25800.7, high=25813.85,
                 low=25536.8, close=25670) for i in (2, 1)]
    prices = [(25779.85, 25816.05, 25754.65, 25793.35),
              (25792.85, 25805.40, 25782.60, 25798.45),
              (25797.65, 25820.00, 25795.80, 25811.70),
              (25811.60, 25812.55, 25782.20, 25788.45),
              (25788.70, 25900.00, 25775.75, 25776.50)]
    spot = [Bar(timestamp=OPEN+i*MINUTE, open=o, high=h, low=l, close=c)
            for i,(o,h,l,c) in enumerate(prices)]
    # The entry bar sets a higher high. Earlier PE lows are also lower
    # than the PE low at the highest completed Nifty minute.
    options = [OptionBar(timestamp=b.timestamp, expiry=OPEN.date(), strike=25800,
                         option_type='PE', lot_size=65, open=156.55, high=175,
                         low=low, close=150)
               for b,low in zip(spot, [140, 135, 144.90, 143, 100])]
    s = settings(backtest_direction='auto', sizing_mode='risk', stop_mode='swing_premium',
                 option_premium_budget=50000)
    s.entry_setups = ['early_high_rejection']
    return Dataset(name='PDH rejection', daily=daily, spot=spot, options=options), s


@pytest.mark.parametrize('mode', ['paper', 'live'])
def test_pdh_replay_and_mock_execution_use_same_closed_high(tmp_path, mode):
    d,s = pdh_case()
    trade, = run(d,s)['sessions'][0]['trades']
    assert trade['reason']=='stop' and trade['exit']==142.90
    ex,r,b,clock = env(tmp_path,mode,'bearish',signal_close=25788.45)
    r['settings'] = s.model_dump(mode='json')
    r.pop('manual_signal_time',None)
    b.nifty,b.premium = 25788.70,156.55
    contract = dict(b.master()[1],lot_size=65)
    b.master = lambda:[contract]
    market = ex.market_factory(b,[],OPEN.date(),ex.clock)
    market.context = lambda now:dict(nifty=d.spot,nifty_daily=d.daily,previous_nifty=d.daily[-1])
    ex.markets[r['id']] = market
    cache = ex.buy_minutes = BuyMinutes(b,contract,OPEN.date())
    cache.poll = lambda now:({}, {v.timestamp:v for v in d.options[:-1]}, '')
    clock[0] = OPEN+4*MINUTE
    ex.step(r)
    assert not r['current'] and not b.sent
    clock[0] += timedelta(seconds=1)
    ex.step(r)
    for t in (trade,r['current']):
        assert (t['strike'],t['option_type'])==(25800,'PE')
        assert t['entry_time']==clock[0].isoformat()
        assert t['swing_source']=='pdh_sweep' and t['swing_level']==25820
        assert t['swing_time']==d.spot[2].timestamp.isoformat()
        assert t['swing_known_at']==d.spot[4].timestamp.isoformat()
        assert t['swing_option_low']==144.90
        assert t['initial_stop']==t['sizing_stop']==142.90
        assert t['lots']==3 and t['quantity']==195
        assert t['planned_risk']<=3000<4*t['risk_per_lot']
    assert len(b.sent)==(1 if mode=='live' else 0)


@pytest.mark.parametrize('highest', [0,3])
def test_pdh_includes_both_endpoints_and_uses_latest_tie(highest):
    d,s = pdh_case()
    d.spot[highest].high = 25821 if highest==0 else 25820
    s.swing_buffer = 2.5
    trade, = run(d,s)['sessions'][0]['trades']
    assert trade['swing_time']==d.spot[highest].timestamp.isoformat()
    assert trade['initial_stop']==d.options[highest].low-2.5


def test_pdh_touch_and_confirmation_can_share_the_same_bar():
    d,s = pdh_case()
    d.spot[0].high = 25810
    d.spot[2].high = 25812
    d.spot[3].high = 25813.85
    trade, = run(d,s)['sessions'][0]['trades']
    assert trade['swing_time']==trade['nifty_confirmation']['sweep_candle']==d.spot[3].timestamp.isoformat()


def test_pdh_missing_reference_blocks_trade_without_using_another_minute():
    d,s = pdh_case()
    d.options.pop(2)
    day = run(d,s)['sessions'][0]
    assert day['status']=='incomplete' and not day['trades'] and '09:17' in day['reason']
    with pytest.raises(MissingPatternData,match='09:17'):
        sweep_extreme({b.timestamp:b for b in d.spot if b!=d.spot[2]},
                      d.spot[4].timestamp,-1,day['signal'])
    s.stop_mode = 'premium'
    trade, = run(d,s)['sessions'][0]['trades']
    assert trade['initial_stop']==pytest.approx(trade['entry']-s.stop_points)
