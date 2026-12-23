"""Single-position stock executor. Broker fills, never acknowledgements, own inventory."""
import math
import time as timer
from . import realtime
import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime,time,timedelta
from uuid import uuid4
from .models import IST,Bar,now_ist
from .stock_models import StockSettings
from .stock_data import members,validate_engine_universe
from .stock_market import StockMarket
from .stock_strategy import ranking_with_sync,entry_confirmation,risk_plan,protection_levels,rounded,cost,fill,next_full_candle,holding_deadline
from .price_action import entry_signal,MissingPatternData,shortcut_rejection
from .opening_stock_signals import gap_rejection,is_gap_retracement
from .dhan import BrokerError,MarketRateLimit,quote_fresh,limit_price
from .nifty_bias import first_entry,index_bias,breakouts,direction_at
from .strategy import bias_from
from .nifty_futures import daily_series
from .stock_sectors import sector_policy
from .stock_forced_entry import signal as forced_signal,bias_info as forced_bias
from .stock_nifty_stop import live_reference,live_trigger
from .stock_reentry import window as reentry_window, confirmation as reentry_confirmation, bracket_exit_reason

TERMINAL={'TRADED','CANCELLED','REJECTED','EXPIRED','CLOSED'}
FLAT={'closed','skipped'}


def session_settings(r):
    if r.get('engine')=='nifty_buy':
        from .nifty_buy import BuySettings
        # Do not add new exits to sessions armed with the original fixed stop.
        return BuySettings.model_validate({'cost_trigger_points':0,'trail_trigger_points':0,
            'index_rules_version':0,'sizing_mode':'manual',**r['settings']})
    return StockSettings.from_snapshot(r['settings'])


