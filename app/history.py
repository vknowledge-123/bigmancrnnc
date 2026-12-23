import csv
import io
import math
from datetime import date, datetime, time, timedelta

from .dhan import BrokerError, bars
from .models import Bar, Dataset, OptionBar, IST
from .strategy import bias_from, previous_candle, strikes
from .delta_selection import historical_delta_legs
from .spread_filters import StructureRejected
from .price_action import entry_signal
from .nifty_bias import replay_entry,adjustment_candidate


def validate_dataset(dataset):
    for label, rows in [('daily',dataset.daily),('spot',dataset.spot),('options',dataset.options)]:
        seen={}
        for bar in rows:
            key=(bar.timestamp.date(),) if label=='daily' else (bar.timestamp,)
            if label=='options':
                key+=(bar.expiry,bar.strike,bar.option_type)
                if bar.timestamp.date()>bar.expiry:
                    raise ValueError('Option candle occurs after expiry')
            if label!='daily' and (bar.timestamp.second or bar.timestamp.microsecond):
                raise ValueError('Intraday bars must start at exact minute boundaries')
            if key in seen:
                raise ValueError(f'Duplicate {label} candle: {key}')
            seen[key]=bar
    no_entry=dataset.source=='dhan_fixed' and dataset.metadata.get('no_entry_signal') is True
    if not dataset.daily or not dataset.spot or (not dataset.options and not no_entry):
        raise ValueError('Dataset needs daily Nifty candles, minute spot candles and minute option candles')
    return dataset


def parse_csv(text, name):
    rows={'daily':[],'spot':[],'option':[]}
    reader=csv.DictReader(io.StringIO(text.lstrip('\ufeff')))
    needed={'kind','timestamp','open','high','low','close'}
    if not needed.issubset(reader.fieldnames or []):
        raise ValueError('CSV needs kind,timestamp,open,high,low,close columns; see the template')
    for i,row in enumerate(reader,2):
        kind=row['kind'].strip().lower()
        if kind not in rows:
            raise ValueError(f'Row {i}: kind must be daily, spot or option')
        values={k:row[k] for k in ('timestamp','open','high','low','close')}
        values['volume']=row.get('volume') or 0
        if kind=='option':
            values.update({k:row.get(k) for k in ('expiry','strike','option_type','lot_size')})
            values.update({k:row[k] for k in ('oi','iv','spot') if row.get(k)})
        try:
            rows[kind].append((OptionBar if kind=='option' else Bar).model_validate(values))
        except ValueError:
            raise ValueError(f'Row {i}: invalid candle or missing timezone/option metadata') from None
        if i>250000:
            raise ValueError('CSV exceeds 250,000 rows; split it into smaller datasets')
    return validate_dataset(Dataset(name=name,source='csv',daily=rows['daily'],spot=rows['spot'],options=rows['option'],
        metadata={'expiry_mapping':'user supplied fixed contracts','prices':'user supplied historical OHLC'}))


