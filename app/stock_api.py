import csv
import io
from uuid import uuid4
from typing import Literal
from fastapi import Depends,HTTPException
from fastapi.responses import Response
from .stock_models import StockSettings,UniverseImport,StockHistoryRequest,StockBacktestRequest,StockStartRequest,EngineChoice,stock_defaults,StockOptionArchiveImport
from .stock_data import StockData,parse_universe,resolve_nifty50,validate_engine_universe
from .stock_backtest import run_stock_backtest
from .stock_sectors import sector_policy
from .nifty_futures import daily_series


def saved_stock_settings(store,engine):
    defaults=stock_defaults(engine).model_dump(mode='json')
    if engine=='stock_options':defaults.update(store.get('stock_settings','nifty50',{}),engine='stock_options')
    saved=store.get('stock_settings',engine if engine!='stocks' else 'default',defaults)
    saved.setdefault('sector_filter_version',1 if engine!='stocks' else 0)
    saved.setdefault('reentry_rule_version',1)
    saved['early_low_rule_version']=3
    saved['early_low_trend_rule']='higher_highs'
    if engine!='stocks':saved['max_trades']=min(2,saved.get('max_trades',2))
    saved.setdefault('opening_gap_filter_version',1 if engine!='stocks' else 0)
    saved.setdefault('opening_setups_version',1)
    saved.setdefault('nifty_cost_sl_points',60)
    saved['nifty']={'entry_confirmation':'price_action','entry_time':'09:16','pa_pattern_version':2,'bias_rule_version':2,**saved.get('nifty',{})}
    return StockSettings.model_validate(saved)


