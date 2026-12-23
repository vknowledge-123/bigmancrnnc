"""Single-owner hedged strategy executor; durable intents and trade-ID inventory."""
import math
import threading
from copy import deepcopy
from datetime import datetime, time, timedelta
from uuid import uuid4

from . import realtime
from . import selling_live
from .dhan import BrokerError, quote_fresh, limit_price
from .feed import Feed
from .delta_selection import live_delta_legs
from .spread_filters import StructureRejected,spread_exposure
from .models import IST, Settings, Bar, now_ist
from .price_action import entry_signal, entry_not_before, MissingPatternData, shortcut_rejection
from .nifty_bias import daily_bias,first_entry,breakouts
from .market_context import market_context,adaptive_events
from .adaptive_greeks import chain_exposure,hedge_gate
from .strategy import bias_from, previous_candle, strikes, payoff_summary, trading_cost, fill_price, exit_reason

TERMINAL={'TRADED','CANCELLED','REJECTED','EXPIRED'}


def integer(value):
    n=float(value)
    if not math.isfinite(n) or not n.is_integer():
        raise ValueError('Broker returned invalid whole quantity')
    return int(n)


class Executor:
    def __init__(self,store,get_broker,clock=now_ist):
        self.auto_snapshots={}
        self.store=store; self.get_broker=get_broker; self.clock=clock
        self.lock=threading.RLock(); self.stop=threading.Event(); self.wake=threading.Event()
        self.feed=None; self.current=None; self.latched={}; self.thread=None; self.scan_cache={}

    def launch(self):
        self.store.acquire()
        for row in self.store.list('session'):
            if row['status'] not in ('closed','skipped'):
                row.update(status='recovery',message='Restarted: reconcile and resume or exit explicitly.')
                self.save(row,'restart')
        self.thread=threading.Thread(target=self.run,daemon=True,name='iron-condor-executor')
        self.thread.start()

    def save(self,row,event=None):
        self.store.put('session',row['id'],row,{'event':event} if event else None)

    def active(self):
        return [r for r in self.store.list('session') if r['status'] not in ('closed','skipped')]

    def group(self,row):
        root=row.get('parent_id',row['id'])
        others=[r for r in self.store.list('session') if r['id']!=row['id'] and r.get('parent_id',r['id'])==root]
        return [row]+others

    def group_exit(self,row,reason):
        for member in self.group(row):
            if member['status'] not in ('closed','skipped'):
                member.update(exit_requested=True,exit_reason=reason)
                self.save(member,'group_exit_requested')

    def monitor_context(self,row,broker,settings):
        if settings.management_mode!='adaptive_v1' or row.get('parent_id'):return
        now=self.clock();minute=now.replace(second=0,microsecond=0).isoformat()
        if row.get('context_checked_minute')==minute:return
        row['context_checked_minute']=minute
        try:
            context=market_context(realtime.candles(broker,now.date(),now),[Bar.model_validate(b) for b in row.get('daily',[row['previous']])],now.date(),now,settings.adjustment_time)
            positions=[dict(l,quantity=l['qty']) for book in self.group(row) for l in book['legs'] if l['qty']]
            chain=broker.chain(row['expiry']);received=self.clock()
            if received-now>timedelta(seconds=settings.quote_age_seconds):raise ValueError('Greek/context request took too long; no new exposure')
            exposure=chain_exposure(chain,positions,received)
            row.update(adaptive_context=context,current_greeks=exposure,context_issue=None)
            self.store.put('adaptive_minute',row['id']+'_'+minute,dict(session_id=row['id'],context=context,greeks=exposure,pnl=row.get('group_pnl',row.get('pnl'))))
        except (ValueError,BrokerError) as exc:
            row['context_issue']=str(exc);row['adjustment_message']='Holding new exposure: '+str(exc)

    def maybe_adjust(self,row,broker,settings):
        adaptive=settings.management_mode=='adaptive_v1'
        if adaptive and row.get('hedge_attempted') and row.get('hedge_id'):
            prior=self.store.get('session',row['hedge_id'])
            if prior and prior['status']=='skipped' and not prior.get('orders') and not prior.get('pending') and not any(l['qty'] for l in prior['legs']):
                row.update(hedge_attempted=False,rejected_through=prior['entry_signal_time'])
        if row.get('parent_id') or not (settings.directional_adjustment or adaptive) or row.get('hedge_attempted') or row['status']!='open' or row['exit_requested']:return
        now=self.clock()
        if now.strftime('%H:%M')<=settings.adjustment_time:return
        last=row.get('adjustment_last_poll')
        if last and (now-datetime.fromisoformat(last)).total_seconds()<2:return
        row['adjustment_last_poll']=now.isoformat()
        try:
            if adaptive:
                if row.get('context_issue') or not row.get('adaptive_context') or row['adaptive_context']['asof']!=now.replace(second=0,microsecond=0).isoformat():return
                event=row['adaptive_context'].get('management_event')
                events=[event] if event else []
            else:events=breakouts(realtime.candles(broker,now.date(),now),now.date(),now,settings.adjustment_time)
        except MissingPatternData as exc:
            row['adjustment_message']=str(exc);return
        event=next((e for e in events if e['bias']!=row['bias'] and datetime.fromisoformat(e['time'])>datetime.fromisoformat(row['opened_at'])),None)
        if event is None:return
        if adaptive and event['time']<=row.get('rejected_through',''):return
        signal=datetime.fromisoformat(event['time']);row['adjustment_event']=event
        if now>signal+timedelta(seconds=settings.entry_window_seconds):
            row.update(hedge_attempted=True,adjustment_message='First opposite breakout missed its entry window; no delayed hedge');self.save(row,'adjustment_missed');return
        # Deterministic identity makes restart between either journal write safe.
        key=row['id']+'-hedge'
        if adaptive and row.get('rejected_through'):key+='-'+signal.strftime('%H%M')
        child=self.store.get('session',key)
        if child is None:
            config=settings.model_copy(update={'strategy':'credit_spread','directional_adjustment':False,'entry_confirmation':'price_action'})
            child=dict(id=key,parent_id=row['id'],mode=row['mode'],account=row['account'],date=row['date'],expiry=row['expiry'],settings=config.model_dump(),
                bias=event['bias'],daily=row.get('daily',[row['previous']]),daily_bias=row.get('daily_bias'),previous=row['previous'],status='armed',
                message='Opposite breakout: adding protected credit spread; original remains open',legs=[],quantity=0,pending=None,orders=[],cash=0.,fees=0.,
                credit_cash=0.,pnl=None,exit_requested=False,resume_requested=False,exit_reason=None,created_at=now.isoformat(),entry_signal_time=signal.isoformat(),
                entry_confirmation=dict(mode='directional_adjustment',stage='confirmed',bias=event['bias'],signal_time=signal.isoformat(),breakout=event))
            self.save(child,'adjustment_created')
        row.update(hedge_id=key,hedge_attempted=True,adjustment_message='Protected adjustment created; original position retained');self.save(row,'adjustment_linked')

    def arm(self,request):
        now=self.clock(); broker=self.get_broker()
        if request.mode=='live' and request.live_confirmation!='LIVE':
            raise ValueError('Type LIVE to arm real orders')
        if now.weekday()>4 or now.time()>=time.fromisoformat(request.settings.exit_time):
            raise ValueError('Arm on a trading weekday before square-off')
        expiries=broker.expiries()
        if request.expiry<now.date() or request.expiry.isoformat() not in expiries:
            raise ValueError('Choose an available expiry on/after today')
        daily=broker.daily(now.date()-timedelta(days=15),now.date())
        previous=previous_candle(daily,now.date());info=daily_bias(daily,now.date(),request.settings.bias_rule_version)
        extra={}
        if request.settings.management_mode=='adaptive_oi':
            if request.expiry.isoformat()!=min(x for x in expiries if x>=now.date().isoformat()):
                raise ValueError('Automatic profile requires the nearest listed expiry')
            info,extra=selling_live.prepare(self,request,broker,daily,now)
        bias=info['bias']
        with self.lock:
            if self.active():
                raise ValueError('Exit or reconcile the current session first')
            if any(r['date']==now.date().isoformat() and r['mode']==request.mode for r in self.store.list('session')):
                raise ValueError('One session per mode per day; a completed/failed session cannot re-enter')
            row=dict(id=uuid4().hex,mode=request.mode,account=broker.account,date=now.date().isoformat(),
                expiry=request.expiry.isoformat(),settings=request.settings.model_dump(),bias=bias,**extra,
                daily=[b.model_dump(mode='json') for b in daily],daily_bias=info,previous=previous.model_dump(mode='json'),status='skipped' if bias=='skip' else 'armed',
                message='Doji: no trade' if bias=='skip' else 'Armed; waiting for entry time',
                legs=[],quantity=0,pending=None,orders=[],cash=0.0,fees=0.0,credit_cash=0.0,
                pnl=None,exit_requested=False,resume_requested=False,exit_reason=None,created_at=now.isoformat())
            self.save(row,'armed'); self.wake.set()
            return row

    def command(self,key,action):
        # Commands are independent of the worker record, so broker round-trips cannot overwrite a click.
        row=self.store.get('session',key)
        if not row:
            raise ValueError('Session not found')
        if row['status'] in ('closed','skipped'):
            return row
        if action not in ('exit','resume'):
            raise ValueError('Unknown command')
        self.store.queue_command('command',key,dict(action=action,id=uuid4().hex))
        self.wake.set()
        return dict(ok=True,message='Command queued; broker flatness must be verified before closing')

    def consume(self,row):
        command=self.store.get('command',row['id'])
        if command and command['id']!=row.get('last_command'):
            row['last_command']=command['id']
            if command['action']=='exit':
                row.update(exit_requested=True,exit_reason='manual_exit',status='exiting')
            else:
                row['resume_requested']=True
            self.save(row,'command_'+command['action'])

    def on_tick(self):
        with self.lock:
            row=deepcopy(self.current)
        if not row or row['status'] not in ('open','entering') or not row['credit_cash']:
            self.wake.set(); return
        settings=Settings(**row['settings'])
        if settings.directional_adjustment or row.get('parent_id') or settings.management_mode=='adaptive_oi':
            self.wake.set();return
        quotes=self.feed.snapshot()
        pnl=self.mark(row,quotes,settings)
        if pnl is not None:
            reason=exit_reason(pnl,row['credit_cash'],settings)
            if reason:
                with self.lock: self.latched.setdefault(row['id'],reason)
        self.wake.set()

    def mark(self,row,quotes,settings):
        pnl=row['cash']
        for leg in row['legs']:
            qty=leg['qty']
            if not qty: continue
            q=quotes.get(leg['security_id'])
            if not quote_fresh(q,self.clock(),settings.quote_age_seconds): return None
            price=q['bid' if qty>0 else 'ask']
            pnl+=qty*price-trading_cost(price,abs(qty),settings)
        return round(pnl,2)

    def get_quotes(self,row,broker,settings):
        ids=list({l['security_id'] for r in self.group(row) for l in r['legs']})
        if self.feed is None:
            self.feed=Feed(broker,self.on_tick)
        self.feed.subscribe(ids)
        quotes=self.feed.snapshot()
        if not ids or any(not quote_fresh(quotes.get(s),self.clock(),settings.quote_age_seconds) for s in ids):
            rest=broker.quotes(ids)
            for sid,q in rest.items():
                if sid not in quotes or q['time']>=quotes[sid]['time']:
                    quotes[sid]=q
        return quotes

    def reconcile_positions(self,row,broker,check_orders=True):
        positions=broker.positions()
        group=self.group(row)
        for leg in row['legs']:
            actual=sum(integer(p.get('netQty',0)) for p in positions if str(p.get('securityId'))==leg['security_id']
                and p.get('exchangeSegment')=='NSE_FNO' and p.get('productType')=='INTRADAY')
            expected=sum(l['qty'] for r in group for l in r['legs'] if l['security_id']==leg['security_id'])
            if actual!=expected:
                raise BrokerError(f'Position mismatch on {leg["strike"]}{leg["option_type"]}: broker {actual}, group {expected}')
        if check_orders:
            owned={o.get('order_id') for r in group for o in r['orders']}
            owned.update(r['pending'].get('order_id') for r in group if r.get('pending'))
            ids={l['security_id'] for l in row['legs']}
            for o in broker.orders():
                if str(o.get('securityId')) in ids and o.get('exchangeSegment')=='NSE_FNO' and o.get('productType')=='INTRADAY':
                    if str(o.get('orderStatus','')).upper() not in TERMINAL and str(o.get('orderId')) not in owned:
                        raise BrokerError('External pending order on a strategy contract; reconcile in Dhan')
        row['last_reconciled']=self.clock().isoformat()

    def fill(self,row,intent,trade_id,qty,price,exchange_time=None):
        if not math.isfinite(price) or price<=0 or qty<=0:
            raise BrokerError('Invalid trade quantity or price')
        old=intent['applied'].get(trade_id)
        if old:
            if old!=dict(qty=qty,price=price): raise BrokerError('Broker changed an already recorded trade')
            return
        if sum(t['qty'] for t in intent['applied'].values())+qty>abs(intent['delta']):
            raise BrokerError('Fills exceed submitted quantity')
        signed=qty if intent['delta']>0 else -qty
        if not intent['applied'] and intent.get('sent_at') and intent['purpose']=='entry':
            sent=datetime.fromisoformat(intent['sent_at'])
            stamp=self.store.monitor.exchange_fill(exchange_time,sent,self.clock())
            if stamp:intent['exchange_fill_at']=stamp
            elapsed=(self.clock()-sent).total_seconds()*1000
            self.store.monitor.record('paper_fill' if row['mode']=='paper' else 'fill',elapsed)
            self.store.monitor.record('slippage',(price-intent['decision_price'])*(1 if signed>0 else -1))
        leg=next(l for l in row['legs'] if l['security_id']==intent['security_id'])
        settings=Settings(**row['settings'])
        fee=trading_cost(price,qty,settings,order=not intent['applied'])
        row['cash']-=signed*price+fee; row['fees']+=fee; leg['qty']+=signed
        intent['applied'][trade_id]=dict(qty=qty,price=price)
        if intent['purpose']=='entry':
            leg['entry_value']=leg.get('entry_value',0)+price*qty
        self.save(row,'fill')

    def reconcile_order(self,row,broker):
        intent=row['pending']; order=broker.order(intent)
        if not isinstance(order,dict) or not order.get('orderId'):
            raise BrokerError('Order identity unresolved; never resubmit an uncertain order')
        if intent.get('order_id'):
            if str(order['orderId'])!=intent['order_id']: raise BrokerError('Order ID mismatch')
        elif order.get('correlationId')!=intent['correlation']:
            raise BrokerError('Correlation ID mismatch')
        side='BUY' if intent['delta']>0 else 'SELL'
        for key,wanted in [('securityId',intent['security_id']),('transactionType',side),('exchangeSegment','NSE_FNO'),('productType','INTRADAY')]:
            if str(order.get(key))!=wanted: raise BrokerError('Broker order identity mismatch')
        if order.get('dhanClientId') and str(order['dhanClientId'])!=row['account']: raise BrokerError('Order account mismatch')
        if integer(order['quantity'])!=abs(intent['delta']): raise BrokerError('Order quantity mismatch')
        intent['order_id']=str(order['orderId'])
        for trade in broker.trades(intent['order_id']):
            for key,wanted in [('orderId',intent['order_id']),('securityId',intent['security_id']),('transactionType',side),('exchangeSegment','NSE_FNO'),('productType','INTRADAY')]:
                if str(trade.get(key))!=wanted: raise BrokerError('Broker trade identity mismatch')
            if trade.get('dhanClientId') and str(trade['dhanClientId'])!=row['account']: raise BrokerError('Trade account mismatch')
            tid=str(trade.get('exchangeTradeId') or '')
            if not tid: raise BrokerError('Missing exchange trade ID')
            self.fill(row,intent,tid,integer(trade['tradedQuantity']),float(trade['tradedPrice']),trade.get('exchangeTime'))
        filled=sum(t['qty'] for t in intent['applied'].values())
        status=str(order.get('orderStatus','')).upper()
        intent['state']=status
        if integer(order.get('filledQty',0))!=filled:
            row['message']='Order and trade book disagree; waiting for reconciliation'
            self.save(row); return
        if status not in TERMINAL:
            elapsed=(self.clock()-datetime.fromisoformat(intent['created_at'])).total_seconds()
            settings=Settings(**row['settings'])
            timed_out=elapsed>=settings.order_timeout_seconds
            if row['exit_requested'] or timed_out or self.clock().strftime('%H:%M')>=settings.exit_time:
                if intent.get('cancel_attempts',0)<3 and elapsed-intent.get('last_cancel_elapsed',-10)>=5:
                    intent['cancel_attempts']=intent.get('cancel_attempts',0)+1
                    intent['last_cancel_elapsed']=elapsed
                    self.save(row,'cancel_intent')
                    broker.cancel(intent['order_id'])
                row['message']='Waiting for cancellation and final fills; no replacement order will be sent'
                if intent.get('cancel_attempts',0)>=3:
                    row['message']='Cancellation limit reached: inspect/cancel this order in Dhan; reconciliation continues'
            self.save(row); return
        self.reconcile_positions(row,broker)
        row['orders'].append(deepcopy(intent)); row['pending']=None
        if filled!=abs(intent['delta']) or status!='TRADED':
            if intent['purpose']=='exit':
                row.update(status='recovery',exit_requested=False,message='Exit rejected or partially filled. Exposure remains; inspect Dhan and retry Exit.')
            else:
                row.update(status='exiting',exit_requested=True,exit_reason='entry_failed',message='Entry incomplete; unwinding actual filled exposure')
        self.save(row,'order_terminal')

    def send(self,row,leg,delta,purpose,broker,quotes,settings):
        if row['pending']: raise BrokerError('Pending order must reconcile first')
        self.consume(row)
        entry_base=datetime.fromisoformat(row['entry_signal_time']) if row.get('entry_signal_time') else datetime.combine(self.clock().date(),time.fromisoformat(settings.entry_time),IST)
        if purpose=='entry' and self.clock()<entry_not_before(entry_base,settings):
            row['message']='Waiting until '+entry_not_before(entry_base,settings).strftime('%H:%M:%S')+' IST to submit entry'
            return
        if purpose=='entry' and self.clock()>entry_base+timedelta(seconds=settings.entry_window_seconds):
            row.update(exit_requested=True,status='exiting',exit_reason='entry_timeout');return
        if purpose=='entry' and (row['exit_requested'] or self.clock().strftime('%H:%M')>=settings.exit_time or self.stop.is_set()):
            row.update(exit_requested=True,status='exiting',exit_reason='entry_cancelled'); return
        if row['mode']=='live': self.reconcile_positions(row,broker)
        self.consume(row)
        if purpose=='entry' and row['exit_requested']: return
        if purpose=='entry' and settings.management_mode=='adaptive_oi':
            sent=self.clock()
            if sent.strftime('%H:%M')>=settings.exit_time or sent>entry_base+timedelta(seconds=settings.entry_window_seconds):
                row.update(exit_requested=True,exit_reason='entry_timeout')
                return
            if any(not quote_fresh(quotes.get(l['security_id']),sent,settings.quote_age_seconds) for l in row['legs']):
                row['message']='Refresh stale portfolio quotes before entry'
                return
            if (sent-datetime.fromisoformat(row['chain_received'])).total_seconds()>settings.quote_age_seconds:
                selling_live.reject(row,'Chain snapshot expired before order submission')
                return
        audit=row.get('entry_confirmation') or {}
        if purpose=='entry' and audit.get('single_sweep_entry') and not row['orders'] and not any(l['qty'] for l in row['legs']):
            spot=quotes.get('13')
            if not quote_fresh(spot,self.clock(),settings.quote_age_seconds,depth=False):
                row['message']='Waiting for fresh Nifty spot to verify the opening range'
                return
            blocked=shortcut_rejection(audit,spot['ltp'])
            if blocked:
                row.update(status='skipped',message=blocked)
                self.save(row,'opening_range_rejected')
                return
        q=quotes.get(leg['security_id'])
        if not quote_fresh(q,self.clock(),settings.quote_age_seconds):
            row['message']='Waiting for fresh bid/ask; protective exits are application-managed'; return
        if purpose=='entry' and (q['ask']-q['bid'])/q['ask']*100>settings.max_spread_pct:
            raise BrokerError('Entry spread exceeds liquidity limit')
        if purpose=='entry' and delta<0:
            hedge=next(l for l in row['legs'] if l['option_type']==leg['option_type'] and l['side']>0)
            if hedge['qty']<abs(leg['qty']+delta): raise BrokerError('Short order would exceed filled hedge coverage')
        if purpose=='exit' and delta<0:
            short=next(l for l in row['legs'] if l['option_type']==leg['option_type'] and l['side']<0)
            if short['qty']<0 and (row['status']!='resizing' or leg['qty']+delta<abs(short['qty'])):
                raise BrokerError('Cannot release hedge before corresponding short is flat')
        intent=dict(correlation='ic-'+uuid4().hex[:24],order_id=None,security_id=leg['security_id'],delta=delta,
            price=limit_price(q,delta,leg['tick_size'],settings.limit_buffer_ticks),purpose=purpose,applied={},
            state='SUBMITTING',created_at=self.clock().isoformat())
        intent['decision_price']=q['ask' if delta>0 else 'bid']
        row['pending']=intent; self.save(row,'intent_before_submit')
        sent=self.clock()
        intent['sent_at']=sent.isoformat()
        if purpose=='entry' and row.get('entry_signal_time'):
            target=entry_not_before(datetime.fromisoformat(row['entry_signal_time']),settings)
            self.store.monitor.record('submit',(sent-target).total_seconds()*1000)
        if row['mode']=='paper':
            price=fill_price(q['ask' if delta>0 else 'bid'],delta>0,settings)
            self.fill(row,intent,'paper-'+uuid4().hex,abs(delta),price)
            intent['state']='TRADED'; row['orders'].append(deepcopy(intent)); row['pending']=None
            self.save(row,'paper_fill'); return
        try:
            with self.store.monitor.measure('ack'):response=broker.submit(intent)
            if not isinstance(response,dict) or not response.get('orderId'):
                raise BrokerError('Missing order acknowledgement')
            intent['order_id']=str(response['orderId']); intent['state']=str(response.get('orderStatus','PENDING'))
            row['message']='Order acknowledged; waiting for verified fills'
        except Exception:
            intent['state']='UNCERTAIN'
            row['message']='Submission uncertain; look up correlation ID, never automatically resubmit'
        self.save(row,'submission_response')

    def step(self,row):
        broker=self.get_broker(); now=self.clock(); settings=Settings(**row['settings'])
        if broker.account!=row['account']: raise BrokerError('Saved session belongs to another Dhan account')
        self.consume(row)
        group=self.group(row)
        for other in group:
            if other['id']!=row['id'] and other.get('pending'):
                # Another basket's unjournalled fills must reconcile before we
                # compare aggregate positions or send another order.
                if other['mode']=='live':self.reconcile_order(other,broker)
                return
        linked=len(group)>1 or settings.directional_adjustment or settings.management_mode=='adaptive_v1' or bool(row.get('parent_id'))
        shared_exit=next((r.get('exit_reason') for r in group if r['exit_requested'] and r.get('exit_reason') in ('manual_exit','daily_loss','profit_target','stop_loss','square_off')),None)
        if linked and shared_exit:row.update(exit_requested=True,exit_reason=shared_exit)
        if linked and row['exit_requested'] and row.get('exit_reason') in ('manual_exit','daily_loss','profit_target','stop_loss','square_off'):
            self.group_exit(row,row['exit_reason'])
        with self.lock:
            trigger=self.latched.get(row['id'])
        if trigger:
            row.update(exit_requested=True,exit_reason=trigger)
        cutoff=now.strftime('%H:%M')>=settings.exit_time
        if cutoff and row['status']=='armed' and not row['legs'] and (settings.entry_confirmation=='price_action' or settings.bias_rule_version==2) and not row['exit_requested']:
            row.update(status='skipped',message='No completed price-action entry before square-off')
            self.save(row,'no_confirmation');return
        if cutoff and row['status']!='recovery': row.update(exit_requested=True,exit_reason=row['exit_reason'] or 'square_off')
        if row['pending']:
            if row['mode']=='paper':
                row['pending']['state']='CANCELLED'
                row['orders'].append(deepcopy(row['pending']))
                row.update(pending=None,status='recovery',message='Interrupted paper order recovered; resume to unwind recorded fills')
                self.save(row,'paper_recovery'); return
            self.reconcile_order(row,broker); return
        if row['date']!=now.date().isoformat():
            raise BrokerError('Prior-day session requires broker reconciliation; no new overnight orders are sent')
        if row['status']=='recovery' and not row['resume_requested'] and not row['exit_requested']: return
        if row['resume_requested']:
            if settings.management_mode=='adaptive_oi' and row['status']=='recovery':
                row.update(exit_requested=True,exit_reason='recovery_unwind')
            if row['mode']=='live': self.reconcile_positions(row,broker)
            row['resume_requested']=False
            # Partially entered sessions never resume opening exposure after a restart.
            if row['legs'] and any(l['qty']!=l['side']*row['quantity'] for l in row['legs']):
                row.update(exit_requested=True,exit_reason='recovery_unwind')
            row['status']='open' if row['legs'] else 'armed'
        if row['exit_requested'] and not any(l['qty'] for l in row['legs']):
            if row['mode']=='live' and row['legs']: self.reconcile_positions(row,broker)
            row.update(status='closed',pnl=round(row['cash'],2),message='Closed; actual strategy quantities are zero')
            self.save(row,'closed'); return
        if not time(9,15)<=now.time()<time(15,30):
            row['message']='Waiting for trading hours; any remaining exposure needs attention'
            self.save(row); return
        if settings.management_mode=='adaptive_oi' and not row['exit_requested']:
            selling_live.step(self,row,broker,settings,now)
            self.save(row)
            return
        scheduled=datetime.combine(now.date(),time.fromisoformat(settings.entry_time),IST)
        entry_base=datetime.fromisoformat(row['entry_signal_time']) if row.get('entry_signal_time') else scheduled
        entry_deadline=entry_base+timedelta(seconds=settings.entry_window_seconds)
        if row['status'] in ('preflight','entering') and now>entry_deadline:
            row.update(exit_requested=True,exit_reason='entry_timeout')
        if row['status']=='armed' and not row['exit_requested']:
            entry=scheduled
            if hasattr(broker,'start_stream'):broker.start_stream(now.date())
            if now<scheduled:return
            if settings.entry_confirmation=='price_action' or settings.bias_rule_version==2:
                if row.get('entry_signal_time'):
                    entry=datetime.fromisoformat(row['entry_signal_time'])
                else:
                    last=row.get('pa_last_poll')
                    # Always allow a fresh request at a minute boundary, even if
                    # the previous poll was just before the candle closed.
                    if last and datetime.fromisoformat(last).replace(second=0,microsecond=0)==now.replace(second=0,microsecond=0) and (now-datetime.fromisoformat(last)).total_seconds()<5:return
                    row['pa_last_poll']=now.isoformat()
                    try:
                        rows=realtime.candles(broker,now.date(),now)
                        with self.store.monitor.measure('signal'):entry,audit=first_entry(rows,[Bar.model_validate(v) for v in row.get('daily',[row['previous']])],
                            now.date(),settings,asof=now,scan_cache=self.scan_cache)
                    except MissingPatternData as exc:
                        row['message']='Waiting for complete Nifty candles: '+str(exc)
                        self.save(row);return
                    row['entry_confirmation']=audit
                    if entry is None:
                        row['message']='Price action: '+audit['stage'].replace('_',' ')
                        self.save(row);return
                    row['entry_signal_time']=entry.isoformat();row['bias']=audit['bias']
                    self.save(row,'price_action_confirmed')
                row['entry_not_before']=entry_not_before(entry,settings).isoformat()
                now=self.clock()
            if (now-entry).total_seconds()>settings.entry_window_seconds:
                row.update(status='skipped',message='Entry window missed; no trade')
                self.save(row,'missed_entry'); return
            quotes=self.get_quotes(row,broker,settings)
            q=quotes.get('13')
            if not quote_fresh(q,now,settings.quote_age_seconds,depth=False): raise BrokerError('Fresh Nifty spot is unavailable')
            row['spot']=q['ltp']
            if settings.selection_mode=='delta':
                try:
                    with self.store.monitor.measure('strike'):resolved,audit=live_delta_legs(broker,row['expiry'],row['bias'],settings,**({'asof':now} if settings.structure_filter else {}))
                except StructureRejected as exc:
                    row.update(status='skipped',message=str(exc));self.save(row,'structure_skipped');return
                row['selection']={**audit,'received_at':self.clock().isoformat()}
            else:
                with self.store.monitor.measure('strike'):resolved=broker.resolve(strikes(q['ltp'],row['bias'],settings),row['expiry'])
            row['legs']=[dict(**leg,qty=0) for leg in resolved]
            row['quantity']=settings.lots*row['legs'][0]['lot_size']
            row['exposure']=spread_exposure(row['legs'],row['quantity'])
            row['status']='preflight'; self.save(row,'contracts_selected')
        quotes=self.get_quotes(row,broker,settings)
        row['quotes']=quotes
        if row['status']=='preflight' and not row['exit_requested']:
            if any(not quote_fresh(quotes.get(l['security_id']),self.clock(),settings.quote_age_seconds) for l in row['legs']):
                row['message']='Waiting for fresh quotes on every strategy leg'; self.save(row); return
            prices={l['role']:quotes[l['security_id']]['ask' if l['side']>0 else 'bid'] for l in row['legs']}
            summary=payoff_summary(row['legs'],prices,row['quantity'])
            if not settings.min_credit<=summary['credit_points']<settings.wing_width:
                if row.get('parent_id') or settings.structure_filter:
                    row.update(status='skipped',message='Spread credit outside configured bounds');self.save(row,'credit_skipped');return
                raise BrokerError('Spread credit outside configured bounds')
            row.update(summary)
            if row.get('parent_id'):
                parent=self.store.get('session',row['parent_id'])
                if not parent or parent['exit_requested'] or parent['status']!='open':
                    row.update(exit_requested=True,exit_reason='original_not_open');self.save(row);return
                if settings.management_mode=='adaptive_v1':
                    try:
                        began=self.clock();chain=broker.chain(row['expiry']);received=self.clock()
                        if received-began>timedelta(seconds=settings.quote_age_seconds):raise ValueError('Greek request exceeded freshness limit')
                        positions=[dict(l,quantity=l['qty']) for book in self.group(row) for l in book['legs'] if l['qty']]
                        current=chain_exposure(chain,positions,received)
                        proposed=chain_exposure(chain,[dict(l,quantity=l['side']*row['quantity']) for l in row['legs']],received)
                        marks=[self.mark(book,quotes,settings) for book in self.group(row)]
                        pnl=sum(marks) if all(p is not None for p in marks) else None
                        allowed,message=hedge_gate(current['totals']['delta'],proposed['totals']['delta'],pnl)
                        row['adaptive_gate']=dict(allowed=allowed,reason=message,current=current,proposed=proposed)
                    except (ValueError,BrokerError) as exc:allowed=False;message='Current Greeks unavailable; no adjustment: '+str(exc)
                    if not allowed:
                        row.update(status='skipped',message=message);self.save(row,'adaptive_hedge_rejected');return
                if summary['expiry_max_loss']+parent.get('expiry_max_loss',0)>settings.capital_limit:
                    row.update(status='skipped',message='Adjustment exceeds combined capital limit');self.save(row,'adjustment_skipped');return
            if row['mode']=='live':
                self.reconcile_positions(row,broker)
                with self.store.monitor.measure('checks'):margin=broker.margin(row['legs'],row['quantity'],quotes)
                row['margin']=margin
                used=sum(r.get('margin',{}).get('required',0) for r in self.group(row) if r['id']!=row['id'] and r['status'] not in ('closed','skipped'))
                if margin['required']>min(margin['available'],settings.capital_limit-used): raise BrokerError('Required margin exceeds available funds or combined capital limit')
            row.update(status='entering',message='Entering hedges before short options'); self.save(row,'preflight_passed')
        pnl=self.mark(row,quotes,settings)
        if pnl is not None:
            row['pnl']=pnl
            if linked:
                group=self.group(row);marks=[self.mark(r,quotes,settings) for r in group]
                if all(p is not None for p in marks):
                    row['group_pnl']=round(sum(marks),2)
                    credit=sum(r['credit_cash'] for r in group if r.get('opened_at'))
                    if settings.management_mode=='adaptive_v1':credit=next((r['credit_cash'] for r in group if not r.get('parent_id') and r.get('opened_at')),0)
                    reason='daily_loss' if row['group_pnl']<=-settings.max_daily_loss else None
                    if not reason and credit and all(r['status'] in ('open','closed','skipped') for r in group):reason=exit_reason(row['group_pnl'],credit,settings)
                    if reason:self.group_exit(row,reason)
            elif row['status']=='open':
                reason=exit_reason(pnl,row['credit_cash'],settings)
                if reason: row.update(exit_requested=True,exit_reason=reason)
            elif row['status']=='entering' and pnl<=-settings.max_daily_loss:
                row.update(exit_requested=True,exit_reason='daily_loss')
        if row['exit_requested']:
            row['status']='exiting'
            # Shorts first, hedges last; actual filled quantity only.
            ordered=sorted(row['legs'],key=lambda l:l['side'])
            leg=next((l for l in ordered if l['qty']),None)
            if leg: self.send(row,leg,-leg['qty'],'exit',broker,quotes,settings)
        elif row['status']=='entering':
            leg=next((l for l in row['legs'] if l['qty']!=l['side']*row['quantity']),None)
            if leg:
                if leg['side']<0 and all(quote_fresh(quotes.get(l['security_id']),self.clock(),settings.quote_age_seconds) for l in row['legs']):
                    # Include actual paid hedges/filled shorts when assessing remaining entry credit.
                    projected={l['role']:(l['entry_value']/abs(l['qty']) if l['qty'] else quotes[l['security_id']]['ask' if l['side']>0 else 'bid']) for l in row['legs']}
                    if payoff_summary(row['legs'],projected,row['quantity'])['credit_points']<settings.min_credit:
                        row.update(exit_requested=True,exit_reason='credit_deteriorated')
                        self.save(row,'entry_aborted'); return
                self.send(row,leg,leg['side']*row['quantity']-leg['qty'],'entry',broker,quotes,settings)
            else:
                actual={l['role']:l['entry_value']/row['quantity'] for l in row['legs']}
                summary=payoff_summary(row['legs'],actual,row['quantity'])
                row.update(summary,status='open',message='Monitoring combined exit value',opened_at=now.isoformat())
                if summary['credit_points']<settings.min_credit:
                    row.update(exit_requested=True,exit_reason='credit_deteriorated')
        elif row['status']=='open':
            row['message']='Monitoring combined exit value' if pnl is not None else 'Stale option data: price exits cannot be evaluated'
            self.monitor_context(row,broker,settings)
            self.maybe_adjust(row,broker,settings)
        self.save(row)

    def run(self):
        while not self.stop.is_set():
            self.wake.clear()
            rows=self.active()
            for row in rows:
                with self.lock: self.current=deepcopy(row)
                try:
                    self.step(row)
                except Exception as exc:
                    row.update(status='recovery',message=str(exc) if isinstance(exc,(ValueError,RuntimeError)) else 'Execution interrupted; reconcile before resuming')
                    self.save(row,'recovery_required')
            if not rows:
                with self.lock: self.current=None
                if self.feed: self.feed.subscribe([])
            self.wake.wait(.5)

    def shutdown(self):
        self.stop.set(); self.wake.set()
        if self.feed: self.feed.close()
        if self.thread: self.thread.join(timeout=15)
        if not self.thread or not self.thread.is_alive(): self.store.release()
