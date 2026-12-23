from datetime import date, timedelta

import pytest
from fastapi.testclient import TestClient

from app import gas_api
from app.dhan import BrokerError, MarketRateLimit
from app.gas_api import nearest, fetch
from app.gas_signals import STEP, analyse, pivots, scan, session_hours
from app.models import Bar

FRIDAY = date(2026, 12, 18)
DAY = date(2026, 12, 21)
START, END = session_hours(DAY)
CONTRACT = dict(symbol="NATURALGAS-FUT", expiry="2026-12-28", security_id="578249",
                exchange_segment="MCX_COMM", instrument="FUTCOM")


def session(day, short=False, setup=False):
    opening, close = session_hours(day)
    rows = []
    initial = [(99, 100, 96, 97), (97, 102, 95, 101), (101, 102, 95, 97), (97, 104, 96, 103)]
    count = (close-opening)//STEP
    for i in range(count):
        o, h, l, c = 100, 101, 99, 100
        if setup and i < len(initial):
            o, h, l, c = initial[i]
        if i == count-30:
            l = 97
        if i == count-18:
            h = 103
        if i == count-1:
            c = 100.5
        if short:
            o, h, l, c = 200-o, 200-l, 200-h, 200-c
        rows.append(Bar(timestamp=opening+i*STEP, open=o, high=h, low=l, close=c))
    return rows


@pytest.mark.parametrize("short", [False, True])
def test_sequence_and_cutoffs(short):
    days = {FRIDAY:session(FRIDAY,short), DAY:session(DAY,short,True)}
    for i,stage in enumerate(["before_open","waiting_virtual","waiting_stop","waiting_real","confirmed"]):
        s = analyse(DAY,days,START+i*STEP+timedelta(seconds=299))
        assert s["stage"] == stage
        assert s["bias"] == ("short" if short else "long")
        assert len(s["candles"]) == i
    assert s["virtual_stop"] == (105 if short else 95)
    assert s["sweep_level"] == (103 if short else 97)
    assert s["signal_at"] == START+4*STEP
    assert s["signal_price"] == (97 if short else 103)
    assert [e["event"] for e in s["events"]] == ["sweep","virtual","virtual_stop","signal"]
    assert analyse(DAY,days,END)["events"] == s["events"]


def test_swings_only_strict_and_within_window():
    rows = session(FRIDAY)
    close = session_hours(FRIDAY)[1]
    rows[-60].low = 90
    rows[-61].high = 111
    levels = pivots(rows,close)
    assert [(p["price"],p["known_at"]) for p in levels] == [(97,rows[-27].timestamp),(103,rows[-15].timestamp)]
    rows[-32].low = 97
    rows[-17].high = 103
    assert pivots(rows,close) == []
    assert session_hours(date(2026,6,1))[1].strftime("%H:%M") == "23:30"
    assert close.strftime("%H:%M") == "23:55"


def test_require_sweep_reversal_stop_and_fresh_confirmation():
    rows = session(DAY,setup=True)[:4]
    levels = [dict(kind="low",price=97)]
    rows[0].low = 97
    assert scan(rows[:1],levels,"long")["stage"] == "waiting_sweep"
    rows[1].close = 100
    assert scan(rows[:2],levels,"long")["stage"] == "waiting_virtual"
    rows[1].close = 101
    rows[2].low = 96
    assert scan(rows,levels,"long")["stage"] == "waiting_stop"
    rows[3].low = 94
    assert scan(rows,levels,"long")["stage"] == "waiting_real"
    assert scan(rows,[],"long")["stage"] == "no_swings"


def test_incomplete_data_and_doji_cannot_signal():
    days = {DAY:session(DAY,setup=True)}
    assert analyse(DAY,days,END)["stage"]=="incomplete"
    days[FRIDAY] = session(FRIDAY)
    days[FRIDAY][-1].close = 100
    assert analyse(DAY,days,END)["stage"]=="doji"
    days[FRIDAY][-1].close = 100.5
    days[DAY].pop(2)
    result = analyse(DAY,days,END)
    assert result["stage"]=="incomplete" and "09:10" in result["reason"] and not result["events"]
    days[FRIDAY].pop()
    assert "Previous session" in analyse(DAY,days,END)["reason"]


def test_master_exact_expiry_and_product():
    row = dict(EXCH_ID="MCX", SEGMENT="M", INSTRUMENT="FUTCOM", SYMBOL_NAME="NATURALGAS",
               UNDERLYING_SYMBOL="NATURALGAS", SECURITY_ID="578249", SM_EXPIRY_DATE="2026-12-28 00:00:00")
    excluded = [dict(row, SYMBOL_NAME="NATGASMINI"),dict(row,INSTRUMENT="OPTFUT"),
                dict(row,SM_EXPIRY_DATE="2026-12-01")]
    with pytest.raises(BrokerError):
        nearest(excluded,DAY)
    assert nearest(excluded+[dict(row,SM_EXPIRY_DATE="2027-01-25"), row],date(2026,12,28))==CONTRACT
    with pytest.raises(BrokerError):
        nearest([row,dict(row,SECURITY_ID="10")],DAY)


