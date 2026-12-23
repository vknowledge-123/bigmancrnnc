from copy import deepcopy
from datetime import timedelta
import json
from types import SimpleNamespace
import pytest
from app.models import Bar
from app.stock_models import StockSettings
from app.sector_indices import INDICES,resolve_indices
from app.sector_sync import select_sector,completed
from app.stock_strategy import ranking,ranking_with_sync
from app.stock_backtest import replay_day
from app.stock_market import StockMarket
from app.stock_broker import StockBroker
from app.stock_data import StockData
from app.store import Store
from app.price_action import MissingPatternData
from test_stocks import START,Broker
from test_nifty50 import fixture
from test_stock_options import option_fixture,option_env
from test_stock_forced_entry import settings_for
from test_stock_reentry import candles

OPEN=START.replace(minute=15)
IT,AUTO,OIL,FIN,FMCG,TELECOM,HEALTH,METAL,CPSE=[s for s,_ in INDICES]


def series(values,opens=None):
    return [Bar(timestamp=OPEN+timedelta(minutes=i),open=(opens[i] if opens else 100 if i==0 else values[i-1]),
                high=max(opens[i] if opens else 100 if i==0 else values[i-1],v)+.1,
                low=min(opens[i] if opens else 100 if i==0 else values[i-1],v)-.1,close=v) for i,v in enumerate(values)]


def attach(c,bear=False,count=15):
    # A shared early excursion, then a reversal. All known candles match.
    n=[99,98]+[99+i*.1 for i in range(count-2)]
    if bear:n=[200-v for v in n]
    c['nifty']=series(n)
    c['sector_indices']={sector:series([100+(v-100)*scale for v in n]) for (sector,_),scale in zip(INDICES,[1,.5,.3,.2,.15,.12,.10,.08,.05],strict=True)}
    return c


@pytest.mark.parametrize('bear',[False,True])
def test_sector_priority_and_stock_rank_with_fallback(bear):
    c,u,s=fixture(bear);attach(c,bear);s.sector_sync_enabled=True;known=OPEN+timedelta(minutes=15)
    # IT is highest return for long, lowest for short; INFY is its leader.
    selected,rows,a=ranking_with_sync(c,known,'bearish' if bear else 'bullish',s)
    assert a['selected_sector']==IT and selected['symbol']=='INFY'
    assert selected['rank']==next(r['rank'] for r in rows if r['symbol']=='INFY')
    # Reject every IT stock by opening gap, preserving full-universe rank.
    for symbol in ['INFY','TCS','HCLTECH','TECHM']:
        c['stocks'][symbol][0].open=104
    selected,rows,a=ranking_with_sync(c,known,'bearish' if bear else 'bullish',s)
    assert a['selected_sector']==AUTO and selected['sector']==AUTO
    it=next(r for r in a['sectors'] if r['sector']==IT)
    assert it['eligible_stock_count']==0 and 'next' in it['reason']
    # Once all stocks fail, never choose a nonsynchronized/unmapped sector.
    for bars in c['stocks'].values():bars[0].open=104
    selected,_,a=ranking_with_sync(c,known,'bearish' if bear else 'bullish',s)
    assert selected is None and a['status']=='no_eligible_stock'


def test_two_candles_and_exact_sixty_percent_including_signal_candle():
    s=StockSettings(sector_sync_enabled=True)
    assert s.sector_sync_min_match_pct==60 and s.sector_sync_min_candles==2
    c={'nifty':series([101,102,101,100,99]),'sector_indices':{sector:series([101,102,101,102,103]) for sector,_ in INDICES}}
    known=OPEN+timedelta(minutes=5)
    a=select_sector(c,known,'bearish',s)
    assert all(r['match_pct']==60 and r['synchronized'] for r in a['sectors'])
    c['sector_indices'][IT][-1].open=104 # final candle now matches: 4/5
    assert select_sector(c,known,'bearish',s)['sectors'][0]['matched_candles']==4
    assert select_sector(c,OPEN+timedelta(minutes=2),'bearish',s)['status']=='selected'
    assert select_sector({},OPEN+timedelta(minutes=1),'bearish',s)['status']=='insufficient_observations'
    s.sector_sync_min_match_pct=61
    assert not select_sector(c,known,'bearish',s)['sectors'][1]['synchronized']


