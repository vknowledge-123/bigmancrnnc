"""Long stock-option execution; exits are triggered by the cash underlying."""
from datetime import datetime,time,timedelta
from uuid import uuid4
from .models import Bar,IST
from .price_action import shortcut_rejection
from .opening_stock_signals import gap_rejection,is_gap_retracement
from . import realtime
from .dhan import BrokerError,quote_fresh,limit_price
from .stock_options import option_master,select_atm,premium_plan
from .stock_strategy import protection_levels,fill,cost,holding_deadline
from .stock_nifty_stop import live_reference,live_trigger


def enter_option(ex,r,b,market,s,selected,audit,known,eligible):
    now=ex.clock();direction=1 if r['bias']=='bullish' else -1
    setup=r['setup']
    if 'option_contract' not in setup:
        try:
            with ex.store.monitor.measure('strike'):
                stream=getattr(b,'stream',None)
                contracts=(stream and stream.stock_options.get(str(selected['security_id']))) or option_master(b)
                setup['option_contract']=select_atm(contracts,selected,audit['candle']['close'],now.date(),r['bias'])
        except ValueError as exc:
            if str(exc).startswith('No exact'):ex.reset(r,str(exc));ex.save(r);return
            raise
        ex.save(r,'stock_option_contract_frozen')
    contract=setup['option_contract']
    underlying=market.quote(selected['security_id'])
    if not quote_fresh(underlying,ex.clock(),s.quote_age_seconds):raise BrokerError('Fresh underlying quote unavailable')
    snapshots=realtime.quotes(b,[contract['security_id']],s.quote_age_seconds);q=snapshots.get(contract['security_id']);nifty=snapshots.get('13')
    if not quote_fresh(q,ex.clock(),s.quote_age_seconds):raise BrokerError('Fresh stock-option bid/ask unavailable')
    signal=None if setup.get('reentry') else setup['nifty_confirmation']
    need_spot=(s.nifty_cost_sl_enabled and s.nifty_cost_sl_points) or (signal and signal.get('single_sweep_entry')) or is_gap_retracement(signal)
    if need_spot and not quote_fresh(nifty,ex.clock(),s.quote_age_seconds,False):raise BrokerError('Fresh Nifty entry reference unavailable')
    spot=nifty.get('ltp') if nifty else None
    blocked=gap_rejection(signal,ex.clock(),price=spot) or shortcut_rejection(signal,spot)
    if blocked:
        ex.reset(r,blocked,ex.clock())
        ex.save(r,'opening_range_rejected')
        return
    if (q['ask']-q['bid'])/q['ask']*10000>s.max_spread_bps:raise BrokerError('Stock-option bid/ask spread exceeds configured limit')
    price=limit_price(q,1,contract['tick_size'],s.limit_buffer_ticks) if r['mode']=='live' else fill(q['ask'],1,s)
    try:
        with ex.store.monitor.measure('risk'):
            budget=premium_plan(price,contract,s)
            levels=protection_levels(underlying['ltp'],direction,Bar.model_validate(audit['candle']),selected['tick_size'],s)
    except ValueError as exc:ex.reset(r,str(exc));ex.save(r);return
    if r['mode']=='live':
        ex.checks(b,r,known,contract['security_id'],1,budget['quantity'],price,'NSE_FNO','selected stock option')
    ex.consume(r);now=ex.clock()
    if r['exit_requested'] or (setup.get('reentry') and now>datetime.fromisoformat(setup['deadline'])) or now>known+timedelta(seconds=s.entry_window_seconds) or now.time()>=time.fromisoformat(s.nifty.exit_time):return
    if not all(quote_fresh(x,now,s.quote_age_seconds,depth) for x,depth in [(q,True),(underlying,True)]+([(nifty,False)] if need_spot else [])):
        raise BrokerError('Entry snapshots became stale during stock-option checks')
    t=dict(selected,**budget,**levels)
    t.update(contract,decision_price=q['ask'],underlying_security_id=selected['security_id'],underlying_tick_size=selected['tick_size'],
        underlying_entry=underlying['ltp'],underlying_side=direction,bias=r['bias'],entry=price,entry_limit=price,side=1,
        nifty_entry=nifty['ltp'] if s.nifty_cost_sl_enabled and s.nifty_cost_sl_points else None,correlation='sto-'+uuid4().hex[:24],
        submitted_at=now.isoformat(),entry_time=now.isoformat(),entry_not_before=eligible.isoformat(),
        sector_sync=setup.get('sector_sync'),stock_confirmation=audit,nifty_confirmation=setup['nifty_confirmation'],ranking_time=setup['ranking_time'],
        cash=0.,fees=0.,qty=0,entry_qty=0,entry_value=0.,fills={},bracket=[])
    t.update(selected_stock=dict(selected),reentry=bool(setup.get('reentry')),reentry_deadline=setup['deadline'] if setup.get('reentry') else None)
    place_option(ex,r,b,t,price,s,now)


