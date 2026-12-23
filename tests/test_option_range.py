import csv
import gzip
import io
from datetime import date,datetime,timedelta
from types import SimpleNamespace

import pytest
from pydantic import ValidationError

from app.daily_report import daily_csv
from app.historical_stock_contracts import NiftyContractMaster
from app.models import Bar,IST
from app.nifty_buy_api import BuyReplay
from app.nifty_buy_range import run_range,SessionOptions
from app.stock_data import StockData
from app.stock_models import StockBacktestRequest,stock_defaults
from app.stock_option_rolling import RollingStockOptionHistory
from app.store import Store
from test_historical_stock_contracts import content,epoch
from test_nifty_buy import settings
from test_stock_option_rolling import setup

MON=date(2026,11,23)
WED=date(2026,11,25)
TUE=date(2026,12,1)
FRI=MON-timedelta(days=3)
MINUTE=timedelta(minutes=1)


def catalog(expiry,lot):
    raw=gzip.decompress(content(expiry,'NIFTY','26000',(24900,24950),lot))
    raw=raw.replace(epoch(expiry-timedelta(days=1)).encode(),epoch(FRI).encode())
    return gzip.compress(raw.replace(b'OPTSTK',b'OPTIDX'))


def stamp(day):
    return datetime.combine(day,datetime.min.time(),IST).replace(hour=9,minute=25)


def price(t,**changes):
    return Bar(**dict(dict(timestamp=t,open=25000,close=25001,high=25002,low=24999),**changes))


@pytest.fixture
def masters(monkeypatch):
    calls=[]
    def fetch(self,d):
        calls.append(d)
        expiry,lot={FRI:(MON,65),MON:(TUE,75)}[d]
        return catalog(expiry,lot),'NSE',f'{d}T18:00:00+05:30'
    monkeypatch.setattr(NiftyContractMaster,'fetch',fetch)
    monkeypatch.setattr('app.nifty_buy_range.now_ist',lambda:stamp(TUE+timedelta(days=1)))
    return calls


class History:
    def __init__(self):
        self.lanes=[]
        self.missing=False

    def daily(self,*args):
        return [price(stamp(d)) for d in [FRI,MON,WED]]

    def spot_history(self,day):
        t=stamp(day)
        # An exact 25,000 signal selects the 24,900 CE in this fixture's master.
        return [price(t-MINUTE,close=25000),price(t),price(t+MINUTE,high=25160)]

    def rolling(self,req,offset,kind):
        assert req.expiry_flag=='WEEK' and req.expiry_code==1 and kind=='CE'
        self.lanes.append((req.session_date,offset))
        t=stamp(req.session_date)
        closes=[100,110 if req.session_date==MON else 95]
        strikes=[25000+50*offset,25050+50*offset]
        if self.missing and req.session_date==WED:strikes[1]=25100
        return {'ce':dict(timestamp=[t.timestamp(),(t+MINUTE).timestamp()],strike=strikes,
                          open=[100,100],close=closes,high=[110,110],low=[90,90],volume=[50,40])}


def replay(tmp_path,broker):
    return run_range(StockData(Store(tmp_path)),lambda:broker,MON,WED,settings(),lambda *a:None,lambda:False)


def test_holiday_early_expiry_rollover_different_lots_and_cached_replay(tmp_path,masters,monkeypatch):
    broker=History()
    out=replay(tmp_path,broker)
    assert masters==[FRI,MON]
    assert broker.lanes==[(MON,-2),(MON,-3),(WED,-2),(WED,-3)]
    days=out['sessions']
    assert [(d['date'],d['expiry'],d['pnl']) for d in days]==[(str(MON),str(MON),650),(str(WED),str(TUE),-375)]
    assert out['metrics']['net_pnl']==275 and out['metrics']['trades']==2
    assert out['metrics']['win_rate']==50 and out['metrics']['max_drawdown']==375
    assert [t['lot_size'] for d in days for t in d['trades']]==[65,75]
    table=list(csv.DictReader(io.StringIO(daily_csv(days).body.decode())))
    assert table[1]['cumulative_net_excluding_incomplete_inr']=='275.0'
    assert out['resolved_sessions']==2 and [d['lot_size'] for d in days]==[65,75]
    assert out['setup_performance']==[dict(setup='forced_bullish',trades=2,wins=1,losses=1,flat=0,reentries=0,
                                          net_pnl=275,avg_net_pnl=137.5,win_rate=50,max_drawdown=375)]
    monkeypatch.setattr('app.historical_stock_contracts.parse_contract_master',lambda *a:pytest.fail('uncached'))
    assert replay(tmp_path,None)==out
    assert masters==[FRI,MON]


