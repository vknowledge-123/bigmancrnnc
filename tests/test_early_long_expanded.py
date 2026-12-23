from datetime import timedelta,datetime,time
from copy import deepcopy
import pytest
from app.models import Bar,IST
from app.early_low_context import last_two_hours
from app.opening_stock_signals import OpeningStockSignals
from app.nifty_bias import first_entry
from app.stock_models import stock_defaults,StockSettings,StockStartRequest
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.stock_data import StockData
from app.stock_market import StockMarket
from app.store import Store
from app.price_action import MissingPatternData
from test_nifty50 import fixture
from test_stocks import START,Market,Broker
from test_stock_options import OptionsBroker,contracts

KEY='early_low_rejection'
OPEN=START.replace(minute=15)


def prior():
    start=(OPEN-timedelta(days=3)).replace(hour=13,minute=30)
    wave=[-2,-1,0,1,2,1,0,-1,-2,-1]
    rows=[]
    for i in range(120):
        price=1000+i*.5+wave[i%10]
        rows.append(Bar(timestamp=start+timedelta(minutes=i),open=price-.1,high=price+.2,low=price-.2,close=price))
    p=Bar(timestamp=start.replace(hour=0,minute=0),open=950,high=1100,low=900,close=1060)
    return p,rows


def today(values):
    return [Bar(timestamp=OPEN+timedelta(minutes=i),open=o,high=h,low=l,close=c) for i,(o,h,l,c) in enumerate(values)]


def scan(values,history=None,previous=None,asof=None):
    p,rows=prior();p=previous or p;rows=rows if history is None else history
    s=stock_defaults('nifty50').nifty;s.bias_rule_version=1
    bars=today(values)
    return first_entry(bars,[p],OPEN.date(),s,asof=asof or bars[-1].timestamp+timedelta(minutes=1),
        allowed_setups=[KEY],early_low_version=2,previous_minutes=rows)


@pytest.mark.parametrize('values,reason',[
    ([(905,906,900,901),(901,910,900,909)],'previous_day_low_touch'),
    ([(960,965,950,955),(955,970,954,969)],'gap_down_at_least_100_points'),
    ([(1045,1046,1040,1042),(1042,1050,1041,1049)],'first_minute_sweeps_latest_two_prior_lows')])
def test_three_alternatives_require_prior_uptrend_and_red_high_break(values,reason):
    at,a=scan(values)
    assert at==OPEN+timedelta(minutes=2) and a['activation_reason']==reason
    assert a['previous_session_context']['uptrend'] and a['early_low_rule_version']==2
    assert a['confirmation_level']==values[0][1]
    assert a['entry_not_before'].endswith('09:17:01+05:30')
    assert scan(values,asof=at-timedelta(seconds=1))[0] is None
    p,rows=prior();p.close=940
    assert scan(values,previous=p)[0] is None
    # Net rise alone is insufficient when the latest structure declines.
    p,rows=prior()
    for b in rows[-25:]:
        b.open-=100;b.high-=100;b.low-=100;b.close-=100
    assert scan(values,history=rows)[0] is None


def test_gap_threshold_is_open_vs_previous_close_not_intraday_fall():
    # Above both swing lows, so the alternative cannot hide a failed gap test.
    p,rows=prior();p.close=1150;p.high=1160
    assert scan([(1050,1060,1049,1055),(1055,1065,1054,1064)],previous=p)[0] is None # no earlier red
    values=[(1050,1060,1049,1049.5),(1049.5,1065,1049,1064)]
    assert scan(values,previous=p)[1]['activation_reason']=='gap_down_at_least_100_points'
    p.close=1149.99
    assert scan(values,previous=p)[0] is None


def test_two_latest_lows_strict_and_first_candle_only():
    p,rows=prior();ctx=last_two_hours(p,rows);lo=min(x['price'] for x in ctx['swing_lows'])
    values=[(1060,1061,lo,1059),(1059,1065,lo,1064)]
    assert scan(values)[0] is None
    values[0]=(1060,1061,lo-.01,1059)
    assert scan(values)[1]['activation_reason']=='first_minute_sweeps_latest_two_prior_lows'
    # Later candle sweeps both but first candle does not: no activation.
    assert scan([(1060,1061,1059,1059.5),(1059.5,1065,lo-1,1064)])[0] is None


