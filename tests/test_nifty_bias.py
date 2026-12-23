from datetime import datetime,date
import pytest
from app.models import Bar,IST
from app.nifty_bias import daily_bias


def bar(day,op,hi,lo,cl):
    return Bar(timestamp=datetime(2026,11,day,tzinfo=IST),open=op,high=hi,low=lo,close=cl)


@pytest.mark.parametrize('earlier,latest,expected,reason',[
    ((105,110,90,95),(104,111,91,96),'mixed','two_red_higher_high'),
    ((105,110,90,95),(104,110,89,96),'bearish','previous_daily_bearish'),
    ((95,110,90,105),(96,109,89,104),'mixed','two_green_lower_low'),
    ((95,110,90,105),(96,111,90,104),'bullish','previous_daily_bullish'),
    ((95,110,90,105),(104,109,90,96),'bearish','previous_daily_bearish'),
    ((95,110,90,105),(104,111,90,96),'bearish','previous_daily_bearish'),
    ((95,110,90,105),(104,111,89.95,96),'mixed','red_breaks_previous_green_low'),
    ((95,110,90,105),(104,109,91,96),'bearish','previous_daily_bearish'),
    ((105,110,90,95),(96,110,91,104),'bullish','previous_daily_bullish'),
    ((105,110,90,95),(96,109,91,104),'bullish','previous_daily_bullish'),
    ((95,110,90,105),(89,92,85,87),'mixed','red_breaks_previous_green_low'),
    ((105,110,90,95),(111,115,109,114),'bullish','previous_daily_bullish'),
    ((105,110,90,95),(96,109,89,104),'mixed','green_lower_low'),
    ((105,110,90,95),(96,111,90,104),'bullish','previous_daily_bullish'),
    ((105,110,90,95),(96,111,89.95,104),'mixed','green_lower_low'),
    ((100,110,90,100),(105,111,90,96),'bearish','previous_daily_bearish'),
    ((100,110,90,100),(105,111,89,96),'mixed','breaks_previous_doji_low'),
    ((105,110,90,95),(100,112,89,100),'skip','previous_daily_skip'),
    ((95,110,90,105),(104,111,91,96),'bearish','previous_daily_bearish'),
    ((105,110,90,95),(96,109,90,104),'bullish','previous_daily_bullish'),
    ((95,110,90,105),(104,110,91,96),'bearish','previous_daily_bearish'),
])
def test_daily_bias_mirrors_and_touch_boundaries(earlier,latest,expected,reason):
    daily=[bar(24,*earlier),bar(25,*latest)]
    result=daily_bias(daily,date(2026,11,26))
    assert result['bias']==expected and result['reason']==reason
    assert result['allowed_directions']==(['bullish','bearish'] if expected=='mixed' else [] if expected=='skip' else [expected])


def test_daily_bias_never_uses_current_day_and_legacy_keeps_single_candle():
    daily=[bar(24,105,110,90,95),bar(25,104,111,91,96)]
    result=daily_bias(daily,date(2026,11,26))
    assert daily_bias(daily+[bar(26,100,120,80,115)],date(2026,11,26))==result
    assert daily_bias(daily,date(2026,11,26),version=1)['bias']=='bearish'
    with pytest.raises(ValueError,match='Need 2'):daily_bias(daily[-1:],date(2026,11,26))


@pytest.mark.parametrize('engine',['nifty50','stock_options','nifty_buy'])
def test_november_eleven_prior_resistance_already_crossed(engine):
    from app.nifty_bias import index_bias
    from app.nifty_buy import snapshot,BuyControls
    from app.stock_models import stock_defaults
    s=snapshot(stock_defaults('nifty50'),BuyControls()) if engine=='nifty_buy' else stock_defaults(engine)
    spot=[bar(5,24378.05,24579.90,24296.30,24536.60),
          bar(6,24538.20,25030.35,24388.05,25030.35),
          bar(8,25070.45,25131.85,24985.30,24986.40),
          bar(9,25076.40,25084.05,24838.75,25044.65)]
    futures=[bar(5,24320,24641.6,24311,24588),bar(6,24450,25065,24380,25032.4),
             bar(8,25055,25117,24975,25029),bar(9,25059,25086,24843,25033.2)]
    info=index_bias(spot,date(2026,11,11),s,futures)
    assert info['level_breaks']==[]
    assert info['bias']=='bearish' and info['allowed_directions']==['bearish']


