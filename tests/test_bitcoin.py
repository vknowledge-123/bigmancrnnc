import json
from datetime import date, timedelta

import httpx
import pytest
from fastapi.testclient import TestClient

from app import bitcoin
from app.bitcoin import Bitcoin, DAY, Replay, Rules, analyse, opening, session_date
from app.coindcx import CHANNEL, PAIR, PublicFeed, read_range, stream_bars
from app.models import Bar
from app.store import Store
from app.sweep_signals import STEP

SAT = date(2026,12,19)
START = opening(SAT)


def session(start, short=False, prior=False):
    rows = []
    first = [(100,101,97,99),(99,100,95,96),(96,103,94,101),
             (101,102,94,96),(96,104,95,103)]
    for i in range(288):
        o,h,l,c = 100,101,99,100
        if prior:
            if i == 215:
                l = 97
            if i == 250:
                l = 98
            if i == 266:
                l = 96
            if i == 287:
                c = 100.5
        elif i < len(first):
            o,h,l,c = first[i]
        if short:
            o,h,l,c = 200-o,200-l,200-h,200-c
        rows.append(Bar(timestamp=start+i*STEP,open=o,high=h,low=l,close=c,volume=1))
    return rows


@pytest.mark.parametrize("short",[False,True])
def test_swept_filter_and_reversal_order(short):
    previous = session(START-DAY,short,True)
    rows = session(START,short)
    r = analyse(SAT,previous,rows,START+DAY,Rules())
    assert r["bias"]==("short" if short else "long")
    assert [p["eligible"] for p in r["levels"]]==[False,True]
    assert r["levels"][0]["swept_at"]==previous[266].timestamp
    assert r["levels"][1]["swept_at"] is None
    assert r["sweep_level"]==(104 if short else 96)
    assert r["virtual_stop"]==(106 if short else 94)
    assert r["signal_at"]==START+5*STEP
    assert [e["event"] for e in r["events"]]==["sweep","virtual","virtual_stop","signal"]
    assert [e["time"] for e in r["events"]]==[b.timestamp for b in rows[1:5]]
    other = analyse(SAT,previous,rows,START+DAY,Rules(ignore_swept=False))
    assert other["events"][0]["time"]==START
    assert other["levels"][0]["swept_at"]==previous[266].timestamp
    assert other["levels"][0]["eligible"]


def test_utc_day_and_partial_bar_weekend():
    assert START.isoformat()=="2026-12-19T05:30:00+05:30"
    assert session_date(START-STEP)==SAT-DAY
    assert session_date(START)==SAT
    prev,rows=session(START-DAY,prior=True),session(START)
    r=analyse(SAT,prev,rows,START+5*STEP-timedelta(seconds=1),Rules())
    assert r["previous"]["window_start"].isoformat()=="2026-12-19T00:30:00+05:30"
    assert len(r["candles"])==4 and r["stage"]=="waiting_real"
    assert analyse(SAT,prev,rows,START,Rules())["stage"]=="before_open"
    assert analyse(SAT,prev,rows,START+DAY,Rules(weekends=False))["stage"]=="weekend"
    prev[-1].close=prev[0].open
    assert analyse(SAT,prev,rows,START+DAY,Rules())["stage"]=="doji"


@pytest.mark.parametrize("hours",[5,8,12,24])
def test_window_hours_and_incomplete_sessions(hours):
    prev,rows=session(START-DAY,prior=True),session(START)
    rules=Rules(window_hours=hours)
    r=analyse(SAT,prev,rows,START+DAY,rules)
    assert len(r["levels"])==(2 if hours==5 else 3)
    assert r["previous"]["window_start"]==START-timedelta(hours=hours)
    for past,now in [(prev[1:],rows),(prev,rows[:2]+rows[3:]),(prev,rows[:-1])]:
        r=analyse(SAT,past,now,START+DAY,rules)
        assert r["stage"]=="incomplete" and not r["events"]


