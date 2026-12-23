"""Run-local exact premium supplements for Nifty option buying."""
import csv
import io
from datetime import time

from .models import OptionBar

FIELDS='timestamp expiry strike option_type lot_size exchange_contract_id open high low close volume'.split()


class MissingPremium(ValueError):
    """No observation for the required contract and minute."""


def template(sessions):
    stream=io.StringIO()
    writer=csv.DictWriter(stream,fieldnames=FIELDS,extrasaction='ignore')
    writer.writeheader()
    for day in sessions:
        writer.writerows(day.get('missing_premiums',[]))
    return stream.getvalue()


def parse_supplement(text,start,end):
    if not text:return {}
    reader=csv.DictReader(io.StringIO(text.lstrip('\ufeff')))
    if reader.fieldnames!=FIELDS:
        raise ValueError('Use the missing premiums CSV template with the original column names')
    days={}
    for i,row in enumerate(reader,2):
        if i>10001:raise ValueError('At most 10,000 supplemental candles per run')
        token=row.pop('exchange_contract_id')
        if not token or not token.isdecimal() or None in row:
            raise ValueError(f'Row {i} needs the NSE contract ID and original columns')
        row['volume']=row['volume'] or 0
        try:bar=OptionBar.model_validate(row)
        except ValueError:raise ValueError(f'Invalid row {i}. Enter exact OHLC and retain timestamp and contract fields') from None
        stamp=bar.timestamp
        if (not start<=stamp.date()<=end or stamp.date()>bar.expiry or stamp.second or stamp.microsecond
                or not time(9,15)<=stamp.time()<time(15,30)):
            raise ValueError(f'Row {i} is outside the backtest or not a regular session minute')
        key=(stamp,bar.strike,bar.option_type)
        rows=days.setdefault(stamp.date(),{})
        if key in rows:raise ValueError(f'Duplicate premium minute at row {i}')
        rows[key]=(token,bar)
    if not days:raise ValueError('The premium supplement has no candles')
    return days
