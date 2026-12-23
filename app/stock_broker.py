"""Cash-equity market data and broker-managed bracket orders."""
import csv
import io
import json
from datetime import datetime,timedelta
import httpx
from .dhan import Dhan,BrokerError,bars,positive
from .models import IST,now_ist


class StockBroker(Dhan):
    def sector_index_master(self):
        from .sector_indices import resolve_indices
        path=self.root/'sector-indices.json'
        if path.exists():
            saved=json.loads(path.read_text(encoding='utf-8'))
            if saved.get('date')==str(now_ist().date()) and saved.get('schema_version')==1:
                return resolve_indices(saved['rows'])
        try:
            response=httpx.get('https://images.dhan.co/api-data/api-scrip-master-detailed.csv',timeout=40)
            response.raise_for_status()
        except httpx.HTTPError:raise BrokerError('Could not load Dhan sector index master') from None
        rows=[r for r in csv.DictReader(io.StringIO(response.text.lstrip('\ufeff'))) if r.get('EXCH_ID')=='NSE' and r.get('SEGMENT')=='I' and r.get('INSTRUMENT')=='INDEX']
        resolved=resolve_indices(rows)
        temp=path.with_suffix('.tmp');temp.write_text(json.dumps(dict(date=str(now_ist().date()),schema_version=1,rows=rows)),encoding='utf-8');temp.replace(path)
        return resolved

    def index_history(self,security_id,day):
        rows=bars(self.call('POST','/charts/intraday',dict(securityId=str(security_id),exchangeSegment='IDX_I',
            instrument='INDEX',interval='1',oi=False,fromDate=f'{day} 09:14:00',toDate=f'{day} 15:30:00'),'history'))
        return [b for b in rows if b.timestamp.date()==day and '09:15'<=b.timestamp.strftime('%H:%M')<'15:30']

    def equity_master(self):
        path=self.root/'stock-instruments.json'
        if path.exists():
            saved=json.loads(path.read_text(encoding='utf-8'))
            if saved.get('date')==str(now_ist().date()) and saved.get('schema_version')==2:return saved['rows']
        try:
            r=httpx.get('https://images.dhan.co/api-data/api-scrip-master-detailed.csv',timeout=60);r.raise_for_status()
        except httpx.HTTPError:raise BrokerError('Could not refresh equity instrument master') from None
        result=[]
        for row in csv.DictReader(io.StringIO(r.text.lstrip('\ufeff'))):
            if row.get('EXCH_ID')!='NSE' or row.get('SEGMENT')!='E' or row.get('SERIES')!='EQ' or row.get('INSTRUMENT')!='EQUITY':continue
            result.append(dict(security_id=str(row['SECURITY_ID']),isin=row['ISIN'],series='EQ',
                tick_size=positive(row['TICK_SIZE'],'tick size')/100,name=row['SYMBOL_NAME'],trading_symbol=row.get('UNDERLYING_SYMBOL','').strip().upper(),
                exchange_segment='NSE_EQ',buy_sell=row.get('BUY_SELL_INDICATOR',''),
                bracket_flag=row.get('BRACKET_FLAG',''),surveillance=row.get('ASM_GSM_FLAG','')))
        if not result:raise BrokerError('No NSE EQ instruments in master')
        temp=path.with_suffix('.tmp');temp.write_text(json.dumps(dict(date=str(now_ist().date()),schema_version=2,rows=result)),encoding='utf-8');temp.replace(path)
        return result

    def equity_daily(self,sid,start,end):
        return bars(self.call('POST','/charts/historical',dict(securityId=str(sid),exchangeSegment='NSE_EQ',
            instrument='EQUITY',expiryCode=0,oi=False,fromDate=str(start),toDate=str(end)),'history'))

    def equity_history(self,sid,start,end=None):
        end=end or start
        rows=bars(self.call('POST','/charts/intraday',dict(securityId=str(sid),exchangeSegment='NSE_EQ',
            instrument='EQUITY',interval='1',oi=False,fromDate=f'{start} 09:14:00',toDate=f'{end} 15:30:00'),'history'))
        return [b for b in rows if start<=b.timestamp.date()<=end and '09:15'<=b.timestamp.strftime('%H:%M')<'15:30']

    def equity_quotes(self,ids):
        result={}
        for offset in range(0,len(ids),1000):
            raw=self.call('POST','/marketfeed/quote',{'NSE_EQ':list(map(int,ids[offset:offset+1000]))},'quote')
            for sid,row in raw.get('NSE_EQ',{}).items():
                try:
                    stamp=None
                    for fmt in ('%d/%m/%Y %H:%M:%S','%Y-%m-%d %H:%M:%S'):
                        try:stamp=datetime.strptime(row.get('last_trade_time',''),fmt).replace(tzinfo=IST);break
                        except (ValueError,TypeError):pass
                    if stamp is None:continue
                    depth=row.get('depth') or {}
                    bids=[positive(x['price'],'bid') for x in depth.get('buy',[]) if x.get('quantity',0)>0]
                    asks=[positive(x['price'],'ask') for x in depth.get('sell',[]) if x.get('quantity',0)>0]
                    q=dict(ltp=positive(row['last_price'],'LTP'),time=stamp.isoformat(),received_at=now_ist().isoformat(),source='rest',
                        previous_close=(row.get('ohlc') or {}).get('close'),upper_circuit=row.get('upper_circuit_limit'),lower_circuit=row.get('lower_circuit_limit'))
                    if bids and asks and max(bids)<=min(asks):q.update(bid=max(bids),ask=min(asks))
                    result[str(sid)]=q
                except (ValueError,TypeError,KeyError):continue
        return result

    def prepare_account(self,pool):
        return [pool.submit(self.call,'GET',path,None,'account') for path in ('/fundlimit','/positions','/orders')]

    def stock_margin(self,sid,side,quantity,price,segment='NSE_EQ',*,funds=None):
        data=self.call('POST','/margincalculator',dict(dhanClientId=self.account,exchangeSegment=segment,transactionType='BUY' if side==1 else 'SELL',
            quantity=quantity,productType='INTRADAY',securityId=str(sid),price=price,triggerPrice=0),group='account' if funds is not None else 'trade')
        if funds is None:funds=self.call('GET','/fundlimit')
        required=positive(data.get('totalMargin',data.get('total_margin')),'margin')
        available=float(funds.get('availabelBalance',funds.get('availableBalance',0)))
        import math
        if not math.isfinite(available) or available<required:raise BrokerError('Insufficient available funds for stock intraday order')
        return dict(required=required,available=available)

    def super_submit(self,intent):
        return self.call('POST','/super/orders',dict(dhanClientId=self.account,correlationId=intent['correlation'],
            transactionType='BUY' if intent['side']==1 else 'SELL',exchangeSegment='NSE_EQ',productType='INTRADAY',
            orderType='LIMIT',securityId=intent['security_id'],quantity=intent['quantity'],price=intent['entry_limit'],
            targetPrice=intent['target'],stopLossPrice=intent['stop'],trailingJump=0))

    def super_orders(self):
        rows=self.call('GET','/super/orders')
        if not isinstance(rows,list):raise BrokerError('Invalid super order book')
        return rows

    def super_cancel(self,oid,leg):
        return self.call('DELETE',f'/super/orders/{oid}/{leg}')

    def super_target(self,oid,target):
        return self.call('PUT',f'/super/orders/{oid}',dict(dhanClientId=self.account,orderId=str(oid),legName='TARGET_LEG',targetPrice=target))

    def super_stop(self,oid,stop):
        return self.call('PUT',f'/super/orders/{oid}',dict(dhanClientId=self.account,orderId=str(oid),legName='STOP_LOSS_LEG',stopLossPrice=stop,trailingJump=0))

    def stock_exit(self,intent):
        return self.call('POST','/orders',dict(dhanClientId=self.account,correlationId=intent['correlation'],
            transactionType='SELL' if intent['side']==1 else 'BUY',exchangeSegment=intent.get('exchange_segment','NSE_EQ'),productType='INTRADAY',
            orderType='MARKET',validity='DAY',securityId=intent['security_id'],quantity=intent['quantity'],
            disclosedQuantity=0,price=0,triggerPrice=0,afterMarketOrder=False))
