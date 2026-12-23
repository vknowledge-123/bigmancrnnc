'use strict';
// Both markets share the chart and event table, but have separate state,
// controls, requests and clocks.
const bitcoinDetail=$('gas-detail').cloneNode(true);
for(const el of [bitcoinDetail,...bitcoinDetail.querySelectorAll('[id]')]) {
  el.id=el.id.replace(/^gas-/,'btc-');
}
$('btc-chart-slot').replaceWith(bitcoinDetail);
$('btc-chart').setAttribute('aria-label','Bitcoin futures chart');
function mountSweeps(bitcoin) {
  const route=bitcoin?'bitcoin':'natural-gas';
  const root=$('view-'+route);
  const prefix=bitcoin?'btc-':'gas-';
  const field=key=>$(prefix+key);
  for(const el of root.querySelectorAll('[id]')) el.classList.add('gas-'+el.id.slice(prefix.length));
  const defaultTitle=field('contract').textContent;
  const hm = s => s ? s.slice(11, 16) : '—';
  const when=(s,t)=>bitcoin && t && t.slice(0,10)!==s.date ? hm(t)+' (+1d)' : hm(t);
  const stage = {
    before_open:'Before first close', no_data:'No data', incomplete:'Incomplete data',
    doji:'Flat previous session', no_swings:'No qualifying swings',
    waiting_sweep:'Awaiting sweep', waiting_virtual:'Awaiting virtual reversal',
    waiting_stop:'Awaiting virtual stop', waiting_real:'Awaiting fresh reversal',
    confirmed:'Entry confirmed', weekend:'Weekend signals disabled'
  };
  const bias = s => ({long:'Long',short:'Short',neutral:'Neutral'}[s.bias] || '—');
  function statusLabel(s) {
    if(s.entries?.length===2) return s.entries[1].stop_at?'Second SL hit':'Second entry confirmed';
    if(s.entries?.[0]?.stop_at) return s.through===s.closing?'First SL hit · No re-entry':'First SL hit · Watching for re-entry';
    if(s.through===s.closing) {
      const ended = {
        waiting_sweep:'No entry · No swing sweep',
        waiting_virtual:'No entry · No virtual reversal',
        waiting_stop:'No entry · Virtual stop never hit',
        waiting_real:'No entry · No fresh reversal after the stop'
      };
      if(ended[s.stage]) return ended[s.stage];
    }
    return stage[s.stage];
  }
  const names = s => {
    const entry=(s.bias==='long'?'▲':'▼')+' Setup '+bias(s);
    return {sweep:'Sweep',virtual:'Virtual',virtual_stop:'Stop hit',signal:entry+' 1',stop:'SL 1',second_signal:entry+' 2',second_stop:'SL 2'};
  };
  const table = (headers, rows) => `<div class="table-wrap"><table><thead><tr>
    ${headers.map(h=>`<th>${h}</th>`).join('')}</tr></thead><tbody>${rows.join('')}</tbody></table></div>`;
  const row = cells => '<tr>'+cells.map(c=>`<td>${c}</td>`).join('')+'</tr>';
  const sessionDate = ago => new Date(Date.now()+(bitcoin?0:19800000)-ago*86400000).toISOString().slice(0,10);
  let current, windowMode='both', live=true, timer, version=0, active=false;
  field('start').value=sessionDate(7);
  field('end').value=sessionDate(1);
  let tickTimer, tickVersion=0;
  function stopTicker() {
    clearTimeout(tickTimer);
    tickVersion++;
  }
  async function ticker() {
    if(!bitcoin || !active || !live) return;
    stopTicker();
    const id=tickVersion;
    let tick;
    try {tick=await api('/bitcoin/ticker');} catch(e) {
      if(e.message==='Not Found') {
        field('ticker').textContent='Bitcoin service offline';
        return;
      }
      tick=null;
    }
    if(id!==tickVersion || !active || !live) return;
    const label=field('ticker');
    label.textContent=tick?.streaming?'● Live · '+money(tick.price)+' USDT · Forming candle':'Stream reconnecting · REST candles';
    label.classList.toggle('long',!!tick?.streaming);
    tickTimer=setTimeout(ticker,5000);
  }

  const gapPanel=createGapPanel(route,root,field('chart'),()=>load());
  const chart=createGasChart(field,names,bitcoin,gapPanel);
  // A running workbench can serve the new page before its Python process
  // reloads. Older responses include only the final 60 bars. Reuse the
  // preceding report, or request that one date once for this contract.
  let priorCache;
  async function completeHistory(data) {
    const sessions=data.sessions || [data.session];
    const partial=sessions.filter(s=>s.prior_candles?.length===60);
    if(!partial.length) return;
    const byDate=new Map(sessions.map(s=>[s.date,s.candles]));
    const contract=c=>[c.symbol,c.expiry,c.security_id].join('/');
    for(const s of partial) {
      const date=s.previous.date, key=contract(data.contract)+'/'+date;
      let candles=byDate.get(date);
      if(!candles && priorCache?.key===key) candles=priorCache.candles;
      if(!candles) {
        const past=await api('/natural-gas/backtest',{start:date,end:date});
        if(contract(past.contract)===contract(data.contract)) candles=past.sessions.find(r=>r.date===date)?.candles;
      }
      if(!candles || candles[0]?.timestamp.slice(0,16)!==date+'T09:00' ||
         !s.prior_candles.every((bar,i)=>['timestamp','open','high','low','close'].every(k=>bar[k]===candles.at(i-60)?.[k]))) {
        throw Error('Previous session does not match the signal history. Restart the workbench to load both sessions.');
      }
      s.prior_candles=candles;
      if(!byDate.has(date)) priorCache={key,candles};
    }
  }
  function draw() {
    if(current && active && !field('detail').hidden) chart.update(current,current.prior_candles?.length?windowMode:'current');
  }

  function show(s) {
    current=s;
    gapPanel.render(s,t=>{
      if(windowMode!=='both'){windowMode='both';draw();}
      chart.focus(t);field('frame').scrollIntoView({block:'nearest'});
    });
    field('detail').hidden=false;
    field('both').disabled=field('prior').disabled=!s.prior_candles?.length;
    field('current').disabled=!s.candles.length;
    field('heading').textContent=s.date+' · '+bias(s)+' bias';
    field('stage').textContent=statusLabel(s);
    const p=s.previous;
    const pivotTime=t=>bitcoin?t.slice(5,10)+' '+hm(t):hm(t);
    field('context').textContent=(p ? `Previous session ${p.date} · Open ${money(p.open)} · Close ${money(p.close)} · Swings ${pivotTime(p.window_start)}–${pivotTime(p.window_end)} IST. ` : '') +
      (s.reason || 'Data through '+when(s,s.through)+' IST.')+(s.prior_issue?' '+s.prior_issue:'');
    field('stats').innerHTML=[['Swept level',money(s.sweep_level)],['Virtual entry',when(s,s.virtual_at)],['Virtual stop',money(s.virtual_stop)],['First entry',when(s,s.signal_at)],['SL 1',money(s.entries?.[0]?.stop)],['Second entry',when(s,s.entries?.[1]?.known_at)],['SL 2',money(s.entries?.[1]?.stop)]]
      .map(([k,v])=>`<div><small>${k}</small><b>${v}</b></div>`).join('');
    field('events').innerHTML=s.events.length ? table(['Event','Candle','Known at','Level / close','Rule'],s.events.map(e=>{
      const info=e.swept ? 'Crossed '+e.swept.map(p=>money(p.price)).join(', ')+' · Extreme '+money(e.extreme) :
        e.opposite_time ? `Closed ${s.bias==='long'?'above':'below'} ${money(e.threshold)} from ${when(s,e.opposite_time)}` : e.event==='virtual_stop'?'Virtual stop touched or crossed':'Signal stop touched or crossed';
      return row([`<button class="gas-locate" data-time="${esc(e.time)}">${names(s)[e.event]} ↗</button>`,when(s,e.time),when(s,e.known_at),money(e.price),info]);
    })) : `<p class="help">${esc(s.reason || statusLabel(s))}</p>`;
    field('level-title').textContent='Previous swings · '+s.levels.length+(bitcoin?
      ' · '+s.levels.filter(p=>p.swept_at).length+' already swept':'');
    const columns=['Pivot candle','Swing','Level','Confirmed at'];
    if(bitcoin) columns.push('Status at session open');
    field('levels').innerHTML=table(columns,s.levels.map(p=>{
      const cells=[`<button class="gas-locate" data-time="${esc(p.time)}">${pivotTime(p.time)} ↗</button>`,p.kind,money(p.price),pivotTime(p.known_at)];
      if(bitcoin) cells.push(p.swept_at?'Swept '+pivotTime(p.swept_at)+(p.eligible?' · Filter off':' · Excluded'):'Unswept');
      return row(cells);
    }));
    for(const button of field('detail').querySelectorAll('.gas-locate')) {
      button.onclick=()=>{
        if(windowMode!=='both') windowMode=field('levels').contains(button)?'prior':'current';
        draw();
        chart.focus(button.dataset.time);
        field('frame').scrollIntoView({block:'center'});
      };
    }
    draw();
  }

  function results(data) {
    const el=field('results'), list=data.sessions;
    el.hidden=false;
    el.innerHTML=`<h2>${data.signals} liquidity signals · ${list.length} session${list.length===1?'':'s'} · ${data.unavailable} unavailable</h2>`+
      table(['Session','Bias','Virtual','Stop hit','First entry','Signal close','SL 1','Second entry','Second close','SL 2','Liquidity status','Model entries','Model net'],list.map((s,i)=>row([
        `<button data-index="${i}">${s.date}</button>`,bias(s),when(s,s.virtual_at),
        when(s,s.events.find(e=>e.event==='virtual_stop')?.known_at),when(s,s.signal_at),money(s.signal_price),money(s.entries?.[0]?.stop),when(s,s.entries?.[1]?.known_at),money(s.entries?.[1]?.price),money(s.entries?.[1]?.stop),esc(s.reason || statusLabel(s)),
        s.mix?.selected?.trades.length??'—',s.mix?.comparable?money(s.mix.closed[s.mix.mode].reduce((a,b)=>a+b,0)):'—'
      ])));
    function select(i) {
      el.querySelectorAll('tbody tr').forEach((tr,j)=>tr.classList.toggle('selected',j===i));
      windowMode='both';
      show(list[i]);
    }
    el.querySelectorAll('button').forEach(b=>b.onclick=()=>select(Number(b.dataset.index)));
    select(Math.max(0,list.findIndex(s=>s.signal_at)));
  }
  function reset() {
    clearTimeout(timer);
    stopTicker();
    version++;
    field('refresh').disabled=field('dates').querySelector('button').disabled=false;
    field('detail').hidden=field('results').hidden=true;
    field('status').textContent='';
    field('contract').textContent=defaultTitle;
    current=null;
    chart.clear();
  }
  async function load() {
    clearTimeout(timer);
    const id=++version, msg=field('status');
    if(!live) field('detail').hidden=field('results').hidden=true;
    field('refresh').disabled=field('dates').querySelector('button').disabled=true;
    msg.classList.remove('error');
    msg.textContent='Loading five-minute candles from '+(bitcoin?'CoinDCX…':'Dhan…');
    try {
      const settings=bitcoin?{window_hours:Number(field('hours').value),ignore_swept:field('ignore').checked,weekends:field('weekends').checked}:{};
      const payload={rules:settings};
      if(!live)Object.assign(payload,{start:field('start').value,end:field('end').value});
      const data=await api(gapPanel.root+(live?'/live':'/backtest'),payload);
      if(id!==version)return;
      gapPanel.update(data);
      if(id!==version) return;
      if(!bitcoin) await completeHistory(data);
      if(id!==version) return;
      const c=data.contract;
      field('contract').textContent=bitcoin?defaultTitle:`${c.symbol} · Expiry ${c.expiry} · ID ${c.security_id}`;
      msg.textContent='Snapshot '+data.asof.slice(0,19).replace('T',' ')+' IST';
      if(live) {
        const s=data.session;
        show(s);
        const now=Date.now(), closed=now>=Date.parse(s.closing);
        if(closed) msg.textContent+=' · Session ended';
        else msg.textContent+=' · Automatic updates';
        const retry=data.retry_seconds*1000;
        const delay=bitcoin ? Math.min(retry,300000-now%300000+1800) :
          closed && s.stage!=='incomplete' ? 86400000-(now+19800000)%86400000+3000 :
          Math.min(retry,300000-now%300000+3000);
        if(active) timer=setTimeout(load,delay);
      } else results(data);
    } catch(e) {
      if(id!==version) return;
      chart.clear();
      field('detail').hidden=field('results').hidden=true;
      const oldServer=bitcoin && e.message==='Not Found';
      msg.textContent=oldServer?'The running server needs a restart to load Bitcoin Futures. Restart run.py after trading sessions have ended.':e.message;
      msg.classList.add('error');
      if(oldServer) return;
      if(active && live && !/401|credential|token|Connection/i.test(e.message)) {
        msg.textContent+=' · Retrying in one minute.';
        timer=setTimeout(load,60000);
      }
    } finally {
      if(id===version) field('refresh').disabled=field('dates').querySelector('button').disabled=false;
    }
  }
  function mode(isLive) {
    if(live===isLive) return;
    reset();
    windowMode='both';
    live=isLive;
    field('live').setAttribute('aria-pressed',live);
    field('replay').setAttribute('aria-pressed',!live);
    field('dates').hidden=live;
    field('refresh').hidden=!live;
    if(bitcoin) field('ticker').hidden=!live;
    if(live) {load();ticker();}
  }
  if(bitcoin) field('rules').onchange=()=>{
    if(live) {load();return;}
    reset();
    field('status').textContent='Run the backtest to apply these settings.';
  };
  field('live').onclick=()=>mode(true);
  field('replay').onclick=()=>mode(false);
  field('refresh').onclick=load;
  field('dates').onsubmit=e=>{e.preventDefault();load();};
  for(const mode of ['both','current','prior']) {
    field(mode).onclick=()=>{windowMode=mode;draw();chart.fit();};
  }
  function sync() {
    const visible=!root.hidden && !$('workspace').hidden && !document.hidden;
    if(visible===active) return;
    active=visible;
    if(!active) {
      clearTimeout(timer);
      stopTicker();
      if(root.hidden) chart.expand(false);
      if($('workspace').hidden) reset();
    } else {
      const button=document.querySelector('[data-view="'+route+'"]');
      if(button.parentElement.scrollWidth>button.parentElement.clientWidth)
        button.scrollIntoView({block:'nearest',inline:'nearest'});
      if(live) {load();ticker();}
      else draw();
    }
  }
  const watch=new MutationObserver(sync);
  for(const el of [root,$('workspace')]) watch.observe(el,{attributes:true,attributeFilter:['hidden']});
  document.addEventListener('visibilitychange',sync);
  sync();
}
mountSweeps(false);
mountSweeps(true);