@pytest.mark.parametrize('engine',['nifty50','stock_options','nifty_buy'])
@pytest.mark.parametrize('low,expected',[(25172.10,'bullish'),(25054.40,'bullish'),(25054.35,'mixed')])
def test_november_seventeen_green_high_does_not_override_the_low(engine,low,expected):
    from app.nifty_bias import index_bias
    from app.nifty_buy import snapshot,BuyControls
    from app.stock_models import stock_defaults
    s=snapshot(stock_defaults('nifty50'),BuyControls()) if engine=='nifty_buy' else stock_defaults(engine)
    rows=[bar(11,25200,25337.60,25150,25210),bar(12,25200,25300,25100,25210),
          bar(13,25209.85,25246.35,25054.40,25144.30),
          bar(16,25206.15,25337.60,low,25291.10)]
    # The latest high only touches the older resistance, so the pair decides.
    info=index_bias(rows,date(2026,11,17),s,rows)
    assert info['level_breaks']==[]
    assert info['bias']==expected
    assert info['allowed_directions']==(['bullish'] if expected=='bullish' else ['bullish','bearish'])
    assert info['red_to_green']==dict(red_low=25054.40,green_low=low,broken=expected=='mixed')


def test_december_seven_green_lower_low_after_red_is_mixed():
    daily=[
        Bar(timestamp=datetime(2026,12,3,tzinfo=IST),open=25779.85,high=25820,low=25480.75,close=25648.5),
        Bar(timestamp=datetime(2026,12,4,tzinfo=IST),open=25677.65,high=25802.65,low=25457.15,close=25698.9),
    ]
    result=daily_bias(daily,date(2026,12,7))
    assert result['bias']=='mixed' and result['reason']=='green_lower_low'
    assert result['allowed_directions']==['bullish','bearish']
    assert daily_bias(daily,date(2026,12,7),1)['bias']=='bullish'


@pytest.mark.parametrize('engine',['nifty50','stock_options','nifty_buy'])
@pytest.mark.parametrize('red_low,expected',[(24985.30,'bearish'),(24388.05,'bearish'),(24388.00,'mixed')])
def test_november_nine_green_to_red_checks_older_breaks(engine,red_low,expected):
    from app.nifty_bias import index_bias,level_breaks
    from app.nifty_buy import snapshot,BuyControls
    from app.stock_models import stock_defaults
    s=snapshot(stock_defaults('nifty50'),BuyControls()) if engine=='nifty_buy' else stock_defaults(engine)
    rows=[bar(4,23742.25,23960.60,23696.15,23960.60),
          bar(5,24378.05,24579.90,24296.30,24536.60),
          bar(6,24538.20,25030.35,24388.05,25030.35),
          bar(8,25070.45,25131.85,red_low,24986.40)]
    assert not level_breaks(rows,'Nifty spot')
    info=index_bias(rows,date(2026,11,9),s,rows)
    assert info['bias']==expected
    assert info['allowed_directions']==(['bearish'] if expected=='bearish' else ['bullish','bearish'])
    assert info['green_to_red']==dict(green_low=24388.05,red_low=red_low,broken=expected=='mixed')

    # Spot alone breaks, but both markets stayed below their own reference.
    spot=[rows[0].model_copy(update={'high':25100}),*rows[1:]]
    futures=[rows[0].model_copy(update={'high':25200}),*rows[1:]]
    result=index_bias(spot,date(2026,11,9),s,futures)
    assert result['bias']=='mixed' and result['allowed_directions']==['bullish','bearish']
    assert result['base_reason']==info['reason'] and result['green_to_red']==info['green_to_red']
    assert result['reason']=='daily_resistance_break'
    assert [e['source'] for e in result['level_breaks']]==['Nifty spot']