def test_doji_matches_doji_and_colour_alone_does_not_prove_prior_move():
    s=StockSettings(sector_sync_enabled=True)
    c={'nifty':series([101,101]),'sector_indices':{sector:series([101,101]) for sector,_ in INDICES}}
    assert select_sector(c,OPEN+timedelta(minutes=2),'bearish',s)['sectors'][0]['match_pct']==100
    # Both candles green, but sector still below its opening value at Nifty peak.
    c['nifty']=series([101,102])
    c['sector_indices'][IT]=series([99,99.5],opens=[98,99])
    c['sector_indices'][IT][0].open=100 # first mismatch, relax threshold to show excursion rule
    s.sector_sync_min_match_pct=50
    r=select_sector(c,OPEN+timedelta(minutes=2),'bearish',s)['sectors'][0]
    assert not r['synchronized'] and 'upswing' in r['reason']


def test_no_future_leak_and_missing_or_duplicate_sector_blocks_selection():
    c,u,s=fixture();attach(c);s.sector_sync_enabled=True;k=OPEN+timedelta(minutes=15)
    before=ranking_with_sync(c,k,'bullish',s)
    for bars in [c['nifty'],*c['sector_indices'].values()]:bars.append(Bar(timestamp=k,open=100,high=999,low=1,close=900))
    assert ranking_with_sync(c,k,'bullish',s)==before
    c['sector_indices'][FIN].pop(2)
    with pytest.raises(MissingPatternData,match='FINSRV25'):ranking_with_sync(c,k,'bullish',s)
    c['sector_indices'][FIN]=deepcopy(c['sector_indices'][AUTO]);c['sector_indices'][FIN].append(c['sector_indices'][FIN][0])
    with pytest.raises(MissingPatternData,match='Duplicate'):ranking_with_sync(c,k,'bullish',s)


def test_disabled_needs_no_index_data_and_legacy_snapshots_are_off():
    c,u,s=fixture();expected=ranking(c,START+timedelta(minutes=5),'bullish',s)
    selected,rows,a=ranking_with_sync(c,START+timedelta(minutes=5),'bullish',s)
    assert (selected,rows)==expected and a is None
    assert not StockSettings.from_snapshot({}).sector_sync_enabled


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('bear',[False,True])
def test_cash_and_option_replay_share_sync_and_reentry_freezes_audit(engine,bear):
    c,_,_,k,bias,s,_,_=option_fixture(False);settings_for(s,engine,bear);attach(c,bear);s.sector_sync_enabled=True
    candles(c,bear)
    result=replay_day(c,START.date(),s)
    assert len(result['trades'])==2
    first,second=result['trades']
    assert first['symbol']==second['symbol']=='INFY'
    assert first['sector_sync']==second['sector_sync']==result['attempts'][0]['sector_sync']
    assert first['sector_sync']['selected_sector']==IT
    if engine=='stock_options':assert first['option_type']==('PE' if bear else 'CE')


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('mode',['paper','live'])
def test_paper_and_mock_live_use_same_sync_selection(tmp_path,monkeypatch,engine,bear,mode):
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch,mode,bear)
    settings_for(s,engine,bear);s.live_direction=s.backtest_direction;s.backtest_direction='auto';s.sector_sync_enabled=True
    r.update(engine=engine,settings=s.model_dump(mode='json'),manual_signal_time=at[0].replace(second=0).isoformat())
    attach(c,bear)
    if engine=='nifty50':b=Broker();ex.get_broker=lambda:b
    ex.step(r)
    assert r['current']['symbol']=='INFY' and r['current']['sector_sync']['selected_sector']==IT
    assert len(b.sent)==(mode=='live')


