from copy import deepcopy
from datetime import datetime

import pytest

from app.execution import Executor
from app.models import Settings, IST
from app.store import Store
from app.strategy import strikes


NOW=datetime(2026,10,26,9,25,10,tzinfo=IST)


class Broker:
    account='123'
    def __init__(self):
        self.inventory={str(i):0 for i in range(4)}; self.book={}; self.fills={}; self.sent=[]; self.cancelled=[]; self.uncertain=False
    def positions(self):
        return [dict(securityId=s,exchangeSegment='NSE_FNO',productType='INTRADAY',netQty=n) for s,n in self.inventory.items()]
    def orders(self): return list(self.book.values())
    def submit(self,intent):
        self.sent.append(deepcopy(intent)); oid=str(len(self.sent))
        self.book[oid]=dict(orderId=oid,correlationId=intent['correlation'],securityId=intent['security_id'],
            transactionType='BUY' if intent['delta']>0 else 'SELL',exchangeSegment='NSE_FNO',productType='INTRADAY',
            quantity=abs(intent['delta']),filledQty=0,orderStatus='PENDING',dhanClientId=self.account)
        self.fills[oid]=[]
        if self.uncertain: raise TimeoutError()
        return dict(orderId=oid,orderStatus='PENDING')
    def order(self,intent):
        return self.book[intent['order_id']] if intent.get('order_id') else next(o for o in self.book.values() if o['correlationId']==intent['correlation'])
    def trades(self,oid): return self.fills[oid]
    def cancel(self,oid): self.cancelled.append(oid)
    def add_fill(self,oid,qty,price,tid='T1'):
        o=self.book[oid]; self.inventory[o['securityId']]+=qty if o['transactionType']=='BUY' else -qty
        self.fills[oid].append(dict(**{k:o[k] for k in ['orderId','securityId','transactionType','exchangeSegment','productType','dhanClientId']},exchangeTradeId=tid,tradedQuantity=qty,tradedPrice=price))
        o['filledQty']+=qty
        if o['filledQty']==o['quantity']: o['orderStatus']='TRADED'


@pytest.fixture
def env(tmp_path):
    store=Store(tmp_path); broker=Broker(); executor=Executor(store,lambda:broker,lambda:NOW)
    settings=Settings(fee_per_order=0,turnover_cost_bps=0,slippage_points=0)
    legs=[dict(**l,security_id=str(i),expiry='2026-10-29',lot_size=50,tick_size=.05,qty=0) for i,l in enumerate(strikes(25000,'bullish',settings))]
    row=dict(id='session',mode='live',account=broker.account,date='2026-10-26',expiry='2026-10-29',settings=settings.model_dump(),
        bias='bullish',status='entering',legs=legs,quantity=50,pending=None,orders=[],cash=0.,fees=0.,credit_cash=2000,
        exit_requested=False,resume_requested=False,exit_reason=None,pnl=None)
    executor.save(row)
    quotes={l['security_id']:dict(ltp=20,bid=19,ask=21,time=NOW.isoformat(),received_at=NOW.isoformat()) for l in legs}
    executor.get_quotes=lambda *a:quotes
    return executor,broker,row,settings,quotes


def test_hedges_before_shorts(env):
    ex,b,r,s,q=env
    ex.step(r)
    assert b.sent[0]['security_id']=='0'
    b.add_fill('1',50,21); ex.step(r); ex.step(r)
    assert b.sent[1]['security_id']=='1'
    b.add_fill('2',50,21); ex.step(r)
    # Better short prices maintain positive entry credit.
    q['2'].update(bid=60,ask=61); q['3'].update(bid=60,ask=61)
    ex.step(r)
    assert b.sent[2]['security_id']=='2'


