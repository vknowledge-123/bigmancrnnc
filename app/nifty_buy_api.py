import csv
import io
from calendar import monthrange
from datetime import date, timedelta
from typing import Literal
from uuid import uuid4

from fastapi import Depends, HTTPException
from fastapi.responses import Response
from pydantic import Field, model_validator

from .early_low_context import last_two_hours
from .history import validate_dataset
from .models import Dataset, Model, OptionBar, now_ist
from .nifty_buy import BuyControls, BuySettings, snapshot
from .nifty_buy_backtest import run, setup_performance
from .nifty_futures import daily_series
from .stock_api import saved_stock_settings


class BuyStart(Model):
    mode: Literal['paper','live']='paper'
    live_confirmation: str=''
    settings: BuySettings
    universe_id: Literal['NIFTY']='NIFTY'


PRESETS={'1m':1,'3m':3,'6m':6,'1y':12}


def range_start(end,months):
    """Trailing calendar months ending on the inclusive Through date."""
    exclusive=end+timedelta(days=1)
    year,month=divmod(exclusive.year*12+exclusive.month-1-months,12)
    return date(year,month+1,min(exclusive.day,monthrange(year,month+1)[1]))


class BuyReplay(Model):
    period: Literal['custom','1m','3m','6m','1y']='custom'
    allow_entry_delay: bool=False
    use_intraday_gap_range: bool=False
    include_early_long: bool=False
    include_round_sweep: bool=False
    supplement_csv: str | None=Field(default=None,max_length=2_000_000)
    dataset_id: str | None=Field(default=None,min_length=1,max_length=100)
    start_date: date | None=None
    end_date: date | None=None
    settings: BuySettings

    @model_validator(mode='after')
    def selection(self):
        if self.use_intraday_gap_range and self.settings.backtest_direction!='auto':
            raise ValueError('Regular-session gap retracement requires automatic Nifty setups')
        if self.dataset_id:
            if (self.start_date or self.end_date or self.period!='custom' or self.supplement_csv is not None
                    or self.allow_entry_delay or self.include_early_long or self.include_round_sweep or self.use_intraday_gap_range):
                raise ValueError('Select a saved dataset or a date range')
            return self
        today=now_ist().date()
        if self.period in PRESETS and not self.end_date:
            self.end_date=today-timedelta(days=1)
        if not self.end_date or self.end_date>=today:
            raise ValueError('Use completed trading days before today')
        if self.period in PRESETS:
            start=range_start(self.end_date,PRESETS[self.period])
            if self.start_date and self.start_date!=start:
                raise ValueError('Start date does not match the chosen period')
            self.start_date=start
        if not self.start_date or self.end_date<self.start_date:
            raise ValueError('Choose an ordered Nifty trading date range')
        if self.start_date<range_start(self.end_date,60):
            raise ValueError('Choose at most five years per run')
        return self