def place_option(ex,r,b,t,price,s,now):
    deadline=holding_deadline(now,s);t['holding_deadline']=deadline.isoformat() if deadline else None
    r['current']=t;r['status']='entering';r['message']='Submitting option entry';ex.save(r,'stock_option_entry_intent')
    if r['mode']=='live':
        ex.submitted(t)
        with ex.store.monitor.measure('ack'):response=b.submit(dict(security_id=t['security_id'],delta=t['quantity'],price=price,correlation=t['correlation']))
        if not isinstance(response,dict) or not response.get('orderId'):raise BrokerError('Stock-option entry acknowledgement uncertain; never resubmit')
        t['order_id']=str(response['orderId']);ex.save(r,'stock_option_entry_acknowledged')
    else:
        t['simulated']=True
        ex.submitted(t);ex.filled(t,price)
        fee=cost(price,t['quantity'],s)
        t.update(qty=t['quantity'],entry_qty=t['quantity'],entry_value=price*t['quantity'],cash=-price*t['quantity']-fee,fees=fee,counted=True)
        r['status']='open';r['message']='Paper option filled. Monitoring exit levels.';ex.save(r,'stock_option_paper_fill')


def manage_option(ex,r,b,market,s):
    t=r['current'];now=ex.clock();direction=t['underlying_side']
    deadline=holding_deadline(datetime.fromisoformat(t['submitted_at']),s)
    if deadline and now>=deadline:t.setdefault('exit_reason','max_holding_time')
    if now.date().isoformat()!=r['date'] or now.time()>=time.fromisoformat(s.nifty.exit_time):t['exit_reason']='square_off'
    if r['exit_requested']:t['exit_reason']='manual_exit'
    # Once a filled position has been reconciled, let fresh ticks evaluate
    # exits between broker polls. Every exit still runs _exit_live's fresh sync.
    synced=ex.last_option_sync
    recent=(r['status']=='open' and synced and synced[0]==(r['id'],t.get('correlation')) and
            0<=(now-synced[1]).total_seconds()<1 and not t.get('exit_reason') and
            not t.get('active_orders') and not t.get('exit_intent') and
            t['entry_qty']==t['quantity']==t['qty'] and getattr(b,'stream',None))
    if r['mode']=='live' and not recent:
        parent=ex._sync(r,b,s)
        ex.last_option_sync=((r['id'],t.get('correlation')),ex.clock()) if parent['orderStatus']=='TRADED' else None
        if parent['orderStatus'] in ('REJECTED','CANCELLED','EXPIRED'):
            if not t['entry_qty']:ex._finish(r,s,'Entry '+parent['orderStatus'].lower());return
            if t['qty']:t['exit_reason']='partial_entry_cancelled'
        if not t['qty'] and t['entry_qty'] and not t['active_orders']:
            ex._finish(r,s,t.get('exit_reason','option_exit'));return
        if parent['orderStatus'] not in ('TRADED','CANCELLED','REJECTED','EXPIRED','CLOSED') and (now-datetime.fromisoformat(t['submitted_at'])).total_seconds()>s.order_timeout_seconds:
            t['exit_reason']='entry_timeout'
    if t.get('instrument')=='OPTIDX':
        try:snapshots=realtime.quotes(b,[t['security_id']],s.quote_age_seconds,exits=True)
        except BrokerError:snapshots={}
        underlying=snapshots.get('13');q=snapshots.get(t['security_id'])
    else:
        try:underlying=market.quote(t['underlying_security_id']) if market else b.equity_quotes([t['underlying_security_id']]).get(t['underlying_security_id'])
        except BrokerError:underlying=None
        try:q=realtime.quotes(b,[t['security_id']],s.quote_age_seconds,exits=True).get(t['security_id'])
        except BrokerError:q=None
    now=ex.clock()
    if deadline and now>=deadline:t.setdefault('exit_reason','max_holding_time')
    if now.date().isoformat()!=r['date'] or now.time()>=time.fromisoformat(s.nifty.exit_time):t['exit_reason']='square_off'
    if r['exit_requested']:t['exit_reason']='manual_exit'
    if quote_fresh(q,now,s.quote_age_seconds):
        t['last_quote']=q
        r['pnl']=round(r['realized']+t['cash']+t['qty']*q['bid']-(cost(q['bid'],t['qty'],s) if t['qty'] else 0),2)
        if r['pnl']<=-s.daily_loss_limit and not t.get('exit_reason'):t['exit_reason']='daily_loss'
    if t.get('instrument')=='OPTIDX':
        if t['qty'] and not t.get('exit_reason'):
            from .nifty_buy_execution import monitor
            monitor(ex,r,b,s,now,underlying,q)
    elif quote_fresh(underlying,now,s.quote_age_seconds,False) and t['qty'] and not t.get('exit_reason'):
        t.pop('underlying_issue',None);t['last_underlying_quote']=underlying;price=underlying['ltp']
        if direction*(price-t['stop'])<=0:t['exit_reason']='cost_sl' if t['cost_sl_active'] else 'stop'
        elif direction*(price-t['target'])>=0:t['exit_reason']='target'
        elif not t['cost_sl_active']:
            nifty_hit=live_trigger(b,t,ex.clock,s)
            price_hit=s.cost_sl_enabled and direction*(price-t['cost_sl_trigger'])>=0 and direction*(t['cost_sl_trigger']-t['target'])<0
            if nifty_hit or price_hit:
                t.update(stop=t['cost_sl_stop'],cost_sl_active=True,cost_sl_activated_at=now.isoformat(),cost_sl_source='nifty_points' if nifty_hit else 'stock_r_multiple')
                ex.save(r,'stock_option_underlying_cost_sl')
                if direction*(price-t['stop'])<=0:t['exit_reason']='cost_sl'
    elif not quote_fresh(underlying,now,s.quote_age_seconds,False):t['underlying_issue']='Underlying quote stale; timed/manual exits remain active'
    if t.get('exit_reason'):
        r['status']='exiting'
        if r['mode']=='live':ex._exit_live(r,b,s)
        elif quote_fresh(q,now,s.quote_age_seconds):
            price=fill(q['bid'],-1,s);fee=cost(price,t['qty'],s)
            t['cash']+=t['qty']*price-fee;t['fees']+=fee;t['qty']=0;t['exit']=price
            ex._finish(r,s,t['exit_reason'])
    else:
        r['status']='open' if t['qty'] else 'entering'
        r['message']=t.get('underlying_issue') or 'Monitoring underlying exit levels and actual option fills'
        if t.get('instrument')=='OPTIDX':
            r['message']=t.get('underlying_issue') or 'Monitoring option premium SL, Nifty target and trailing triggers'
            if t.get('minute_issue'):r['message']+=' / '+t['minute_issue']
            if not quote_fresh(q,now,s.quote_age_seconds):
                r['message']+=' (option quote unavailable, P&L may be stale)'
