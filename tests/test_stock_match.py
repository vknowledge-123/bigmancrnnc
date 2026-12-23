from datetime import timedelta
from copy import deepcopy
from types import SimpleNamespace
from threading import RLock

import pytest

from app.price_action import MissingPatternData
from app.stock_backtest import replay_day
from app.stock_market import StockMarket
from app.stock_models import StockSettings
from app.stock_strategy import ranking, ranking_with_sync
from test_stock_options import option_env, option_fixture
from test_stocks import START, Broker
from test_sector_sync import attach, OPEN, IT
from test_stock_reentry import candles


def match_colours(c, symbol):
    """Copy only Nifty's direction, keeping the stock's original closes."""
    for stock,nifty in zip(c['stocks'][symbol], c['nifty']):
        if stock.timestamp >= START + timedelta(minutes=5):
            break
        assert stock.timestamp == nifty.timestamp
        colour = (nifty.close > nifty.open) - (nifty.close < nifty.open)
        stock.open = stock.close - .05*colour
        stock.high = max(stock.high,stock.open)
        stock.low = min(stock.low,stock.open)


def setup(c, bear):
    # TCS has the larger absolute price move. INFY matches all Nifty candles.
    tcs = c['stocks']['TCS'][14]
    tcs.open = tcs.close = 96 if bear else 104
    tcs.high,tcs.low = tcs.close+.1,tcs.close-.1
    match_colours(c,'INFY')


@pytest.mark.parametrize('bear', [False,True])
def test_percentage_priority_and_ties_with_unchanged_candles(bear):
    c,_,_,k,bias,s,_,_ = option_fixture(bear)
    setup(c,bear)
    assert not StockSettings.from_snapshot({}).max_stock_match_enabled
    selected,rows = ranking(c,k,bias,s)
    assert selected['symbol']=='TCS'
    assert next(x for x in rows if x['symbol']=='INFY')['stock_match_pct']==100
    s.max_stock_match_enabled=True
    selected,rows = ranking(c,k,bias,s)
    assert rows[0]==selected and selected['symbol']=='INFY'
    assert selected['stock_matched_candles']==selected['stock_match_total']==15
    match_colours(c,'TCS')
    selected,rows = ranking(c,k,bias,s)
    assert selected['symbol']=='TCS' and selected['stock_match_pct']==100
    assert rows[1]['symbol']=='INFY'
    c['stocks']['TCS'][0].open=103
    assert ranking(c,k,bias,s)[0]['symbol']=='INFY'


def test_three_completed_minutes_no_future_or_partial_score():
    c,_,_,_,bias,s,_,_ = option_fixture()
    k=OPEN+timedelta(minutes=3)
    c['stocks']['TCS'][1].open-=.1
    s.max_stock_match_enabled=True
    before=ranking(c,k,bias,s)
    row=next(x for x in before[1] if x['symbol']=='TCS')
    assert (row['stock_matched_candles'],row['stock_match_total'])==(2,3)
    assert row['stock_match_pct']==pytest.approx(200/3)
    c['nifty'][3].close+=9
    c['stocks']['TCS'][3].close+=10
    assert ranking(c,k,bias,s)==before
    c['stocks']['TCS'].pop(1)
    with pytest.raises(MissingPatternData,match='TCS stock candle'):
        ranking(c,k,bias,s)
    s.max_stock_match_enabled=False
    selected,rows=ranking(c,k,bias,s)
    assert selected['symbol']=='INFY'
    assert next(x for x in rows if x['symbol']=='TCS')['stock_match_pct'] is None
    s.max_stock_match_enabled=True
    c['nifty'].append(c['nifty'][0])
    with pytest.raises(MissingPatternData,match='Duplicate NIFTY'):
        ranking(c,k,bias,s)


def test_match_priority_respects_sector_choice_and_no_sector_skip():
    c,_,_,k,bias,s,_,_=option_fixture()
    attach(c)
    s.max_stock_match_enabled=True
    s.sector_sync_enabled=True
    match_colours(c,'BSE')
    selected,rows,audit=ranking_with_sync(c,k,bias,s)
    assert rows[0]['symbol']=='BSE' and rows[0]['stock_match_pct']==100
    assert not rows[0]['eligible'] and selected['sector']==IT==audit['selected_sector']
    for sector in c['sector_indices']:
        c['sector_indices'][sector]=deepcopy(c['stocks']['TCS'][:15])
    selected,rows,audit=ranking_with_sync(c,k,bias,s)
    assert not selected and audit['status']=='no_synchronized_sector'
    assert rows[0]['stock_match_pct']==100
    s.sector_sync_enabled=False
    assert ranking(c,k,bias,s)[0]['symbol']=='BSE'


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('bear',[True,False])
@pytest.mark.parametrize('mode',['live','paper'])
def test_replay_and_mock_execution_choose_same_matched_stock(tmp_path,monkeypatch,engine,bear,mode):
    c,_,_,k,bias,s,_,_=option_fixture(bear)
    setup(c,bear)
    s.engine=engine
    s.max_stock_match_enabled=True
    t=replay_day(c,k.date(),s)['trades'][0]
    assert t['symbol']=='INFY' and t['stock_match_pct']==100
    ex,r,b,at,c,_=option_env(tmp_path,monkeypatch,mode,bear)
    setup(c,bear)
    r.update(engine=engine,settings=s.model_dump(mode='json'))
    if engine=='nifty50':
        b=Broker()
        ex.get_broker=lambda:b
    ex.step(r)
    assert r['current']['symbol']==t['symbol']
    assert r['current']['stock_matched_candles']==t['stock_matched_candles']
    assert len(b.sent)==int(mode=='live')
    if engine=='stock_options':
        assert r['current']['option_type']==('PE' if bear else 'CE')


def test_reentry_retains_original_match_and_frozen_window():
    c,_,_,k,_,s,_,_=option_fixture()
    setup(c,False)
    candles(c)
    s.max_stock_match_enabled=True
    first,second=replay_day(c,k.date(),s)['trades']
    assert first['stock_match_total']==second['stock_match_total']==15
    assert second['stock_match_pct']==100 and second['reentry']


def test_repair_backfills_missing_middle_minute():
    c,_,_,k,_,_,_,_=option_fixture()
    rows=c['stocks']['TCS']
    m=object.__new__(StockMarket)
    m.members=[{'symbol':'TCS','security_id':'123'}]
    m.day=k.date()
    m.lock=RLock()
    m.base={'TCS':{}}
    m.clock=lambda:k
    m.context=lambda asof:m.base
    m.broker=SimpleNamespace(equity_history=lambda sid,day:rows)
    incomplete={'stocks':{'TCS':rows[:2]+rows[3:]}}
    repaired=m.repair(incomplete,k,full_window=True)
    assert rows[2].timestamp in repaired['TCS'] and k not in repaired['TCS']
