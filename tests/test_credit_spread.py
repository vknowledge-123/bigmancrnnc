from datetime import date,datetime,timedelta

import pytest

from app.models import Settings,Bar,OptionBar,Dataset,BacktestRequest,IST
from app.strategy import strikes,payoff_summary
from app.backtest import run_backtest
from app.history import download_fixed_history
from app.models import FixedHistoryRequest


@pytest.mark.parametrize('bias,kind,short,hedge',[('bullish','PE',24850,24750),('bearish','CE',25150,25250)])
def test_directional_point_spreads_and_payoff(bias,kind,short,hedge):
    settings=Settings(strategy='credit_spread')
    legs=strikes(25000,bias,settings)
    assert len(legs)==2 and [l['side'] for l in legs]==[1,-1]
    assert all(l['option_type']==kind for l in legs)
    assert [l['strike'] for l in legs]==[hedge,short]
    summary=payoff_summary(legs,{legs[0]['role']:10,legs[1]['role']:30},65)
    assert summary['credit_cash']==1300
    assert summary['expiry_max_loss']==5200
    assert summary['lower_breakeven']==(short-20 if kind=='PE' else None)
    assert summary['upper_breakeven']==(short+20 if kind=='CE' else None)


def fixture(bias):
    day=date(2026,10,26);expiry=date(2026,10,29)
    settings=Settings(strategy='credit_spread',exit_time='09:28',slippage_points=0,fee_per_order=20,turnover_cost_bps=0)
    entry=datetime(2026,10,26,9,25,tzinfo=IST)
    daily=[Bar(timestamp=entry.replace(day=23,hour=0,minute=0),open=24900,
        close=25000 if bias=='bullish' else 24800,high=25100,low=24700)]
    spot=[];options=[]
    for minute in range(-1,4):
        stamp=entry+timedelta(minutes=minute)
        spot.append(Bar(timestamp=stamp,open=25000,close=25000,high=25001,low=24999))
        for leg in strikes(25000,bias,settings):
            price=10 if leg['side']>0 else 30
            options.append(OptionBar(timestamp=stamp,open=price,close=price,high=price+1,low=price-1,
                expiry=expiry,strike=leg['strike'],option_type=leg['option_type'],lot_size=65))
    return Dataset(name='Two legs only',daily=daily,spot=spot,options=options),BacktestRequest(
        dataset_id='fixture',start_date=day,end_date=day,settings=settings)


@pytest.mark.parametrize('bias',['bullish','bearish'])
def test_backtest_needs_only_bias_side_and_charges_four_orders(bias):
    ds,req=fixture(bias)
    result=run_backtest(ds,req);day=result['days'][0]
    assert day['status']=='closed' and len(day['legs'])==2
    assert day['bias']==bias and day['fees']==80 and day['pnl']==-80
    assert day['quantity']==65 and day['credit_cash']==1300
    assert day['reason']=='square_off' and day['exit_time'][11:16]=='09:28'


def test_credit_spread_doji_skips():
    ds,req=fixture('bullish');ds.daily[0].close=ds.daily[0].open
    assert run_backtest(ds,req)['days'][0]['status']=='skipped'


def test_default_preserves_existing_condor_snapshots():
    assert Settings().strategy=='iron_condor'
    assert len(strikes(25000,'bullish',Settings()))==4


@pytest.mark.parametrize('bias',['bullish','bearish'])
def test_direct_history_downloads_only_two_required_contracts(bias):
    ds,req=fixture(bias)
    class Broker:
        calls=[]
        def daily(self,*args):return ds.daily
        def spot_history(self,*args):return ds.spot
        def resolve(self,legs,expiry):return [{**l,'expiry':str(expiry),'security_id':str(i),'lot_size':65} for i,l in enumerate(legs)]
        def option_history(self,day,contract):
            self.calls.append(contract)
            return [Bar(**{k:v for k,v in b.model_dump().items() if k not in ('expiry','strike','option_type','lot_size')})
                    for b in ds.options if b.strike==contract['strike'] and b.option_type==contract['option_type']]
    broker=Broker()
    downloaded=download_fixed_history(broker,FixedHistoryRequest(session_date=req.start_date,
        expiry_date=ds.options[0].expiry,historical_lot_size=65,settings=req.settings))
    assert len(broker.calls)==2
    assert run_backtest(downloaded,req)['metrics']['trades']==1
