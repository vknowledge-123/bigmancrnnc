"""Versioned user-supplied sector membership, not a live index-weight feed."""

from .sector_indices import INDICES
from .stock_data import nifty50_source

# Only the intersection with the user's existing 50-stock snapshot is eligible.
# Energy in the supplied Oil & Gas table maps to the named Oil/Gas sector;
# Auto table membership maps to Automobile, not all Consumer Discretionary.
SECTORS_V1 = (
    ('Financial Services',39.18,('HDFCBANK','ICICIBANK','SBIN','AXISBANK','KOTAKBANK','BAJFINANCE','BSE','SHRIRAMFIN','BAJAJFINSV','SBILIFE','JIOFIN','HDFCLIFE')),
    ('Oil, Gas & Consumable Fuels',9.15,('RELIANCE','ONGC')),
    ('Information Technology',7.91,('INFY','TCS','HCLTECH','TECHM')),
    ('Automobile and Auto Components',6.41,('M&M','MARUTI','BAJAJ-AUTO','EICHERMOT','TMPV')),
)


# Keep the supplied symbol lists separate from the universe used for orders.
ADDITIONS = {
    'FMCG': 'PATANJALI RADICO ITC NESTLEIND HINDUNILVR VBL UNITDSPR GODREJCP BRITANNIA MARICO TATACONSUM COLPAL GODFRYPHLP DABUR UBL',
    'MidSmall IT & Telecom': 'COFORGE TATAELXSI MPHASIS PERSISTENT HFCL OFSS CYIENT INDUSTOWER KPITTECH NETWEB SAGILITY TATACOMM LTTS TATATECH ZENSARTECH AFFLE INTELLECT BHARTIHEXA HEXT IKS',
    'Healthcare': 'SUNPHARMA LAURUSLABS DIVISLAB GLENMARK APOLLOHOSP TORNTPHARM MAXHEALTH LUPIN CIPLA BIOCON DRREDDY AUROPHARMA MANKIND FORTIS ALKEM GLAND ZYDUSLIFE IPCALAB KIMS ABBOTINDIA',
    'Metal': 'APLAPOLLO HINDALCO VAML TATASTEEL VEDL ADANIENT JSWSTEEL SAIL HINDCOPPER HINDZINC NATIONALUM JINDALSTEL NMDC LLOYDSME JSL',
    'CPSE': 'BEL COALINDIA NTPC POWERGRID ONGC OIL COCHINSHIP SJVN NHPC NBCC NLCINDIA',
}
UNIVERSE = frozenset(nifty50_source()['symbols'])
SECTORS_V2 = SECTORS_V1 + tuple(
    (name,None,tuple(symbol for symbol in members.split() if symbol in UNIVERSE))
    for name,members in ADDITIONS.items()
)
POLICIES = {1:SECTORS_V1,2:SECTORS_V2}


def sectors_for(symbol,version=2):
    return [name for name,_,symbols in POLICIES[version] if symbol in symbols]


def sector_for(symbol,version=2):
    return next(iter(sectors_for(symbol,version)),None)


def sector_policy(version=2):
    groups=POLICIES[version]
    indices=dict(INDICES)
    return dict(version=version,source='User supplied sector tables, fixed membership snapshot',
        eligible_count=len({symbol for _,_,symbols in groups for symbol in symbols}),
        universe_count=len(UNIVERSE),
        sectors=[dict(name=name,index_name=indices[name],weight_pct=weight,symbols=list(symbols))
                 for name,weight,symbols in groups],
        note='Only members of the supplied Nifty 50 snapshot can qualify. Each stock has one rank and can match any of its indices. Weights are for reference only.')
