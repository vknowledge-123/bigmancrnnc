'use strict';
// MA Gap research controls and shared time-aligned price/oscillator annotations.
function createGapPanel(market,view,host,reload){
  const nifty=market==='nifty', minutes=nifty?3:5, root='/ma-gap/'+market;
  const modes={existing:'Existing liquidity',gap:'MA Gap only',both:'Liquidity + direction',either:'Either signal',momentum:'Liquidity + momentum'};
  const select=(key,caption,options)=>'<label>'+caption+'<select name="'+key+'">'+Object.entries(options).map(([k,v])=>'<option value="'+k+'">'+v+'</option>').join('')+'</select></label>';
  const check=(key,caption)=>'<label class="mg-check"><input name="'+key+'" type="checkbox">'+caption+'</label>';
  const num=(key,caption,step=1)=>'<label>'+caption+'<input name="'+key+'" type="number" required min="0" step="'+step+'"></label>';
  const pair=(key,label,i)=>'<div class="mg-pair">'+check(key,label)+num('fast'+i,'Fast')+num('slow'+i,'Slow')+'</div>';
  const panel=document.createElement('details');
  panel.className='panel mg-controls';
  panel.innerHTML='<summary>MA Gap Mix · '+minutes+' min <span class="mg-current"></span></summary>'+
    '<form><div class="mg-grid">'+select('mode','Research entry',modes)+
    select('exits','Research exits',{existing:'Existing rules',atr:'ATR stop and target',hybrid:'Swing stop + ATR trail'})+
    select('source','Price source',{ohlc4:'OHLC4',close:'Close',hl2:'HL2',hlc3:'HLC3',open:'Open'})+
    num('window','Confirmation window ('+(nifty?'1m':'5m')+' bars)')+num('moves','Consecutive MA moves')+num('limit','Max entries (1–2)')+
    '</div><div class="mg-row">'+check('show','Show histogram')+check('arrows','Show crossover arrows')+check('confirm_second','Filter second signal')+'</div>'+
    '<div class="mg-pairs">'+pair('ema1','EMA',1)+pair('ema2','EMA',2)+pair('sma','SMA',3)+
    '<div class="mg-pair">'+check('price','Price vs SMA')+num('length','Length')+'</div></div>'+
    '<div class="mg-grid">'+num('atr','ATR period')+num('stop_mult','Stop × ATR','any')+num('reward','Reward multiple','any')+
    num('units','Underlying units','any')+num('slippage','Slippage per side (points)','any')+num('costs','Round-trip cost / trade','any')+'</div>'+
    '<div class="mg-row">'+check('trail','Trail after ATR target')+'<button class="primary">Save & apply</button><span role="status"></span></div></form>'+
    '<p class="help">Direction checks the sign of the latest completed Blend. Momentum checks consecutive moves even before zero. Waiting ends at the original stop or window expiry. Either skips simultaneous conflicts. A pure crossover uses its candle extreme for a swing stop. Hybrid activates trailing at ATR × stop × reward. The trail uses a '+minutes+'m colour reversal. Up to two entries, with a fresh same-direction signal after an initial SL.</p>'+
    '<p class="help">Signal research only. Does not change orders or option risk settings. Based on MA Gap Mix by Options360.</p>';
  view.querySelector('.page-title').after(panel);
  const hist=document.createElement('div');
  hist.className='mg-plot';
  hist.innerHTML='<div class="mg-head"><strong>MA Gap Mix · '+minutes+'m</strong><small><b>▲ Indicator Long</b> · <b>▼ Indicator Short</b></small><span></span></div><svg role="img" aria-label="MA Gap Mix percentage histogram"></svg>';
  const detail=document.createElement('article');
  detail.className='panel mg-results';
  detail.hidden=hist.hidden=true;
  const anchor=host.parentElement.querySelector('.gas-grip');
  anchor.after(hist);
  (nifty?host.closest('article'):host.closest('.panel')).after(detail);
  let prefs,report,focus,points=[],mix,latest,activeRun,crosses=[],priorEntries=[];
  const indicator=d=>d>0?'▲ Indicator Long':'▼ Indicator Short';
  const form=panel.querySelector('form'), status=form.querySelector('[role=status]'), head=hist.querySelector('span'), svg=hist.querySelector('svg');
  const hm=t=>t?.slice(11,16)||'—';
  const sign=d=>d===1?'Long':'Short';
  const pct=x=>x==null?'—':x.toFixed(4)+'%';
  function populate(s){
    prefs=s;
    for(const input of form.elements)if(input.name){
      if(input.type==='checkbox')input.checked=s[input.name];else input.value=s[input.name];
    }
    panel.querySelector('.mg-current').textContent=modes[s.mode]+' · '+s.exits;
    form.dataset.ready='yes';
  }
  form.onsubmit=async e=>{
    e.preventDefault();
    const body={};
    for(const input of form.elements)if(input.name)body[input.name]=input.type==='checkbox'?input.checked:input.type==='number'?Number(input.value):input.value;
    status.textContent='Saving…';
    try{populate(await api(root+'/settings',body));status.textContent='Saved';reload();}
    catch(e){status.textContent=e.message;}
  };
  panel.ontoggle=async()=>{
    if(panel.open&&!prefs)try{populate(await api(root+'/settings'));}catch(e){status.textContent=e.message;}
  };
  const table=(headers,rows)=>'<div class="table-wrap"><table><thead><tr>'+headers.map(k=>'<th>'+k+'</th>').join('')+'</tr></thead><tbody>'+rows.map(r=>'<tr>'+r.map(x=>'<td>'+x+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>';
  function comparison(r,title){
    const box=detail.querySelector('.mg-compare');
    box.innerHTML='<h3>'+title+'</h3><p class="help">'+r.included+' matched sessions · '+r.excluded+' unavailable</p>'+
      table(['Entry rule','Trades','Net','Win rate','Max drawdown','Profit factor'],r.rows.map(x=>[
        x.mode===prefs.mode?'<b>'+modes[x.mode]+'</b>':modes[x.mode],x.trades,money(x.net),x.win_rate==null?'—':money(x.win_rate)+'%',money(x.drawdown),money(x.profit_factor)]))+
      '<p class="help">Underlying '+(market==='bitcoin'?'USDT':'points')+' × '+prefs.units+' units. Next candle open fills, '+prefs.slippage+' points slippage per side and '+prefs.costs+' total cost per trade. SL first on ambiguous bars. Open trades close at session end. Drawdown uses closed trades. No option premiums or broker fills.</p>';
  }
  function render(session,fn){
    focus=fn;
    mix=session.mix;
    detail.hidden=!mix;
    hist.hidden=!mix||!prefs?.show||!(mix.points.length||mix.history?.length);
    hist.querySelector('small').hidden=!prefs?.arrows;
    points=mix?[...(mix.history||[]),...mix.points]:[];
    latest=points.at(-1);
    if(!mix)return;
    const previous=mix.prior_verified?mix.history:[];
    crosses=[...previous,...mix.points].filter(p=>p.cross);
    priorEntries=session.prior_signals||[];
    const sessionDate=nifty?session.prior_candles?.[0]?.time.slice(0,10):session.previous?.date;
    const dated=t=>t.slice(0,10)+' · '+hm(t);
    const selected=mix.selected;
    const cond=mix.issue?'Data unavailable':selected?.pending?'Confirmed · waiting for next open':selected?.waiting?'Waiting for MA confirmation':
      selected?.trades.at(-1)?.reason|| (selected?.trades.length?'Position open':'No simulated entry');
    const jump=(t,txt)=>'<button class="text-button" data-jump="'+esc(t)+'">'+esc(txt)+'</button>';
    detail.innerHTML='<div class="mg-row"><h3>'+modes[mix.mode]+' · '+esc(cond)+'</h3><small>'+mix.warmup+' / '+mix.required+' warm-up bars</small></div>'+
      (mix.issue?'<p class="warn">'+esc(mix.issue)+'</p>':'')+
      (selected?.pending?'<p class="help">'+sign(selected.pending.direction)+' confirmed at '+hm(selected.pending.known_at)+' IST. The simulation will use the next candle open.</p>':'')+
      (selected?.waiting?'<p class="help">'+sign(selected.waiting.direction)+' setup at '+hm(selected.waiting.known_at)+' IST. A touch of '+money(selected.waiting.stop)+' cancels confirmation.</p>':'')+
      (selected?.trades.length?table(['Side','Trigger','MA close IST','Blend','Known IST','Fill IST','Entry','SL','TG','Exit','Net'],selected.trades.map(t=>[
        sign(t.direction),esc(t.setup)+' · '+hm(t.original),t.reading_at?.slice(0,10)===session.date?hm(t.reading_at):esc(t.reading_at?.slice(0,16).replace('T',' ')||'—'),
        pct(t.blend),hm(t.known_at),jump(t.entry_time,hm(t.entry_time)),money(t.entry),money(t.stop),money(t.target),
        t.reason?jump(t.exit_time,t.reason+' '+money(t.exit)+' · '+hm(t.exit_time)):t.exit_next?'TSL pending':'Open',money(t.net)])):'')+
      '<div class="mg-row">'+(selected?.events||[]).map(e=>jump(e.time,e.kind+' · '+hm(e.known_at||e.time))).join('')+'</div>'+
      (prefs.arrows?'<p class="help">Blue ▲ Indicator Long and orange ▼ Indicator Short mark completed MA Gap Mix zero crosses. A count such as ×3 groups nearby labels. Zoom in or select a time below to see each signal.</p>':'')+
      (sessionDate?'<details class="mg-prior"><summary>Previous setups · '+esc(sessionDate)+' · '+priorEntries.length+(priorEntries.length===1?' entry':' entries')+'</summary>'+
        table(['Confirmed IST','Setup','Direction','Close','SL'],priorEntries.map(e=>[jump(e.time,dated(e.known_at)),esc(e.setup_label||e.setup||'Liquidity'),e.direction==='bullish'?'Long':'Short',money(e.price),money(e.stop)]))+'</details>':'')+
      '<details class="mg-crosses"><summary>MA crossover signals · '+crosses.length+'</summary>'+
      table(['Close IST','Indicator signal','Blend','ATR'],crosses.map(p=>[jump(p.marker,dated(p.known_at)),indicator(p.cross),pct(p.blend),money(p.atr)]))+'</details>'+
      (report?'<div class="mg-compare"></div>':'')+
      (report&&nifty?'<button class="secondary mg-full">Compare all sessions in this run</button>':'');
    if(report)comparison(report,nifty?'Entry comparison · selected session':'Entry comparison · date range');
    const button=detail.querySelector('.mg-full');
    if(button)button.onclick=async()=>{
      button.disabled=true;button.textContent='Comparing saved sessions…';
      try{
        const r=await api(root+'/compare',{run:activeRun});
        if(button.isConnected)comparison(r.comparison,'Entry comparison · saved run');
        button.remove();
      }catch(e){button.disabled=false;button.textContent='Retry · '+e.message;}
    };
    inspect();
  }
  detail.onclick=e=>{const btn=e.target.closest('[data-jump]');if(btn)focus(btn.dataset.jump);};
  function inspect(t){
    if(hist.hidden)return;
    const p=t?points.findLast(p=>Date.parse(p.marker)<=Date.parse(t)):latest;
    head.textContent=p?p.known_at.slice(5,10)+' · '+hm(p.known_at)+' IST close · '+pct(p.blend)+' · ATR '+money(p.atr)+(p.cross?' · '+sign(p.cross)+' cross':''):'Awaiting completed bar';
    const cursor=svg.querySelector('.mg-cursor');
    if(cursor){
      const at=svg.querySelector('[data-bar="'+p?.marker+'"]');
      cursor.setAttribute('visibility',t&&at?'visible':'hidden');
      if(at)cursor.setAttribute('transform','translate('+at.dataset.x+' 0)');
    }
  }
  function draw(project,width,spacing){
    if(hist.hidden)return;
    const items=points.map(p=>[p,project(p.marker)]).filter(([,x])=>x!=null&&x>=0&&x<=width);
    const peak=Math.max(0.000001,...items.map(([p])=>Math.abs(p.blend)));
    const w=Math.max(.8,Math.min(28,spacing*.8));
    const baseline=63;
    svg.innerHTML='<line x1="0" y1="63" x2="'+width+'" y2="63" stroke="#adbfce"/>'+
      items.map(([p,x])=>{
        const h=Math.max(.6,Math.abs(p.blend)*55/peak);
        const left=Math.max(0,x-w/2), right=Math.min(width,x+w/2);
        return '<rect data-bar="'+p.marker+'" data-x="'+x+'" x="'+left+'" width="'+(right-left)+'" y="'+(p.blend>0?baseline-h:baseline)+'" height="'+h+'" fill="'+(p.blend>0?'#008879':'#ce5260')+'"><title>'+p.known_at.slice(5,10)+' · '+hm(p.known_at)+' IST · '+pct(p.blend)+'</title></rect>';
      }).join('')+
      '<g class="mg-cursor" visibility="hidden"><line y1="0" y2="125" stroke="#385075" stroke-dasharray="4 2"/></g>'+
      (items.length?'<text x="'+(width+3)+'" y="13">'+peak.toFixed(3)+'%</text><text x="'+(width+3)+'" y="67">0</text><text x="'+(width+3)+'" y="122">−'+peak.toFixed(3)+'%</text>':'');
  }
  svg.onpointermove=e=>{if(e.target.dataset.bar)inspect(e.target.dataset.bar);};
  svg.onpointerleave=()=>inspect();
  svg.onclick=e=>{if(e.target.dataset.bar)focus(e.target.dataset.bar);};
  function marks(){
    if(!mix)return [];
    const list=priorEntries.map(e=>({
      time:e.time,known_at:e.known_at,direction:e.direction==='bullish'?1:-1,setup:true,
      label:(e.direction==='bullish'?'▲ Setup Long ':'▼ Setup Short ')+e.number,
      color:e.direction==='bullish'?'#007568':'#ba344b'
    }));
    if(prefs.arrows)for(const p of crosses)list.push({time:p.marker,known_at:p.known_at,direction:p.cross,
      color:p.cross>0?'#2169c5':'#b4540a',cross:true,label:indicator(p.cross)});
    for(const e of mix.selected?.events||[]){
      if(!e.direction||e.kind==='Confirmation expired'||e.kind==='Setup invalidated')continue;
      if(prefs.mode==='existing'&&prefs.exits==='existing')continue;
      const confirmation=e.kind==='Confirmed';
      if(confirmation&&!mix.selected.pending)continue;
      const entry=e.kind.startsWith('Entry')||confirmation;
      list.push({...e,label:entry?'✓ '+sign(e.direction):e.kind,color:entry?'#175354':'#704b99'});
    }
    return list;
  }
  function update(data,run){
    if(!prefs||JSON.stringify(prefs)!==JSON.stringify(data.mix_settings))populate(data.mix_settings);
    report=data.comparison;activeRun=run;
  }
  function clear(){mix=null;detail.hidden=hist.hidden=true;}
  return {render,draw,update,clear,marks,inspect,root};
}
