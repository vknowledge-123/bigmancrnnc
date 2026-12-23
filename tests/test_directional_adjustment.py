from datetime import datetime,date,timedelta
from copy import deepcopy
import pytest
from app.models import Bar,OptionBar,Dataset,Settings,BacktestRequest,IST,FixedHistoryRequest
from app.nifty_bias import breakouts,first_entry
from app.backtest import run_backtest
from app.history import download_fixed_history
from app.execution import Executor
from app.store import Store
from app.strategy import strikes
from app.dhan import BrokerError


DAY=date(2026,11,26)


def fixture(bear=True):
    start=datetime(2026,11,26,9,15,tzinfo=IST);spot=[];options=[]
    for i in range(66):
        stamp=start+timedelta(minutes=i);o=25000 if i<=60 else 25020
        h,l,c=(25010,24990,25000) if i<60 else (25025,24999,25020)
        if not bear:o,h,l,c=50000-o,50000-l,50000-h,50000-c
        spot.append(Bar(timestamp=stamp,open=o,high=h,low=l,close=c))
        for strike,kind,premium in [(25150,'CE',30),(25250,'CE',10),(24850,'PE',30),(24750,'PE',10)]:
            options.append(OptionBar(timestamp=stamp,expiry=date(2026,12,1),strike=strike,option_type=kind,lot_size=65,open=premium,high=premium,low=premium,close=premium))
    daily=[Bar(timestamp=datetime(2026,11,d,tzinfo=IST),open=25100 if bear else 24900,high=25200,low=24800,close=24900 if bear else 25100) for d in (24,25)]
    s=Settings(bias_rule_version=2,directional_adjustment=True,strategy='credit_spread',exit_time='10:20',slippage_points=0,fee_per_order=0,turnover_cost_bps=0)
    ds=Dataset(name='Adjustment fixture',daily=daily,spot=spot,options=options)
    req=BacktestRequest(dataset_id='test',start_date=DAY,end_date=DAY,settings=s)
    return ds,req


@pytest.mark.parametrize('bear',[True,False])
def test_closed_minute_breakout_uses_prior_extreme_and_mirrors(bear):
    ds,req=fixture(bear);at=datetime(2026,11,26,10,16,tzinfo=IST)
    assert breakouts(ds.spot,DAY,at-timedelta(seconds=1))==[]
    events=breakouts(ds.spot,DAY,at)
    assert len(events)==1 and events[0]['bias']==('bullish' if bear else 'bearish')
    assert events[0]['day_high']==25010 and events[0]['day_low']==24990
    # Wick beyond the high/low with a close inside the prior range is not a signal.
    ds.spot[60].close=25000
    assert breakouts(ds.spot,DAY,at)==[]


@pytest.mark.parametrize('bear',[True,False])
def test_adjustment_keeps_original_and_combines_all_legs(bear):
    ds,req=fixture(bear);r=run_backtest(ds,req);day=r['days'][0]
    assert r['metrics']['incomplete']==0 and day['status']=='closed'
    assert len(day['baskets'])==2 and len(day['legs'])==4
    assert day['baskets'][0]['bias']!=day['baskets'][1]['bias']
    assert day['baskets'][0]['exit_time']==day['baskets'][1]['exit_time']
    assert day['baskets'][1]['entry_time'][11:19]=='10:16:01'
    assert sum(b['pnl'] for b in day['baskets'])==day['pnl']
    assert day['intraday_curve'][0]['baskets']==1 and day['intraday_curve'][-1]['baskets']==2
    assert len(day['adjustments'])==1


def test_missing_adjustment_contract_excludes_whole_session():
    ds,req=fixture();ds.options=[b for b in ds.options if b.option_type!='PE']
    r=run_backtest(ds,req)
    assert r['metrics']['incomplete']==1 and r['metrics']['net_pnl']==0
    assert 'adjustment' in r['days'][0]['reason']


def test_exit_signal_prevents_later_adjustment():
    ds,req=fixture();req.settings.fee_per_order=100;req.settings.max_daily_loss=100
    r=run_backtest(ds,req);d=r['days'][0]
    assert d['reason']=='daily_loss' and len(d['baskets'])==1 and not d['adjustments']