def register_stock_api(app,store,broker,jobs,executor,require,engine_lock,option_executor):
    data=StockData(store);auth=[Depends(require)]
    def get(kind,key):
        value=store.get(kind,key)
        if value is None:raise HTTPException(404,'Stock record not found')
        return value

    @app.get('/api/stocks/state',dependencies=auth)
    def state(engine:Literal['stocks','nifty50','stock_options']='stocks'):
        base='nifty50' if engine=='stock_options' else engine
        universes=[{k:r[k] for k in ('id','name','total','included','excluded','unresolved')} for r in store.summaries('stock_universe','engine name total included excluded unresolved'.split()) if r.get('engine','stocks')==base]
        datasets=[{k:r[k] for k in ('id','name','start','end','universe_id','status','issues')} for r in store.summaries('stock_dataset','engine name start end universe_id status issues'.split()) if r.get('engine','stocks')==base]
        results=[dict(id=r['id'],dataset_name=r['dataset_name'],start=r['start'],end=r['end'],metrics=r['metrics']) for r in store.summaries('stock_backtest','engine dataset_name start end metrics'.split()) if r.get('engine','stocks')==engine][:30]
        settings=saved_stock_settings(store,engine)
        return dict(engine=store.get('engine','default',{'engine':'stocks'})['engine'],settings=settings.model_dump(mode='json'),
            profile=engine,option_archives=[dict(id=r['id'],name=r['name']) for r in store.summaries('stock_option_archive','name'.split())],sector_policy=sector_policy(settings.sector_membership_version),universes=universes,datasets=datasets,results=results,sessions=store.recent('stock_session','engine',engine,30,'stocks'),jobs=store.list('job',12))

    @app.post('/api/engine',dependencies=auth)
    def choose(payload:EngineChoice):
        with engine_lock:
            if executor.active() or option_executor.active():raise ValueError('Finish the active engine session before switching engines')
            store.put('engine','default',payload.model_dump());return dict(ok=True)

    @app.post('/api/stocks/settings',dependencies=auth)
    def settings(payload:StockSettings):store.put('stock_settings',payload.engine if payload.engine!='stocks' else 'default',payload.model_dump(mode='json'));return dict(ok=True)

    @app.get('/api/stocks/option-expiries',dependencies=auth)
    def option_expiries():
        from .stock_options import option_master
        return sorted({r['expiry'] for r in option_master(broker())})

    @app.post('/api/stocks/option-archives',dependencies=auth)
    def option_archive(payload:StockOptionArchiveImport):
        from .stock_options import validate_archive
        raw=validate_archive(payload.text);key=uuid4().hex
        store.put('stock_option_archive',key,dict(raw,name=payload.name))
        return dict(option_archive_id=key)

    @app.post('/api/stocks/nifty50/universe',dependencies=auth)
    def nifty50_universe():
        def work(progress,cancel):
            progress(0,1,'Resolving the supplied 50 symbols against Dhan NSE EQ instruments')
            result=resolve_nifty50(broker().equity_master())
            if cancel():raise ValueError('Universe import cancelled')
            key=uuid4().hex;store.put('stock_universe',key,result)
            progress(1,1,'Nifty 50 snapshot saved')
            return dict(stock_universe_id=key,included=result['included'],unresolved=result['unresolved'])
        return jobs.start('stock Nifty 50 universe',work)

    @app.post('/api/stocks/universes',dependencies=auth)
    def universe(payload:UniverseImport):
        def work(progress,cancel):
            progress(0,1,'Resolving CSV ISINs against Dhan NSE EQ instruments')
            result=parse_universe(payload.text,payload.name,broker().equity_master())
            if cancel():raise ValueError('Universe import cancelled')
            key=uuid4().hex;store.put('stock_universe',key,result)
            progress(1,1,'Universe imported')
            return dict(stock_universe_id=key,included=result['included'],excluded=result['excluded'],unresolved=result['unresolved'])
        return jobs.start('stock universe',work)

    @app.get('/api/stocks/universes/{key}',dependencies=auth)
    def universe_detail(key:str):return get('stock_universe',key)

    @app.post('/api/stocks/history',dependencies=auth)
    def history(payload:StockHistoryRequest):
        b=broker()
        return jobs.start('stock history',lambda progress,cancel:data.download(b,payload.universe_id,payload.start_date,payload.end_date,progress,cancel))

    @app.post('/api/stocks/backtests',dependencies=auth)
    def backtest(payload:StockBacktestRequest):
        saved=get('stock_dataset',payload.dataset_id) if payload.dataset_id else None
        universe=saved['universe'] if saved else get('stock_universe',payload.history.universe_id)
        validate_engine_universe(universe,payload.settings.engine)
        if payload.option_history_source=='rolling' and payload.option_expiry and str(payload.option_expiry)<saved['end']:
            raise ValueError('Historical expiry must be on or after every session in this dataset; split datasets at expiry boundaries')
        def work(progress,cancel):
            provider=None
            dataset=saved
            dataset_id=payload.dataset_id
            if payload.history:
                h=payload.history
                record=data.download(broker(),h.universe_id,h.start_date,h.end_date,progress,cancel)
                dataset_id=record['stock_dataset_id']
                dataset=get('stock_dataset',dataset_id)
            if dataset.get('issues'):raise ValueError('Stock history has missing data. Retry the same range to reuse completed downloads.')
            if payload.settings.engine=='stock_options':
                from .stock_options import OptionHistory,ArchivedOptionHistory
                if payload.option_history_source in ('rolling','auto'):
                    from .stock_option_rolling import RollingStockOptionHistory
                    from .historical_stock_contracts import HistoricalStockContractMaster
                    master=HistoricalStockContractMaster(store,[r['symbol'] for r in dataset['universe']['rows'] if r['status']=='included'],cancel,progress) if payload.option_metadata_source=='automatic' else None
                    calendar=None
                    if payload.option_history_source=='auto':
                        from .strategy import previous_candle
                        daily=data.read(dataset['nifty_daily'])
                        calendar={bar.timestamp.date():previous_candle(daily,bar.timestamp.date()).timestamp.date()
                                  for bar in daily if dataset['start']<=str(bar.timestamp.date())<=dataset['end']}
                        if not calendar:raise ValueError('No trading sessions in this stock history range')
                    provider=RollingStockOptionHistory(data,broker(),payload.option_expiry,payload.option_expiry_code,payload.option_historical_units,cancel,progress,master,calendar=calendar)
                else:
                    provider=ArchivedOptionHistory(dict(get('stock_option_archive',payload.option_archive_id),id=payload.option_archive_id),payload.option_expiry) if payload.option_archive_id else OptionHistory(data,broker(),payload.option_expiry,cancel)
            replay_dataset=data.with_previous_nifty_minutes(dataset,broker(),cancel) if payload.settings.needs_previous_nifty_minutes() and payload.settings.backtest_direction=='auto' else dataset
            if payload.settings.sector_sync_enabled:replay_dataset=data.with_sector_indices(replay_dataset,broker(),cancel,progress)
            result=run_stock_backtest(data,replay_dataset,payload.settings,progress,cancel,provider,
                                      lambda dates:daily_series(store,broker,dates),
                                      broker if replay_dataset.get('source')=='dhan_equity' else None)
            if provider:
                result['option_history']=dict(expiry=str(payload.option_expiry) if payload.option_expiry else 'Resolved per session from historical master',contracts=provider.used,source='dhan_expired_rolling' if payload.option_history_source=='rolling' else 'verified_archive' if payload.option_archive_id else 'dhan_fixed_contracts')
                if payload.option_history_source=='auto':
                    result['option_history'].update(source='Dhan listed or rolling MONTH 1',catalogs=provider.master.summaries,
                        metadata_basis='NSE_SESSION_CONTRACT_MASTER')
                    result['assumptions']=[line.replace('Historical expiry is explicitly supplied; verify it is the actual nearest expiry for the session.',
                        'The pre-open NSE master determines each ranked stock nearest monthly expiry. Expired prices use Dhan MONTH 1, matched by actual strike. Listed prices use the exact contract.') for line in result['assumptions']]
                    result['coverage']='partial' if result['metrics']['incomplete'] else 'complete'
                if payload.option_history_source=='rolling':
                    basis='NSE_SESSION_CONTRACT_MASTER' if provider.master else 'USER_VERIFIED expiry/series and historical lot/tick sizes'
                    result['option_history'].update(expiry_code=payload.option_expiry_code,historical_units=[r.model_dump() for r in payload.option_historical_units],metadata_basis=basis)
                    if provider.master:result['option_history']['catalogs']=provider.master.summaries
                    result['assumptions'].append('Expired premiums: Dhan MONTH series, ATM +/-3, actual strikes joined per minute. The selected strike stays fixed; missing coverage is incomplete. Metadata source: '+basis+'. Automatic lookup uses the session-dated NSE master for the entire universe and resolves the ranked stock, monthly expiry, ATM contract, lot size and tick size without current-master fallback.')
            if cancel():raise ValueError('Stock backtest cancelled')
            key=uuid4().hex;result['dataset_id']=dataset_id;store.put('stock_backtest',key,result)
            return dict(stock_backtest_id=key,metrics=result['metrics'])
        return jobs.start('stock backtest',work)

    @app.get('/api/stocks/backtests/{key}',dependencies=auth)
    def result(key:str):return get('stock_backtest',key)

    @app.get("/api/stocks/backtests/{key}/daily.csv",dependencies=auth)
    def daily_report(key:str):
        from .daily_report import daily_csv
        return daily_csv(result(key)["days"])

    @app.get('/api/stocks/backtests/{key}/csv',dependencies=auth)
    def export(key:str):
        result=get('stock_backtest',key);stream=io.StringIO()
        fields=['max_stock_match_enabled','stock_matched_candles','stock_match_total','stock_match_pct','sector_sync_selected','sector_sync_return_pct','sector_sync_match_pct','reentry','reentry_deadline','symbol','instrument','expiry','strike','option_type','lot_size','lots','history_source','expiry_code','metadata_basis','selection_reference_time','selection_known_at','master_session','master_date','master_published_at','master_source','master_sha256','exchange_contract_id','underlying_entry','underlying_side','nifty_entry','cost_sl_source','rank','sector','sector_filter_version','selection_reason','bias','side','quantity','ranking_time','session_open','opening_gap_pct','opening_gap_filter_version','change_pct','previous_close','entry_time','entry_price_bar_time','entry_fill_model','entry','initial_stop','stop','target','cost_sl_trigger','cost_sl_active','cost_sl_activated_at','cost_sl_trigger_bar','cost_sl_ambiguous_bar','holding_deadline','exit_time','exit_price_bar_time','exit_time_model','exit','reason','gross_pnl','fees','pnl']
        writer=csv.DictWriter(stream,fieldnames=fields,extrasaction='ignore');writer.writeheader();writer.writerows(result['trades'])
        return Response(stream.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="stock-backtest.csv"'})

    @app.post('/api/stocks/sessions',dependencies=auth)
    def start(payload:StockStartRequest):
        with engine_lock:return executor.arm(payload)

    @app.post('/api/stocks/sessions/{key}/{action}',dependencies=auth)
    def command(key:str,action:str):return executor.command(key,action)

    @app.get('/api/stocks/sessions/{key}/events',dependencies=auth)
    def events(key:str):get('stock_session',key);return store.events(key)

    return data