def test_missing_index_blocks_mock_live_order_but_open_position_exits_remain_active(tmp_path,monkeypatch):
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch,'live')
    settings_for(s,'stock_options',False);s.live_direction='bullish';s.sector_sync_enabled=True
    r.update(settings=s.model_dump(mode='json'),manual_signal_time=at[0].replace(second=0).isoformat());attach(c)
    c['sector_indices'][AUTO].pop(0)
    with pytest.raises(MissingPatternData):ex.step(r)
    assert not b.sent and r['current'] is None
    r['current']={'existing':True};calls=[]
    monkeypatch.setattr(ex,'manage',lambda *args:calls.append(1))
    ex.step(r);assert calls==[1]


def master_rows():
    return [dict(EXCH_ID='NSE',SEGMENT='I',INSTRUMENT='INDEX',SYMBOL_NAME=name,SECURITY_ID=str(sid)) for (_,name),sid in zip(INDICES,[29,14,470,469,28,821,447,31,45],strict=True)]


def test_exact_index_identity_no_generic_finance_substitution():
    rows=master_rows();resolved=resolve_indices(rows)
    assert resolved[FIN]['security_id']=='469'
    for bad in [rows[:-1],rows+[rows[0]],[dict(r,SYMBOL_NAME='FINNIFTY') if r['SECURITY_ID']=='469' else r for r in rows]]:
        with pytest.raises(ValueError,match='Missing or ambiguous'):resolve_indices(bad)


def test_index_history_payload_and_session_filter():
    calls=[];bars=series([100,101])
    def call(*args):
        calls.append(args)
        return dict(timestamp=[int(b.timestamp.timestamp()) for b in bars],open=[100,100],high=[101,102],low=[99,99],close=[100,101],volume=[0,0])
    b=SimpleNamespace(call=call)
    assert len(StockBroker.index_history(b,'469',OPEN.date()))==2
    payload=calls[0][2]
    assert payload['securityId']=='469' and payload['exchangeSegment']=='IDX_I' and payload['instrument']=='INDEX' and payload['interval']=='1'


def test_live_incomplete_snapshot_retries_and_complete_snapshot_is_frozen():
    indices=resolve_indices(master_rows());rows=series([101,102]);calls=[];complete=[False]
    def fetch(sid,day):
        calls.append(sid)
        return rows if complete[0] or sid!='469' else rows[:1]
    m=object.__new__(StockMarket);m.broker=SimpleNamespace(sector_index_master=lambda:indices,index_history=fetch)
    k=OPEN+timedelta(minutes=2)
    with pytest.raises(MissingPatternData):m.sector_context({},k)
    assert not m.sector_snapshots
    complete[0]=True;ctx=m.sector_context({},k);count=len(calls)
    assert m.sector_context({},k)==ctx and len(calls)==count


def test_historical_index_cache_enriches_copy_not_original(tmp_path):
    data=StockData(Store(tmp_path));rows=series([101,102]);ref=data.chunk('nifty',lambda:rows)
    dataset={'nifty_minute':ref};calls=[]
    broker=SimpleNamespace(sector_index_master=lambda:resolve_indices(master_rows()),index_history=lambda sid,day:(calls.append(sid) or rows))
    updated=data.with_sector_indices(dataset,broker)
    assert 'sector_indices' not in dataset and len(calls)==9
    assert data.with_sector_indices(dataset,broker)==updated and len(calls)==9
    assert data.read(updated['sector_indices'][str(OPEN.date())][IT])==rows


def test_historical_partial_index_response_is_not_cached(tmp_path):
    data=StockData(Store(tmp_path));rows=series([101,102]);ref=data.chunk('nifty',lambda:rows)
    indices=resolve_indices(master_rows());complete=[False]
    b=SimpleNamespace(sector_index_master=lambda:indices,index_history=lambda sid,day:rows if complete[0] else rows[:1])
    with pytest.raises(MissingPatternData):data.with_sector_indices({'nifty_minute':ref},b)
    complete[0]=True
    assert len(data.with_sector_indices({'nifty_minute':ref},b)['sector_indices'][str(OPEN.date())])==9


