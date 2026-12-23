"""Backtest orchestration with optional exact-contract history completion."""
from datetime import date

from .backtest import run_backtest
from .dhan import BrokerError
from .history import complete_contract_history, download_fixed_history, validate_dataset
from .models import CompleteHistoryRequest, FixedHistoryRequest


def run_with_history(dataset, request, broker_factory, progress=lambda *a:None, cancelled=lambda:False):
    result=run_backtest(dataset,request,progress,cancelled)
    if dataset.source not in ('dhan_rolling','dhan_fixed'):
        return result,dataset
    completed=dataset; client=None; spot_attempts=[]
    for day in [d for d in result['days'] if d.get('spot_data_issue')]:
        if cancelled():raise ValueError('Backtest cancelled')
        session=date.fromisoformat(day['date'])
        attempt=dict(date=day['date'],status='unavailable')
        try:
            progress(0,1,f'{session}: completing Nifty spot minutes')
            if client is None:client=broker_factory()
            fresh=[b for b in client.spot_history(session) if b.timestamp.date()==session]
            index={b.timestamp:b for b in completed.spot};seen=set();added=0
            for bar in fresh:
                if bar.timestamp in seen:raise ValueError('Duplicate minute in downloaded Nifty spot history')
                seen.add(bar.timestamp)
                if bar.timestamp in index and index[bar.timestamp]!=bar:
                    raise ValueError('Downloaded Nifty spot candle conflicts with saved history; original data retained')
                if bar.timestamp not in index:index[bar.timestamp]=bar;added+=1
            if not added:raise ValueError('Dhan did not return the missing Nifty spot minutes')
            completed=validate_dataset(completed.model_copy(update={
                'spot':sorted(index.values(),key=lambda b:b.timestamp),
                'name':completed.name[:75]+' [spot completed]',
                'metadata':{**completed.metadata,'spot_completed_from':request.dataset_id}}))
            attempt.update(status='downloaded',added_minutes=added)
        except (BrokerError,ValueError) as exc:
            if cancelled():raise ValueError('Backtest cancelled') from None
            attempt['message']=str(exc)
        spot_attempts.append(attempt)
    if completed is not dataset:result=run_backtest(completed,request,progress,cancelled)
    def finish(output):
        for attempt in spot_attempts:
            day=next(d for d in output['days'] if d['date']==attempt['date'])
            if attempt['status']=='downloaded':
                attempt['status']='still_incomplete' if day.get('spot_data_issue') else 'complete'
            day['spot_history_completion']=attempt
        if spot_attempts:output['spot_history_completion']=spot_attempts
        return output,completed
    missing=[d for d in result['days'] if d['status']=='incomplete' and (d.get('data_issue') or d.get('selection_issue'))]
    if not missing:
        return finish(result)
    attempts=[]
    for day in missing:
        if cancelled(): raise ValueError('Backtest cancelled')
        session=date.fromisoformat(day['date'])
        expiry=date.fromisoformat(day['expiry'])
        sizes={b.lot_size for b in completed.options if b.timestamp.date()==session and b.expiry==expiry}
        attempt={'date':day['date'],'status':'unavailable'}
        try:
            if len(sizes)!=1 or next(iter(sizes))<=1:
                raise ValueError('Confirm historical units per lot using the manual exact-contract download')
            repair=CompleteHistoryRequest(**{
                **request.model_dump(),'start_date':session,'end_date':session,
                'historical_lot_size':next(iter(sizes))})
            progress(0,4,f'{session}: completing fixed-contract history')
            if client is None: client=broker_factory()
            if day.get('selection_issue'):
                fresh=download_fixed_history(client,FixedHistoryRequest(session_date=session,expiry_date=expiry,
                    historical_lot_size=repair.historical_lot_size,settings=request.settings),progress,cancelled)
                index={(b.timestamp,b.expiry,b.strike,b.option_type):b for b in completed.options}
                index.update({(b.timestamp,b.expiry,b.strike,b.option_type):b for b in fresh.options})
                metadata={**completed.metadata,**fresh.metadata,'completed_from':request.dataset_id,
                          'delta_sessions':{**completed.metadata.get('delta_sessions',{}),**fresh.metadata.get('delta_sessions',{})}}
                completed=validate_dataset(completed.model_copy(update={'options':list(index.values()),'metadata':metadata,
                    'name':completed.name[:80]+' [delta history]'}))
            else:
                completed=complete_contract_history(client,completed,repair,progress,cancelled)
            attempt.update(status='downloaded',message='Downloaded selected strategy contracts; replay validates required minutes')
        except (BrokerError,ValueError) as exc:
            if cancelled(): raise ValueError('Backtest cancelled') from None
            attempt['message']=str(exc)
        attempts.append(attempt)
    if completed is not dataset:
        result=run_backtest(completed,request,progress,cancelled)
    for attempt in attempts:
        day=next(d for d in result['days'] if d['date']==attempt['date'])
        if attempt['status']=='downloaded':
            attempt['status']='complete' if day['status']!='incomplete' else 'still_incomplete'
        day['history_completion']=attempt
    result['history_completion']=attempts
    return finish(result)
