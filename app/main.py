import csv
import io
import os
import threading
from contextlib import asynccontextmanager
from datetime import timedelta
from pathlib import Path
from uuid import uuid4

from fastapi import Depends, FastAPI, HTTPException, Request, Response
from fastapi.exceptions import RequestValidationError
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import Field

from .auth import Auth
from .backtest import run_backtest, compare_strikes
from .spread_research import combine_datasets,compare_spreads
from .hybrid_api import register_hybrid_api
from .models import SpreadComparisonRequest
from .backtest_history import run_with_history
from .delta_selection import add_entry_greeks
from .dhan import Dhan, BrokerError, MarketPacing
from .execution import Executor
from .history import demo_dataset, download_history, download_fixed_history, complete_contract_history, parse_csv, validate_dataset
from .jobs import Jobs
from .models import BacktestRequest, CompleteHistoryRequest, FixedHistoryRequest, Credentials, Dataset, HistoryRequest, Login, Model, Settings, StartRequest, now_ist
from .store import Store
from .nifty_bias import daily_bias
from .strategy import bias_from, previous_candle, strikes
from .stock_broker import StockBroker
from .stock_execution import StockExecutor
from .stock_market import StockMarket
from .nifty_buy_api import register_buy_api
from .stock_api import register_stock_api
from .gas_api import register_gas
from .bitcoin import register_bitcoin

STATIC=Path(__file__).parent/'static'


class CSVImport(Model):
    name: str=Field(min_length=1,max_length=100)
    text: str=Field(min_length=1,max_length=25_000_000)


class MergeRequest(Model):
    dataset_ids: list[str]=Field(min_length=2,max_length=100)
    name: str=Field(min_length=1,max_length=100)