@pytest.mark.parametrize('engine',['nifty50','stock_options','nifty_buy'])
@pytest.mark.parametrize('spot_high',[26150.55,25986.80])
def test_december_first_red_to_green_checks_both_series(engine,spot_high):
    from app.nifty_bias import index_bias
    from app.nifty_buy import snapshot,BuyControls
    from app.stock_models import stock_defaults
    s=snapshot(stock_defaults('nifty50'),BuyControls()) if engine=='nifty_buy' else stock_defaults(engine)
    spot=[bar(23,25929.15,25992.60,25343.85,25349.65),
          bar(25,25658.35,25951.65,25619,25819.25),
          bar(26,25873.20,25974.95,25733.50,25884.50),
          bar(27,25839.25,25909.15,25565.90,25607.20),
          bar(30,25785.70,spot_high,25729.65,25971.55)]
    futures=[bar(23,25969,26000,25335.70,25369.50),
             bar(25,25740,26114.10,25730,25937),
             bar(26,25960,26093,25834.40,26029.40),
             bar(27,25952,26000,25681,25699.30),
             bar(30,25790,26169,25777.20,26135.20)]
    info=index_bias(spot,date(2026,12,1),s,lambda dates:futures)
    assert info['red_to_green']['broken'] is False
    # Nov 25 futures exceeded the Nov 23 high, and Nov 26 spot exceeded
    # the Nov 25 high. The two series cannot use different reference days.
    assert info['reason']=='previous_daily_bullish'
    assert info['bias']=='bullish' and info['allowed_directions']==['bullish']
    assert info['level_breaks']==[]
    rejected={e['anchor'] for e in info['level_rejections']}
    assert rejected==({'2026-11-23','2026-11-25'} if spot_high>25992.60 else {'2026-11-25'})


@pytest.mark.parametrize('green_last',[True,False])
def test_opposite_colours_check_futures_support_and_require_decisive_data(green_last):
    from app.nifty_bias import index_bias
    from app.stock_models import stock_defaults
    s=stock_defaults('nifty50')
    rows=[bar(23,100,110,89,105),bar(25,100,110,90,105),
          bar(26,105 if green_last else 100,110,90,100 if green_last else 105),
          bar(27,100 if green_last else 105,110,90,105 if green_last else 100)]
    futures=[bar(23,100,110,92,105),bar(25,100,110,94,105),
             bar(26,100,110,93,105),bar(27,100,110,91,105)]
    day=date(2026,11,30)
    with pytest.raises(ValueError,match='Missing Nifty futures'):
        index_bias(rows,day,s,futures[1:])
    info=index_bias(rows,day,s,futures)
    assert info['bias']=='mixed' and info['reason']=='daily_support_break'
    assert info['level_breaks'][0]['source']=='Nifty futures'


@pytest.mark.parametrize('engine',['nifty50','stock_options','nifty_buy'])
def test_december_eight_spot_invalidates_futures_resistance(engine):
    from app.nifty_bias import index_bias
    from app.nifty_buy import snapshot,BuyControls
    from app.stock_models import stock_defaults
    s=snapshot(stock_defaults('nifty50'),BuyControls()) if engine=='nifty_buy' else stock_defaults(engine)
    def candle(day,op,hi,lo,cl):
        return Bar(timestamp=datetime(2026,12,day,tzinfo=IST),open=op,high=hi,low=lo,close=cl)
    spot=[candle(2,25800.70,25813.85,25536.80,25670),
          candle(3,25779.85,25820,25480.75,25648.50),
          candle(4,25677.65,25802.65,25457.15,25698.90),
          candle(7,25726.90,25921.20,25677,25921.20)]
    futures=[candle(day,25800,hi,25790,25810) for day,hi in
             [(2,25929),(3,25928.60),(4,25919),(7,26013)]]
    info=index_bias(spot,date(2026,12,8),s,lambda dates:reversed(futures))
    assert info['bias']=='bullish' and info['allowed_directions']==['bullish']
    assert info['level_breaks']==[]
    rejected,=info['level_rejections']
    assert rejected['source']=='Nifty futures' and rejected['other_source']=='Nifty spot'
    assert rejected['other_level']==25813.85 and rejected['other_intervening_extreme']==25820
    assert rejected['other_extreme_date']=='2026-12-03'
