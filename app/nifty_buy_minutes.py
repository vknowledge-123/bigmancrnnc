"""Read closed minutes off the order-monitoring thread. One cache per selected contract."""
import threading
from datetime import timedelta

from .dhan import MarketRateLimit
from .nifty_buy_risk import MINUTE


def closed_minutes(rows,asof):
    start=asof.replace(hour=9,minute=15,second=0,microsecond=0)
    end=min(asof,start.replace(hour=15,minute=30))
    result={}
    for bar in rows:
        stamp=bar.timestamp
        if start<=stamp and stamp+MINUTE<=end:
            if stamp in result or stamp.second or stamp.microsecond:
                raise ValueError('Invalid or duplicate Nifty minute')
            result[stamp]=bar
    return result


class BuyMinutes:
    def __init__(self,b,contract,day):
        self.broker=b
        self.contract={'security_id':contract['security_id']}
        self.day=day
        self.lock=threading.Lock()
        self.spot={}
        self.option={}
        self.issues={}
        self.next_at={}
        self.worker=None

    def refresh(self,now):
        for key in ('spot','option'):
            with self.lock:
                if self.next_at.get(key,now)>now:continue
            try:
                rows=(self.broker.spot_history(self.day) if key=='spot' else
                      self.broker.option_history(self.day,self.contract,include_open=True))
                candles=closed_minutes(rows,now)
                stream=getattr(self.broker,'stream',None)
                if stream and stream.day==self.day:
                    instrument=(0,'13') if key=='spot' else (2,str(self.contract['security_id']))
                    stream.seed(instrument,rows,now)
                minute=now.replace(second=0,microsecond=0)
                with self.lock:
                    # Do not overwrite previously finalized minutes on a late refresh.
                    previous=getattr(self,key)
                    updated={**candles,**previous}
                    setattr(self,key,updated)
                    if minute-MINUTE in updated:
                        self.next_at[key]=minute+MINUTE
                        self.issues.pop(key,None)
                    else:
                        self.next_at[key]=now+timedelta(seconds=5)
                        self.issues[key]=f'Waiting for closed {key} candle'
            except Exception as exc:
                delay=exc.retry_after if isinstance(exc,MarketRateLimit) else 10
                with self.lock:
                    self.issues[key]=f'{key} history delayed, retrying'
                    self.next_at[key]=now+timedelta(seconds=delay)

    def poll(self,now):
        stream=getattr(self.broker,'stream',None)
        if stream and stream.day==self.day:
            key=(2,str(self.contract['security_id']))
            stream.subscribe([key])
            spot=stream.history((0,'13'),now)
            premium=stream.history(key,now)
            if spot and premium:return spot,premium,''
            with self.lock:
                for name,ready in (('spot',spot),('option',premium)):
                    if ready:
                        setattr(self,name,ready)
                        self.next_at[name]=now.replace(second=0,microsecond=0)+MINUTE
                        self.issues.pop(name,None)
        with self.lock:
            due=any(self.next_at.get(k,now)<=now for k in ('spot','option'))
            if due and (not self.worker or not self.worker.is_alive()):
                self.worker=threading.Thread(target=self.refresh,args=(now,),daemon=True,name='nifty-buy-minutes')
                self.worker.start()
            return self.spot,self.option,' / '.join(self.issues.values())


def minute_cache(ex,b,contract,day):
    cache=getattr(ex,'buy_minutes',None)
    if cache is None or (cache.broker,cache.day,cache.contract['security_id'])!=(b,day,contract['security_id']):
        cache=ex.buy_minutes=BuyMinutes(b,contract,day)
    return cache