@pytest.mark.parametrize('kind',['PE','CE'])
def test_two_leg_execution_hedge_first_then_short_and_reverse_exit(env,kind):
    ex,b,r,s,q=env;s.strategy='credit_spread'
    r['settings']=s.model_dump();r['legs']=[l for l in r['legs'] if l['option_type']==kind]
    hedge,short=r['legs'];q[short['security_id']].update(bid=40,ask=41)
    ex.step(r)
    assert b.sent[0]['security_id']==hedge['security_id'] and b.sent[0]['delta']==50
    b.add_fill('1',50,21);ex.step(r);ex.step(r)
    assert b.sent[1]['security_id']==short['security_id'] and b.sent[1]['delta']==-50
    b.add_fill('2',50,40);ex.step(r)
    r.update(exit_requested=True,exit_reason='manual_exit')
    ex.step(r)
    assert b.sent[2]['security_id']==short['security_id'] and b.sent[2]['delta']==50
    b.add_fill('3',50,41);ex.step(r);ex.step(r)
    assert b.sent[3]['security_id']==hedge['security_id'] and b.sent[3]['delta']==-50
    b.add_fill('4',50,19);ex.step(r);ex.step(r)
    assert r['status']=='closed' and all(l['qty']==0 for l in r['legs'])


def test_delta_selection_is_journalled_before_paper_hedge_entry(env,monkeypatch):
    ex,b,r,s,q=env
    selected=[{k:v for k,v in l.items() if k!='qty'} for l in r['legs']]
    selected[2]['selected_delta']=-.3;selected[3]['selected_delta']=.15
    monkeypatch.setattr('app.execution.live_delta_legs',lambda *a:(selected,{'method':'dhan_live_chain'}))
    s.selection_mode='delta'
    r.update(mode='paper',status='armed',legs=[],settings=s.model_dump())
    q['13']=dict(ltp=25000,time=NOW.isoformat(),received_at=NOW.isoformat())
    q['2'].update(bid=40,ask=41);q['3'].update(bid=40,ask=41)
    ex.step(r)
    assert r['selection']['method']=='dhan_live_chain'
    assert r['legs'][0]['qty']==50
    assert all(l['qty']==0 for l in r['legs'][1:])
    assert ex.store.get('session','session')['legs'][2]['selected_delta']==-.3
    assert b.sent==[]


def test_delta_selection_failure_sends_no_orders(env,monkeypatch):
    from app.delta_selection import DeltaSelectionError
    ex,b,r,s,q=env;s.selection_mode='delta'
    r.update(status='armed',legs=[],settings=s.model_dump())
    q['13']=dict(ltp=25000,time=NOW.isoformat(),received_at=NOW.isoformat())
    def fail(*a): raise DeltaSelectionError('No valid delta')
    monkeypatch.setattr('app.execution.live_delta_legs',fail)
    with pytest.raises(DeltaSelectionError):ex.step(r)
    assert b.sent==[] and r['pending'] is None


def price_action_env(env,at):
    from test_price_action import pattern,previous,opening_history
    ex,b,r,s,q=env
    s.entry_confirmation='price_action';s.strategy='credit_spread'
    ex.clock=lambda:at[0]
    r.update(mode='paper',status='armed',legs=[],credit_cash=0,settings=s.model_dump(),previous=previous().model_dump(mode='json'))
    b.spot_history=lambda day:opening_history()+pattern()
    b.resolve=lambda legs,expiry:[{**l,'expiry':str(expiry),'security_id':str(i*2),'lot_size':50,'tick_size':.05} for i,l in enumerate(legs)]
    q['2'].update(bid=40,ask=41)
    q['13']=dict(ltp=25100,time=at[0].isoformat(),received_at=at[0].isoformat())
    for quote in q.values():quote.update(time=at[0].isoformat(),received_at=at[0].isoformat())
    return ex,b,r,s,q


def test_live_pattern_waits_for_close_then_enters_hedge_first(env):
    at=[NOW.replace(minute=29,second=59)]
    ex,b,r,s,q=price_action_env(env,at)
    ex.step(r)
    assert r['status']=='armed' and r['legs']==[] and b.sent==[]
    assert r['entry_confirmation']['stage']=='waiting_confirmation'
    at[0]=NOW.replace(minute=30,second=5)
    for quote in q.values():quote.update(time=at[0].isoformat(),received_at=at[0].isoformat())
    ex.step(r)
    assert r['entry_signal_time'][11:19]=='09:30:00'
    assert r['legs'][0]['side']==1 and r['legs'][0]['qty']==50
    assert r['legs'][1]['qty']==0
    assert r['status']=='entering'


