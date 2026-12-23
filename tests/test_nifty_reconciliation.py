from datetime import datetime, timedelta

import httpx
import pytest
import csv
import io

from app.models import Bar, IST
from app.nifty_reconciliation import parse_nse, reconcile
from app.opening_stock_signals import OpeningStockSignals
from app.store import Store
from app.daily_report import daily_csv


START = datetime(2026, 12, 7, 9, 15, tzinfo=IST)
MINUTE = timedelta(minutes=1)
SESSION = START.date() + timedelta(days=1)
HEADER = b'Index Name,Index Date,Open Index Value,High Index Value,Low Index Value,Closing Index Value\n'
ROW = b'Nifty 50,07-12-2026,25726.9,25921.2,25677,25921.2\n'
PRIOR = Bar(timestamp=START, open=25726.9, high=25921.2, low=25677, close=25921.2)


def history():
    return [Bar(timestamp=START+i*MINUTE, open=25726.9, high=25856.05, low=25677,
                close=25845.65, volume=i) for i in range(375)]


@pytest.fixture
def archive(tmp_path, monkeypatch):
    calls=[]
    def fetch(url, **kwargs):
        calls.append(url)
        return httpx.Response(200, request=httpx.Request('GET',url), content=HEADER+ROW)
    monkeypatch.setattr(httpx,'get',fetch)
    return Store(tmp_path), calls


@pytest.mark.parametrize('bad', [ROW*2, ROW.replace(b'07-12', b'08-12'), ROW.replace(b'50', b'500'),
                                 ROW.replace(b'25921.2',b'25000'), ROW.replace(b'25921.2',b'inf')])
def test_archive_rejects_wrong_series_or_bad_values(bad):
    with pytest.raises(ValueError):
        parse_nse(HEADER+bad, START.date())


def test_independent_daily_correction_and_cached_close(archive):
    store, calls = archive
    wrong = PRIOR.model_copy(update=dict(high=25850, close=25800))
    current = PRIOR.model_copy(update=dict(timestamp=START+timedelta(days=1), high=30000))
    for _ in range(2):
        daily, audit = reconcile([wrong,current], SESSION, history()+[current], store)
        assert daily == [PRIOR,current] and wrong.high == 25850
        assert audit['minute'] == dict(open=25726.9,high=25856.05,low=25677,last=25845.65)
        assert audit['corrected_fields'] == ['high','close']
        assert audit['status']=='corrected' and audit['gap_source']=='daily'
    assert len(calls)==1 and calls[0].endswith('07122026.csv')


def test_missing_or_duplicated_minutes_cannot_change_daily_prices(archive):
    store,calls=archive
    rows=history()
    for minutes in (rows[1:],rows[:-1]+rows[:1],rows+[rows[0]]):
        daily,audit=reconcile([PRIOR],SESSION,minutes,store,intraday_gap=True)
        assert daily==[PRIOR] and audit['status']=='incomplete' and 'gap_range' not in audit
    assert not calls


def test_stale_tail_checked_but_not_used(archive):
    store,calls=archive
    minutes=history()
    for b in minutes[-15:]:b.volume=0
    _,audit=reconcile([PRIOR],SESSION,minutes,store,intraday_gap=True)
    assert calls and '15 minutes' in audit['warnings'][0] and 'gap_range' not in audit


def test_unavailable_archive_keeps_original_and_blocks_override(archive,monkeypatch):
    def offline(*args,**kwargs):raise httpx.ReadTimeout('offline')
    monkeypatch.setattr(httpx,'get',offline)
    daily,audit=reconcile([PRIOR],SESSION,history(),archive[0],intraday_gap=True)
    assert daily==[PRIOR] and audit['status']=='unverified'
    assert audit['warnings'] and 'gap_range' not in audit


def test_matched_session_needs_no_download(archive):
    store,calls=archive
    prior=PRIOR.model_copy(update=dict(high=25856.05,close=25845.65))
    _,audit=reconcile([prior],SESSION,history(),store)
    assert not calls and audit['status']=='matched'


def test_csv_labels_official_close_and_minute_last_separately(archive):
    _,audit=reconcile([PRIOR],SESSION,history(),archive[0],intraday_gap=True)
    result=daily_csv([dict(date=str(SESSION),status='skipped',pnl=0,trades=[],reconciliation=audit)])
    row=next(csv.DictReader(io.StringIO(result.body.decode())))
    assert row['minute_last']=='25845.65' and row['nse_close']=='25921.2'
    assert row['gap_retracement_reference']=='regular_minutes'


@pytest.mark.parametrize('bull',[True,False])
def test_december_8_retracement_and_mirror_preserve_official_levels(archive,bull):
    rows=[(25883.3,25926.4,25873.95,25918.35),(25917.35,25918.95,25883.35,25883.9),
          (25885.85,25902.35,25881.6,25901.5)]
    def bar(t,o,h,l,c):
        if not bull:o,h,l,c=52000-o,52000-l,52000-h,52000-c
        return Bar(timestamp=t,open=o,high=h,low=l,close=c)
    prior=bar(START,PRIOR.open,PRIOR.high,PRIOR.low,PRIOR.close)
    _,audit=reconcile([PRIOR],SESSION,history(),archive[0],intraday_gap=True)
    assert audit['status']=='verified' and audit['official']['close']==25921.2
    gap=audit['gap_range']
    if not bull:gap=dict(high=52000-gap['low'],low=52000-gap['high'])
    direction='bullish' if bull else 'bearish'
    key='gap_retracement_'+direction
    for ref in (None,gap):
        scanner=OpeningStockSignals(prior,[key,'gap_second_'+direction],gap_range=ref)
        for i,row in enumerate(rows):
            stamp=START+timedelta(days=1)+i*MINUTE
            entry=scanner.update(bar(stamp,*row),stamp+MINUTE)
            if i<2 or not ref or not bull:assert entry is None
        if ref and bull:
            assert entry['entry_setup']==key and entry['gap_source']=='regular_minutes'
            assert entry['previous_high']==prior.high and entry['previous_low']==prior.low
            assert entry['signal_time'].endswith('09:18:00+05:30')
