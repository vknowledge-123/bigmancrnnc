import csv,gzip,io
from datetime import datetime,date,timedelta
import pytest
from app.historical_stock_contracts import HistoricalStockContractMaster,parse_contract_master
from app.stock_option_rolling import RollingStockOptionHistory
from app.stock_models import StockBacktestRequest
from app.store import Store
from test_stock_option_rolling import setup


def epoch(day):return str(int((datetime.combine(day,datetime.min.time())-datetime(1980,1,1)).total_seconds()))


def content(day,symbol='INFY',sid='100',strikes=(96,100,104),lot=10):
    rows=[]
    for expiry in [day,day+timedelta(days=30)]:
        for strike in strikes:
            for kind in ['CE','PE']:
                rows.append(dict(FinInstrmId=str(1000+len(rows)),UndrlygFinInstrmId=sid,FinInstrmNm='OPTSTK',TckrSymb=symbol,
                    XpryDt=epoch(expiry),StrkPric=str(strike*100),OptnTp=kind,NewBrdLotQty=str(lot),BidIntrvl='5',
                    StartDt=epoch(day-timedelta(days=60)),PrtdToTrad='0',DelFlg='N',StockRcrdDt=epoch(day-timedelta(days=1))))
    stream=io.StringIO();writer=csv.DictWriter(stream,fieldnames=rows[0]);writer.writeheader();writer.writerows(rows)
    return gzip.compress(stream.getvalue().encode())


def master(store,day,blob=None):
    m=HistoricalStockContractMaster(store,['INFY','TCS']);raw=blob or content(day);calls=[]
    def fetch(file_day):
        calls.append(file_day)
        if file_day==day:return content(day+timedelta(days=30)),'https://nsearchives.nseindia.com/after-close','%sT18:00:00+05:30'%day
        return raw,'https://nsearchives.nseindia.com/dated-master','%sT18:00:00+05:30'%file_day
    m.fetch=fetch
    return m,calls


def test_preopen_snapshot_exact_expiry_lot_tick_and_cache(tmp_path):
    day=date(2026,11,23);m,calls=master(Store(tmp_path),day)
    selected=dict(symbol='INFY',security_id='100');r=m.resolve(selected,day,102,'CE',1)
    assert r['expiry']==str(day) and r['strike']==100 and r['lot_size']==10 and r['tick_size']==.05
    assert r['exchange_trading_flag']=='0' and r['master_date']==str(day-timedelta(days=1))
    assert r['master_sha256'] and m.summaries[0]['symbols_missing']==['TCS']
    assert m.resolve(selected,day,102,'CE',2)['expiry']==str(day+timedelta(days=30))
    other=HistoricalStockContractMaster(Store(tmp_path),['INFY','TCS'])
    other.fetch=lambda day:pytest.fail('Validated cache should avoid network')
    assert other.resolve(selected,day,102,'CE',1)==r
    with pytest.raises(ValueError,match='mismatch'):m.resolve(selected,day,102,'CE',1,'2026-11-26')
    with pytest.raises(ValueError,match='Missing historical expiry'):m.resolve(dict(selected,security_id='wrong'),day,102,'CE',1)


def test_missing_catalog_reports_ranked_symbol_without_current_fallback(tmp_path):
    day=date(2026,11,23);m=HistoricalStockContractMaster(Store(tmp_path),['INFY'])
    m.fetch=lambda day:(_ for _ in ()).throw(ValueError('archive unavailable'))
    m.prepare(day)
    with pytest.raises(ValueError,match=r'INFY PE, session 2026-11-23, monthly series 1.*archive unavailable'):
        m.resolve(dict(symbol='INFY',security_id='100'),day,102,'PE',1)


def test_invalid_historical_units_and_future_records_fail(tmp_path):
    day=date(2026,11,23)
    raw=content(day,lot=0);parsed=parse_contract_master(raw,day,{'INFY'})
    assert 'lot size' in parsed['issues']['INFY']
    raw=content(day+timedelta(days=5));parsed=parse_contract_master(raw,day,{'INFY'})
    assert 'after the requested session' in parsed['issues']['INFY']
    with pytest.raises(ValueError,match='schema'):parse_contract_master(gzip.compress(b'bad,header\n1,2'),day,{'INFY'})


def test_automatic_rolling_resolves_metadata_after_ranking(tmp_path):
    p,b,args=setup(tmp_path);_,selected,_,known,bias,s=args
    p.master,_=master(p.data.store,known.date());p.expiry=None
    contract,rows=p(selected,102,known,bias)
    assert contract['metadata_basis']=='NSE_SESSION_CONTRACT_MASTER' and contract['lot_size']==10
    assert contract['expiry']==str(known.date()) and contract['strike']==100
    assert contract['master_date']==str(known.date()-timedelta(days=1))
    assert contract['security_id'].startswith('rolling:') and len(rows)==2
    # Request contains no guessed symbol, expiry, or historical units.
    req=StockBacktestRequest(dataset_id='d',settings=s,option_history_source='rolling')
    assert req.option_metadata_source=='automatic' and req.option_expiry is None


def test_actual_master_strike_not_replaced_by_rolling_candidate(tmp_path):
    p,b,args=setup(tmp_path);_,selected,_,known,bias,s=args
    p.master,_=master(p.data.store,known.date(),content(known.date(),strikes=(99,101,103)))
    p.expiry=None
    with pytest.raises(ValueError,match='exact historical contract INFY'):p(selected,102,known,bias)