def test_live_pattern_missing_candle_waits_without_orders(env):
    from test_price_action import pattern
    at=[NOW.replace(minute=30,second=5)]
    ex,b,r,s,q=price_action_env(env,at)
    rows=pattern();rows.pop(2);b.spot_history=lambda day:rows
    ex.step(r)
    assert r['status']=='armed' and r['legs']==[] and b.sent==[]
    assert 'Missing Nifty minute' in r['message']


def test_live_pattern_never_enters_old_confirmation(env):
    at=[NOW.replace(minute=32,second=0)]
    ex,b,r,s,q=price_action_env(env,at)
    ex.step(r)
    assert r['status']=='skipped' and b.sent==[] and r['legs']==[]


def test_live_no_pattern_at_squareoff_is_skipped(env):
    at=[NOW.replace(hour=15,minute=15,second=0)]
    ex,b,r,s,q=price_action_env(env,at)
    ex.step(r)
    assert r['status']=='skipped' and b.sent==[]


def test_short_without_filled_hedge_blocked(env):
    ex,b,r,s,q=env
    with pytest.raises(RuntimeError,match='hedge coverage'): ex.send(r,r['legs'][2],-50,'entry',b,q,s)
    assert not b.sent


def test_ack_is_not_fill_and_trades_deduplicated(env):
    ex,b,r,s,q=env
    ex.send(r,r['legs'][0],50,'entry',b,q,s)
    assert r['legs'][0]['qty']==0
    b.add_fill('1',20,21)
    ex.reconcile_order(r,b); first=r['cash']
    ex.reconcile_order(r,b)
    assert r['legs'][0]['qty']==20 and r['cash']==first


def test_intent_committed_before_network(env):
    ex,b,r,s,q=env
    original=b.submit
    def send(intent):
        assert ex.store.get('session','session')['pending']['correlation']==intent['correlation']
        return original(intent)
    b.submit=send
    ex.send(r,r['legs'][0],50,'entry',b,q,s)


def test_uncertain_submission_is_not_resent(env):
    ex,b,r,s,q=env; b.uncertain=True
    ex.send(r,r['legs'][0],50,'entry',b,q,s)
    assert r['pending']['state']=='UNCERTAIN'
    ex.step(r); ex.step(r)
    assert len(b.sent)==1 and r['pending']['order_id']=='1'


def test_partial_terminal_entry_unwinds_actual_quantity(env):
    ex,b,r,s,q=env
    ex.send(r,r['legs'][0],50,'entry',b,q,s)
    b.add_fill('1',20,21); b.book['1']['orderStatus']='CANCELLED'
    ex.step(r)
    assert r['exit_requested'] and r['legs'][0]['qty']==20
    ex.step(r)
    assert b.sent[-1]['delta']==-20 and b.sent[-1]['purpose']=='exit'


def test_exit_shorts_before_hedges(env):
    ex,b,r,s,q=env
    for l in r['legs']: l['qty']=l['side']*50; b.inventory[l['security_id']]=l['qty']
    r.update(status='open',exit_requested=True,exit_reason='manual_exit')
    ex.step(r)
    assert b.sent[-1]['security_id']=='2' and b.sent[-1]['delta']==50


def test_rejected_exit_does_not_loop(env):
    ex,b,r,s,q=env
    r['legs'][0]['qty']=50; b.inventory['0']=50
    r.update(status='exiting',exit_requested=True)
    ex.step(r); b.book['1']['orderStatus']='REJECTED'; ex.step(r)
    assert r['status']=='recovery' and not r['exit_requested']
    ex.step(r); ex.step(r)
    assert len(b.sent)==1


def test_position_mismatch_blocks_submission(env):
    ex,b,r,s,q=env; b.inventory['0']=1
    with pytest.raises(RuntimeError,match='mismatch'): ex.send(r,r['legs'][0],50,'entry',b,q,s)
    assert not b.sent