def test_full_window_missing_duplicate_and_future_rows():
    p,rows=prior();baseline=last_two_hours(p,rows)
    assert baseline['uptrend'] and len(baseline['swing_lows'])==2 and len(baseline['swing_highs'])==2
    assert last_two_hours(p,rows+today([(2000,2100,1900,2000)]))==baseline
    for bad in (rows[:-1],rows[1:],rows+rows[:1]):
        with pytest.raises(MissingPatternData):last_two_hours(p,bad)
    # Last two minutes cannot form fully confirmed pivots.
    rows[-1].low=1
    assert last_two_hours(p,rows)['swing_lows']==baseline['swing_lows']


def test_green_equal_to_red_high_and_deadline():
    red=(960,965,950,955);green=(955,970,954,969)
    assert scan([red]*4+[green])[0]==OPEN+timedelta(minutes=5)
    assert scan([red]*5+[green])[0] is None
    assert scan([red,(955,970,954,965)])[0] is None
    assert scan([red,(955,970,954,955)])[0] is None


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('mode',['paper','live'])
def test_expanded_setup_replay_matches_execution(tmp_path,monkeypatch,engine,mode):
    c,u,s=fixture();s.engine=engine;s.entry_setups=[KEY];s.early_low_rule_version=2;s.nifty=stock_defaults('nifty50').nifty
    s.nifty.exit_time='09:40';s.nifty.bias_rule_version=1
    p,rows=prior();c['previous_nifty']=p;c['nifty_daily']=[p];c['previous_nifty_minutes']=rows
    c['nifty']=today([(960,965,950,955),(955,970,954,969)])
    c['nifty'] += [c['nifty'][-1].model_copy(update={'timestamp':OPEN+timedelta(minutes=i)}) for i in range(2,26)]
    if engine=='stock_options':
        import app.stock_option_execution as module
        monkeypatch.setattr(module,'option_master',lambda b:contracts())
        c['option_provider']=lambda *a:(contracts()[0],[Bar(timestamp=b.timestamp,open=5,high=5,low=5,close=5) for b in c['stocks']['INFY']])
    result=replay_day(c,OPEN.date(),s);trade=result['trades'][0]
    assert trade['entry_time'].endswith('09:17:01+05:30')
    at=[OPEN+timedelta(minutes=2)];b=OptionsBroker(lambda:at[0]) if engine=='stock_options' else Broker()
    store=Store(tmp_path);store.put('stock_universe','u',u)
    ex=StockExecutor(store,lambda:b,lambda:at[0],lambda *a:Market(c,lambda:at[0]))
    r=ex.arm(StockStartRequest(settings=s,universe_id='u',mode=mode,live_confirmation='LIVE'))
    ex.step(r);assert not r['current']
    at[0]+=timedelta(seconds=1);ex.step(r)
    assert r['current']['nifty_confirmation']['activation_reason']=='gap_down_at_least_100_points'
    assert r['current']['symbol']==trade['symbol'] and len(b.sent)==(mode=='live')


def test_previous_history_enrichment_cached_without_mutating_dataset(tmp_path):
    data=StockData(Store(tmp_path));p,rows=prior();calls=[]
    nd=data.chunk('daily',lambda:[p]);nm=data.chunk('today',lambda:today([(960,965,950,955)]))
    original=dict(nifty_daily=nd,nifty_minute=nm)
    class BrokerHistory:
        def spot_history(self,day):calls.append(day);return rows
    enriched=data.with_previous_nifty_minutes(original,BrokerHistory())
    assert 'previous_nifty_minutes' not in original
    assert list(enriched['previous_nifty_minutes'])==[str(p.timestamp.date())]
    assert data.with_previous_nifty_minutes(original,BrokerHistory())==enriched and len(calls)==1


def test_live_prior_history_is_validated_before_caching():
    p,rows=prior();market=object.__new__(StockMarket);market.previous_nifty=p;calls=[]
    class BrokerHistory:
        def spot_history(self,day):calls.append(day);return rows[:-1] if len(calls)==1 else rows
    market.broker=BrokerHistory()
    with pytest.raises(MissingPatternData):market.previous_session_minutes()
    assert not hasattr(market,'previous_minutes')
    assert market.previous_session_minutes()==rows
    assert market.previous_session_minutes()==rows and len(calls)==2


def test_legacy_snapshots_keep_low_touch_only():
    old=StockSettings.from_snapshot(dict(engine='nifty50',entry_setups=[KEY]))
    assert old.early_low_rule_version==1 and not old.needs_previous_nifty_minutes()
    assert stock_defaults('nifty50').early_low_rule_version==3