def test_direct_download_includes_adjustment_contracts():
    ds,req=fixture();seen=[]
    class Broker:
        def daily(self,*a):return ds.daily
        def spot_history(self,*a):return ds.spot
        def resolve(self,legs,expiry):
            return [dict(l,expiry=str(expiry),security_id=str(l['strike'])+l['option_type'],lot_size=65) for l in legs]
        def option_history(self,day,c):
            seen.append(c)
            return [Bar(**{k:v for k,v in b.model_dump().items() if k not in ('strike','option_type','expiry','lot_size')}) for b in ds.options if b.strike==c['strike'] and b.option_type==c['option_type']]
    downloaded=download_fixed_history(Broker(),FixedHistoryRequest(session_date=DAY,expiry_date='2026-12-01',historical_lot_size=65,settings=req.settings))
    assert len(seen)==4 and run_backtest(downloaded,req)['metrics']['incomplete']==0


def paper_env(tmp_path,bear=True):
    ds,req=fixture(bear);s=req.settings;now=[datetime(2026,11,26,9,25,1,tzinfo=IST)];store=Store(tmp_path)
    class Broker:
        account='test'
        def daily(self,*a):return ds.daily
        def spot_history(self,*a):return ds.spot
        def expiries(self):return ['2026-12-01']
        def resolve(self,legs,expiry):return [dict(l,security_id=str(l['strike'])+l['option_type'],expiry=str(expiry),lot_size=65,tick_size=.05) for l in legs]
    b=Broker();ex=Executor(store,lambda:b,lambda:now[0])
    def quotes(*a):
        out={str(r.strike)+r.option_type:dict(ltp=r.close,bid=r.close,ask=r.close,time=now[0].isoformat(),received_at=now[0].isoformat()) for r in ds.options}
        out['13']=dict(ltp=25020 if bear else 24980,time=now[0].isoformat(),received_at=now[0].isoformat())
        if now[0].hour==9:out['13']['ltp']=25000
        return out
    ex.get_quotes=quotes
    from app.models import StartRequest
    r=ex.arm(StartRequest(mode='paper',expiry=date(2026,12,1),settings=s))
    for _ in range(4):ex.step(r)
    assert r['status']=='open'
    return ex,b,r,s,now


@pytest.mark.parametrize('bear',[True,False])
def test_paper_adjustment_hedge_first_once_and_group_manual_exit(tmp_path,bear):
    ex,b,r,s,now=paper_env(tmp_path,bear);original=deepcopy(r['legs'])
    now[0]=now[0].replace(hour=10,minute=16,second=0);ex.step(r)
    child=ex.store.get('session',r['hedge_id']);ex.step(child)
    assert all(l['qty']==0 for l in child['legs'])  # not before :01
    now[0]+=timedelta(seconds=1);ex.step(child)
    assert child['legs'][0]['side']==1 and child['legs'][0]['qty']==65
    assert child['legs'][1]['qty']==0
    ex.step(child);ex.step(child)
    assert child['status']=='open' and r['legs']==original
    ex.step(r);assert len(ex.store.list('session'))==2
    ex.command(r['id'],'exit')
    for _ in range(8):
        for row in ex.active():ex.step(row)
    rows=ex.store.list('session')
    assert all(row['status']=='closed' and all(l['qty']==0 for l in row['legs']) for row in rows)


def test_shared_contract_reconciliation_uses_net_owned_quantity(tmp_path):
    ex,b,r,s,now=paper_env(tmp_path);leg=r['legs'][0]
    child=deepcopy(r);child.update(id='child',parent_id=r['id']);child['legs']=[dict(leg,qty=-20)]
    ex.save(child)
    b.positions=lambda:[dict(securityId=l['security_id'],exchangeSegment='NSE_FNO',productType='INTRADAY',netQty=l['qty']-(20 if l is leg else 0)) for l in r['legs']]
    b.orders=lambda:[]
    ex.reconcile_positions(r,b)
    child['legs'][0]['qty']=-19;ex.save(child)
    with pytest.raises(BrokerError,match='Position mismatch'):ex.reconcile_positions(r,b)