def test_wrong_trade_identity_never_changes_cash(env):
    ex,b,r,s,q=env
    ex.send(r,r['legs'][0],50,'entry',b,q,s); b.add_fill('1',20,21)
    b.fills['1'][0]['securityId']='wrong'
    with pytest.raises(RuntimeError,match='identity'): ex.reconcile_order(r,b)
    assert r['cash']==0


def test_paper_never_calls_order_api(env):
    ex,b,r,s,q=env; r['mode']='paper'
    ex.send(r,r['legs'][0],50,'entry',b,q,s)
    assert not b.sent and r['legs'][0]['qty']==50 and r['pending'] is None


def test_restart_paper_pending_never_queries_broker(env):
    ex,b,r,s,q=env; r['mode']='paper'; r['pending']={'state':'SUBMITTING'}
    b.order=lambda _:pytest.fail('Paper recovery must not query real order')
    ex.step(r)
    assert r['pending'] is None and r['status']=='recovery'


def test_exit_command_survives_worker_roundtrip(env):
    ex,b,r,s,q=env
    original=b.positions
    def positions(): ex.command('session','exit'); return original()
    b.positions=positions
    ex.send(r,r['legs'][0],50,'entry',b,q,s)
    assert not b.sent and r['exit_requested']


def test_stale_quote_blocks_new_order(env):
    ex,b,r,s,q=env; q['0']['received_at']='2026-10-26T09:00:00+05:30'
    ex.send(r,r['legs'][0],50,'entry',b,q,s)
    assert not b.sent


def test_timeout_cancel_is_bounded(env):
    ex,b,r,s,q=env
    ex.send(r,r['legs'][0],50,'entry',b,q,s)
    for seconds in (20,30,40,50,60):
        ex.clock=lambda seconds=seconds:NOW.replace(minute=26,second=seconds%60)
        ex.step(r)
    assert len(b.cancelled)<=3 and len(b.sent)==1


def test_process_ownership(env):
    ex,_,_,_,_=env; ex.store.acquire()
    other=Store(ex.store.root)
    with pytest.raises(RuntimeError,match='Another'): other.acquire()
    ex.store.release(); other.acquire(); other.release()


def test_live_complete_pattern_without_opening_sweep_sends_no_orders(env):
    from test_price_action import bars,pattern,START
    at=[NOW.replace(minute=30,second=0)]
    ex,b,r,s,q=price_action_env(env,at)
    b.spot_history=lambda day:bars([(25000,26000,24000,25000)]*10,start=START.replace(minute=15))+pattern()
    ex.step(r)
    assert r['status']=='armed' and r['legs']==[] and b.sent==[]
    assert r['entry_confirmation']['stage']=='waiting_sweep'


@pytest.mark.parametrize('mode',['paper','live'])
def test_price_action_orders_wait_until_one_second_after_close(env,mode):
    at=[NOW.replace(minute=30,second=0,microsecond=0)]
    ex,b,r,s,q=price_action_env(env,at)
    # Resolve contracts and prepare while waiting; no order may be sent at :00.
    ex.step(r)
    assert not b.sent and not r['orders'] and all(l['qty']==0 for l in r['legs'])
    assert r['entry_not_before'][11:19]=='09:30:01'
    r['mode']=mode
    at[0]=at[0].replace(microsecond=999999)
    ex.step(r)
    assert not b.sent and not r['orders']
    at[0]=at[0].replace(second=1,microsecond=0)
    ex.step(r)
    if mode=='paper':
        assert r['orders'][0]['created_at'][11:19]=='09:30:01'
        assert r['legs'][0]['qty']==50 and r['legs'][1]['qty']==0
    else:
        assert b.sent[0]['created_at'][11:19]=='09:30:01'
        assert b.sent[0]['delta']==50


def test_price_action_poll_at_boundary_does_not_wait_five_seconds(env):
    at=[NOW.replace(minute=29,second=59)]
    ex,b,r,s,q=price_action_env(env,at)
    ex.step(r)
    at[0]=NOW.replace(minute=30,second=0)
    ex.step(r)
    assert r['entry_signal_time'][11:19]=='09:30:00'
    assert not r['orders']
    at[0]=NOW.replace(minute=30,second=1)
    ex.step(r)
    assert r['orders'][0]['created_at'][11:19]=='09:30:01'
