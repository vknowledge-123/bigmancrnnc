"""Exact Dhan index identities for the supplied index lists."""
ORIGINAL_INDICES = (
    ('Information Technology','NIFTYIT'),
    ('Automobile and Auto Components','NIFTY AUTO'),
    ('Oil, Gas & Consumable Fuels','NIFTY OIL AND GAS'),
    ('Financial Services','NIFTY FINSRV25 50'),
)


INDICES = ORIGINAL_INDICES + (
    ('FMCG','NIFTY FMCG'),
    ('MidSmall IT & Telecom','NIFTY MS IT TELCM'),
    ('Healthcare','NIFTY HEALTHCARE'),
    ('Metal','NIFTY METAL'),
    ('CPSE','NIFTYCPSE'),
)


def indices_for(version):
    return ORIGINAL_INDICES if version==1 else INDICES


def resolve_indices(rows):
    result={}
    for sector,name in INDICES:
        matches=[r for r in rows if r.get('EXCH_ID')=='NSE' and r.get('SEGMENT')=='I'
                 and r.get('INSTRUMENT')=='INDEX' and r.get('SYMBOL_NAME','').strip().upper()==name]
        if len(matches)!=1 or not str(matches[0].get('SECURITY_ID','')).isdigit():
            raise ValueError('Missing or ambiguous Dhan sector index: '+name)
        result[sector]=dict(name=name,security_id=str(matches[0]['SECURITY_ID']),exchange_segment='IDX_I',instrument='INDEX')
    if len({r['security_id'] for r in result.values()})!=len(INDICES):raise ValueError('Duplicate sector index security IDs')
    return result
