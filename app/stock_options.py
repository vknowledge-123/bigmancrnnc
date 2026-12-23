"""Exact-contract stock options. Never roll an open position to another strike."""
import csv
import io
import json
from datetime import date,timedelta
import httpx
from .models import now_ist,Bar
from .dhan import bars,positive,BrokerError
from .stock_strategy import cost


def option_master(broker):
    path=broker.root/'stock-option-instruments.json'
    if path.exists():
        saved=json.loads(path.read_text(encoding='utf-8'))
        if saved.get('date')==str(now_ist().date()):return saved['rows']
    try:
        response=httpx.get('https://images.dhan.co/api-data/api-scrip-master-detailed.csv',timeout=60);response.raise_for_status()
    except httpx.HTTPError:raise BrokerError('Could not refresh stock-option instrument master') from None
    result=[]
    for row in csv.DictReader(io.StringIO(response.text.lstrip('\ufeff'))):
        if row.get('EXCH_ID')!='NSE' or row.get('INSTRUMENT')!='OPTSTK':continue
        result.append(dict(symbol=row['UNDERLYING_SYMBOL'],underlying_security_id=str(row['UNDERLYING_SECURITY_ID']),
            security_id=str(row['SECURITY_ID']),expiry=row['SM_EXPIRY_DATE'][:10],strike=positive(row['STRIKE_PRICE'],'strike'),
            option_type=row['OPTION_TYPE'],lot_size=int(positive(row['LOT_SIZE'],'lot size')),
            tick_size=positive(row['TICK_SIZE'],'tick size')/100,instrument='OPTSTK',exchange_segment='NSE_FNO'))
    if not result:raise BrokerError('No stock options in instrument master')
    temp=path.with_suffix('.tmp');temp.write_text(json.dumps(dict(date=str(now_ist().date()),rows=result)),encoding='utf-8');temp.replace(path)
    return result


def select_atm(contracts,selected,spot,day,bias,expiry=None):
    kind='CE' if bias=='bullish' else 'PE'
    rows=[r for r in contracts if r['symbol']==selected['symbol'] and str(r['underlying_security_id'])==str(selected['security_id'])
          and r['option_type']==kind and r['expiry']>=str(day)]
    if expiry:rows=[r for r in rows if r['expiry']==str(expiry)]
    if not rows:raise ValueError('No exact stock option available for '+selected['symbol']+'; verify expiry/history coverage')
    expiry=min(r['expiry'] for r in rows);rows=[r for r in rows if r['expiry']==expiry]
    rows.sort(key=lambda r:(abs(r['strike']-spot),r['strike']))
    result=rows[0]
    if sum(r['strike']==result['strike'] for r in rows)!=1:raise ValueError('Ambiguous stock option contract')
    if result['lot_size']<1 or result['tick_size']<=0:raise ValueError('Invalid stock option contract units')
    return dict(result,atm_reference=spot,atm_tie_rule='lower_strike')


def premium_plan(price,contract,s):
    quantity=s.option_lots*contract['lot_size'];debit=quantity*price
    if debit+2*cost(price,quantity,s)>min(s.option_premium_budget,s.position_value_cap):
        raise ValueError('Risk or position budget cannot fund requested option lots')
    return dict(quantity=quantity,lots=s.option_lots,premium_debit=debit,position_value=debit,
        planned_risk=None,risk_basis='Underlying stock stop does not cap option-premium loss; full debit is at risk')


class OptionHistory:
    def __init__(self,data,broker,expiry,cancel=lambda:False):
        if expiry is None:raise ValueError('Choose the actual historical stock-option expiry; it is not a backtest end date')
        self.data=data;self.broker=broker;self.expiry=str(expiry);self.cancel=cancel
        self.contracts=option_master(broker);self.used=[]

    def __call__(self,selected,spot,known,bias):
        if self.cancel():raise ValueError('Stock-option history cancelled')
        contract=select_atm(self.contracts,selected,spot,known.date(),bias,self.expiry)
        def fetch():
            return bars(self.broker.call('POST','/charts/intraday',dict(securityId=contract['security_id'],exchangeSegment='NSE_FNO',
                instrument='OPTSTK',interval='1',oi=False,fromDate=f'{known.date()} 09:14:00',toDate=f'{known.date()} 15:30:00'),'history'))
        key=f'stock-option-v1:{contract["security_id"]}:{contract["expiry"]}:{known.date()}'
        chunk=self.data.chunk(key,fetch,self.cancel)
        self.used.append(dict(contract=contract,date=str(known.date()),chunk=chunk))
        return contract,self.data.read(chunk,known.date())


def validate_archive(text):
    raw=json.loads(text)
    if raw.get('catalog_complete') is not True:raise ValueError('Confirm catalog_complete: true for the verified historical expiry/strike catalog')
    contracts=raw.get('contracts',[]);ids=set()
    if not contracts or len(contracts)>20000:raise ValueError('Archive needs 1 to 20000 exact contract records')
    for c in contracts:
        for key in ('symbol','underlying_security_id','security_id','expiry','strike','option_type','lot_size','tick_size'):
            if key not in c:raise ValueError('Archive contract missing '+key)
        c['expiry']=date.fromisoformat(c['expiry']).isoformat()
        for key in ('strike','tick_size'):c[key]=positive(c[key],key)
        lot=positive(c['lot_size'],'lot size')
        if not lot.is_integer():raise ValueError('Historical lot size must be an integer')
        c['lot_size']=int(lot);c['security_id']=str(c['security_id']);c['underlying_security_id']=str(c['underlying_security_id'])
        if c['option_type'] not in ('CE','PE') or c['security_id'] in ids:raise ValueError('Invalid or duplicate archive contract')
        ids.add(c['security_id']);c.update(instrument='OPTSTK',exchange_segment='NSE_FNO')
    candles=raw.get('candles',[]);seen=set();clean=[]
    if not candles or len(candles)>200000:raise ValueError('Archive needs 1 to 200000 option candles')
    expiries={c['security_id']:c['expiry'] for c in contracts}
    for row in candles:
        sid=str(row['security_id']);bar=Bar.model_validate({k:v for k,v in row.items() if k!='security_id'})
        key=(sid,bar.timestamp.isoformat())
        if sid not in ids or key in seen:raise ValueError('Unknown contract or duplicate option candle')
        if str(bar.timestamp.date())>expiries[sid] or bar.timestamp.second or bar.timestamp.microsecond:raise ValueError('Invalid historical option candle time')
        seen.add(key);clean.append(dict(security_id=sid,**bar.model_dump(mode='json')))
    return dict(contracts=contracts,candles=clean,catalog_complete=True,source='user_verified_fixed_stock_option_archive')


class ArchivedOptionHistory:
    def __init__(self,archive,expiry):
        if expiry is None:raise ValueError('Choose the actual historical option expiry')
        self.archive=archive;self.expiry=expiry;self.used=[]

    def __call__(self,selected,spot,known,bias):
        contract=select_atm(self.archive['contracts'],selected,spot,known.date(),bias,self.expiry)
        rows=[Bar.model_validate({k:v for k,v in row.items() if k!='security_id'}) for row in self.archive['candles'] if row['security_id']==contract['security_id'] and row['timestamp'][:10]==str(known.date())]
        self.used.append(dict(contract=contract,date=str(known.date()),archive=self.archive.get('id')))
        return contract,rows