@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('bear',[False,True])
def test_automatic_nifty_signal_not_only_forced_entry(tmp_path,monkeypatch,engine,bear):
    from test_stocks import Market
    def prepare(c):
        # Keep the existing double-bottom/top fixture, with its prior move
        # visible in completed closes relative to the session opening price.
        first=c['nifty'][0];first.open=24995 if bear else 25005
        first.high=max(first.high,first.open);first.low=min(first.low,first.open)
        indices={}
        for (sector,_),scale in zip(INDICES,[1,.5,.3,.2,.15,.12,.10,.08,.05],strict=True):
            indices[sector]=[Bar(timestamp=b.timestamp,**{f:100+(getattr(b,f)-first.open)*scale for f in ['open','high','low','close']}) for b in c['nifty']]
        c['sector_indices']=indices
    c,_,_,_,_,s,_,_=option_fixture(bear);s.engine=engine;s.sector_sync_enabled=True
    prepare(c);result=replay_day(c,START.date(),s)
    assert result['trades'][0]['symbol']=='INFY' and result['trades'][0]['entry_time'].endswith('09:30:01+05:30')
    assert result['trades'][0]['nifty_confirmation'].get('mode')!='forced_direction'
    ex,r,b,at,c,s=option_env(tmp_path,monkeypatch,'paper',bear);s.engine=engine;s.sector_sync_enabled=True;s.nifty_cost_sl_enabled=False
    r.update(engine=engine,settings=s.model_dump(mode='json'));prepare(c);indices=c.pop('sector_indices');calls=[]
    def market(*args):
        m=Market(c,lambda:at[0])
        m.sector_context=lambda ctx,k:(calls.append(k) or dict(ctx,sector_indices=indices))
        return m
    ex.market_factory=market
    if engine=='nifty50':b=Broker();ex.get_broker=lambda:b
    ex.step(r)
    assert len(calls)==1 and r['current']['symbol']=='INFY'
    assert r['current']['sector_sync']['selected_sector']==result['trades'][0]['sector_sync']['selected_sector']


@pytest.mark.parametrize('enabled',[False,True])
def test_api_settings_and_backtest_enrichment_respect_toggle(tmp_path,monkeypatch,enabled):
    from fastapi import FastAPI
    from fastapi.testclient import TestClient
    from threading import RLock
    import app.stock_api as module
    store=Store(tmp_path);c,u,s=fixture();settings_for(s,'nifty50',False);s.sector_sync_enabled=enabled
    store.put('stock_dataset','dataset',dict(universe=u,end=str(OPEN.date())))
    jobs=SimpleNamespace(start=lambda kind,fn:fn(lambda *a:None,lambda:False))
    app=FastAPI();sentinel=object();calls=[]
    module.register_stock_api(app,store,lambda:sentinel,jobs,None,lambda:None,RLock(),None)
    def enrich(self,d,b,cancel,progress):
        assert b is sentinel;calls.append(1);return dict(d,sector_indices='enriched')
    monkeypatch.setattr(StockData,'with_sector_indices',enrich)
    def replay(data,dataset,settings,*args):
        assert ('sector_indices' in dataset)==enabled
        return dict(metrics={'trades':0},trades=[],settings=settings.model_dump(mode='json'))
    monkeypatch.setattr(module,'run_stock_backtest',replay)
    with TestClient(app) as client:
        assert client.post('/api/stocks/settings',json=s.model_dump(mode='json')).status_code==200
        saved=store.get('stock_settings','nifty50')
        assert saved['sector_sync_enabled']==enabled and saved['sector_sync_min_match_pct']==60
        response=client.post('/api/stocks/backtests',json=dict(dataset_id='dataset',settings=s.model_dump(mode='json')))
        assert response.status_code==200,response.text
        assert len(calls)==int(enabled)
        csv=client.get('/api/stocks/backtests/'+response.json()['stock_backtest_id']+'/csv')
        assert 'sector_sync_match_pct' in csv.text