def test_websocket_only_final_futures_bars():
    raw=dict(pair=PAIR,duration="5m",open_time=START.timestamp(),open="100",high="102",
             low="98",close="99",volume="5",is_closed=False)
    def parse(channel=CHANNEL):
        nested=dict(data=[raw],channel=channel,pr="futures",pt="LTP")
        return list(stream_bars("42"+json.dumps(["candlestick",dict(data=json.dumps(nested))])))
    assert not parse("B-BTC_USDT_5m")
    feed=PublicFeed()
    feed.record(*parse()[0],START+STEP)
    assert not feed.completed(START,START+STEP)
    raw["is_closed"]=True
    feed.record(*parse()[0],START)
    assert not feed.completed(START,START+STEP)
    feed.record(*parse()[0],START+STEP)
    assert feed.completed(START,START+STEP)[START].close==99
    raw["pair"]="B-ETH_USDT"
    assert not parse()


def test_rest_range_and_bad_data():
    item=dict(time=int(START.timestamp()*1000),open=100,high=101,low=99,close=100,volume=3)
    def handler(req):
        assert req.url.params["pair"]==PAIR and req.url.params["resolution"]=="5"
        assert req.url.params["pcode"]=="f"
        assert req.url.params["to"]==str(int((START+STEP).timestamp())-1)
        return httpx.Response(200,json={"s":"ok","data":data})
    with httpx.Client(transport=httpx.MockTransport(handler)) as client:
        data=[item,dict(item,time=item["time"]+300000)]
        assert list(read_range(client,START,START+STEP))==[START]
        for data in [[item,item],[dict(item,time=item["time"]+1000)],[dict(item,low=120)]]:
            with pytest.raises(ValueError):
                read_range(client,START,START+STEP)


def test_rest_gap_recovery_and_historical_cache(tmp_path,monkeypatch):
    prev,rows=session(START-DAY,prior=True),session(START)
    source={b.timestamp:b for b in prev+rows}
    calls=[]
    def get(client,start,end):
        calls.append((start,end))
        return {t:b for t,b in source.items() if start<=t<end}
    monkeypatch.setattr(bitcoin,'read_range',get)
    monkeypatch.setattr(bitcoin,'now_ist',lambda:START+5*STEP)
    service=Bitcoin(Store(tmp_path))
    monkeypatch.setattr(service.feed,'snapshot',lambda:{})
    service.today={START:rows[0]}
    service.feed.record(rows[4],True,START+5*STEP)
    assert service.live(Rules())["session"]["stage"]=="confirmed"
    assert calls[-1]==(START+STEP,START+5*STEP)
    service.live(Rules())
    assert len(calls)==2
    monkeypatch.setattr(bitcoin,'now_ist',lambda:START+DAY)
    request=Replay(start=SAT,end=SAT)
    assert service.replay(request)["signals"]==1
    assert Bitcoin(Store(tmp_path)).replay(request)["signals"]==1
    assert len(calls)==3


def test_authenticated_routes(tmp_path,monkeypatch):
    from app.main import create_app
    app=create_app(tmp_path,start_worker=False)
    service=app.state.bitcoin
    monkeypatch.setattr(service.feed,"snapshot",lambda:dict(streaming=False))
    monkeypatch.setattr(bitcoin,"now_ist",lambda:START+DAY)
    monkeypatch.setattr(service,"history",lambda a,b:{SAT-DAY:session(START-DAY,prior=True),SAT:session(START)})
    with TestClient(app) as client:
        client.headers["X-Condor-Request"]="1"
        assert client.post('/api/bitcoin/live',json={}).status_code==401
        assert client.get('/api/bitcoin/ticker').status_code==401
        client.post('/api/login',json={"password":(tmp_path/"admin-password.txt").read_text()}).raise_for_status()
        req=dict(start=str(SAT),end=str(SAT))
        post=lambda **kwargs:client.post('/api/bitcoin/backtest',json={**req,**kwargs})
        assert post().json()["signals"]==1
        assert post(weekends=False).json()["signals"]==0
        assert post(window_hours=6).status_code==422
        assert post(end=str(SAT+DAY)).status_code==400
        assert post(start=str(SAT-31*DAY)).status_code==400
        assert client.post('/api/bitcoin/live',json={}).json()["session"]["stage"]=="before_open"
