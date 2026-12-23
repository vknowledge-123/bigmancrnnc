from uuid import uuid4
from fastapi import Depends
from .models import Dataset
from .hybrid_models import HybridRequest,PairHistoryRequest
from .hybrid_research import merge_history,expiry_coverage,study
from .history import download_history


def register_hybrid_api(app,store,jobs,require,broker,save_dataset):
    def load(payload):
        datasets=[]
        for key in payload.dataset_ids:
            raw=store.get('dataset',key)
            if not raw:raise ValueError('Dataset not found: '+key)
            datasets.append(Dataset.model_validate(raw))
        return merge_history(datasets,payload.start_date,payload.end_date)

    @app.post('/api/hybrid/coverage',dependencies=[Depends(require)])
    def coverage(payload:HybridRequest):
        ds=load(payload)
        return dict(sessions=expiry_coverage(ds),sources=ds.metadata['sources'])

    @app.post('/api/compare-hybrids',dependencies=[Depends(require)])
    def compare(payload:HybridRequest):
        ds=load(payload)
        def work(progress,cancel):
            result=study(ds,payload,progress,cancel)
            if cancel():raise ValueError('Research cancelled')
            result['dataset_ids']=payload.dataset_ids;result['research_request']=payload.model_dump(mode='json')
            key=uuid4().hex;store.put('backtest',key,result)
            return dict(backtest_id=key,metrics=result['metrics'],comparison_status=result['comparison']['status'])
        return jobs.start('hybrid research',work)

    @app.post('/api/data/dhan-pair',dependencies=[Depends(require)])
    def pair_history(payload:PairHistoryRequest):
        client=broker()
        def work(progress,cancel):
            total=sum((2*r.strike_range+1)*2 for r in (payload.near,payload.far));done=0;datasets=[]
            for r in (payload.near,payload.far):
                offset=done
                datasets.append(download_history(client,r,lambda n,t,m:progress(offset+n,total,f'{r.expiry_date}: {m}'),cancel))
                done+=(2*r.strike_range+1)*2
            if cancel():raise ValueError('Download cancelled')
            day=payload.near.session_date;combined=merge_history(datasets,day,day)
            combined.name=f'Nifty {day} / {payload.near.expiry_date} + {payload.far.expiry_date}'
            combined.source='dhan_rolling'
            combined.metadata.update(paired_download=payload.model_dump(mode='json'),
                expiry_mapping='USER_CONFIRMED: rolling API does not return absolute expiry',
                coverage_note='Both expiries downloaded; synchronized selected-contract coverage is checked only during replay. Missing bars remain incomplete.')
            return save_dataset(combined)
        return jobs.start('paired history',work)
