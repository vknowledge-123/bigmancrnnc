"""Dhan v2 REST adapter. Mutating order calls are never automatically retried."""
import csv
import io
import math
import threading
import time
from email.utils import parsedate_to_datetime
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_CEILING, ROUND_FLOOR

import httpx

from .models import Bar, IST, now_ist


class BrokerError(RuntimeError):
    pass


class MarketRateLimit(BrokerError):
    """A read-only data request can be repeated after the broker cooldown."""
    def __init__(self,group,seconds):
        self.retry_after=max(1,math.ceil(seconds))
        super().__init__(f'Dhan HTTP 429 on {group} data. Retry in {self.retry_after}s.')


class MarketPacing:
    """One set of data lanes for stock and index clients in the workbench."""
    spacing={'quote':1.1,'chain':3.1,'history':.30,'account':.30}

    def __init__(self):
        self.locks={k:threading.Lock() for k in self.spacing}
        self.next_at=dict.fromkeys(self.spacing,0.)
        self.failures=dict.fromkeys(self.spacing,0)
        self.generation=dict.fromkeys(self.spacing,0)
        self.background=threading.BoundedSemaphore(2)

    def read(self,group,request,retry):
        # Sleep outside the shared lock, allowing a live read to take the next
        # available slot even during a slow chart download. In-flight successes
        # cannot clear a newer cooldown.
        deadline=time.monotonic()+8
        for attempt in range(4):
            while True:
                with self.locks[group]:
                    delay=self.next_at[group]-time.monotonic()
                    if delay<=0:
                        generation=self.generation[group]
                        self.next_at[group]=time.monotonic()+self.spacing[group]
                        break
                    if self.failures[group] and (not retry or self.next_at[group]>deadline):
                        raise MarketRateLimit(group,delay)
                time.sleep(delay)
            response=request()
            with self.locks[group]:
                if response.status_code!=429:
                    if generation==self.generation[group]:self.failures[group]=0
                    return response
                self.generation[group]+=1
                self.limited(group,response.headers.get('Retry-After'))
                if not retry or attempt==3:
                    raise MarketRateLimit(group,self.next_at[group]-time.monotonic())

    def limited(self,group,header):
        self.failures[group]=min(self.failures[group]+1,7)
        delay=min(60,2**(self.failures[group]-1))
        if header:
            try:
                value=float(header)
            except ValueError:
                try:value=parsedate_to_datetime(header).timestamp()-time.time()
                except (ValueError,TypeError,OverflowError,OSError):value=0
            if math.isfinite(value):delay=max(delay,value)
        self.next_at[group]=max(self.next_at[group],time.monotonic()+delay)


def unwrap(raw):
    if isinstance(raw, dict):
        if str(raw.get('status', '')).lower() in ('failure', 'failed', 'error') or raw.get('errorCode'):
            # Broker payloads can contain account material. Do not echo them.
            code = str(raw.get('errorCode', 'REQUEST_FAILED'))[:40]
            raise BrokerError(f'Dhan rejected the request ({code})')
        if 'data' in raw:
            return unwrap(raw['data'])
    return raw


def bars(raw):
    raw = unwrap(raw)
    if not isinstance(raw, dict) or not isinstance(raw.get('timestamp'),list):
        raise BrokerError('Historical response has no timestamp array')
    count = len(raw['timestamp'])
    fields=('open','high','low','close')
    if any(not isinstance(raw.get(k,[]),list) or len(raw.get(k,[])) != count for k in fields):
        raise BrokerError('Historical OHLC array lengths disagree')
    volume=raw.get('volume')
    if volume==[]:volume=None  # Index feeds can omit volume.
    if volume is not None and (not isinstance(volume,list) or len(volume)!=count):
        raise BrokerError('Historical volume array length disagrees with candles')
    result = []
    for i, stamp in enumerate(raw['timestamp']):
        try:
            result.append(Bar(timestamp=datetime.fromtimestamp(float(stamp), IST),
                              **{k:raw[k][i] for k in fields},
                              volume=volume[i] if volume is not None else 0))
        except (TypeError, ValueError, OverflowError, OSError):
            raise BrokerError(f'Invalid historical candle at row {i+1}') from None
    return result