def create_app(root=None, start_worker=True, broker_factory=Dhan):
    store=Store(root or os.environ.get('CONDOR_DATA_DIR',str(Path(__file__).parent.parent/'data')))
    auth=Auth(store); jobs=Jobs(store)
    holder={}; broker_lock=threading.RLock()
    pacing=MarketPacing()

    def broker():
        with broker_lock:
            if 'client' in holder:return holder['client']
            credentials=store.credentials()
            if not credentials: raise ValueError('Save Dhan credentials in Connection first')
            holder['client']=broker_factory(credentials,store.root)
            if hasattr(holder['client'],'market_pacing'):holder['client'].market_pacing=pacing
            if start_worker and broker_factory is Dhan:
                holder['client'].start_stream=start_stream
            return holder['client']

    executor=Executor(store,broker)
    engine_lock=threading.RLock()
    stock_holder={}
    def stock_broker():
        with broker_lock:
            if 'client' in stock_holder:return stock_holder['client']
            credentials=store.credentials()
            if not credentials:raise ValueError('Save Dhan credentials in Connection first')
            stock_holder['client']=StockBroker(credentials,store.root)
            stock_holder['client'].market_pacing=pacing
            if start_worker and broker_factory is Dhan:
                stock_holder['client'].start_stream=start_stream
            return stock_holder['client']
    def stop_stream():
        stream=stock_holder.pop('stream',None)
        if stream:stream.close()

    def start_stream(day):
        from .realtime import Stream
        now=now_ist()
        if now.date()!=day or now.hour<8 or now.hour*60+now.minute>=931:return
        with broker_lock:
            stream=stock_holder.get('stream')
            if stream is None or stream.stop.is_set() or stream.day!=day:
                stop_stream()
                stream=Stream(stock_broker(),store,stock_executor.wake)
                stock_holder['stream']=stream
                stream.secondary_wake=executor.wake
                stock_holder['client'].stream=stream
                stream.start()
            if 'client' in holder:holder['client'].stream=stream
            stream.keep_alive()
            return stream

    def stock_market(client,members,day,clock):
        if hasattr(client,'start_stream'):client.start_stream(day)
        return StockMarket(client,members,day,clock,daily_cache=app.state.stock_data.cached_daily,
                           reconciliation_store=store)
    stock_executor=StockExecutor(store,stock_broker,market_factory=stock_market)

    @asynccontextmanager
    async def lifespan(app):
        if start_worker:
            store.acquire()
        try:
            if start_worker:
                jobs.recover()
                executor.launch()
                stock_executor.launch()
            yield
        finally:
            app.state.bitcoin.feed.close()
            stop_stream()
            jobs.shutdown()
            stock_executor.shutdown()
            executor.shutdown()

    app=FastAPI(title='Nifty Condor Workbench',version='1.0.0',lifespan=lifespan,docs_url=None,redoc_url=None,openapi_url=None)
    from .latency import register_updates
    register_updates(app,store,auth)
    app.state.store=store; app.state.executor=executor; app.state.jobs=jobs
    app.state.stock_executor=stock_executor

    @app.middleware('http')
    async def local_security(request,call_next):
        host=request.url.hostname
        if host not in ('localhost','127.0.0.1','::1','testserver'):
            return JSONResponse({'detail':'Local-only application. Use http://127.0.0.1:8010'},status_code=403)
        if request.client and request.client.host not in ('127.0.0.1','::1','localhost','testclient'):
            return JSONResponse({'detail':'Remote connections are disabled'},status_code=403)
        if request.method not in ('GET','HEAD','OPTIONS'):
            origin=request.headers.get('origin')
            if (origin and origin.rstrip('/')!=str(request.base_url).rstrip('/')) or request.headers.get('sec-fetch-site')=='cross-site':
                return JSONResponse({'detail':'Cross-origin request blocked'},status_code=403)
            if request.headers.get('x-condor-request')!='1':
                return JSONResponse({'detail':'Missing request protection header'},status_code=403)
            try: length=int(request.headers.get('content-length','0'))
            except ValueError: length=30_000_001
            if length>30_000_000:
                return JSONResponse({'detail':'Request exceeds 30 MB'},status_code=413)
        result=await call_next(request)
        result.headers['Cache-Control']='no-store'
        result.headers['X-Content-Type-Options']='nosniff'
        result.headers['X-Frame-Options']='DENY'
        result.headers['Content-Security-Policy']="default-src 'self'; script-src 'self'; style-src 'self' 'unsafe-inline'; img-src 'self' data:; connect-src 'self'; frame-ancestors 'none'; base-uri 'self'; form-action 'self'"
        return result

    def require(request:Request):
        if not auth.valid(request.cookies.get('condor_session')):
            raise HTTPException(401,'Sign in to the local workbench')

    app.state.stock_data=register_stock_api(app,store,stock_broker,jobs,stock_executor,require,engine_lock,executor)
    from . import selling_history
    selling_history.register(app,app.state.stock_data,broker,jobs,require)
    register_buy_api(app,store,jobs,require,stock_broker,stock_executor,engine_lock)
    register_gas(app,store,broker,require)
    app.state.bitcoin=register_bitcoin(app,store,require)
    from .ma_service import register_ma_gap
    register_ma_gap(app,store,require)

    @app.exception_handler(ValueError)
    async def value_error(request,exc):
        return JSONResponse({'detail':str(exc)},status_code=400)

    @app.exception_handler(BrokerError)
    async def broker_error(request,exc):
        return JSONResponse({'detail':str(exc)},status_code=502)

    @app.exception_handler(RequestValidationError)
    async def validation_error(request,exc):
        return JSONResponse({'detail':[dict(loc=e['loc'],msg=e['msg']) for e in exc.errors()]},status_code=422)

    @app.exception_handler(Exception)
    async def unknown_error(request,exc):
        return JSONResponse({'detail':'Internal error. No broker payload or credentials are exposed.'},status_code=500)

    @app.get('/health')
    def health(): return dict(app='Nifty Condor Workbench',ok=True,history_workflow=2)

    @app.get('/')
    def home(): return FileResponse(STATIC/'index.html')

    @app.post('/api/login')
    def login(payload:Login,response:Response):
        token=auth.login(payload.password)
        response.set_cookie('condor_session',token,httponly=True,samesite='strict',max_age=43200)
        return dict(ok=True)

    @app.post('/api/logout',dependencies=[Depends(require)])
    def logout(request:Request,response:Response):
        auth.logout(request.cookies.get('condor_session')); response.delete_cookie('condor_session')
        return dict(ok=True)

    @app.get('/api/state',dependencies=[Depends(require)])
    def state():
        credentials=store.credentials()
        return dict(now=now_ist().isoformat(),history_workflow=2,stock_engine_available=True,delta_selection_available=True,credit_spread_available=True,price_action_available=True,price_action_activation_available=True,price_action_entry_delay_seconds=1,settings=Settings.model_validate({'pa_pattern_version':2,'bias_rule_version':2,'directional_adjustment':True,**store.get('settings','default',{})}).model_dump(),
            selling_oi_recovery=True,selling_entry_trial=True,connected=bool(credentials),client_id=credentials['client_id'] if credentials else '',
            sessions=store.list('session',50),jobs=store.list('job',10),datasets=store.list('dataset_summary'),
            websocket=bool(executor.feed and executor.feed.connected),
            live_running=any(r['mode']=='live' for r in executor.active()+stock_executor.active()))

    @app.post('/api/settings',dependencies=[Depends(require)])
    def save_settings(payload:Settings):
        store.put('settings','default',payload.model_dump()); return dict(ok=True)

    @app.post('/api/credentials',dependencies=[Depends(require)])
    def credentials(payload:Credentials):
        with engine_lock, broker_lock:
            if executor.active() or stock_executor.active(): raise ValueError('Exit/reconcile active sessions before changing credentials')
            stop_stream()
            store.credentials(payload.model_dump()); holder.clear();stock_holder.clear()
            if executor.feed: executor.feed.close(); executor.feed=None
        return dict(ok=True)

    @app.get('/api/market',dependencies=[Depends(require)])
    def market():
        b=broker(); today=now_ist().date()
        daily=b.daily(today-timedelta(days=15),today);previous=previous_candle(daily,today)
        info=daily_bias(daily,today,2)
        q=b.quotes().get('13')
        return dict(previous=previous.model_dump(mode='json'),bias=info['bias'],daily_bias=info,spot=q,
                    expiries=b.expiries(),contracts=b.master())

    @app.get('/api/chain/{expiry}',dependencies=[Depends(require)])
    def chain(expiry:str):
        from datetime import date
        return broker().chain(date.fromisoformat(expiry))

    @app.post('/api/sessions',dependencies=[Depends(require)])
    def arm(payload:StartRequest):
        with engine_lock:
            if stock_executor.active():raise ValueError('Finish the active stock session first')
            return executor.arm(payload)

    @app.post('/api/sessions/{key}/{action}',dependencies=[Depends(require)])
    def command(key:str,action:str): return executor.command(key,action)

    @app.get('/api/sessions/{key}/events',dependencies=[Depends(require)])
    def events(key:str): return store.events(key)

    def save_dataset(dataset):
        validate_dataset(dataset)
        key=uuid4().hex
        store.put('dataset',key,dataset.model_dump(mode='json'))
        dates=sorted({b.timestamp.date().isoformat() for b in dataset.spot})
        summary=dict(name=dataset.name,source=dataset.source,start=dates[0],end=dates[-1],sessions=len(dates),
            option_bars=len(dataset.options),metadata=dataset.metadata)
        store.put('dataset_summary',key,summary)
        return dict(dataset_id=key,**summary)

    register_hybrid_api(app,store,jobs,require,broker,save_dataset)

    @app.post('/api/data/import',dependencies=[Depends(require)])
    def import_csv(payload:CSVImport):
        return jobs.start('import',lambda progress,cancel:save_dataset(parse_csv(payload.text,payload.name)))

    @app.post('/api/data/json',dependencies=[Depends(require)])
    def import_json(payload:Dataset): return save_dataset(payload)

    @app.post('/api/data/demo',dependencies=[Depends(require)])
    def demo(): return jobs.start('demo',lambda progress,cancel:save_dataset(demo_dataset()))

    @app.post('/api/data/merge',dependencies=[Depends(require)])
    def merge(payload:MergeRequest):
        def work(progress,cancel):
            sources=[]; groups={'daily':{},'spot':{},'options':{}}
            for i,key in enumerate(dict.fromkeys(payload.dataset_ids)):
                if cancel(): raise ValueError('Merge cancelled')
                raw=store.get('dataset',key)
                if not raw: raise ValueError('Dataset not found')
                ds=Dataset.model_validate(raw); sources.append(ds.source)
                progress(i+1,len(payload.dataset_ids),f'Merging {ds.name}')
                for kind in groups:
                    for bar in getattr(ds,kind):
                        k=(bar.timestamp.date(),) if kind=='daily' else (bar.timestamp,)
                        if kind=='options': k+=(bar.expiry,bar.strike,bar.option_type)
                        old=groups[kind].get(k)
                        if old is not None and old!=bar: raise ValueError('Conflicting candles: do not merge different vendors or expiry mappings for the same contract')
                        groups[kind][k]=bar
            if 'demo' in sources and any(s!='demo' for s in sources): raise ValueError('Artificial demo prices cannot be merged with historical market data')
            source=sources[0] if len(set(sources))==1 else 'csv'
            ds=Dataset(name=payload.name,source=source,**{k:list(v.values()) for k,v in groups.items()},metadata={'merged_from':payload.dataset_ids,'expiry_mapping':'Inherited from source datasets; verify each historical expiry mapping'})
            return save_dataset(ds)
        return jobs.start('merge',work)

    @app.post('/api/data/dhan',dependencies=[Depends(require)])
    def download(payload:HistoryRequest):
        b=broker()
        return jobs.start('history',lambda progress,cancel:save_dataset(download_history(b,payload,progress,cancel)))

    @app.get('/api/data/available-expiries',dependencies=[Depends(require)])
    def history_expiries():
        rows=broker().master()
        return [dict(expiry=expiry,lot_sizes=sorted({r['lot_size'] for r in rows if r['expiry']==expiry}))
                for expiry in sorted({r['expiry'] for r in rows})]

    @app.post('/api/data/dhan-fixed',dependencies=[Depends(require)])
    def download_fixed(payload:FixedHistoryRequest):
        b=broker()
        def work(progress,cancel):
            dataset=download_fixed_history(b,payload,progress,cancel)
            replay=BacktestRequest(dataset_id='new',start_date=payload.session_date,
                end_date=payload.session_date,settings=payload.settings)
            result=run_backtest(dataset,replay,progress,cancel)
            if cancel(): raise ValueError('Download cancelled')
            saved=save_dataset(dataset)
            key=uuid4().hex; result['dataset_id']=saved['dataset_id']
            store.put('backtest',key,result)
            return dict(backtest_id=key,dataset_id=saved['dataset_id'],metrics=result['metrics'])
        return jobs.start('fixed history + backtest',work)

    @app.get('/api/data/template',dependencies=[Depends(require)])
    def template():
        content='kind,timestamp,open,high,low,close,volume,expiry,strike,option_type,lot_size\n'
        content+='daily,2026-10-23T00:00:00+05:30,24900,25100,24800,25000,0,,,,\n'
        content+='spot,2026-10-26T09:25:00+05:30,25000,25010,24990,25005,0,,,,\n'
        content+='option,2026-10-26T09:25:00+05:30,50,52,48,49,1000,2026-10-29,24850,PE,50\n'
        return Response(content,media_type='text/csv',headers={'Content-Disposition':'attachment; filename="format-example-not-complete-data.csv"'})

    @app.post('/api/backtests',dependencies=[Depends(require)])
    def backtest(payload:BacktestRequest):
        raw=store.get('dataset',payload.dataset_id)
        if not raw: raise ValueError('Dataset not found')
        def work(progress,cancel):
            original=Dataset.model_validate(raw)
            if payload.settings.management_mode=='adaptive_oi':
                from .selling_replay import replay_dataset
                dataset=original
                result=replay_dataset(original,payload,progress,cancel,
                    option_loader=selling_history.option_loader(app.state.stock_data,broker,payload,cancel,progress),
                    futures=lambda ds:selling_history.daily_series(store,broker,ds),
                    minutes=lambda day:selling_history.minutes(app.state.stock_data,broker,day,cancel))
            else:
                result,dataset=run_with_history(original,payload,broker,progress,cancel)
            if cancel(): raise ValueError('Backtest cancelled')
            dataset_id=save_dataset(dataset)['dataset_id'] if dataset is not original else payload.dataset_id
            key=uuid4().hex; result['dataset_id']=dataset_id
            store.put('backtest',key,result)
            return dict(backtest_id=key,dataset_id=dataset_id,metrics=result['metrics'])
        return jobs.start('backtest',work)

    @app.post('/api/compare-spreads',dependencies=[Depends(require)])
    def spread_comparison(payload:SpreadComparisonRequest):
        datasets=[]
        for key in payload.dataset_ids:
            raw=store.get('dataset',key)
            if not raw:raise ValueError('Dataset not found: '+key)
            datasets.append(Dataset.model_validate(raw))
        dataset=combine_datasets(datasets,payload)
        def work(progress,cancel):
            result=compare_spreads(dataset,payload,progress,cancel)
            if cancel():raise ValueError('Comparison cancelled')
            key=uuid4().hex;result['dataset_ids']=payload.dataset_ids
            result['research_request']=payload.model_dump(mode='json')
            store.put('backtest',key,result)
            return dict(backtest_id=key,metrics=result['metrics'],comparison_status=result['comparison']['status'])
        return jobs.start('spread comparison',work)

    @app.post('/api/compare',dependencies=[Depends(require)])
    def compare(payload:BacktestRequest):
        raw=store.get('dataset',payload.dataset_id)
        if not raw: raise ValueError('Dataset not found')
        def work(progress,cancel):
            result=compare_strikes(Dataset.model_validate(raw),payload,progress,cancel)
            key=uuid4().hex; result['dataset_id']=payload.dataset_id
            store.put('backtest',key,result)
            return dict(backtest_id=key,metrics=result['metrics'])
        return jobs.start('comparison',work)

    @app.post('/api/data/complete-contracts',dependencies=[Depends(require)])
    def complete_contracts(payload:CompleteHistoryRequest):
        raw=store.get('dataset',payload.dataset_id)
        if not raw: raise ValueError('Dataset not found')
        b=broker()
        def work(progress,cancel):
            dataset=complete_contract_history(b,Dataset.model_validate(raw),payload,progress,cancel)
            result=run_backtest(dataset,payload,progress,cancel)
            if cancel(): raise ValueError('Contract download cancelled')
            saved=save_dataset(dataset)
            key=uuid4().hex; result['dataset_id']=saved['dataset_id']
            store.put('backtest',key,result)
            return dict(backtest_id=key,dataset_id=saved['dataset_id'],metrics=result['metrics'])
        return jobs.start('contract history + backtest',work)

    @app.get('/api/backtests/{key}',dependencies=[Depends(require)])
    def get_backtest(key:str):
        result=store.get('backtest',key)
        if not result: raise HTTPException(404,'Backtest not found')
        if any(d.get('legs') and 'entry_greeks' not in d for d in result['days']):
            raw=store.get('dataset',result.get('dataset_id',''))
            if raw: add_entry_greeks(Dataset.model_validate(raw),result)
        return result

    @app.get('/api/backtests/{key}/csv',dependencies=[Depends(require)])
    def export(key:str):
        result=get_backtest(key)
        stream=io.StringIO()
        fields=['date','strategy','status','bias','expiry','spot','quantity','credit_cash','pnl','fees','reason','entry_time','entry_price_bar_time','entry_fill_model','exit_time']
        writer=csv.DictWriter(stream,fieldnames=fields,extrasaction='ignore'); writer.writeheader(); writer.writerows(result['days'])
        return Response(stream.getvalue(),media_type='text/csv',headers={'Content-Disposition':'attachment; filename="backtest.csv"'})

    @app.post('/api/jobs/{key}/cancel',dependencies=[Depends(require)])
    def cancel_job(key:str): jobs.cancel(key); return dict(ok=True)

    @app.get('/api/openapi.json',dependencies=[Depends(require)])
    def schema(): return app.openapi()

    app.mount('/static',StaticFiles(directory=STATIC),name='static')
    return app


app=create_app()
