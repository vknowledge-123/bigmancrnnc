from datetime import timedelta

import pytest

from app.price_action import MissingPatternData
from app.sector_indices import resolve_indices
from app.stock_backtest import replay_day
from app.stock_models import StockSettings
from app.stock_options import select_atm
from app.stock_sectors import ADDITIONS, sector_policy, sectors_for
from app.stock_strategy import ranking_with_sync
from test_nifty50 import fixture
from test_sector_sync import (CPSE, FMCG, HEALTH, METAL, OIL, OPEN, TELECOM,
                              attach, master_rows)
from test_stock_forced_entry import settings_for
from test_stock_options import contracts, option_env, option_fixture
from test_stocks import START, Broker

KNOWN=OPEN+timedelta(minutes=15)


def test_index_snapshot_and_exact_names():
    policy=sector_policy()
    symbols={row['name']:set(row['symbols']) for row in policy['sectors']}
    assert len(symbols)==9 and policy['eligible_count']==40
    assert len(set().union(*symbols.values()))==40
    assert [len(v.split()) for v in ADDITIONS.values()]==[15,20,20,15,11]
    assert symbols[FMCG]=={'ITC','NESTLEIND','HINDUNILVR','TATACONSUM'}
    assert symbols[HEALTH]=={'SUNPHARMA','APOLLOHOSP','MAXHEALTH','CIPLA','DRREDDY'}
    assert symbols[METAL]=={'HINDALCO','TATASTEEL','ADANIENT','JSWSTEEL'}
    assert symbols[CPSE]=={'BEL','COALINDIA','NTPC','POWERGRID','ONGC'}
    assert not symbols[TELECOM] and not sectors_for('COFORGE')
    assert sectors_for('ONGC')==[OIL,CPSE]
    rows=master_rows()
    rows[5]['SYMBOL_NAME']='Nifty MS IT Telcm'
    assert resolve_indices(rows)[TELECOM]['security_id']=='821'
    rows[5]['SECURITY_ID']=rows[4]['SECURITY_ID']
    with pytest.raises(ValueError,match='Duplicate'):resolve_indices(rows)


def prefer(c,bear,sector,symbol):
    attach(c,bear)
    # The most favourable index has no members in this Nifty 50 snapshot.
    for name,scale in [(TELECOM,3),(sector,2)]:
        c['sector_indices'][name]=[b.model_copy(update={
            k:100+(getattr(b,k)-100)*scale for k in ('open','high','low','close')
        }) for b in c['nifty']]
    c['stocks'][symbol],c['stocks']['INFY']=c['stocks']['INFY'],c['stocks'][symbol]


@pytest.mark.parametrize('bear',[False,True])
@pytest.mark.parametrize('sector,symbol',[(FMCG,'ITC'),(HEALTH,'MAXHEALTH'),(METAL,'HINDALCO'),
                                          (CPSE,'ONGC'),(OIL,'ONGC')])
def test_preference_falls_through_empty_sector_and_shared_stock_once(bear,sector,symbol):
    c,_,s=fixture(bear)
    s.sector_sync_enabled=True
    prefer(c,bear,sector,symbol)
    selected,ranking,audit=ranking_with_sync(c,KNOWN,'bearish' if bear else 'bullish',s)
    assert len(ranking)==len({row['symbol'] for row in ranking})==50
    assert selected['symbol']==symbol and selected['sector']==sector==audit['selected_sector']
    assert len(audit['sectors'])==9
    telecom=next(row for row in audit['sectors'] if row['sector']==TELECOM)
    assert telecom['priority']==1 and telecom['eligible_stock_count']==0 and not telecom['selected']
    assert all(row['matched_candles']==15 for row in audit['sectors'])
    assert selected['sector_sync_return_pct']==next(row['return_pct'] for row in audit['sectors'] if row['selected'])


def test_new_data_required_only_for_new_synchronized_sessions():
    c,_,s=fixture()
    attach(c)
    c['sector_indices'][METAL].pop(1)
    assert ranking_with_sync(c,KNOWN,'bullish',s)[0]
    s.sector_sync_enabled=True
    with pytest.raises(MissingPatternData,match='NIFTY METAL'):
        ranking_with_sync(c,KNOWN,'bullish',s)
    original=s.model_dump(exclude={'sector_membership_version'})
    old=StockSettings.from_snapshot(original)
    assert old.sector_membership_version==1
    assert len(ranking_with_sync(c,KNOWN,'bullish',old)[2]['sectors'])==4


@pytest.mark.parametrize('mode',['paper','live'])
@pytest.mark.parametrize('engine',['nifty50','stock_options'])
@pytest.mark.parametrize('bear',[False,True])
def test_cpse_ongc_replay_and_simulated_execution_agree(tmp_path,monkeypatch,mode,engine,bear):
    c,_,_,_,_,s,rows,_=option_fixture(bear)
    settings_for(s,engine,bear)
    s.sector_sync_enabled=True
    prefer(c,bear,CPSE,'ONGC')
    sid=next(row['security_id'] for row in c['members'] if row['symbol']=='ONGC')
    options=[dict(item,symbol='ONGC',underlying_security_id=sid) for item in contracts()]
    c['option_provider']=lambda selected,spot,at,bias:(select_atm(options,selected,spot,at.date(),bias),rows)
    replay=replay_day(c,START.date(),s)['trades'][0]
    ex,r,b,at,ctx,_=option_env(tmp_path,monkeypatch,mode,bear)
    prefer(ctx,bear,CPSE,'ONGC')
    if engine=='nifty50':
        b=Broker()
        ex.get_broker=lambda:b
    else:
        monkeypatch.setattr('app.stock_option_execution.option_master',lambda _:options)
    s.live_direction=s.backtest_direction
    s.backtest_direction='auto'
    r.update(engine=engine,settings=s.model_dump(mode='json'),manual_signal_time=KNOWN.isoformat())
    ex.step(r)
    assert r['current']['symbol']==replay['symbol']=='ONGC'
    assert r['current']['sector']==replay['sector']==CPSE
    assert r['current']['sector_sync']==replay['sector_sync']
    if engine=='stock_options':
        assert r['current']['option_type']==replay['option_type']==('PE' if bear else 'CE')
    assert len(b.sent)==int(mode=='live')
    ex.shutdown()