def test_missing_strike_excludes_day_and_never_substitutes(tmp_path,masters):
    broker=History()
    broker.missing=True
    out=replay(tmp_path,broker)
    assert out['coverage']=='partial'
    assert out['metrics']['net_pnl']==650 and out['metrics']['trades']==1
    d=out['sessions'][1]
    assert 'Missing exact' in d['reason'] and d['pnl'] is None and d['trades']==[]
    table=list(csv.DictReader(io.StringIO(daily_csv(out['sessions']).body.decode())))
    assert table[1]['net_inr']=='' and table[1]['status']=='incomplete'


def test_master_cannot_use_after_open_or_guess_expiry(tmp_path,monkeypatch):
    m=NiftyContractMaster(Store(tmp_path),['NIFTY'])
    monkeypatch.setattr(m,'fetch',lambda day:(catalog(TUE,65),'NSE',f'{MON}T09:15:00+05:30'))
    with pytest.raises(ValueError,match='pre-open'):m.nearest(MON,FRI)


def test_listed_contract_mismatch_never_prices(tmp_path,masters,monkeypatch):
    monkeypatch.setattr('app.nifty_buy_range.now_ist',lambda:stamp(WED))
    broker=SimpleNamespace(resolve=lambda *args:[dict(expiry=str(TUE),option_type='CE',strike=24900,lot_size=65)])
    options=SessionOptions(StockData(Store(tmp_path)),lambda:broker,WED,MON,[],lambda:False)
    with pytest.raises(ValueError,match='disagrees'):options.bar(stamp(WED),24900,'CE')


def test_verified_fixed_premiums_remain_cached_after_expiry(tmp_path,masters,monkeypatch):
    data=StockData(Store(tmp_path))
    monkeypatch.setattr('app.nifty_buy_range.now_ist',lambda:stamp(WED))
    broker=SimpleNamespace(option_history=lambda day,row,include_open:[price(stamp(day),open=123,low=121,high=126,close=124)])
    options=SessionOptions(data,lambda:broker,WED,MON,[],lambda:False)
    contract=options.contract(24900,'CE')
    broker.resolve=lambda *a:[dict(contract,security_id=contract['exchange_contract_id'])]
    original=options.bar(stamp(WED),24900,'CE')
    monkeypatch.setattr('app.nifty_buy_range.now_ist',lambda:stamp(TUE+timedelta(days=1)))
    replayed=SessionOptions(data,lambda:pytest.fail('broker called'),WED,MON,[],lambda:False)
    assert not replayed.listed
    assert replayed.bar(stamp(WED),24900,'CE')==original
    assert replayed.provenance(24900,'CE')==options.provenance(24900,'CE')
    assert replayed.source=='dhan_fixed_contract'


def test_range_and_manual_inputs_are_exclusive():
    for bad in [dict(start_date=WED,end_date=MON),dict(start_date=MON),dict(dataset_id='d',start_date=MON,end_date=MON)]:
        with pytest.raises(ValidationError):BuyReplay(settings=settings(),**bad)
    args=dict(settings=stock_defaults('stock_options'),option_history_source='auto',
              history=dict(universe_id='u',start_date=MON,end_date=WED))
    assert StockBacktestRequest(**args).dataset_id is None
    for extra in [dict(option_expiry=MON),dict(dataset_id='d'),dict(option_expiry_code=2)]:
        with pytest.raises(ValidationError):StockBacktestRequest(**args,**extra)


def test_stock_switch_to_listed_after_rollover(tmp_path,monkeypatch):
    provider,b,args=setup(tmp_path)
    _,selected,_,known,bias,_=args
    day=known.date()
    def contract(*args):
        return dict(symbol=selected['symbol'],strike=100,option_type='CE',lot_size=10,tick_size=.05,
                    expiry=str(day+timedelta(days=30)),exchange_contract_id='900')
    master=SimpleNamespace(resolve=contract,prepare=lambda *a:None,days={})
    p=RollingStockOptionHistory(provider.data,b,None,1,[],master=master,calendar={day:day-timedelta(days=1)})
    monkeypatch.setattr('app.stock_option_rolling.now_ist',lambda:known+timedelta(days=2))
    class Listed:
        def __init__(self,*a):self.used=[{}]
        def __call__(self,*a):return dict(contract(),security_id='900'),[price(known)]
    monkeypatch.setattr('app.stock_options.OptionHistory',Listed)
    p.prepare_day(day)
    c,rows=p(selected,100,known,bias)
    assert c['history_source']=='dhan_fixed_contracts' and rows and not b.calls