def download_history(broker, request, progress, cancelled):
    day=request.session_date
    daily=broker.daily(day-timedelta(days=15),day)
    spot=[b for b in broker.spot_history(day) if b.timestamp.date()==day]
    collected={}
    total=(2*request.strike_range+1)*2
    number=0
    if request.expiry_code!=1 and request.strike_range>3:
        raise ValueError('Dhan documents ATM +/-3 for other than near-expiry contracts; reduce the range')
    for kind in ('CE','PE'):
        for offset in range(-request.strike_range,request.strike_range+1):
            if cancelled():
                raise ValueError('Download cancelled; incomplete data was not committed')
            number+=1
            progress(number,total,f'Downloading {kind} ATM{offset:+d}')
            raw=broker.rolling(request,offset,kind)
            values=raw.get(kind.lower()) if isinstance(raw,dict) else None
            if not isinstance(values,dict):
                raise BrokerError('Dhan returned no rolling option series')
            parsed=bars(values)
            actual=values.get('strike',[])
            if len(actual)!=len(parsed):
                raise BrokerError('Rolling data must include the actual strike for every minute')
            optional={}
            for name in ('oi','iv','spot'):
                series=values.get(name,values.get('open_interest') if name=='oi' else None)
                if series is None or series==[]:continue
                if not isinstance(series,list) or len(series)!=len(parsed):
                    raise BrokerError(f'Rolling {name} array length disagrees with candles')
                optional[name]=series
            for i,(candle,strike) in enumerate(zip(parsed,actual)):
                if candle.timestamp.date()!=day:
                    continue
                numeric=float(strike)
                if not math.isfinite(numeric) or not numeric.is_integer():
                    raise BrokerError('Invalid actual strike in rolling data')
                bar=OptionBar(**candle.model_dump(),expiry=request.expiry_date,strike=int(numeric),
                              option_type=kind,lot_size=request.historical_lot_size,
                              **{name:v[i] for name,v in optional.items()})
                key=(bar.timestamp,bar.strike,bar.option_type)
                if key in collected and collected[key]!=bar:
                    raise BrokerError('Rolling series disagree for the same actual contract/minute')
                collected[key]=bar
    return validate_dataset(Dataset(name=f'Nifty {day} / {request.expiry_date}',source='dhan_rolling',
        daily=daily,spot=spot,options=list(collected.values()),metadata={
            'download':request.model_dump(mode='json'),'expiry_mapping':'USER_CONFIRMED: API does not return absolute expiry',
            'prices':'Dhan historical OHLC; no historical bid/ask','fixed_strikes':True,
            'coverage_note':'Only returned actual strikes are cached; missing minutes fail the affected backtest session.'}))


def complete_contract_history(broker, dataset, request, progress=lambda *a:None, cancelled=lambda:False):
    """Create a copy with entire selected contract series fetched by security ID.

    The caller confirms historical units per lot. A current master can resolve
    active expiries only; expired IDs must never be guessed or reused.
    """
    if dataset.source not in ('dhan_rolling','dhan_fixed'):
        raise ValueError('Exact-contract completion requires a Dhan historical dataset')
    dates=sorted({b.timestamp.date() for b in dataset.spot
                  if request.start_date<=b.timestamp.date()<=request.end_date})
    if not dates:
        raise ValueError('No spot sessions exist within this date range')
    spot={b.timestamp:b for b in dataset.spot}
    plan=[]
    for day in dates:
        previous=previous_candle(dataset.daily,day)
        bias=bias_from(previous)
        if bias=='skip':
            continue
        entry,confirmation=replay_entry(dataset.spot,dataset.daily,day,request.settings)
        bias=confirmation['bias']
        if entry is None:continue
        if entry not in spot:
            raise ValueError(f'{day}: entry-time Nifty spot candle is missing')
        expiries=sorted({b.expiry for b in dataset.options if b.timestamp.date()==day and b.expiry>=day})
        if not expiries:
            raise ValueError(f'{day}: no option expiry available at entry')
        if cancelled(): raise ValueError('Contract download cancelled')
        try:
            selected=(historical_delta_legs(dataset,entry,expiries[0],bias,request.settings)[0]
                      if request.settings.selection_mode=='delta' else strikes(spot[entry].open,bias,request.settings))
            event=adjustment_candidate(dataset.spot,day,entry,bias,request.settings,dataset.daily)
            if event:
                at=datetime.fromisoformat(event['time']);config=request.settings.model_copy(update={'strategy':'credit_spread'})
                if at not in spot:raise ValueError('Missing adjustment entry-time Nifty candle')
                selected+=(historical_delta_legs(dataset,at,expiries[0],event['bias'],config)[0]
                           if config.selection_mode=='delta' else strikes(spot[at].open,event['bias'],config))
            selected=list({(l['strike'],l['option_type']):l for l in selected}.values())
            contracts=broker.resolve(selected,expiries[0])
        except BrokerError as exc:
            raise BrokerError(f'{exc}. Exact history needs contracts in the current Dhan master; '
                              'for expired contracts, import verified fixed-contract CSV data.') from None
        if any(c['lot_size']!=request.historical_lot_size for c in contracts):
            raise ValueError('Confirmed units per lot disagree with the resolved contracts. '
                             'Check historical lot size; this is not the number of lots.')
        plan.extend((day,c) for c in contracts)
    if not plan:
        raise ValueError('No trading sessions need contract history (previous candles are dojis)')
    downloaded={}; audit=[]; replacements=set(); corrected=set()
    for i,(day,contract) in enumerate(plan):
        if cancelled(): raise ValueError('Contract download cancelled; no dataset was saved')
        progress(i,len(plan),f'Downloading {day} {contract["strike"]}{contract["option_type"]}')
        expiry=date.fromisoformat(contract['expiry'])
        candles=[b for b in broker.option_history(day,contract) if b.timestamp.date()==day]
        if not candles:
            raise BrokerError(f'No fixed-contract history for {day} {contract["strike"]}{contract["option_type"]}')
        for candle in candles:
            bar=OptionBar(**candle.model_dump(),expiry=expiry,strike=contract['strike'],
                          option_type=contract['option_type'],lot_size=request.historical_lot_size)
            key=(bar.timestamp,expiry,bar.strike,bar.option_type)
            if key in downloaded:
                raise BrokerError('Duplicate minute in fixed-contract history')
            downloaded[key]=bar
        replacements.add((day,expiry,contract['strike'],contract['option_type']))
        corrected.add((day,expiry))
        audit.append(dict(session_date=str(day),**contract,candles=len(candles)))
        progress(i+1,len(plan),f'Downloaded {day} {contract["strike"]}{contract["option_type"]}')
    if cancelled(): raise ValueError('Contract download cancelled; no dataset was saved')
    options=[]
    for bar in dataset.options:
        if (bar.timestamp.date(),bar.expiry,bar.strike,bar.option_type) in replacements:
            continue
        if (bar.timestamp.date(),bar.expiry) in corrected:
            bar=bar.model_copy(update={'lot_size':request.historical_lot_size})
        options.append(bar)
    options.extend(downloaded.values())
    retained_audit=[row for row in dataset.metadata.get('fixed_contract_downloads',[])
                    if (date.fromisoformat(row['session_date']),date.fromisoformat(row['expiry']),
                        row['strike'],row['option_type']) not in replacements]
    metadata={**dataset.metadata,'completed_from':request.dataset_id,
        'fixed_contract_downloads':retained_audit+audit,'completion_settings':request.settings.model_dump(),
        'confirmed_units_per_lot':request.historical_lot_size,
        'previous_units_per_lot':sorted({b.lot_size for b in dataset.options
                                       if (b.timestamp.date(),b.expiry) in corrected}),
        'coverage_note':'Selected contracts replaced with Dhan security-ID history. '
                        'Missing minutes remain missing; backtest validates each required minute.'}
    name=dataset.name.removesuffix(' [fixed contracts]')[:80]+' [fixed contracts]'
    return validate_dataset(Dataset(name=name,source=dataset.source,
                                    daily=dataset.daily,spot=dataset.spot,options=options,metadata=metadata))