def positive(value, name):
    number = float(value)
    if not math.isfinite(number) or number <= 0:
        raise BrokerError(f'Invalid {name}')
    return number


class Dhan:
    def __init__(self, credentials, root, transport=None):
        self.account = credentials['client_id']
        self.token = credentials['access_token']
        self.root = root
        self.http = httpx.Client(base_url='https://api.dhan.co/v2', timeout=10,
                                 headers={'access-token':self.token, 'client-id':self.account}, transport=transport)
        self.market_pacing=MarketPacing()
        self.trade_lock=threading.Lock()
        self.last_trade=0.
        self.instruments = []

    def call(self, method, path, body=None, group='trade'):
        def request():
            try:return self.http.request(method,path,json=body) if body is not None else self.http.request(method,path)
            except httpx.HTTPError:
                raise BrokerError('Dhan connection failed; order outcome may be uncertain') from None

        if group=='trade':
            # Never replay submissions, amendments or cancellations after an error.
            with self.trade_lock:
                delay=.3-(time.monotonic()-self.last_trade)
                if delay>0:time.sleep(delay)
                self.last_trade=time.monotonic()
                response=request()
        else:
            if group=='account' and (method,path) not in {
                    ('GET','/orders'),('GET','/positions'),('GET','/fundlimit'),('POST','/margincalculator')}:
                raise ValueError('Unsupported preflight read')
            pacing=self.market_pacing
            retry=method=='POST' and group=='history' and path in (
                '/charts/historical','/charts/intraday','/charts/rollingoption')
            if group=='history':
                with pacing.background:response=pacing.read(group,request,retry)
            else:response=pacing.read(group,request,False)
        if response.status_code==429:
            raise BrokerError('Dhan HTTP 429 on trading API. Reconcile broker orders before resuming.')
        if response.status_code not in (200,201,202,204):
            raise BrokerError(f'Dhan HTTP {response.status_code}; check token, API access and account requirements')
        if not response.content.strip() and response.status_code in (202,204):
            return None
        try:return unwrap(response.json())
        except ValueError:raise BrokerError('Dhan returned an invalid JSON response') from None

    def daily(self, start, end):
        return bars(self.call('POST','/charts/historical', dict(securityId='13', exchangeSegment='IDX_I',
                    instrument='INDEX', expiryCode=0, oi=False, fromDate=str(start),toDate=str(end)), 'history'))

    def spot_history(self, day):
        # Dhan excludes the exact fromDate minute in observed responses. Request
        # one minute before the session so the required 09:15 candle is included.
        rows=bars(self.call('POST','/charts/intraday', dict(securityId='13', exchangeSegment='IDX_I',
                    instrument='INDEX', interval='1', oi=False, fromDate=f'{day} 09:14:00',
                    toDate=f'{day} 15:30:00'), 'history'))
        return [b for b in rows if str(b.timestamp.date())==str(day) and '09:15'<=b.timestamp.strftime('%H:%M')<'15:30']

    def option_history(self, day, contract, *, include_open=False):
        """One fixed security ID; never substitute a rolling ATM series."""
        start='09:14:00' if include_open else '09:15:00'
        rows=bars(self.call('POST','/charts/intraday', dict(securityId=contract['security_id'],
                    exchangeSegment='NSE_FNO', instrument='OPTIDX', interval='1', oi=False,
                    fromDate=f'{day} {start}', toDate=f'{day} 15:30:00'), 'history'))
        if not include_open:return rows
        return [b for b in rows if b.timestamp.date()==day and '09:15'<=b.timestamp.strftime('%H:%M')<'15:30']

    def rolling(self, request, offset, kind):
        return self.call('POST','/charts/rollingoption', dict(securityId='13',exchangeSegment='NSE_FNO',
            instrument='OPTIDX', interval='1', expiryFlag=request.expiry_flag, expiryCode=str(request.expiry_code),
            strike='ATM' if offset == 0 else f'ATM{offset:+d}', drvOptionType='CALL' if kind=='CE' else 'PUT',
            requiredData=['open','high','low','close','volume','strike','oi','iv','spot'],
            fromDate=request.session_date.isoformat(),toDate=(request.session_date+timedelta(days=1)).isoformat()), 'history')

    def expiries(self):
        data = self.call('POST','/optionchain/expirylist', {'UnderlyingScrip':13,'UnderlyingSeg':'IDX_I'}, 'chain')
        if not isinstance(data, list):
            raise BrokerError('Invalid expiry list')
        return data

    def chain(self, expiry):
        return self.call('POST','/optionchain', {'UnderlyingScrip':13,'UnderlyingSeg':'IDX_I','Expiry':str(expiry)}, 'chain')

    def master(self):
        cache = self.root / 'nifty-instruments.json'
        import json
        if cache.exists():
            saved = json.loads(cache.read_text())
            if saved.get('date') == now_ist().date().isoformat():
                self.instruments = saved['rows']
                return self.instruments
        try:
            response = httpx.get('https://images.dhan.co/api-data/api-scrip-master-detailed.csv', timeout=60)
            response.raise_for_status()
        except httpx.HTTPError:
            raise BrokerError('Could not refresh Dhan instrument master') from None
        rows = []
        for row in csv.DictReader(io.StringIO(response.text.lstrip('\ufeff'))):
            if row.get('EXCH_ID') != 'NSE' or row.get('INSTRUMENT') != 'OPTIDX' or row.get('UNDERLYING_SYMBOL') != 'NIFTY':
                continue
            try:
                tick = positive(row['TICK_SIZE'], 'tick size')
                # Detailed master expresses tick size in paise (e.g. 5 = Rs .05).
                tick /= 100
                rows.append(dict(security_id=str(row['SECURITY_ID']),expiry=row['SM_EXPIRY_DATE'][:10],
                    strike=int(float(row['STRIKE_PRICE'])),option_type=row['OPTION_TYPE'],
                    lot_size=int(float(row['LOT_SIZE'])),tick_size=tick, symbol=row.get('DISPLAY_NAME','')))
            except (KeyError, ValueError):
                raise BrokerError('Nifty instrument master schema changed') from None
        if not rows:
            raise BrokerError('Nifty options not found in current instrument master')
        self.instruments = rows
        temp = cache.with_suffix('.tmp')
        temp.write_text(json.dumps({'date':now_ist().date().isoformat(),'rows':rows}))
        temp.replace(cache)
        return rows

    def resolve(self, legs, expiry):
        rows = self.master()
        result = []
        for leg in legs:
            matches = [r for r in rows if r['expiry']==str(expiry) and r['strike']==leg['strike'] and r['option_type']==leg['option_type']]
            if len(matches)!=1:
                raise BrokerError(f'Contract unavailable or ambiguous: {expiry} {leg["strike"]} {leg["option_type"]}')
            result.append({**leg,**matches[0]})
        if len({r['lot_size'] for r in result}) != 1 or result[0]['lot_size']<=0:
            raise BrokerError('Inconsistent contract lot sizes')
        return result

    def quotes(self, ids=()):
        body = {'IDX_I':[13]}
        if ids:
            body['NSE_FNO']=list(map(int, ids))
        raw = self.call('POST','/marketfeed/quote',body,'quote')
        received = now_ist()
        result = {}
        for segment, values in raw.items():
            if not isinstance(values,dict):
                continue
            for sid,row in values.items():
                try:
                    stamp = None
                    for fmt in ('%d/%m/%Y %H:%M:%S','%Y-%m-%d %H:%M:%S'):
                        try:
                            stamp = datetime.strptime(row.get('last_trade_time',''),fmt).replace(tzinfo=IST)
                            break
                        except (ValueError,TypeError):
                            pass
                    # Index snapshots may omit LTT: request reception indicates a REST snapshot, not a trade.
                    if segment=='IDX_I' and stamp is None:
                        stamp=received
                    if stamp is None:
                        continue
                    quote=dict(ltp=positive(row['last_price'],'LTP'),time=stamp.isoformat(),
                               received_at=received.isoformat(), source='rest')
                    depth=row.get('depth') or {}
                    bids=[positive(x['price'],'bid') for x in depth.get('buy',[]) if float(x.get('quantity',0))>0]
                    asks=[positive(x['price'],'ask') for x in depth.get('sell',[]) if float(x.get('quantity',0))>0]
                    if bids and asks and max(bids)<=min(asks):
                        quote.update(bid=max(bids),ask=min(asks))
                    result[str(sid)]=quote
                except (KeyError, ValueError, TypeError, BrokerError):
                    continue
        return result

    def positions(self):
        data=self.call('GET','/positions')
        if not isinstance(data,list):
            raise BrokerError('Invalid positions response')
        return data

    def orders(self):
        data=self.call('GET','/orders')
        if not isinstance(data,list):
            raise BrokerError('Invalid order book')
        return data

    def order(self, intent):
        path='/orders/'+intent['order_id'] if intent.get('order_id') else '/orders/external/'+intent['correlation']
        return self.call('GET',path)

    def trades(self, order_id):
        data=self.call('GET','/trades/'+order_id)
        if isinstance(data,dict):
            data=[data]
        if not isinstance(data,list):
            raise BrokerError('Invalid trades response')
        return data

    def submit(self, intent):
        return self.call('POST','/orders',dict(dhanClientId=self.account,correlationId=intent['correlation'],
            transactionType='BUY' if intent['delta']>0 else 'SELL',exchangeSegment='NSE_FNO',productType='INTRADAY',
            orderType='LIMIT',validity='DAY',securityId=intent['security_id'],quantity=abs(intent['delta']),
            disclosedQuantity=0,price=intent['price'],triggerPrice=0,afterMarketOrder=False))

    def cancel(self, order_id):
        return self.call('DELETE','/orders/'+order_id)

    def margin(self, legs, quantity, quotes):
        scripts=[dict(exchangeSegment='NSE_FNO',transactionType='BUY' if l['side']>0 else 'SELL',quantity=quantity,
            productType='INTRADAY',securityId=l['security_id'],price=quotes[l['security_id']]['ask' if l['side']>0 else 'bid'],triggerPrice=0) for l in legs]
        data=self.call('POST','/margincalculator/multi',dict(dhanClientId=self.account,
             includePosition='false',includeOrder='false',scripList=scripts))
        required=positive(data.get('totalMargin',data.get('total_margin')), 'margin')
        funds=self.call('GET','/fundlimit')
        available=float(funds.get('availabelBalance',funds.get('availableBalance',0)))
        if not math.isfinite(available):
            raise BrokerError('Invalid available funds')
        # Hedge purchases happen first; reserve their gross premium as well.
        hedge_cash=sum(q['price']*quantity for q in scripts if q['transactionType']=='BUY')
        return dict(required=max(required,hedge_cash), available=available, basket_margin=required)


def quote_fresh(q, now, age, depth=True):
    try:
        return (q is not None and -2 <= (now-datetime.fromisoformat(q['time'])).total_seconds() <= age
            and -2 <= (now-datetime.fromisoformat(q['received_at'])).total_seconds() <= age
            and positive(q['ltp'],'price')>0 and (not depth or 0<q['bid']<=q['ask']<math.inf))
    except (ValueError, TypeError, KeyError, BrokerError):
        return False


def limit_price(q, delta, tick, buffer):
    tick=Decimal(str(tick))
    raw=Decimal(str(q['ask' if delta>0 else 'bid']))+(tick*buffer if delta>0 else -tick*buffer)
    rounded=(raw/tick).to_integral_value(rounding=ROUND_CEILING if delta>0 else ROUND_FLOOR)*tick
    return float(max(tick,rounded))