def test_mixed_first_signal_and_no_future_direction_leak(monkeypatch):
    ds,req=fixture();ds.daily[0].open=24900;ds.daily[0].close=25100  # latest red touches previous green low
    req.settings.entry_confirmation='price_action'
    at=datetime(2026,11,26,9,35,tzinfo=IST)
    def signals(spot,prev,day,s,end,cursor,bias_override=None,round_entry=False):
        assert not round_entry
        when=at if bias_override=='bullish' else at+timedelta(minutes=2)
        return (when,dict(mode='price_action',stage='confirmed')) if when<=end else (None,dict(stage='waiting'))
    monkeypatch.setattr('app.nifty_bias.entry_signal',signals)
    # Equal lows keep the bearish bias, so the earlier long cannot enter.
    when,a=first_entry(ds.spot,ds.daily,DAY,req.settings)
    assert when==at+timedelta(minutes=2) and a['bias']=='bearish' and a['daily_bias']['bias']=='bearish'
    ds.daily[1].low=ds.daily[0].low-0.05
    when,a=first_entry(ds.spot,ds.daily,DAY,req.settings)
    assert when==at and a['bias']=='bullish' and a['daily_bias']['bias']=='mixed'
    ds.spot[60].close=24980;ds.spot[60].low=24970
    assert first_entry(ds.spot,ds.daily,DAY,req.settings)[0]==at
    ds.spot=[b for b in ds.spot if b.timestamp<at]
    assert first_entry(ds.spot,ds.daily,DAY,req.settings)[0]==at  # No dependence on bars after entry.


def test_live_adjustment_uncertain_submission_never_duplicates(tmp_path):
    from test_execution import Broker
    ex,source,r,s,now=paper_env(tmp_path)
    b=Broker();b.account='test';b.spot_history=source.spot_history
    b.margin=lambda *a:dict(required=100,available=100000)
    b.inventory={l['security_id']:l['qty'] for l in r['legs']}
    def resolve(*args):
        legs=source.resolve(*args)
        for leg in legs:b.inventory.setdefault(leg['security_id'],0)
        return legs
    b.resolve=resolve;ex.get_broker=lambda:b;r['mode']='live';ex.save(r)
    now[0]=now[0].replace(hour=10,minute=16,second=1);ex.step(r)
    child=ex.store.get('session',r['hedge_id']);b.uncertain=True;ex.step(child)
    assert len(b.sent)==1 and child['pending']['state']=='UNCERTAIN'
    ex.step(r);ex.step(r)
    assert len(b.sent)==1 and not r['exit_requested']
    b.add_fill('1',65,10);ex.step(r)
    child=ex.store.get('session',r['hedge_id']);b.uncertain=False;ex.step(child)
    assert len(b.sent)==2 and b.sent[0]['delta']==65 and b.sent[1]['delta']==-65
    b.add_fill('2',65,30);ex.step(child);ex.step(child)
    assert child['status']=='open'
    ex.reconcile_positions(r,b)


def test_post_breakout_new_entries_follow_latest_direction():
    ds,req=fixture();req.settings.entry_time='10:16'
    signal,audit=first_entry(ds.spot,ds.daily,DAY,req.settings)
    assert signal.hour==10 and signal.minute==16 and audit['bias']=='bullish'
    assert audit['daily_bias']['bias']=='bearish'


@pytest.mark.parametrize('difference,expected',[(0,'bullish'),(0.05,'mixed')])
def test_stock_red_then_green_replay_and_paper_select_same_direction(tmp_path,difference,expected):
    from test_stocks import live_env,START
    from app.stock_backtest import replay_day
    ex,r,b,at,context,s=live_env(tmp_path)
    prev=context['previous_nifty'];older=prev.model_copy(update={'timestamp':prev.timestamp-timedelta(days=1),'open':prev.close,'close':prev.open,'low':prev.low+difference})
    context['nifty_daily']=[older,prev];s.nifty.bias_rule_version=2;r['settings']=s.model_dump(mode='json')
    replay=replay_day(context,START.date(),s)
    assert replay['daily_bias']['bias']==expected and replay['trades'][0]['bias']=='bullish'
    at[0]+=timedelta(seconds=1);ex.step(r)
    assert r['daily_bias']['bias']==expected and r['bias']=='bullish' and r['current']['side']==1