def download_fixed_history(broker, request, progress=lambda *a:None, cancelled=lambda:False):
    """Select once at entry spot; fetch exact security IDs, no rolling mapping."""
    day=request.session_date
    if cancelled(): raise ValueError('Download cancelled')
    progress(0,4,'Loading daily bias and entry-time Nifty spot')
    daily=broker.daily(day-timedelta(days=15),day)
    spot=[b for b in broker.spot_history(day) if b.timestamp.date()==day]
    previous=previous_candle(daily,day)
    entry,confirmation=replay_entry(spot,daily,day,request.settings)
    if entry is None:
        return validate_dataset(Dataset(name=f'Nifty {day} / {request.expiry_date} [no confirmation]',
            source='dhan_fixed',daily=daily,spot=spot,options=[],metadata={
                'download':request.model_dump(mode='json'),'no_entry_signal':True,'entry_confirmation':confirmation}))
    candle=next((b for b in spot if b.timestamp==entry),None)
    if candle is None: raise ValueError('Entry-time Nifty spot candle is missing')
    bias=confirmation['bias']
    if bias=='skip': raise ValueError('Previous candle was a doji; strategy has no contracts to download for this session')
    if request.settings.selection_mode=='delta':
        return download_delta_history(broker,request,daily,spot,bias,progress,cancelled,entry,confirmation)
    selected=strikes(candle.open,bias,request.settings)
    event=adjustment_candidate(spot,day,entry,bias,request.settings,daily)
    if event:
        at=datetime.fromisoformat(event['time']);hedge_spot=next((b for b in spot if b.timestamp==at),None)
        if hedge_spot is None:raise ValueError('Missing adjustment entry-time Nifty candle')
        selected+=strikes(hedge_spot.open,event['bias'],request.settings.model_copy(update={'strategy':'credit_spread'}))
    selected=list({(l['strike'],l['option_type']):l for l in selected}.values())
    contracts=broker.resolve(selected,request.expiry_date)
    if any(c['lot_size']!=request.historical_lot_size for c in contracts):
        raise ValueError('Historical units per lot disagree with the selected contracts; verify the lot size')
    options=[]; audit=[]
    for i,contract in enumerate(contracts):
        if cancelled(): raise ValueError('Download cancelled')
        progress(i,len(contracts),f'Downloading fixed {contract["strike"]}{contract["option_type"]}')
        rows=[b for b in broker.option_history(day,contract) if b.timestamp.date()==day]
        if not rows: raise BrokerError(f'No exact-contract history for {contract["strike"]}{contract["option_type"]}')
        options.extend(OptionBar(**b.model_dump(),expiry=request.expiry_date,strike=contract['strike'],
            option_type=contract['option_type'],lot_size=request.historical_lot_size) for b in rows)
        audit.append(dict(session_date=str(day),**contract,candles=len(rows)))
        progress(i+1,len(contracts),f'Downloaded fixed {contract["strike"]}{contract["option_type"]}')
    if cancelled(): raise ValueError('Download cancelled')
    return validate_dataset(Dataset(name=f'Nifty {day} / {request.expiry_date} [fixed contracts]',
        source='dhan_fixed',daily=daily,spot=spot,options=options,metadata={
            'download':request.model_dump(mode='json'),'fixed_contract_downloads':audit,
            'expiry_mapping':'Exact security IDs resolved from Dhan instrument master',
            'prices':'Dhan historical OHLC; no historical bid/ask','fixed_strikes':True,
            'selection_spot':candle.open,'selection_time':entry.isoformat(),'bias':bias,
            'entry_confirmation':confirmation,
            'confirmed_units_per_lot':request.historical_lot_size,
            'completion_settings':request.settings.model_dump(),
            'coverage_note':'Only the selected strategy contracts are downloaded. Missing minutes remain incomplete; changing strategy or strikes may require new contracts.'}))


