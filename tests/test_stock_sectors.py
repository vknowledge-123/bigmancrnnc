from datetime import timedelta
import pytest
from fastapi.testclient import TestClient
from app.stock_strategy import ranking
from app.stock_models import StockSettings,StockStartRequest
from app.stock_sectors import sector_for,sector_policy
from app.stock_data import nifty50_source
from app.stock_backtest import replay_day
from app.stock_execution import StockExecutor
from app.store import Store
from test_nifty50 import fixture
from test_stocks import START,Market,Broker


def ranked_fixture(bear=False):
    c,u,s=fixture(bear);s.sector_membership_version=1;known=START+timedelta(minutes=5)
    # Keep the execution-minute and all later prices out of the ranking.
    changes={'MAXHEALTH':-5 if bear else 5,'TCS':-3 if bear else 4}
    if bear:changes['BEL']=-4
    for symbol,rows in c['stocks'].items():
        change=changes.get(symbol,-1 if bear else 1)
        b=next(b for b in rows if b.timestamp==known-timedelta(minutes=1))
        b.open=b.close=100+change;b.high=b.close+.2;b.low=b.close-.2
    return c,u,s,known


def test_user_membership_intersection_and_normalized_sector_names():
    policy=sector_policy(1);symbols=[s for group in policy['sectors'] for s in group['symbols']]
    assert len(symbols)==len(set(symbols))==23
    assert set(symbols)<=set(nifty50_source()['symbols'])
    assert sector_for('TCS')=='Information Technology'
    assert sector_for('RELIANCE')=='Oil, Gas & Consumable Fuels'
    assert sector_for('M&M')=='Automobile and Auto Components'
    assert sector_for('MAXHEALTH',1) is None and sector_for('COFORGE') is None


@pytest.mark.parametrize('bear,rank',[(False,2),(True,3)])
def test_rank_every_stock_then_pick_first_allowed_sector(bear,rank):
    c,u,s,known=ranked_fixture(bear);bias='bearish' if bear else 'bullish'
    selected,rows=ranking(c,known,bias,s)
    assert selected['symbol']=='TCS' and selected['rank']==rank
    assert len(rows)==50 and rows[0]['symbol']=='MAXHEALTH'
    assert rows[0]['selection_reason']=='Outside supplied sector membership'
    assert selected['selection_reason']=='Selected' and selected['sector']=='Information Technology'
    assert replay_day(c,START.date(),s)['trades'][0]['symbol']=='TCS'
    s.sector_filter_version=0
    assert ranking(c,known,bias,s)[0]['symbol']=='MAXHEALTH'


def test_no_eligible_direction_skips_and_missing_excluded_candle_blocks():
    c,u,s,known=ranked_fixture()
    for symbol,rows in c['stocks'].items():
        if sector_for(symbol,1):
            b=next(b for b in rows if b.timestamp==known-timedelta(minutes=1))
            b.open=b.close=99;b.low=98;b.high=100
    selected,rows=ranking(c,known,'bullish',s)
    assert selected is None and any(x['selection_reason']=='No positive gain' for x in rows)
    c['stocks']['MAXHEALTH']=[b for b in c['stocks']['MAXHEALTH'] if b.timestamp!=known-timedelta(minutes=1)]
    with pytest.raises(ValueError,match='Missing ranking candle'):ranking(c,known,'bullish',s)


def test_filtered_ranking_is_causal_and_ties_stay_deterministic():
    c,u,s,known=ranked_fixture();before=ranking(c,known,'bullish',s)
    for rows in c['stocks'].values():
        for b in rows:
            if b.timestamp>=known:b.open=b.close=120;b.low=119;b.high=121
    assert ranking(c,known,'bullish',s)==before
    b=next(b for b in c['stocks']['INFY'] if b.timestamp==known-timedelta(minutes=1))
    b.open=b.close=104;b.low=103;b.high=105
    assert ranking(c,known,'bullish',s)[0]['symbol']=='INFY'


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('bear',[False,True])
def test_execution_uses_same_sector_filtered_leader(tmp_path,mode,bear):
    c,u,s,known=ranked_fixture(bear);clock=[known+timedelta(seconds=1)];b=Broker();store=Store(tmp_path)
    store.put('stock_universe','u',u)
    ex=StockExecutor(store,lambda:b,lambda:clock[0],lambda *a:Market(c,lambda:clock[0]))
    r=ex.arm(StockStartRequest(universe_id='u',settings=s,mode=mode,live_confirmation='LIVE'))
    ex.step(r)
    assert r['current']['symbol']=='TCS' and r['current']['rank']==(3 if bear else 2)
    assert r['current']['side']==(-1 if bear else 1)
    assert r['sector_policy']['version']==1 and len(r['setup']['ranking'])==50
    assert len(b.sent)==(1 if mode=='live' else 0)
    if b.sent:assert b.sent[0]['security_id']==r['current']['security_id']


def test_default_filter_upgrades_new_nifty50_runs_not_saved_sessions(tmp_path):
    assert StockSettings.from_snapshot({'engine':'nifty50'}).sector_filter_version==0
    from app.main import create_app
    app=create_app(tmp_path,start_worker=False)
    # Existing saved preferences may predate the filter; new runs get the default.
    app.state.store.put('stock_settings','nifty50',{'engine':'nifty50','target_pct':2.2})
    with TestClient(app) as c:
        c.headers['X-Condor-Request']='1';c.post('/api/login',json={'password':(tmp_path/'admin-password.txt').read_text()})
        state=c.get('/api/stocks/state?engine=nifty50').json()
        assert state['settings']['sector_filter_version']==1 and state['settings']['target_pct']==2.2
        assert len(state['sector_policy']['sectors'])==9
        assert state['sector_policy']['eligible_count']==40
        assert c.get('/api/stocks/state').json()['settings']['sector_filter_version']==0
        state['settings']['sector_filter_version']=0
        assert c.post('/api/stocks/settings',json=state['settings']).status_code==200
        assert c.get('/api/stocks/state?engine=nifty50').json()['settings']['sector_filter_version']==0
