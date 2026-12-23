import threading
import multiprocessing
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path
import __main__

_context=threading.local()


def replay_cpu(fn,*args,**kwargs):
    # Only pure signal computations cross this boundary. No broker, store,
    # credentials or order callbacks are serialized to the child.
    pool=getattr(_context,'pool',None)
    if pool is None:return fn(*args,**kwargs)
    return pool.submit(fn,*args,**kwargs).result()

from uuid import uuid4


class Jobs:
    def __init__(self,store):
        self.store=store
        self.lock=threading.Lock()
        self.active={}
        self.pool=None

    def recover(self):
        """Only the process holding the workbench lock may interrupt saved jobs."""
        for job in self.store.list('job'):
            if job['status']=='running':
                job.update(status='interrupted',message='Application restarted. Start the job again.')
                self.store.put('job',job['id'],job)

    def start(self, kind, work):
        with self.lock:
            self.active={key:item for key,item in self.active.items() if item[1].is_alive()}
            if self.active:
                raise ValueError('A data/backtest job is running; wait or cancel it first')
            key=uuid4().hex
            cancel=threading.Event()
            state=dict(id=key,kind=kind,status='running',processed=0,total=0,message='Starting')
            self.store.put('job',key,state)
            def progress(done,total,message):
                state.update(processed=done,total=total,message=message)
                self.store.put('job',key,state)
            def run():
                if (self.store.owner and Path(getattr(__main__,'__file__','') or '').is_file()
                        and ('backtest' in kind or 'comparison' in kind)):
                    with self.lock:
                        if self.pool is None:
                            self.pool=ProcessPoolExecutor(max_workers=1,mp_context=multiprocessing.get_context('spawn'))
                        _context.pool=self.pool
                try:
                    value=work(progress,cancel.is_set)
                    state.update(status='complete',result=value,message='Complete')
                    if kind=='history':
                        state['message']='Rolling download complete; backtests check fixed-contract coverage and try exact history for gaps'
                    if isinstance(value,dict) and value.get('metrics',{}).get('incomplete'):
                        state['message']=f'Finished with {value["metrics"]["incomplete"]} incomplete session(s); inspect data issues'
                    elif isinstance(value,dict) and value.get('metrics',{}).get('skipped') and not value['metrics'].get('trades'):
                        state['message']='No entries; inspect the skipped sessions and confirmation details'
                    if isinstance(value,dict) and value.get('comparison_status')=='no_eligible_winner':
                        state['message']='No eligible training winner; inspect data gaps and skips. Validation was not run.'
                    elif isinstance(value,dict) and value.get('comparison_status')=='validation_incomplete':
                        state['message']='Validation has data gaps; partial P&L is not a valid comparison.'
                    elif isinstance(value,dict) and value.get('comparison_status')=='validation_no_trades':
                        state['message']='Validation lacks trades for one or both strategies; no performance conclusion.'
                except Exception as exc:
                    state.update(status='cancelled' if cancel.is_set() else 'failed',message=str(exc) if isinstance(exc,(ValueError,RuntimeError)) else 'Job failed; inspect input data and retry')
                self.store.put('job',key,state)
            thread=threading.Thread(target=run,daemon=True,name=f'{kind}-{key[:6]}')
            self.active[key]=(cancel,thread)
            thread.start()
            return state

    def cancel(self,key):
        with self.lock:
            if key in self.active:
                self.active[key][0].set()

    def shutdown(self):
        with self.lock:
            for cancel,_ in self.active.values():
                cancel.set()
            if self.pool:self.pool.shutdown(wait=False,cancel_futures=True)