def download_delta_history(broker,request,daily,spot,bias,progress,cancelled,entry=None,confirmation=None):
    day=request.session_date;expiry=request.expiry_date;settings=request.settings
    entry=entry or datetime.combine(day,time.fromisoformat(settings.entry_time),IST)
    prior=next((b for b in spot if b.timestamp==entry-timedelta(minutes=1)),None)
    if prior is None: raise ValueError('Delta history needs the completed minute before entry')
    master=[r for r in broker.master() if r['expiry']==str(expiry)]
    if not master: raise ValueError('Expiry unavailable in current instrument master; import verified historical candles')
    event=adjustment_candidate(spot,day,entry,bias,settings,daily)
    centers=[(prior.close,bias,settings.strategy)]
    if event:
        hedge_at=datetime.fromisoformat(event['time']);hedge_prior=next((b for b in spot if b.timestamp==hedge_at-timedelta(minutes=1)),None)
        if hedge_prior is None:raise ValueError('Missing prior-minute Nifty price for adjustment delta scan')
        centers.append((hedge_prior.close,event['bias'],'credit_spread'))
    universe=[r for r in master if r['strike']%50==0 and any(0<abs(r['strike']-price)<=settings.delta_scan_distance
              and (strategy!='credit_spread' or r['option_type']==('PE' if direction=='bullish' else 'CE'))
              and (r['strike']<price if r['option_type']=='PE' else r['strike']>price) for price,direction,strategy in centers)]
    options=[];audit=[];loaded=set();empty=[]
    def fetch(contract,number,total):
        if cancelled(): raise ValueError('Download cancelled')
        if contract['lot_size']!=request.historical_lot_size: raise ValueError('Historical units per lot disagree with contract master')
        progress(number,total,f'Delta scan: {contract["strike"]}{contract["option_type"]}')
        rows=[b for b in broker.option_history(day,contract) if b.timestamp.date()==day]
        options.extend(OptionBar(**b.model_dump(),expiry=expiry,strike=contract['strike'],
            option_type=contract['option_type'],lot_size=request.historical_lot_size) for b in rows)
        loaded.add((contract['strike'],contract['option_type']))
        audit.append(dict(session_date=str(day),**contract,candles=len(rows)))
        if not rows: empty.append(f'{contract["strike"]}{contract["option_type"]}')
    for i,contract in enumerate(universe): fetch(contract,i,len(universe)+2)
    dataset=Dataset(name=f'Nifty {day} / {expiry} [delta contracts]',source='dhan_fixed',
        daily=daily,spot=spot,options=options,metadata={'selection_mode':'delta','delta_sessions':{str(day):settings.delta_scan_distance}})
    available={(r['strike'],r['option_type']) for r in master}
    try:selected,selection=historical_delta_legs(dataset,entry,expiry,bias,settings,available)
    except StructureRejected as exc:selected=[];selection={'status':'skipped','reason':str(exc)}
    if event and selected:
        hedge_settings=settings.model_copy(update={'strategy':'credit_spread'})
        try:
            hedge_legs,hedge_selection=historical_delta_legs(dataset,hedge_at,expiry,event['bias'],hedge_settings,available)
            selected+=hedge_legs;selection['adjustment_selection']=hedge_selection
        except StructureRejected as exc:selection['adjustment_selection']={'status':'skipped','reason':str(exc)}
    selected=list({(l['strike'],l['option_type']):l for l in selected}.values())
    contracts=broker.resolve(selected,expiry) if selected else []
    extra=[r for r in contracts if (r['strike'],r['option_type']) not in loaded]
    for i,contract in enumerate(extra):fetch(contract,len(universe)+i,len(universe)+len(extra))
    if cancelled(): raise ValueError('Download cancelled')
    dataset.options=options
    dataset.metadata.update(download=request.model_dump(mode='json'),fixed_contract_downloads=audit,
        entry_confirmation=confirmation,
        selection=selection,completion_settings=settings.model_dump(),delta_scan_distance=settings.delta_scan_distance,
        expiry_mapping='Exact security IDs from Dhan master',prices='Dhan historical OHLC; delta estimated from previous-minute closes',
        confirmed_units_per_lot=request.historical_lot_size,empty_contracts=empty,
        coverage_note='Historical deltas are model estimates, not broker Greeks. Only completed prior-minute data selects strikes; all legs remain fixed until exit.')
    progress(len(audit),len(audit),'Delta candidates and selected hedges downloaded')
    return validate_dataset(dataset)


