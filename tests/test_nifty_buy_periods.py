from datetime import date,datetime
import pytest
from pydantic import ValidationError

from app.models import IST
from app.nifty_buy_api import BuyReplay
from app.nifty_buy_backtest import summarize
from test_nifty_buy import settings


@pytest.mark.parametrize('period,end,start',[
    ('1m','2024-02-29','2024-02-01'),
    ('1m','2024-03-30','2024-02-29'),
    ('3m','2024-02-14','2023-11-15'),
    ('6m','2024-06-30','2024-01-01'),
    ('1y','2024-12-31','2024-01-01'),
])
def test_calendar_presets(period,end,start):
    replay=BuyReplay(settings=settings(),period=period,end_date=end)
    assert str(replay.start_date)==start and str(replay.end_date)==end


def test_inclusive_range_and_default_end(monkeypatch):
    monkeypatch.setattr('app.nifty_buy_api.now_ist',lambda:datetime(2025,1,1,0,15,tzinfo=IST))
    replay=BuyReplay(settings=settings(),period='1m')
    assert (replay.start_date,replay.end_date)==(date(2024,12,1),date(2024,12,31))
    BuyReplay(settings=settings(),start_date='2020-01-01',end_date='2024-12-31')
    for bad in [dict(start_date='2019-12-31',end_date='2024-12-31'),
                dict(period='1m',start_date='2024-12-02'),
                dict(period='1y',end_date='2025-01-01'),
                dict(period='6m',dataset_id='d')]:
        with pytest.raises(ValidationError):BuyReplay(settings=settings(),**bad)


def test_reentry_attribution_and_drawdown():
    def trade(key,pnl,peak=0,round_entry=False):
        return dict(nifty_confirmation=dict(entry_setup=key,round_entry=round_entry),bias='bullish',
                    pnl=pnl,intraday_curve=[dict(pnl=peak),dict(pnl=pnl)],reentry=key=='nifty_stop_reentry')
    sessions=[
        dict(status='complete',trades=[trade('sweep_bullish',-20,10),trade('nifty_stop_reentry',40)]),
        dict(status='complete',trades=[trade('sweep_bullish',-100,round_entry=True)]),
        dict(status='complete',trades=[trade('sweep_bullish',0)]),
        dict(status='incomplete',trades=[trade('sweep_bearish',200)]),
    ]
    out=summarize(sessions,settings(),'test','fixture')
    a,b=out['setup_performance']
    assert a['setup']=='sweep_bullish' and a['flat']==1 and a['win_rate']==33.33
    assert a['net_pnl']==20 and a['reentries']==1 and a['max_drawdown']==30
    assert b['setup']=='round_bullish' and b['max_drawdown']==100
    assert out['metrics']['net_pnl']==-80 and out['metrics']['win_rate']==25
    assert out['metrics']['max_drawdown']==100 and out['metrics']['incomplete']==1