def register_buy_api(app,store,jobs,require,broker,executor,engine_lock):
    auth=[Depends(require)]
    prefix='/api/nifty-buy'
    def config(controls=None):
        cash=saved_stock_settings(store,'nifty50')
        if controls is None:
            saved=store.get('nifty_buy_settings','default',{})
            # Migrate saved defaults only. Stale clients must reload the new
            # stop basis before arming. Historical results keep their snapshots.
            if saved.get('stop_mode') in ('spot','swing_spot'):
                saved=dict(saved,stop_mode='swing_premium')
            controls=BuyControls.model_validate(saved)
        return snapshot(cash,controls)
    def check(settings):
        current=config()
        if settings!=current:raise ValueError('Settings have changed. Refresh and review before starting.')
        return current

    from .nifty_signals import register_signals
    register_signals(app,store,auth,broker,config,executor)

    @app.get(prefix+'/state',dependencies=auth)
    def state():
        s=config()
        datasets=[{k:d[k] for k in ('id','name','start','end','option_bars','source')}
                  for d in store.summaries('dataset_summary','id name start end option_bars source'.split()) if d['option_bars']]
        return dict(latest_completed_date=now_ist().date()-timedelta(days=1),settings=s.model_dump(mode='json'),enabled=s.enabled_entry_setups(),datasets=datasets,
                    sessions=store.recent('stock_session','engine','nifty_buy',10),
                    jobs=store.recent('job','kind','nifty_buy_backtest',4),
                    results=store.list('nifty_buy_summary',40))

    @app.post(prefix+'/settings',dependencies=auth)
    def save(controls:BuyControls):
        s=config(controls)
        store.put('nifty_buy_settings','default',controls.model_dump(mode='json'))
        return s

    @app.post(prefix+'/sessions',dependencies=auth)
    def arm(payload:BuyStart):
        with engine_lock:
            check(payload.settings)
            return executor.arm(payload)

    @app.post(prefix+'/backtests',dependencies=auth)
    def start(payload:BuyReplay):
        s=check(payload.settings)
        if payload.include_round_sweep:
            if s.backtest_direction!='auto':raise ValueError('Select Cash setups for the round sweep replay')
            s=s.model_copy(update={'nifty':s.nifty.model_copy(update={'round_sweep_enabled':True})})
        if payload.include_early_long:
            if s.backtest_direction!='auto':raise ValueError('Select Cash setups for the early long replay')
            enabled=s.enabled_entry_setups()
            if 'early_low_rejection' not in enabled:
                s=s.model_copy(update={'entry_setups':enabled+['early_low_rejection']})
        if payload.dataset_id and not store.get('dataset_summary',payload.dataset_id):raise ValueError('Select saved Nifty option history')
        def saved_run(progress,cancel):
            dataset=validate_dataset(Dataset.model_validate(store.get('dataset',payload.dataset_id)))
            def previous(prior):
                day=prior.timestamp.date()
                def fetch():
                    if dataset.source not in ('dhan_fixed','dhan_rolling'):
                        raise ValueError('Previous Nifty session minutes unavailable for this dataset')
                    rows=broker().spot_history(day)
                    last_two_hours(prior,rows)
                    return rows
                data=app.state.stock_data
                chunk=data.chunk(f'v1:NIFTY:minute:{day}:{day}',fetch,cancel)
                return data.read(chunk,day)
            def option_rows(day,expiry,strike,kind):
                # Use the historical lot size, never substitute the current lot size.
                sizes={x.lot_size for x in dataset.options if x.timestamp.date()==day and x.expiry==expiry}
                if len(sizes)!=1:raise ValueError('Historical lot size unavailable or inconsistent')
                data=app.state.stock_data
                def fetch():
                    if expiry<now_ist().date():
                        raise ValueError(f'Missing expired {expiry} {strike} {kind} minutes. Import exact historical premiums.')
                    client=broker()
                    contract=client.resolve([dict(strike=strike,option_type=kind)],expiry)[0]
                    return client.option_history(day,contract,include_open=True)
                chunk=data.chunk(f'v1:OPTIDX:minute:{expiry}:{strike}:{kind}:{day}',fetch,cancel)
                return [OptionBar(**b.model_dump(),expiry=expiry,strike=strike,option_type=kind,lot_size=next(iter(sizes)))
                        for b in data.read(chunk,day)]
            loader=option_rows if dataset.source in ('dhan_rolling','dhan_fixed') else None
            return run(dataset,s,progress,cancel,previous,loader,lambda dates:daily_series(store,broker,dates),
                       reconciliation_store=store if loader else None)

        def work(progress,cancel):
            if payload.dataset_id:
                result=saved_run(progress,cancel)
            else:
                from .nifty_buy_range import run_range
                result=run_range(app.state.stock_data,broker,payload.start_date,payload.end_date,s,progress,cancel,
                                 payload.supplement_csv,allow_entry_delay=payload.allow_entry_delay,
                                 use_intraday_gap_range=payload.use_intraday_gap_range)
                result["period"]=payload.period
                result["early_long_enabled"]='early_low_rejection' in s.enabled_entry_setups()
                if payload.include_early_long:result['dataset_name']+=' | Early long included'
                if result.get('delayed_entries'):result['dataset_name']+=f" | {result['delayed_entries']} delayed"
            if cancel():raise ValueError('Backtest cancelled')
            key=uuid4().hex
            result.update(id=key,dataset_id=payload.dataset_id,created_at=now_ist().isoformat())
            store.put('nifty_buy_result',key,result)
            store.put('nifty_buy_summary',key,dict(name=result['dataset_name'],metrics=result['metrics'],created_at=result['created_at']))
            return dict(nifty_buy_id=key,metrics=result['metrics'])
        return jobs.start('nifty_buy_backtest',work)

    @app.get(prefix+'/backtests/{key}',dependencies=auth)
    def result(key:str):
        row=store.get('nifty_buy_result',key)
        if not row:raise HTTPException(404,'Nifty buying result unavailable')
        if 'setup_performance' not in row:
            row['setup_performance']=setup_performance(row['sessions'])
        # Old reports wrote the rejected second attempt over the first exit.
        # Recover the display from the recorded trade without changing the saved run.
        for day in row['sessions']:
            if (day['status']=='complete' and len(day['trades'])==1 and
                    day.get('reason')=='Premium swing stop must be positive and below entry to size the trade'):
                day['reentry_rejected']=day['reason']
                day['reason']=day['trades'][0]['reason']
        return row

    @app.get(prefix+'/backtests/{key}/setups.csv',dependencies=auth)
    def setups_report(key:str):
        output=io.StringIO()
        fields='setup trades reentries wins losses flat win_rate net_pnl avg_net_pnl max_drawdown'.split()
        writer=csv.DictWriter(output,fieldnames=fields,extrasaction='ignore')
        writer.writeheader()
        writer.writerows(result(key)['setup_performance'])
        return Response(output.getvalue(),media_type='text/csv',
                        headers={'Content-Disposition':'attachment; filename="nifty-option-setups.csv"'})

    @app.get(prefix+'/backtests/{key}/missing.csv',dependencies=auth)
    def missing_report(key:str):
        from .nifty_buy_gaps import template
        return Response(template(result(key)['sessions']),media_type='text/csv',
                        headers={'Content-Disposition':'attachment; filename="nifty-missing-premiums.csv"'})

    @app.get("/api/nifty-buy/backtests/{key}/daily.csv",dependencies=auth)
    def daily_report(key:str):
        from .daily_report import daily_csv
        return daily_csv(result(key)["sessions"],include_lot_size=True)

    @app.get(prefix+'/backtests/{key}/csv',dependencies=auth)
    def export(key:str):
        output=io.StringIO()
        fields='date bias reentry entry_time expiry strike option_type history_source master_date master_sha256 exchange_contract_id security_id lot_size lots quantity sizing_mode sizing_stop sizing_estimate unit_risk risk_per_lot risk_budget planned_risk risk_lots sizing_limit reference_close underlying_entry initial_stop_basis initial_stop swing_source stop_reference swing_time swing_level swing_known_at swing_option_low swing_buffer sizing_swing_stop spot_swing_time spot_swing_level stop_basis stop cost_sl_activated_at trail_activated_at trail_level trail_exit_known target entry exit_time exit exit_source reason gross_pnl fees pnl setup'.split()
        fields.extend(['scheduled_entry_time','entry_delay_minutes','entry_price_source','sizing_proxy'])
        writer=csv.DictWriter(output,fieldnames=fields,extrasaction='ignore')
        writer.writeheader()
        for day in result(key)['sessions']:writer.writerows(day['trades'])
        return Response(output.getvalue(),media_type='text/csv',
                        headers={'Content-Disposition':'attachment; filename="nifty-option-buys.csv"'})
