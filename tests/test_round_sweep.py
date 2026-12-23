"""First reversal on a round Nifty sweep, including exact premium risk."""
from datetime import timedelta

import pytest

from app.nifty_bias import first_entry
from app.nifty_buy import signal_for
from app.nifty_buy_api import BuyReplay
from app.nifty_buy_backtest import run
from app.nifty_buy_minutes import BuyMinutes
from app.stock_models import stock_defaults
from app.stock_strategy import entry_confirmation
from test_nifty_buy import env
from test_single_sweep import sample, DAY, MINUTE, OPEN

KNOWN = OPEN + 16 * MINUTE


def scenario(bear, distance=10):
    d, s = sample(bear, sweep=6, confirm=15)
    if bear:
        d.spot[15].high = 25100 - distance
    else:
        d.spot[15].low = 24900 + distance
    d.options[15].low = 135
    s.nifty.round_sweep_enabled = True
    return d, s


@pytest.mark.parametrize('bear', [True, False])
@pytest.mark.parametrize('engine', ['nifty50', 'stock_options', 'stocks', 'options', 'nifty_buy'])
def test_round_sweep_uses_closed_extreme_across_engines(bear, engine):
    d, s = scenario(bear)
    base = s if engine == 'nifty_buy' else stock_defaults('stocks' if engine == 'options' else engine)
    base.nifty.round_sweep_enabled = True

    def scan(now):
        return first_entry(d.spot, d.daily, DAY, base.nifty, asof=now,
                           round_entry=base.use_index_rules(),
                           allowed_setups=None if engine == 'options' else s.entry_setups)

    assert scan(KNOWN - timedelta(seconds=1))[0] is None
    when, a = scan(KNOWN)
    assert when == KNOWN and a['round_sweep_entry'] and a['round_entry']
    assert a['round_distance'] == 20 and a['sweep_round_distance'] == 10
    assert a['sweep_round_level'] == (25100 if bear else 24900)
    assert a['sweep_extreme_time'] == d.spot[15].timestamp.isoformat()
    assert a['entry_not_before'] == (when + timedelta(seconds=1)).isoformat()
    assert not a.get('virtual_reversal')
    if engine in ('nifty50', 'stock_options', 'stocks'):
        base.entry_trigger = 'stock_confirmation'
        _, ref = entry_confirmation(d.spot, DAY, a['bias'], when, when, base, when, a)
        assert ref['rule'] == 'round_sweep_reversal'
    d.spot[16].high, d.spot[16].low = 25200, 24800
    assert scan(KNOWN + MINUTE) == (when, a)


@pytest.mark.parametrize('bear', [True, False])
@pytest.mark.parametrize('distance', [-10.05, -10, 0, 10, 10.05])
def test_round_sweep_band_and_default(bear, distance):
    d, s = scenario(bear, distance)
    assert not stock_defaults('nifty50').nifty.round_sweep_enabled
    s.nifty.round_sweep_enabled = False
    when, a = signal_for(d.spot, d.daily, DAY, s, [], KNOWN)
    assert when is None and a['virtual_reversals']
    s.nifty.round_sweep_enabled = True
    when, a = signal_for(d.spot, d.daily, DAY, s, [], KNOWN)
    assert when == (KNOWN if abs(distance) <= 10 else None)


@pytest.mark.parametrize('bear', [True, False])
def test_two_same_colour_candles_without_breakout_stay_virtual(bear):
    d, s = scenario(bear)
    if bear:
        d.spot[6].low = 25000
    else:
        d.spot[6].high = 25000
    d.spot[14] = d.spot[15].model_copy(update={'timestamp': d.spot[14].timestamp})
    when, a = signal_for(d.spot, d.daily, DAY, s, [], KNOWN)
    assert when is None and a['virtual_reversals'][0]['rule'] == 'two_consecutive_candles'


@pytest.mark.parametrize('bear', [True, False])
def test_later_round_sweep_cannot_promote_earlier_virtual(bear):
    d, s = scenario(bear, 15)
    d.spot[16].high, d.spot[16].low = 25100, 24900
    when, a = signal_for(d.spot, d.daily, DAY, s, [], KNOWN + MINUTE)
    assert when is None and a['virtual_reversals'][0]['confirmed_at'] == KNOWN.isoformat()


@pytest.mark.parametrize('mode', ['paper', 'live'])
@pytest.mark.parametrize('bear', [False, True])
def test_replay_and_simulated_execution_match(tmp_path, mode, bear):
    d, s = scenario(bear)
    t, = run(d, s)['sessions'][0]['trades']
    assert t['setup'] == ('round_sweep_bearish' if bear else 'round_sweep_bullish')
    assert t['swing_time'] == d.spot[15].timestamp.isoformat()
    assert t['initial_stop'] == 133 and t['swing_source'] == 'round_extreme'
    ex, r, b, clock = env(tmp_path, mode, 'bearish' if bear else 'bullish')
    r['settings'] = s.model_dump(mode='json')
    r.pop('manual_signal_time', None)
    market = ex.market_factory(b, [], DAY, ex.clock)
    market.context = lambda now: dict(nifty=d.spot, nifty_daily=d.daily, previous_nifty=d.daily[-1])
    ex.markets[r['id']] = market
    cache = ex.buy_minutes = BuyMinutes(b, dict(security_id='900'), DAY)
    cache.poll = lambda now: ({}, {v.timestamp: v for v in d.options[:16]}, '')
    clock[0] = KNOWN
    ex.step(r)
    assert not r['current'] and not b.sent
    clock[0] += timedelta(seconds=1)
    ex.step(r)
    assert r['current']['initial_stop'] == 133 and r['current']['swing_time'] == t['swing_time']
    assert len(b.sent) == (1 if mode == 'live' else 0)


def test_replay_override_is_range_only():
    _, s = sample(False)
    with pytest.raises(ValueError, match='date range'):
        BuyReplay(settings=s, dataset_id='sample', include_round_sweep=True)


def test_over_budget_early_rejection_does_not_hide_later_round_signal():
    d, s = scenario(True)
    s.entry_setups.append('early_high_rejection')
    # Both signals select 25,100 PE. Early risk is 220, later risk is 170.
    d.spot[0].open, d.spot[0].low, d.spot[1].close = 25002, 25001, 25000
    s.risk_per_trade = 200
    day = run(d, s)['sessions'][0]
    rejected, = day['entry_rejections']
    assert rejected['setup'] == 'early_high_rejection' and rejected['size']['risk_per_lot'] == 220
    trade, = day['trades']
    assert trade['nifty_confirmation']['round_sweep_entry']
    assert trade['entry_time'] == (KNOWN + timedelta(seconds=1)).isoformat()
