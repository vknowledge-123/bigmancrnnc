from datetime import date,datetime
import pytest
from app.models import Bar,IST
from app.strategy import previous_candles


def candle(day):
    return Bar(timestamp=datetime(2026,11,day,tzinfo=IST),open=100,high=110,low=90,close=95)


def test_two_daily_references_exclude_current_and_future_sessions():
    result=previous_candles([candle(26),candle(24),candle(27),candle(25)],date(2026,11,26))
    assert [b.timestamp.day for b in result]==[24,25]


def test_two_daily_references_fail_on_missing_or_duplicate_days():
    with pytest.raises(ValueError,match='Need 2'):previous_candles([candle(25)],date(2026,11,26))
    with pytest.raises(ValueError,match='Duplicate'):previous_candles([candle(25),candle(25)],date(2026,11,26))