class Feed:
    def __init__(self, rows):
        self.rows, self.requests = rows, []

    def call(self, method, path, body, group):
        assert (method,path,group)==("POST","/charts/intraday","history")
        self.requests.append(body)
        return dict(timestamp=[int(b.timestamp.timestamp()) for b in self.rows],
                    **{k:[getattr(b,k) for b in self.rows] for k in ("open","high","low","close")})


def test_fetch_rejects_duplicate_and_filters_unfinished():
    rows = session(DAY)
    assert len(fetch(Feed(rows),CONTRACT,DAY,DAY,START+STEP)[DAY]) == 1
    with pytest.raises(BrokerError,match="Duplicate"):
        fetch(Feed(rows+rows[:1]),CONTRACT,DAY,DAY,END)


@pytest.mark.parametrize("day", [date(2026,12,11), date(2026,6,11)])
def test_close_timestamp_is_outside_regular_session(day):
    prior = day - timedelta(days=1)
    opening, closing = session_hours(prior)
    now = session_hours(day)[1] + STEP
    previous = session(prior)
    current = session(day, setup=True)
    # Dhan sometimes includes a flat zero-volume row stamped at the close.
    price = previous[-1].close
    marker = Bar(timestamp=closing, open=price, high=price, low=price, close=price, volume=0)
    pre_open = marker.model_copy(update={"timestamp":opening-STEP})
    feed = Feed([pre_open, *previous, marker, *current])
    days = fetch(feed, CONTRACT, prior, day, now)
    assert days[prior] == previous
    report = analyse(day, days, now)
    assert report["stage"] == "confirmed"
    assert report["prior_candles"] == previous
    assert report["candles"] == current
    assert report["previous"]["close"] == price

    # The marker must never stand in for the last actual bar.
    missing = fetch(Feed(previous[:-1]+[marker]+current), CONTRACT, prior, day, now)
    report = analyse(day, missing, now)
    assert report["stage"] == "incomplete"
    assert f"{closing-STEP:%Y-%m-%d %H:%M}" in report["reason"]


def test_two_session_chart_keeps_early_swings_out_of_signal_and_live_bar_out_of_chart():
    previous = session(FRIDAY)
    previous[12].low = 98
    previous[20].high = 102
    current = session(DAY, setup=True)
    result = analyse(DAY, {FRIDAY:previous, DAY:current}, START+4*STEP+timedelta(seconds=10))
    assert result["previous"]["date"] == FRIDAY
    assert result["prior_candles"] == previous
    assert result["candles"] == current[:4]
    assert [p["price"] for p in result["levels"]] == [97,103]
    assert result["events"][0]["swept"] == [result["levels"][0]]
    assert result["signal_at"] == START+4*STEP


def test_live_backtest_api(tmp_path,monkeypatch):
    from app.main import create_app
    feed = Feed(session(FRIDAY)+session(DAY,setup=True))
    app = create_app(tmp_path,start_worker=False,broker_factory=lambda *_:feed)
    app.state.store.credentials(dict(client_id="fake",access_token="fake"))
    monkeypatch.setattr(gas_api,"now_ist",lambda:END)
    monkeypatch.setattr(gas_api,"load_contract",lambda _:CONTRACT)
    url="/api/natural-gas/"
    with TestClient(app) as c:
        assert c.get(url+"live").status_code==401
        c.headers["X-Condor-Request"]="1"
        c.post("/api/login",json={"password":(tmp_path/"admin-password.txt").read_text()}).raise_for_status()
        live = c.get(url+"live").raise_for_status().json()
        assert c.get(url+"live").json()==live
        assert len(feed.requests)==1
        assert feed.requests[0] == dict(securityId="578249",exchangeSegment="MCX_COMM",instrument="FUTCOM",
               interval="5",oi=False,fromDate="2026-12-11 08:55:00",toDate="2026-12-21 23:59:59")
        replay=c.post(url+"backtest",json={"start":str(DAY),"end":str(DAY)}).raise_for_status().json()
        assert replay["sessions"]==[live["session"]] and replay["signals"]==1
        assert len(live["session"]["prior_candles"]) == len(session(FRIDAY))
        assert live["session"]["prior_candles"][0]["timestamp"] == "2026-12-18T09:00:00+05:30"
        assert live["session"]["signal_at"]=="2026-12-21T09:20:00+05:30"
        for start,end in [("2026-12-01","2026-12-22"),("2026-11-01",str(DAY)),(str(DAY),str(FRIDAY))]:
            assert c.post(url+"backtest",json=dict(start=start,end=end)).status_code==400


@pytest.mark.parametrize("error", [BrokerError("Dhan HTTP 401"),MarketRateLimit("history",20)])
def test_data_errors(error):
    class FailedFeed:
        def call(self,*args):
            raise error
    with pytest.raises(type(error),match="Connection|429"):
        fetch(FailedFeed(),CONTRACT,DAY,DAY,END)