class StockExecutor:
    def __init__(self,store,broker,clock=now_ist,market_factory=StockMarket):
        self.store=store;self.get_broker=broker;self.clock=clock;self.market_factory=market_factory
        self.markets={};self.stop=threading.Event();self.thread=None;self.lock=threading.RLock()
        self.virtual_reads=ThreadPoolExecutor(max_workers=1,thread_name_prefix='virtual-premium')
        self.virtual_quotes={}
        self.scan_cache={}
        self.wake=threading.Event()
        self.account_reads=ThreadPoolExecutor(max_workers=3,thread_name_prefix='entry-read')
        self.prepared=None
        self.last_option_sync=None
        self.preview=None
        self.preview_minute=None

    def active(self):return [r for r in self.store.list('stock_session') if r['status'] not in FLAT]
    def save(self,r,event=None):
        detail={'event':event} if event else None
        if event=='stock_rate_limit':
            detail['message']=r['last_data_error']
        elif event in ('stock_recovery_required','closed'):
            detail['message']=r.get('message','')
        self.store.put('stock_session',r['id'],r,detail)

    def launch(self):
        for r in self.active():r.update(status='recovery',message='Restarted: reconcile and resume or exit explicitly');self.save(r)
        self.thread=threading.Thread(target=self.run,daemon=True,name='stock-executor');self.thread.start()

    def arm(self,req):
        now=self.clock()
        if now.weekday()>4 or now.time()>=time.fromisoformat(req.settings.nifty.exit_time):raise ValueError('Arm on a trading weekday before square-off')
        if req.mode=='live' and req.live_confirmation!='LIVE':raise ValueError('Type LIVE to arm real stock orders')
        if req.settings.engine=='nifty_buy':
            universe=None
        else:
            universe=self.store.get('stock_universe',req.universe_id)
            if not universe:raise ValueError('Universe not found')
            validate_engine_universe(universe,req.settings.engine)
            members(universe)
        with self.lock:
            if self.active() or any(r['status'] not in FLAT for r in self.store.list('session')):raise ValueError('Exit/reconcile the active engine session first')
            today=[r for r in self.store.list('stock_session') if r['date']==str(now.date()) and r['mode']==req.mode]
            # A paper startup with no exposure or fills has used no daily risk.
            # Never reset a live session or a paper session that traded.
            if any(req.mode!='paper' or r['status'] not in FLAT or r.get('current') is not None
                   or r.get('trades')!=[] or r.get('realized')!=0 or r.get('pnl')!=0 for r in today):
                raise ValueError('Use the existing daily stock session; daily limits cannot be reset by rearming')
            r=dict(id=uuid4().hex,engine=req.settings.engine,mode=req.mode,date=str(now.date()),account=self.get_broker().account,
                universe_id=req.universe_id,universe=universe,settings=req.settings.model_dump(mode='json'),status='warming',
                sector_policy=sector_policy(req.settings.sector_membership_version) if req.settings.sector_filter_version or req.settings.sector_sync_enabled else None,
                message='Preparing market data',scan_start=datetime.combine(now.date(),time.fromisoformat(req.settings.nifty.entry_time),IST).isoformat(),
                trades=[],attempts=[],realized=0.,pnl=0.,current=None,exit_requested=False,created_at=now.isoformat())
            if req.settings.live_direction!='auto':
                r['manual_signal_time']=max(now.replace(second=0,microsecond=0),datetime.combine(now.date(),time(9,16),IST)).isoformat()
            self.save(r,'armed');self.wake.set();return r

    def command(self,key,action):
        if action not in ('exit','resume'):raise ValueError('Use exit or resume')
        r=self.store.get('stock_session',key)
        if not r:raise ValueError('Stock session not found')
        self.store.queue_command('stock_command',key,dict(id=uuid4().hex,action=action));self.wake.set();return dict(ok=True)

    def consume(self,r):
        command=self.store.get('stock_command',r['id'])
        if command and command['id']!=r.get('last_command'):
            r['last_command']=command['id']
            if command['action']=='exit':r['exit_requested']=True
            elif r['status']=='recovery':
                self.last_option_sync=None
                self.prepared=None
                r['status']='open' if r.get('current') else 'warming'
                if not r.get('current'):
                    market=self.markets.pop(r['id'],None)
                    if market:market.close()

    def reset(self,r,reason,at=None):
        if r.get('setup') and not r['trades']:
            # Preserve other setups that started while this attempt was pending.
            # No signal at or before the rejection minute may be backfilled.
            r['resume_after']=(at or self.clock()).replace(second=0,microsecond=0).isoformat()
        if r.get('setup',{}).get('reentry'):r['reentry_scan_start']=next_full_candle(at or self.clock()).isoformat()
        if r.get('setup'):r['setup']['reason']=reason;r['attempts'].append(r.pop('setup'))
        r.pop('stock_signal',None);r.pop('stock_confirmation',None)
        s=session_settings(r)
        if s.live_direction!='auto' and not r['trades']:r['manual_entry_consumed']=True
        r.update(status='watching',message=reason,scan_start=next_full_candle(at or self.clock(),s.nifty.pa_timeframe_minutes).isoformat())

    def preview_account(self,b,r,now):
        # Live-only, advisory and kept out of the journal. Stay away from
        # minute boundaries. Entry validation always requests its own snapshot.
        if (r['mode']!='live' or r.get('setup') or not hasattr(type(b),'prepare_account')
                or not 10<=now.second<45 or now.time()<time(9,15)):return
        key=(r['id'],now.replace(second=0,microsecond=0))
        if key==self.preview_minute or (self.preview and not self.preview.done()):return
        self.preview_minute=key
        def fetch():
            try:
                funds,positions,orders=[b.call('GET',path,group='account') for path in ('/fundlimit','/positions','/orders')]
                if not isinstance(funds,dict) or not isinstance(positions,list) or not isinstance(orders,list):return
                stream=getattr(b,'stream',None)
                estimates={}
                if stream:
                    with stream.lock:
                        for contract in stream.index_options:
                            q=stream.latest.get((2,contract['security_id']))
                            if quote_fresh(q,self.clock(),3):
                                estimates[contract['security_id']]=round(q['ask']*contract['lot_size'],2)
                self.store.monitor.account_at=self.clock().isoformat()
                return dict(funds=funds,positions=positions,orders=orders,indicative_debit=estimates)
            except (BrokerError,ValueError):
                return None
        self.preview=self.virtual_reads.submit(fetch)

    def prepare(self,b,r,known):
        if r['mode']!='live' or not hasattr(type(b),'prepare_account'):return
        key=(b,r['id'],known)
        if not self.prepared or self.prepared[0]!=key or timer.monotonic()-self.prepared[1]>1.5:
            self.prepared=key,timer.monotonic(),b.prepare_account(self.account_reads)

    def checks(self,b,r,known,sid,side,qty,price,segment,description):
        # Preload only after this signal, never reuse a result across orders.
        with self.store.monitor.measure('checks'):
            self.prepare(b,r,known)
            prepared,self.prepared=self.prepared,None
            funds=positions=orders=None
            if prepared:
                funds,positions,orders=[f.result() for f in prepared[2]]
                if not isinstance(positions,list) or not isinstance(orders,list) or not isinstance(funds,dict):
                    raise BrokerError('Invalid account snapshot')
            if self._position(b,sid,segment,positions):
                raise BrokerError('Existing intraday position in '+description)
            if orders is None:orders=b.orders()
            if any(str(o.get('securityId'))==sid and o.get('exchangeSegment')==segment and
                   o.get('orderStatus') not in TERMINAL for o in orders):
                raise BrokerError('Existing pending order in '+description)
            if prepared:
                b.stock_margin(sid,side,qty,price,segment,funds=funds)
                if timer.monotonic()-prepared[1]>2:
                    raise MissingPatternData('Account checks expired, refreshing before entry')
            elif segment=='NSE_EQ':b.stock_margin(sid,side,qty,price)
            else:b.stock_margin(sid,side,qty,price,segment)

    def submitted(self,t):
        now=self.clock()
        t['order_sent_at']=now.isoformat()
        self.store.monitor.record('submit',(now-datetime.fromisoformat(t['entry_not_before'])).total_seconds()*1000)

    def filled(self,t,price):
        if 'order_sent_at' not in t:return
        self.store.monitor.record('paper_fill' if t.get('simulated') else 'fill',(self.clock()-datetime.fromisoformat(t['order_sent_at'])).total_seconds()*1000)
        self.store.monitor.record('slippage',(price-t['decision_price'])*t['side'])

    def _position(self,b,sid,segment='NSE_EQ',positions=None):
        total=0
        for p in b.positions() if positions is None else positions:
            if str(p.get('securityId'))!=sid or p.get('exchangeSegment')!=segment or p.get('productType')!='INTRADAY':
                continue
            try:
                qty=float(p['netQty'])
            except (KeyError,TypeError,ValueError,OverflowError):
                raise BrokerError('Invalid broker position quantity') from None
            if not qty.is_integer():raise BrokerError('Invalid broker position quantity')
            total+=int(qty)
        return total

    def session_broker(self,r):
        broker=self.get_broker()
        if broker.account!=r['account']:
            raise BrokerError('Saved session belongs to another Dhan account')
        if hasattr(broker,'start_stream'):
            stream=broker.start_stream(self.clock().date())
            if stream:
                t=r.get('current')
                focus=set()
                if t:
                    focus.add((2 if t.get('instrument') in ('OPTIDX','OPTSTK') else 1,str(t['security_id'])))
                    if t.get('instrument')=='OPTSTK':focus.add((1,str(t['underlying_security_id'])))
                stream.focus=focus
                stream.subscribe(focus)
        return broker

    def _sync(self,r,b,s):
        t=r['current'];segment=t.get('exchange_segment','NSE_EQ');orders=b.orders();book=orders if t.get('instrument') in ('OPTSTK','OPTIDX') else b.super_orders()
        matches=[o for o in book if o.get('correlationId')==t['correlation'] or (t.get('order_id') and str(o.get('orderId'))==t['order_id'])]
        if len(matches)!=1:raise BrokerError('Entry order identity unresolved; do not resubmit. Reconcile in Dhan.')
        parent=matches[0]
        for k,v in [('securityId',t['security_id']),('exchangeSegment',segment),('productType','INTRADAY'),('transactionType','BUY' if t['side']==1 else 'SELL')]:
            if str(parent.get(k))!=v:raise BrokerError('Entry order identity mismatch')
        if parent.get('dhanClientId') and str(parent['dhanClientId'])!=r['account']:raise BrokerError('Entry order account mismatch')
        t['order_id']=str(parent['orderId']);t['broker_status']=parent['orderStatus'];t['bracket']=parent.get('legDetails') or []
        owned={t['order_id']}|{str(l['orderId']) for l in t['bracket'] if l.get('orderId')}
        owned|={str(o['orderId']) for o in orders if o.get('correlationId')==t['correlation'] or str(o.get('superOrderId',''))==t['order_id']}
        if t.get('exit_intent'):
            intent=t['exit_intent'];matches=[o for o in orders if o.get('correlationId')==intent['correlation'] or (intent.get('order_id') and str(o['orderId'])==intent['order_id'])]
            if not matches:raise BrokerError('Exit identity unresolved; never duplicate an uncertain exit')
            if len(matches)!=1:raise BrokerError('Ambiguous stock exit identity')
            exit_order=matches[0]
            if str(exit_order.get('securityId'))!=t['security_id'] or exit_order.get('exchangeSegment')!=segment or exit_order.get('productType')!='INTRADAY' or exit_order.get('transactionType')!=('SELL' if t['side']==1 else 'BUY'):
                raise BrokerError('Stock exit identity mismatch')
            intent.update(order_id=str(exit_order['orderId']),status=exit_order['orderStatus']);owned.add(intent['order_id'])
        active=[]
        for o in orders:
            if str(o.get('securityId'))!=t['security_id'] or o.get('exchangeSegment')!=segment or o.get('productType')!='INTRADAY':continue
            if o.get('orderStatus') not in TERMINAL:
                if str(o['orderId']) not in owned:raise BrokerError('External pending stock order; reconcile in Dhan')
                active.append(o)
        fills=b.call('GET','/trades')
        if not isinstance(fills,list):raise BrokerError('Invalid stock trade book')
        # Trade books can arrive newest first, including both sides of a
        # completed bracket on the first poll after a restart.
        if any(not isinstance(f,dict) for f in fills):
            raise BrokerError('Invalid stock trade book')
        for f in sorted(fills,key=lambda f:f.get('transactionType')!=parent['transactionType']):
            if str(f.get('orderId')) not in owned:continue
            if str(f.get('securityId'))!=t['security_id'] or f.get('exchangeSegment')!=segment or f.get('productType')!='INTRADAY':raise BrokerError('Stock fill identity mismatch')
            if f.get('dhanClientId') and str(f['dhanClientId'])!=r['account']:raise BrokerError('Stock fill account mismatch')
            if not str(f.get('exchangeTradeId') or '').strip() or f.get('transactionType') not in ('BUY','SELL'):
                raise BrokerError('Missing stock trade ID or invalid fill side')
            try:
                units=float(f['tradedQuantity'])
                price=float(f['tradedPrice'])
            except (KeyError,ValueError,TypeError,OverflowError):
                raise BrokerError('Invalid stock fill') from None
            if not units.is_integer() or units<=0 or not math.isfinite(price) or price<=0:
                raise BrokerError('Invalid stock fill')
            tid=str(f['orderId'])+':'+str(f['exchangeTradeId']);qty=int(units)
            signed=qty if f['transactionType']=='BUY' else -qty
            value=dict(quantity=qty,price=price,side=1 if signed>0 else -1,order_id=str(f['orderId']))
            if tid in t['fills']:
                if t['fills'][tid]!=value:raise BrokerError('Broker changed a recorded stock fill')
                continue
            if (signed*t['side']>0 and t['entry_qty']+qty>t['quantity']) or (t['qty']+signed)*t['side']<0:
                raise BrokerError('Stock filled quantity exceeds owned exposure')
            first=not any(x['order_id']==value['order_id'] for x in t['fills'].values())
            fee=cost(price,qty,s,first);t['cash']-=signed*price+fee;t['fees']+=fee;t['qty']+=signed;t['fills'][tid]=value
            if signed*t['side']>0:
                if not t['entry_qty']:
                    self.filled(t,price)
                    stamp=self.store.monitor.exchange_fill(f.get('exchangeTime'),datetime.fromisoformat(t['submitted_at']),self.clock())
                    if stamp:t['exchange_fill_at']=stamp
                t['entry_qty']+=qty;t['entry_value']+=qty*price
            self.save(r,'stock_fill')
        actual=self._position(b,t['security_id'],segment)
        if actual!=t['qty']:raise BrokerError('Stock broker position differs from journal; reconcile before trading')
        t['active_orders']=[str(o['orderId']) for o in active]
        if t['entry_qty'] and not t.get('counted'):t['counted']=True;self.save(r,'stock_trade_counted')
        return parent

    def _finish(self,r,s,reason):
        self.last_option_sync=None
        t=r['current'];t.update(exit_time=self.clock().isoformat(),pnl=round(t['cash'],2),reason=reason)
        if t['entry_qty']:
            t['entry']=t['entry_value']/t['entry_qty'];r['realized']=round(r['realized']+t['pnl'],2);r['trades'].append(t)
        r['current']=None;self.reset(r,reason);r['pnl']=r['realized'];self.save(r,'stock_flat')

    def _exit_live(self,r,b,s):
        t=r['current'];parent=self._sync(r,b,s)
        if t.get('exit_intent'):
            if t['exit_intent'].get('status') in ('REJECTED','CANCELLED','EXPIRED') and t['qty']:
                raise BrokerError('Stock exit did not complete; reconcile in Dhan before resuming')
            if not t['qty'] and not t['active_orders']:self._finish(r,s,t.get('exit_reason','exit'))
            return
        # Cancel remaining entry and both server-side contingencies, then wait
        # for cancellation/trade reconciliation before an independent exit.
        legs=list(t['bracket'])
        if parent['orderStatus'] not in TERMINAL:legs.append(dict(legName='ENTRY_LEG',orderStatus=parent['orderStatus']))
        requested=t.setdefault('cancel_requested',[])
        for leg in legs:
            if leg.get('orderStatus') not in TERMINAL and leg.get('orderStatus')!='TRIGGERED' and leg['legName'] not in requested:
                requested.append(leg['legName']);self.save(r,'stock_cancel_intent')
                (b.cancel(t['order_id']) if t.get('instrument') in ('OPTSTK','OPTIDX') else b.super_cancel(t['order_id'],leg['legName']));return
        pending=any(l.get('orderStatus') not in TERMINAL and l.get('orderStatus')!='TRIGGERED' for l in legs)
        if pending or t['active_orders']:
            r['message']='Waiting for broker cancellation/fill reconciliation';return
        if not t['qty']:self._finish(r,s,t.get('exit_reason','exit'));return
        # A triggered bracket may have a new exchange order not visible yet.
        if any(l.get('orderStatus')=='TRIGGERED' for l in t['bracket']):
            r['message']='Bracket triggered; waiting for its exchange order and fills';return
        intent=dict(correlation='stx-'+uuid4().hex[:24],security_id=t['security_id'],side=t['side'],quantity=abs(t['qty']),exchange_segment=t.get('exchange_segment','NSE_EQ'))
        t['exit_intent']=intent;self.save(r,'stock_exit_intent')
        response=b.stock_exit(intent)
        if not isinstance(response,dict) or not response.get('orderId'):raise BrokerError('Stock exit acknowledgement uncertain')
        intent['order_id']=str(response['orderId']);self.save(r,'stock_exit_acknowledged')

    def _amend(self,r,b,field,value,purpose):
        """Journal once; an acknowledgement alone does not move the owned stop."""
        t=r['current'];pending=t.get('protection_pending');now=self.clock()
        if pending:
            leg_name='STOP_LOSS_LEG' if pending['field']=='stop' else 'TARGET_LEG'
            leg=next((l for l in t['bracket'] if l.get('legName')==leg_name),{})
            actual=leg.get('price',leg.get('stopLossPrice' if pending['field']=='stop' else 'targetPrice'))
            if leg.get('orderStatus')=='PENDING' and actual is not None and abs(float(actual)-pending['price'])<t['tick_size']/10:
                t[pending['field']]=pending['price']
                t.setdefault('protection_changes',[]).append(dict(pending,confirmed_at=now.isoformat()))
                del t['protection_pending'];self.save(r,'stock_protection_confirmed')
            else:
                if (now-datetime.fromisoformat(pending['requested_at'])).total_seconds()>15:
                    raise BrokerError('Stock protection change unconfirmed; reconcile in Dhan before resuming. No automatic resubmission.')
                r['message']='Waiting for broker protection-change confirmation';return False
        if abs(t[field]-value)<t['tick_size']/10:return True
        pending=dict(field=field,price=value,purpose=purpose,requested_at=now.isoformat())
        t['protection_pending']=pending;self.save(r,'stock_protection_change_intent')
        response=b.super_stop(t['order_id'],value) if field=='stop' else b.super_target(t['order_id'],value)
        if not isinstance(response,dict) or str(response.get('orderId'))!=t['order_id'] or response.get('orderStatus') in ('REJECTED','CANCELLED','EXPIRED'):
            raise BrokerError('Stock protection change rejected or acknowledgement uncertain; reconcile before resuming')
        self.save(r,'stock_protection_change_acknowledged');return False

    def manage(self,r,b,market,s):
        if r['current'].get('instrument') in ('OPTSTK','OPTIDX'):
            from .stock_option_execution import manage_option
            return manage_option(self,r,b,market,s)
        t=r['current'];now=self.clock()
        # Start at submission so delayed/partial fills never extend exposure.
        deadline=holding_deadline(datetime.fromisoformat(t['submitted_at']),s)
        t['holding_deadline']=deadline.isoformat() if deadline else None
        if deadline is not None and now>=deadline and not t.get('exit_reason'):t['exit_reason']='max_holding_time'
        if now.date().isoformat()!=r['date'] or now.time()>=time.fromisoformat(s.nifty.exit_time):t['exit_reason']='square_off'
        if r['exit_requested']:t['exit_reason']='manual_exit'
        if r['mode']=='live':
            parent=self._sync(r,b,s)
            bracket_pending=parent['orderStatus']=='TRADED' and not any(l.get('orderStatus')=='TRIGGERED' for l in t['bracket'])
            if parent['orderStatus'] in ('REJECTED','CANCELLED','EXPIRED') and not t['entry_qty']:self._finish(r,s,'Entry '+parent['orderStatus'].lower());return
            if parent['orderStatus'] in ('CANCELLED','EXPIRED') and t['qty']:t['exit_reason']='partial_entry_cancelled'
            if not t['qty'] and t['entry_qty'] and not t['active_orders'] and parent['orderStatus'] in TERMINAL:
                self._finish(r,s,bracket_exit_reason(t));return
            age=(now-datetime.fromisoformat(t['submitted_at'])).total_seconds()
            if parent['orderStatus'] not in TERMINAL and age>s.order_timeout_seconds:t['exit_reason']='entry_timeout'
            if t['entry_qty'] and not t.get('target_adjusted') and bracket_pending and not t.get('exit_reason'):
                avg=t['entry_value']/t['entry_qty']
                if s.risk_mode=='candle' and not s.cost_sl_enabled:
                    target=rounded(avg+t['side']*s.reward_multiple*abs(avg-t['stop']),t['tick_size'],t['side']==1)
                    b.super_target(t['order_id'],target);t.update(target=target,target_adjusted=True)
                else:
                    levels=protection_levels(avg,t['side'],Bar.model_validate(t['stock_confirmation']['candle']),t['tick_size'],s)
                    if self._amend(r,b,'stop',levels['stop'],'actual_fill') and self._amend(r,b,'target',levels['target'],'actual_fill'):
                        t.update(levels,entry=avg,target_adjusted=True);self.save(r,'stock_fill_protection_adjusted')
        try:q=market.quote(t['security_id']) if market else b.equity_quotes([t['security_id']]).get(t['security_id'])
        except BrokerError:q=None
        now=self.clock()
        if deadline is not None and now>=deadline and not t.get('exit_reason'):t['exit_reason']='max_holding_time'
        if q and quote_fresh(q,now,s.quote_age_seconds):
            price=q['bid' if t['side']==1 else 'ask'];mark=t['cash']+t['qty']*price-cost(price,abs(t['qty']),s) if t['qty'] else t['cash']
            r['pnl']=round(r['realized']+mark,2);t['last_quote']=q
            if r['pnl']<=-s.daily_loss_limit:t['exit_reason']='daily_loss'
            if r['mode']=='paper' and not t.get('exit_reason'):
                if t['side']*(price-t['stop'])<=0:t['exit_reason']='cost_sl' if t.get('cost_sl_active') else 'stop'
                elif t['side']*(price-t['target'])>=0:t['exit_reason']='target'
            if (s.cost_sl_enabled or (s.nifty_cost_sl_enabled and s.nifty_cost_sl_points)) and t['qty'] and not t.get('cost_sl_active') and not t.get('exit_reason') and (r['mode']=='paper' or (t.get('target_adjusted') and bracket_pending)):
                nifty_hit=live_trigger(b,t,self.clock,s)
                triggered=(s.cost_sl_enabled and t['side']*(price-t['cost_sl_trigger'])>=0 and t['side']*(t['cost_sl_trigger']-t['target'])<0) or nifty_hit
                pending=t.get('protection_pending',{}).get('purpose')=='cost_sl'
                if triggered or pending:
                    if not pending:t['cost_sl_source']='nifty_points' if nifty_hit else 'stock_r_multiple'
                    if r['mode']=='paper' or self._amend(r,b,'stop',t['cost_sl_stop'],'cost_sl'):
                        t.update(stop=t['cost_sl_stop'],cost_sl_active=True,cost_sl_activated_at=now.isoformat())
                        self.save(r,'stock_cost_sl_activated')
                    if t['side']*(price-t['cost_sl_stop'])<=0:t['exit_reason']='cost_sl'
        if now.date().isoformat()!=r['date'] or now.time()>=time.fromisoformat(s.nifty.exit_time):t['exit_reason']='square_off'
        if r['exit_requested']:t['exit_reason']='manual_exit'
        if t.get('exit_reason'):
            r['status']='exiting'
            if r['mode']=='live':self._exit_live(r,b,s)
            elif q and quote_fresh(q,now,s.quote_age_seconds):
                price=fill(q['bid' if t['side']==1 else 'ask'],-t['side'],s);fee=cost(price,abs(t['qty']),s)
                t['cash']+=t['qty']*price-fee;t['fees']+=fee;t['qty']=0;t['exit']=price
                self._finish(r,s,t['exit_reason'])
        else:r['status']='open' if t['qty'] else 'entering';r['message']='Monitoring stock bracket and actual fills'

    def step(self,r):
        self.consume(r);s=session_settings(r);now=self.clock()
        if r['status'] in FLAT:return
        if r['status']=='recovery' and not r['exit_requested']:return
        market=self.markets.get(r['id'])
        if r['current']:
            self.manage(r,self.session_broker(r),market,s);self.save(r);return
        if r['exit_requested'] or now.date().isoformat()!=r['date'] or now.time()>=time.fromisoformat(s.nifty.exit_time) or len(r['trades'])>=s.trade_limit() or r['realized']<=-s.daily_loss_limit:
            message='Session finished; no stock exposure'
            if not r['trades'] and r['mode']=='paper':message+='. No paper trades. You can arm a new paper session before square-off.'
            r.update(status='closed',message=message,pnl=r['realized']);self.save(r,'closed')
            if market:market.close();self.markets.pop(r['id'],None)
            return
        forced=s.live_direction!='auto'
        if forced and not r['trades'] and not r.get('manual_entry_consumed'):
            signal=datetime.fromisoformat(r['manual_signal_time'])
            if now>signal+timedelta(seconds=s.entry_window_seconds):
                self.reset(r,'Missed forced entry window during warmup/data delay',now)
        if forced and r.get('manual_entry_consumed') and not r['trades']:
            message='Forced entry was not placed: '+r.get('message','entry unavailable')
            if r['mode']=='paper':message+='. You can arm a new paper session for a fresh ranking.'
            r.update(status='closed',message=message);self.save(r,'closed')
            if market:market.close();self.markets.pop(r['id'],None)
            return
        retry=s.same_stock_reentry() and bool(r['trades'])
        if retry:
            retry_deadline,blocked=reentry_window(r['trades'],s,now)
            if blocked:
                r.update(status='closed',message=blocked,pnl=r['realized']);self.save(r,'closed')
                if market:market.close();self.markets.pop(r['id'],None)
                return
        if r.get('market_retry_at'):
            if now<datetime.fromisoformat(r['market_retry_at']):return
            r.pop('market_retry_at')
            r['message']='Refreshing market data after cooldown'
        b=self.session_broker(r)
        if not forced:self.preview_account(b,r,now)
        if market is None:
            market=self.market_factory(b,[] if s.engine=='nifty_buy' else members(r['universe']),now.date(),self.clock);self.markets[r['id']]=market
        context=market.context(now)
        if getattr(market,'last_throttle',None) and r.get('last_data_error')!=market.last_throttle:
            r['last_data_error']=market.last_throttle
            r['message']=market.message
            self.save(r,'stock_rate_limit')
        if context is None:r.update(status='warming',message=market.message);self.save(r);return
        if not retry and not forced and s.needs_previous_nifty_minutes() and context['previous_nifty'].close>context['previous_nifty'].open and not context.get('previous_nifty_minutes'):
            context=dict(context,previous_nifty_minutes=market.previous_session_minutes())
        daily=context.get('nifty_daily') or [context['previous_nifty']]
        info=r.get('daily_bias')
        if not info and not retry:
            if forced:info=forced_bias(s.live_direction)
            else:
                loader=context.get('nifty_futures',lambda dates:daily_series(self.store,self.get_broker,dates))
                info=index_bias(daily,now.date(),s,loader)
                if context.get('reconciliation'):r['reconciliation']=context['reconciliation']
            r['daily_bias']=info
        if s.engine=='nifty_buy':
            from .nifty_buy_execution import scan
            return scan(self,r,b,market,s,context,now)
        if retry:
            first=r['trades'][0];r['bias']=first['bias']
            if 'setup' not in r:
                after=datetime.fromisoformat(first['exit_time'])
                # A rejected or missed re-entry must not replay the same signal.
                if r.get('reentry_scan_start'):after=max(after,datetime.fromisoformat(r['reentry_scan_start']))
                r['setup']=dict(reentry=True,selected=first['selected_stock'],nifty_confirmation=first['nifty_confirmation'],
                    ranking_time=first['ranking_time'],ranking=[],sector_sync=first.get('sector_sync'),scan_start=after.isoformat(),
                    deadline=min(retry_deadline,datetime.combine(now.date(),time.fromisoformat(s.nifty.exit_time),IST)-timedelta(seconds=1)).isoformat())
                self.save(r,'stock_reentry_wait')
        elif 'setup' not in r:r['bias']=info['bias']
        if r['bias']=='skip':r.update(status='skipped',message='Previous Nifty candle was a doji');self.save(r);market.close();return
        if 'setup' not in r:
            if forced:
                signal=datetime.fromisoformat(r['manual_signal_time'])
                if now<signal:
                    r.update(status='watching',message='Forced entry: waiting for the first completed market minute');self.save(r);return
                signal,audit=forced_signal(signal,s.live_direction,'live_arm' if r['mode']=='live' else 'paper_arm')
            else:
                with self.store.monitor.measure('signal'):signal,audit=first_entry(context['nifty'],daily,now.date(),s.nifty,asof=now,
                scan_start=datetime.fromisoformat(r['scan_start']),
                resume_after=datetime.fromisoformat(r['resume_after']) if r.get('resume_after') and not r['trades'] else None,
                opening_setups=s.opening_setups_version==1,allowed_setups=s.enabled_entry_setups(),early_low_version=s.early_low_rule_version,previous_minutes=context.get('previous_nifty_minutes'),early_low_trend_rule=s.early_low_trend_rule,bias_info=info,round_entry=s.use_index_rules(),scan_cache=self.scan_cache)
            r['nifty_confirmation']=audit
            if signal is None:
                message=audit['gap_invalidation']['reason'] if audit.get('gap_invalidation') else 'Nifty: '+audit['stage'].replace('_',' ')
                r.update(status='watching',message=message)
                self.save(r)
                return
            if (now-signal).total_seconds()>s.entry_window_seconds:
                self.reset(r,'Missed forced entry window during warmup/data delay' if forced else 'Missed Nifty signal during warmup/data delay',now);self.save(r);return
            r['bias']=audit['bias']
            def rank_current(ctx):
                if s.sector_sync_enabled and not ctx.get('sector_indices') and signal>=datetime.combine(signal.date(),time(9,15),IST)+timedelta(minutes=s.sector_sync_min_candles):
                    if s.sector_membership_version==1:
                        ctx=market.sector_context(ctx,signal,version=1)
                    else:ctx=market.sector_context(ctx,signal)
                with self.store.monitor.measure('ranking'):return ranking_with_sync(ctx,signal,r['bias'],s)
            try:selected,ranks,sync=rank_current(context)
            except MissingPatternData:
                context=market.repair(context,signal,None,s.max_stock_match_enabled)
                selected,ranks,sync=rank_current(context)
            r['setup']=dict(nifty_confirmation=audit,ranking_time=signal.isoformat(),ranking=ranks,selected=selected,sector_sync=sync,
                deadline=min(signal+timedelta(minutes=s.confirmation_wait_minutes),datetime.combine(now.date(),time.fromisoformat(s.nifty.exit_time),IST)).isoformat())
            if selected is None:self.reset(r,sync['reason'] if sync else 'No eligible positive gainer or negative loser for the sector filter');self.save(r);return
            self.save(r,'stock_leader_frozen')
        setup=r['setup'];selected=setup['selected'];signal=datetime.fromisoformat(setup['ranking_time']);deadline=datetime.fromisoformat(setup['deadline'])
        pending=None if retry else setup['nifty_confirmation']
        blocked=gap_rejection(pending,min(now,deadline),rows=context['nifty'])
        if blocked:
            self.reset(r,blocked,now)
            self.save(r,'gap_retracement_cancelled')
            return
        if s.nifty.bias_rule_version==2 and not retry and not forced:
            events=breakouts(context['nifty'],now.date(),now,s.nifty.adjustment_time)
            changed=next((e for e in events if signal<datetime.fromisoformat(e['time'])<=now and e['bias']!=r['bias']),None)
            if changed:
                self.reset(r,'Nifty direction changed while waiting for frozen stock',datetime.fromisoformat(changed['time']));self.save(r);return
        confirm=reentry_confirmation if retry else entry_confirmation
        after=datetime.fromisoformat(setup['scan_start']) if retry else signal
        confirmation_args={} if retry else dict(nifty_audit=setup['nifty_confirmation'])
        try:known,audit=confirm(context['stocks'][selected['symbol']],now.date(),r['bias'],after,deadline,s,now,**confirmation_args)
        except MissingPatternData:
            context=market.repair(context,min(now,deadline),selected['symbol'])
            known,audit=confirm(context['stocks'][selected['symbol']],now.date(),r['bias'],after,deadline,s,now,**confirmation_args)
        now=self.clock()
        if known is None:
            if now>=deadline:self.reset(r,'Stock confirmation expired',now)
            else:r.update(status='waiting_stock',message=f'Frozen {selected["symbol"]}: waiting for stock confirmation')
            self.save(r);return
        eligible=known+timedelta(seconds=1);r.update(stock_signal=known.isoformat(),stock_confirmation=audit,entry_not_before=eligible.isoformat())
        if now<eligible:
            self.prepare(b,r,known)
            self.save(r)
            return
        if (retry and now>deadline) or now>known+timedelta(seconds=s.entry_window_seconds) or now.time()>=time.fromisoformat(s.nifty.exit_time):
            self.reset(r,'Stock entry window missed',now);self.save(r);return
        if s.engine=='stock_options':
            from .stock_option_execution import enter_option
            return enter_option(self,r,b,market,s,selected,audit,known,eligible)
        check_level=not retry and (pending.get('single_sweep_entry') or is_gap_retracement(pending))
        nifty_entry=None if check_level else live_reference(b,self.clock,s)
        side=1 if r['bias']=='bullish' else -1;q=market.quote(selected['security_id'])
        if not quote_fresh(q,self.clock(),s.quote_age_seconds):raise BrokerError('Fresh stock bid/ask unavailable')
        if (q['ask']-q['bid'])/q['ask']*10000>s.max_spread_bps:raise BrokerError('Stock bid/ask spread exceeds configured limit')
        price=limit_price(q,side,selected['tick_size'],s.limit_buffer_ticks) if r['mode']=='live' else fill(q['ask' if side==1 else 'bid'],side,s)
        try:
            with self.store.monitor.measure('risk'):plan=risk_plan(price,side,Bar.model_validate(audit['candle']),selected['tick_size'],s)
        except ValueError as exc:self.reset(r,str(exc));self.save(r);return
        if r['mode']=='live':
            self.checks(b,r,known,selected['security_id'],side,plan['quantity'],price,'NSE_EQ','selected stock')
        self.consume(r);now=self.clock()
        if r['exit_requested'] or (retry and now>deadline) or now>known+timedelta(seconds=s.entry_window_seconds) or now.time()>=time.fromisoformat(s.nifty.exit_time):self.save(r);return
        if check_level:
            index_quote=realtime.quotes(b,age=s.quote_age_seconds).get('13')
            now=self.clock()
            if not quote_fresh(index_quote,now,s.quote_age_seconds,False):
                raise MissingPatternData('Fresh Nifty spot required to check the entry level')
            blocked=gap_rejection(pending,now,price=index_quote['ltp']) or shortcut_rejection(pending,index_quote['ltp'])
            if blocked:
                self.reset(r,blocked,now)
                self.save(r,'opening_range_rejected')
                return
            if s.nifty_cost_sl_enabled and s.nifty_cost_sl_points:nifty_entry=index_quote['ltp']
            self.consume(r)
            if r['exit_requested'] or now>known+timedelta(seconds=s.entry_window_seconds) or now.time()>=time.fromisoformat(s.nifty.exit_time):
                self.save(r)
                return
        if not quote_fresh(q,now,s.quote_age_seconds):
            r['message']='Stock quote became stale during entry checks. Waiting for a fresh quote.'
            self.save(r)
            return
        t=dict(**selected,**plan,bias=r['bias'],nifty_entry=nifty_entry,entry_limit=price,side=side,correlation='stk-'+uuid4().hex[:24],submitted_at=now.isoformat(),
            entry_time=now.isoformat(),entry_not_before=eligible.isoformat(),nifty_confirmation=setup['nifty_confirmation'],
            stock_confirmation=audit,ranking_time=signal.isoformat(),cash=0.,fees=0.,qty=0,entry_qty=0,entry_value=0.,fills={})
        t.update(sector_sync=setup.get('sector_sync'),selected_stock=dict(selected),reentry=retry,reentry_deadline=setup['deadline'] if retry else None)
        deadline=holding_deadline(now,s)
        t['holding_deadline']=deadline.isoformat() if deadline else None
        t['decision_price']=q['ask' if side==1 else 'bid']
        r['current']=t;r['status']='entering';self.save(r,'stock_entry_intent')
        if r['mode']=='live':
            self.submitted(t)
            with self.store.monitor.measure('ack'):response=b.super_submit(t)
            if not isinstance(response,dict) or not response.get('orderId'):raise BrokerError('Super order acknowledgement uncertain; never resubmit')
            t['order_id']=str(response['orderId']);self.save(r,'stock_entry_acknowledged')
        else:
            t['simulated']=True
            self.submitted(t);self.filled(t,price)
            qty=t['quantity'];fee=cost(price,qty,s);t.update(qty=side*qty,entry_qty=qty,entry_value=qty*price,cash=-side*qty*price-fee,fees=fee,counted=True)
            r['status']='open';self.save(r,'stock_paper_fill')

    def run(self):
        while not self.stop.is_set():
            self.wake.clear()
            watching=True
            for r in self.active():
                try:self.step(r)
                except MarketRateLimit as exc:
                    r['last_data_error']=str(exc)
                    r['message']=str(exc)+' Retrying market data automatically.'
                    if not r.get('current'):
                        r['market_retry_at']=(self.clock()+timedelta(seconds=exc.retry_after)).isoformat()
                    self.save(r,'stock_rate_limit')
                except MissingPatternData as exc:
                    watching=False
                    # A broker may publish a closed candle shortly after the
                    # boundary. Keep waiting; never turn delayed data into an order.
                    r['message']='Waiting for complete market candles: '+str(exc)
                    self.save(r,'stock_data_wait')
                except Exception as exc:
                    r.update(status='recovery',message=str(exc) if isinstance(exc,(ValueError,RuntimeError)) else 'Stock execution interrupted; reconcile before resuming')
                    r['last_recovery_error']=r['message']
                    self.save(r,'stock_recovery_required')
                # Closed candle signals cannot change until a new minute or
                # a correction. A pending intent still gets the :01 wakeup.
                watching=watching and r['status']=='watching' and not r.get('setup') and not r.get('current')
            # A tick, command or minute boundary wakes the production worker.
            now=self.clock()
            delay=min(10,60-now.second-now.microsecond/1e6) if watching else min(.5,(1 if now.second==0 else 60-now.second)-now.microsecond/1e6)
            (self.wake if self.thread else self.stop).wait(max(.001,delay))

    def shutdown(self):
        self.stop.set()
        self.wake.set()
        if self.thread:self.thread.join(timeout=15)
        self.account_reads.shutdown(wait=False,cancel_futures=True)
        for m in list(self.markets.values()):m.close()
        self.virtual_reads.shutdown(wait=False,cancel_futures=True)
