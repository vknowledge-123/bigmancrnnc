"""Dhan near-month Nifty daily history, keyed by completed IST trading date."""
import csv
import threading
from datetime import date, timedelta

import httpx

from .dhan import BrokerError, bars
from .models import Bar, now_ist


MASTER='https://images.dhan.co/api-data/api-scrip-master-detailed.csv'
LOCK=threading.Lock()


def near_contract(rows,today):
    candidates=set()
    for row in rows:
        if (row.get('EXCH_ID'),row.get('SEGMENT'),row.get('INSTRUMENT'),row.get('UNDERLYING_SYMBOL'))!=('NSE','D','FUTIDX','NIFTY'):
            continue
        expiry=date.fromisoformat(row['SM_EXPIRY_DATE'][:10])
        if expiry>=today:candidates.add((expiry,str(row['SECURITY_ID'])))
    if not candidates:raise BrokerError('No active Nifty futures reference in Dhan master')
    expiry,sid=min(candidates)
    if not sid.isdigit() or sum(item[0]==expiry for item in candidates)!=1:
        raise BrokerError('Ambiguous Nifty futures security ID')
    return dict(security_id=sid,expiry=str(expiry),asof=str(today))


def reference(store,today):
    saved=store.get('nifty_future_ref',str(today))
    if saved:return saved
    try:
        with httpx.stream('GET',MASTER,timeout=35) as response:
            response.raise_for_status()
            result=near_contract(csv.DictReader(response.iter_lines()),today)
    except httpx.HTTPError:
        raise BrokerError('Unable to load Dhan Nifty futures instrument master') from None
    store.put('nifty_future_ref',str(today),result)
    return result


def daily_series(store,broker,dates):
    """The current reference requests the provider's continuous daily series, never a trade."""
    wanted=sorted(set(dates))
    if not wanted:return []
    today=now_ist().date()
    if wanted[-1]>=today:raise ValueError('Futures bias requires completed trading sessions')
    with LOCK:
        found={d:store.get('nifty_future_day',str(d)) for d in wanted}
        missing=[d for d in wanted if not found[d]]
        if missing:
            client=broker()
            contract=reference(store,today)
            start,end=missing[0],missing[-1]+timedelta(days=1)
            raw=client.call('POST','/charts/historical',dict(securityId=contract['security_id'],
                exchangeSegment='NSE_FNO',instrument='FUTIDX',expiryCode=1,oi=False,
                fromDate=str(start),toDate=str(end)),'history')
            updates={}
            for bar in bars(raw):
                day=bar.timestamp.date()
                if not start<=day<end:continue
                if day in updates:raise ValueError(f'Duplicate Nifty futures session {day}')
                updates[day]=dict(candle=bar.model_dump(mode='json'),reference=contract)
            for day in missing:
                if day in updates:
                    found[day]=updates[day]
                    store.put('nifty_future_day',str(day),updates[day])
        return [Bar.model_validate(found[d]['candle']) for d in wanted if found[d]]
