import csv
import io
from datetime import timedelta

import pytest

from app.nifty_buy_gaps import FIELDS, parse_supplement, template
from app.nifty_buy_range import run_range
from app.stock_data import StockData
from app.store import Store
from test_nifty_buy import settings
from test_nifty_sweep_premium import second_gap_setup
from test_option_range import History, masters, MON, WED, MINUTE, stamp


def run(tmp_path,broker,extra=None):
    return run_range(StockData(Store(tmp_path)),lambda:broker,MON,WED,settings(),lambda *a:None,lambda:False,extra)


def make_csv(gap,**changes):
    out=io.StringIO()
    writer=csv.DictWriter(out,fieldnames=FIELDS,extrasaction='ignore')
    writer.writeheader()
    row=dict(gap,open=100,high=110,low=90,close=95,volume=40)
    writer.writerow({**row,**changes})
    return out.getvalue()


def test_exact_gap_fill_is_local_to_one_run(tmp_path,masters):
    broker=History()
    broker.missing=True
    missing=run(tmp_path,broker)['sessions']
    gap,=missing[1]['missing_premiums']
    assert gap['timestamp']==(stamp(WED)+MINUTE).isoformat()
    assert gap['strike']==24900 and gap['lot_size']==75
    assert gap['timestamp'] in template(missing)
    with pytest.raises(ValueError,match='Invalid row'):
        parse_supplement(template(missing),MON,WED)
    result=run(tmp_path,broker,make_csv(gap))
    assert result['metrics']['net_pnl']==275
    session=result['sessions'][1]
    assert session['supplemental_premiums'][0]['close']==95
    assert 'user CSV' in session['trades'][0]['history_source']
    assert run(tmp_path,broker)['coverage']=='partial'
    for change in [dict(exchange_contract_id='999999'),dict(lot_size=10),dict(expiry=str(WED))]:
        day=run(tmp_path,broker,make_csv(gap,**change))['sessions'][1]
        assert day['status']=='incomplete' and 'does not match' in day['reason']
    day=run(tmp_path,broker,make_csv(gap,timestamp=stamp(WED).isoformat()))['sessions'][1]
    assert day['status']=='incomplete' and 'conflicts' in day['reason']


def test_second_gap_needs_sizing_and_entry_minutes(tmp_path,masters):
    from app.nifty_buy_backtest import run as replay
    from app.nifty_buy_range import SessionOptions
    from test_option_range import FRI
    dataset,s=second_gap_setup(False)
    for candle in dataset.spot:
        candle.timestamp=candle.timestamp.replace(year=MON.year,month=MON.month,day=MON.day)
    for i,candle in enumerate(dataset.daily):
        candle.timestamp=stamp(FRI)-timedelta(days=len(dataset.daily)-1-i)
    dataset.options=[]
    data=StockData(Store(tmp_path))
    b=History()
    contracts=SessionOptions(data,lambda:b,MON,FRI,dataset.spot,lambda:False)
    day=replay(dataset,s,contracts=contracts)['sessions'][0]
    assert day['status']=='incomplete' and not day['trades'] and 'Missing exact' in day['reason'],day['reason']
    gaps=sorted(contracts.missing.values(),key=lambda m:m['timestamp'])
    assert [x['timestamp'][11:16] for x in gaps]==['09:16','09:17']
    text=make_csv(gaps[0])+make_csv(gaps[1]).splitlines(keepends=True)[1]
    partial=SessionOptions(data,lambda:b,MON,FRI,dataset.spot,lambda:False)
    partial.set_supplement(parse_supplement(make_csv(gaps[1]),MON,MON)[MON])
    day=replay(dataset,s,contracts=partial)['sessions'][0]
    assert day['status']=='incomplete' and '09:16' in day['reason']
    repaired=SessionOptions(data,lambda:b,MON,FRI,dataset.spot,lambda:False)
    repaired.set_supplement(parse_supplement(text,MON,MON)[MON])
    trade,=replay(dataset,s,contracts=repaired)['sessions'][0]['trades']
    assert trade['sizing_stop']==88 and trade['entry']==100 and trade['lots']==3


def test_cached_opening_hole_gets_bounded_refresh(tmp_path,masters):
    broker=History()
    data=StockData(Store(tmp_path))
    for offset in range(-10,11):
        data.store.put('nifty_rolling_lane',f'v1:OPTIDX:WEEK:1:{WED}:CE:{offset}',[])
    # Both missing minutes are recovered on the first run, using one
    # refresh per affected lane. Next time no downloads are needed.
    assert run(tmp_path,broker)['metrics']['net_pnl']==275
    assert run(tmp_path,broker)['metrics']['net_pnl']==275
    assert [x for x in broker.lanes if x[0]==WED]==[(WED,-2),(WED,-3)]


def test_unverified_supplement_rejected():
    row=dict(timestamp=stamp(WED).isoformat(),strike=24900,option_type='CE',lot_size=75,
             expiry=str(WED),exchange_contract_id='39977')
    for bad in [dict(timestamp=stamp(WED).replace(second=1).isoformat()),
                dict(timestamp=stamp(WED).replace(tzinfo=None).isoformat()),
                dict(open=0),dict(low=102),dict(high='NaN'),dict(exchange_contract_id='')]:
        with pytest.raises(ValueError):
            parse_supplement(make_csv(row,**bad),MON,WED)
    with pytest.raises(ValueError,match='Duplicate'):
        parse_supplement(make_csv(row)+make_csv(row).splitlines()[1],MON,WED)
