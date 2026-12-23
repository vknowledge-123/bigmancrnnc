"""One CSV row per market session, including skipped and incomplete results."""
import csv
import io

from fastapi.responses import Response


def daily_csv(days,*,include_lot_size=False):
    stream=io.StringIO()
    writer=csv.writer(stream)
    notes=['entry_delay_minutes','sizing_proxy','reentry_rejected'] if include_lot_size else []
    checks=any(day.get('reconciliation') for day in days)
    fields=['prior_session','daily_check','minute_differences','corrected_fields','prior_minute_count',
            'minute_open','minute_high','minute_low','minute_last','nse_open','nse_high','nse_low','nse_close',
            'gap_retracement_reference','check_warnings','nse_source'] if checks else []
    writer.writerow(['date','expiry','trades','wins','losses','win_rate_pct','gross_inr','costs_inr',
                     'net_inr','cumulative_net_excluding_incomplete_inr','status','reason']+notes+(['lot_size'] if include_lot_size else [])+fields)
    total=0.
    for day in days:
        trades=day['trades']
        expiry=day.get('expiry') or ', '.join(sorted({t['expiry'] for t in trades if t.get('expiry')}))
        if day['status']=='incomplete':
            values=['']*8
        else:
            n=len(trades)
            wins=sum(t['pnl']>0 for t in trades)
            total=round(total+day['pnl'],2)
            values=[n,wins,sum(t['pnl']<0 for t in trades),round(100*wins/n,2) if n else '',
                    round(sum(t['gross_pnl'] for t in trades),2),round(sum(t['fees'] for t in trades),2),
                    day['pnl'],total]
        row=[day['date'],expiry,*values,day['status'],day.get('reason','')]
        if include_lot_size:
            first=trades[0] if trades else {}
            rejected=' | '.join(f"{x['signal_time']} {x['strike']} {x['option_type']} {x['reason']}"
                                 for x in day.get('reentry_rejections',[]))
            row.extend([first.get('entry_delay_minutes',''),first.get('sizing_proxy',''),
                        rejected or day.get('reentry_rejected',''),day.get('lot_size') or first.get('lot_size','')])
        if checks:
            a=day.get('reconciliation') or {}
            row.extend([a.get('session'),a.get('status'),', '.join(a.get('differences',[])),
                        ', '.join(a.get('corrected_fields',[])),a.get('minute_count'),
                        *(a.get('minute',{}).get(k) for k in ('open','high','low','last')),
                        *(a.get('official',{}).get(k) for k in ('open','high','low','close')),
                        a.get('gap_source'),' | '.join(a.get('warnings',[])),a.get('source_url')])
        writer.writerow(row)
    return Response(stream.getvalue(),media_type='text/csv',
                    headers={'Content-Disposition':'attachment; filename="daily-pnl.csv"'})