def demo_dataset():
    """Deterministic artificial prices, visibly labelled; not a performance claim."""
    days=[date(2026,10,26),date(2026,10,27),date(2026,10,28)]
    daily=[]
    # The first demo session needs both prior daily bars for version 2 bias.
    for day,op,cl in [(date(2026,10,22),24850,24900),(date(2026,10,23),24900,25000),
                      (days[0],25000,24950),(days[1],24950,25040)]:
        daily.append(Bar(timestamp=datetime.combine(day,time(0),IST),open=op,high=max(op,cl)+70,low=min(op,cl)-70,close=cl))
    spot=[]; options=[]
    expiry=date(2026,10,29)
    for d,day in enumerate(days):
        for minute in range(375):
            stamp=datetime.combine(day,time(9,15),IST)+timedelta(minutes=minute)
            price=25000+math.sin(minute/48+d)*55+(minute/365)*(70 if d!=1 else -100)
            spot.append(Bar(timestamp=stamp,open=price,high=price+3,low=price-3,close=price+1))
            for strike in range(24300,25751,50):
                for kind in ('CE','PE'):
                    intrinsic=max(0,price-strike) if kind=='CE' else max(0,strike-price)
                    premium=intrinsic+max(1,85-minute*.15)*math.exp(-abs(price-strike)/330)
                    close=premium*.997
                    options.append(OptionBar(timestamp=stamp,open=round(premium,2),high=round(premium+1,2),
                        low=round(max(.01,close-.5),2),close=round(close,2),volume=1000,
                        expiry=expiry,strike=strike,option_type=kind,lot_size=50))
    return Dataset(name='DEMO - artificial prices, 3 sessions',source='demo',daily=daily,spot=spot,options=options,
                   metadata={'warning':'Synthetic educational data. Lot size 50 is fictional; do not use this performance to trade.'})
