'use strict';
(() => {
  const el = key => $('sg-'+key);
  const page=$('view-signals'), host=el('stage'), svg=el('chart'), picker=el('picker');
  const root='/nifty-buy/signals';
  const up='#008879', down='#cf485b';
  const clamp=(n,min,max)=>Math.max(min,Math.min(n,max));
  const minute=t=>Number(t.slice(11,13))*60+Number(t.slice(14,16));
  const time=m=>String(Math.floor(m/60)).padStart(2,'0')+':'+String(m%60).padStart(2,'0');
  const direction=m=>m.direction==='bullish'?'BUY':'SELL';
  const setup=k=>stockEntrySetups.find(o=>o[0]===k)?.[1] ||
    ({nifty_stop_reentry:'Re-entry after stop',forced_bullish:'Forced call',forced_bearish:'Forced put'})[k] || k || 'Signal';
  const label=m=>m.setup_label||setup(m.setup);
  const levelText=l=>l.label+'  '+money(l.price)+(l.upper!=null?'–'+money(l.upper):'')+'  ·  '+l.time.slice(11,16);
  const levelDetails=m=>(m.levels||[]).map(l=>esc(levelText(l))).join('<br>');
  let mode='',data=null,first=0,span=0,total=0,origin=555,geom=null,drag=null;
  let active=false,timer,version=0,focusIndex=0,pinned=null;
  const slots=new Map();
  const index=t=>minute(t)-origin;
  function info(bar){
    el('info').innerHTML=bar?`<strong>${bar.time.slice(11,16)} IST</strong>
      ${['open','high','low','close'].map(k=>`<span>${k[0].toUpperCase()} <strong>${money(bar[k])}</strong></span>`).join('')}
      <b class="${bar.close>=bar.open?'sg-buy':'sg-sell'}">${bar.close>=bar.open?'+':''}${money(bar.close-bar.open)}</b>`:'';
  }
  function draw(){
    const W=host.clientWidth,H=host.clientHeight;
    el('tip').hidden=true;
    geom=null;
    svg.innerHTML='';
    info(null);
    for(const k of ['plus','minus','all','focus'])el(k).disabled=true;
    if(!data?.candles.length||!W)return;
    const L=3,R=W-(W<520?68:82),step=(R-L)/span;
    first=clamp(Math.round(first),0,total-span);
    const x=i=>L+(i-first+.5)*step;
    const rows=[...slots].filter(([i])=>i>=first&&i<first+span);
    const visible=[...data.signals,...(data.watching||[])].filter(m=>index(m.time)>=first&&index(m.time)<first+span);
    const last=rows.at(-1)?.[1];
    info(last);
    const low=Math.min(...rows.map(([,b])=>b.low)),high=Math.max(...rows.map(([,b])=>b.high));
    const range=high-low||1;
    let parts=[];
    const line=(a,b,c,d,color,dash='')=>`<line x1="${a}" y1="${b}" x2="${c}" y2="${d}" stroke="${color}" stroke-dasharray="${dash}"/>`;
    const txt=(a,b,value,anchor='middle',cls='')=>`<text x="${a}" y="${b}" text-anchor="${anchor}" class="${cls}">${esc(value)}</text>`;
    const rect=(a,b,w,h,color,r=0)=>`<rect x="${a}" y="${b}" width="${w}" height="${h}" fill="${color}" rx="${r}"/>`;
    const chipW=Math.min(R-4,W<520?208:234);
    const lanes={BUY:[],SELL:[]};
    const chips=visible.map(m=>{
      const side=direction(m),left=chipW/2+3,right=R-chipW/2;
      let center=clamp(x(index(m.time)),left,right);
      const band=lanes[side];
      let lane=band.find(l=>l.last.center+chipW+8<=right);
      if(!lane&&band.length===1&&band[0].count===1&&right-left>=chipW+8){
        lane=band[0];
        lane.last.center=right-chipW-8;
      }
      if(!lane){lane={count:0,height:0};band.push(lane);}
      if(lane.last)center=Math.max(center,lane.last.center+chipW+8);
      const levels=m.levels||[],height=43+levels.length*16;
      lane.height=Math.max(lane.height,height);
      lane.count++;
      lane.last={m,side,center,lane,levels,height};
      return lane.last;
    });
    function layout(band){
      let offset=0;
      for(const lane of band){lane.offset=offset;offset+=lane.height+5;}
      return offset;
    }
    const top=20+layout(lanes.SELL),bottom=H-45-layout(lanes.BUY);
    const y=p=>bottom-(p-low)/range*(bottom-top);
    const gap=span<=35?5:span<=90?15:span<=190?30:60;
    const marks=Math.max(gap,Math.ceil(68/(step*gap))*gap);
    for(let i=first;i<first+span;i++){
      const at=x(i);
      if((origin+i)%marks===0&&at>16){
        parts.push(line(at,2,at,H-33,'#edf1f5'),txt(at,H-10,time(origin+i)));
      }
      if(!slots.has(i))parts.push(rect(at-step/2,top,step,bottom-top,'#fff3e0'));
    }
    el('plus').disabled=span<=Math.min(15,total);
    el('minus').disabled=el('all').disabled=span===total;
    el('focus').disabled=!data.signals.length;
    if(!rows.length){svg.innerHTML=parts.join('')+txt(R/2,H/2,'Missing candles');return;}
    const raw=range/Math.max(3,Math.floor((bottom-top)/55)),power=10**Math.floor(Math.log10(raw));
    const tick=[1,2,2.5,5,10].find(n=>n*power>=raw)*power;
    for(let p=Math.ceil(low/tick)*tick;p<=high;p+=tick){
      parts.push(line(L,y(p),R,y(p),'#e7edf3'));
      if(Math.abs(y(p)-y(last.close))>18)parts.push(txt(W-4,y(p)+4,money(p),'end'));
    }
    // Stop at confirmation so the reference never looks like a later trading signal.
    const dots=[];
    for(const {m,levels} of chips){
      for(const l of levels){
        const pos=index(l.time),at=x(pos),end=x(index(m.time));
        if(at<L||l.price>high||l.price<low)continue;
        const color=l.kind==='sweep'?'#7742aa':'#506988';
        const a=Math.max(L,at-Math.max(step*4,34)),b=Math.min(R,Math.max(end,at+24));
        if(l.upper!=null){
          const upper=y(Math.min(high,l.upper));
          parts.push(rect(a,upper,b-a,y(l.price)-upper,'#50698822'));
        }
        parts.push(line(a,y(l.price),b,y(l.price),color,'5 3'));
        if(slots.has(pos))dots.push(`<circle cx="${at}" cy="${y(l.price)}" r="3.7" fill="${color}" stroke="white"><title>${esc(levelText(l))}</title></circle>`);
      }
    }
    const width=clamp(step*.69,1,13);
    for(const [i,b] of rows){
      const color=b.close>=b.open?up:down;
      parts.push(line(x(i),y(b.high),x(i),y(b.low),color),
        rect(x(i)-width/2,Math.min(y(b.open),y(b.close)),width,Math.max(1,Math.abs(y(b.open)-y(b.close))),color));
    }
    const priceY=y(last.close),priceColor=last.close>=last.open?up:down;
    parts.push(line(L,priceY,R,priceY,priceColor,'3 4'),rect(R,priceY-11,W-R,22,priceColor,4),
      txt((R+W)/2,priceY+4,money(last.close),'middle','sg-chip'));
    parts.push(...dots);
    for(const {m,side,center,lane,levels,height} of chips){
      const waiting=!m.known_at,buy=side==='BUY',color=waiting?'#59697d':buy?'#007568':'#ba344b',sign=buy?1:-1;
      const i=index(m.time),bar=slots.get(i),at=x(i);
      const cy=buy?H-28-lane.offset-height:3+lane.offset;
      const header=waiting?'Unconfirmed · '+(buy?'Long':'Short'):side+'  '+money(m.price)+'  ·  '+m.time.slice(11,16);
      if(bar){
        const tip=y(buy?bar.low:bar.high)+sign*4;
        const link=clamp(at,center-chipW/2+12,center+chipW/2-12);
        parts.push(line(at,tip+sign*10,link,buy?cy:cy+height,color,'3 3'));
        if(!waiting)parts.push(`<path d="M${at} ${tip}l-6 ${sign*10}h12Z" fill="${color}" stroke="white"/>`);
      }
      parts.push(waiting?'<g>':`<g data-index="${i}" style="cursor:pointer">`,
        `<title>${esc([header,label(m),...levels.map(levelText),m.status].filter(Boolean).join(' · '))}</title>`,
        rect(center-chipW/2,cy,chipW,height,'#f1f5fa',6),
        rect(center-chipW/2,cy,chipW,21,color,5),
        txt(center,cy+15,header,'middle','sg-chip'),
        txt(center,cy+36,label(m),'middle','sg-setup'));
      levels.forEach((l,n)=>parts.push(txt(center,cy+52+16*n,levelText(l),'middle',l.kind==='sweep'?'sg-swept':'sg-reference')));
      parts.push('</g>');
    }
    svg.innerHTML=parts.join('')+'<g id="sg-cursor" pointer-events="none"></g>';
    geom={x,y,L,R,step,H,W,line};
  }
  function inspect(i){
    if(!geom)return;
    const {x,y,L,R,W,H,line}=geom,bar=slots.get(i),tip=el('tip');
    pinned=i;
    if(!bar||i<first||i>=first+span){clearCursor();return;}
    info(bar);
    el('cursor').innerHTML=line(x(i),5,x(i),H-31,'#647589','4 4')+line(L,y(bar.close),R,y(bar.close),'#647589','4 4');
    const mark=data.signals.find(m=>index(m.time)===i);
    if(!mark){tip.hidden=true;return;}
    tip.innerHTML=`<b>${direction(mark)} · ${money(mark.price)} · ${mark.strike} ${esc(mark.option_type)}</b><br>
      ${esc(label(mark))}<br>${mark.levels?.length?levelDetails(mark)+'<br>':''}Candle ${mark.time.slice(11,16)} · Confirmed ${mark.known_at.slice(11,16)} IST<br>
      ${esc(mark.status)}${mark.entry_time?' · '+esc(mark.entry_time.slice(11,19))+' IST':''}`;
    tip.hidden=false;
    tip.style.left=clamp(x(i)<W/2?x(i)+15:x(i)-tip.offsetWidth-15,0,W-tip.offsetWidth)+'px';
    tip.style.top=clamp(y(bar.close)-tip.offsetHeight/2,30,H-tip.offsetHeight-44)+'px';
  }
  function clearCursor(){
    pinned=null;
    if(el('cursor'))el('cursor').innerHTML='';
    el('tip').hidden=true;
    info([...slots].filter(([i])=>i>=first&&i<first+span).at(-1)?.[1]);
  }
  function zoom(scale,ratio=.5){
    if(!total)return;
    const next=clamp(Math.round(span*scale),Math.min(total,15),total);
    first+=(span-next)*ratio;span=next;draw();
  }
  function focus(n){
    if(!data?.signals[n])return;
    const i=index(data.signals[n].time);
    span=Math.min(total,host.clientWidth<550?32:75);first=i-Math.round(span*.42);
    focusIndex=(n+1)%data.signals.length;
    draw();inspect(i);
  }
  el('focus').onclick=()=>focus(focusIndex);
  el('all').onclick=()=>{span=total;first=0;draw();};
  el('plus').onclick=()=>zoom(.6);
  el('minus').onclick=()=>zoom(1.65);
  host.onwheel=e=>{
    if(!geom||e.ctrlKey)return;
    e.preventDefault();
    zoom(e.deltaY < 0 ? .8 : 1.25,clamp((e.clientX-host.getBoundingClientRect().left)/geom.R,0,1));
  };
  host.onpointerdown=e=>{
    if(!geom)return;
    const chip=e.target.closest('[data-index]');
    if(chip){inspect(+chip.dataset.index);return;}
    host.setPointerCapture(e.pointerId);
    drag={x:e.clientX,start:first};
  };
  host.onpointermove=e=>{
    if(!geom)return;
    if(drag&&Math.abs(e.clientX-drag.x)>3){
      first=drag.start-Math.round((e.clientX-drag.x)/geom.step);draw();return;
    }
    const chip=e.target.closest('[data-index]');
    inspect(chip?+chip.dataset.index:first+Math.floor((e.clientX-host.getBoundingClientRect().left-geom.L)/geom.step));
  };
  host.onpointerup=host.onpointercancel=()=>{drag=null;};
  host.onpointerleave=()=>{if(!drag)clearCursor();};
  host.onkeydown=e=>{
    if(!geom)return;
    if(['+','=','-'].includes(e.key)){zoom(e.key==='-'?1.65:.6);return;}
    if(!['ArrowRight','ArrowLeft'].includes(e.key))return;
    e.preventDefault();
    const i=clamp((pinned??first+span-1)+(e.key==='ArrowLeft'?-1:1),0,total-1);
    if(i<first||i>=first+span){first=clamp(i-Math.floor(span/2),0,total-span);draw();}
    inspect(i);
  };
  new ResizeObserver(()=>{if(active)draw();}).observe(host);

  function showBias(info){
    const badge=el('bias');
    const value=info?.bias;
    const forced=info?.reason==='explicit_direction_override';
    const name={bullish:'Long',bearish:'Short',mixed:'Mixed',skip:'No trade'}[value];
    badge.dataset.bias=value||'none';
    badge.textContent='Daily bias · '+(forced?'Bypassed':name||'Unavailable');
    badge.title=forced?'Forced direction bypassed the daily bias check':
      info?.reason?.replaceAll('_',' ')||'No daily bias recorded for this session';
    badge.hidden=false;
  }
  function display(next,reset){
    const follow=first+span>=total;
    const full=span===total;
    data=next;slots.clear();
    origin=data.candles.length?minute(data.candles[0].time):555;
    for(const bar of data.candles)slots.set(index(bar.time),bar);
    total=slots.size?index(data.candles.at(-1).time)+1:0;
    if(reset||full||!span){span=total;first=0;focusIndex=0;}
    else if(follow)first=total-span;
    showBias(data.daily_bias);
    el('source').textContent=[data.date,data.source,data.status].join('  ·  ');
    const last=data.candles.at(-1);
    el('stamp').textContent=last?data.candles.length+' candles · Last close '+time(minute(last.time)+1)+' IST':'';
    el('empty').hidden=!!last;
    el('empty').textContent=data.message||'No completed candles yet';
    const note=el('notice');
    note.className=data.missing||['incomplete','delayed'].includes(data.status)?'warn':'';
    note.textContent=[data.missing?data.missing+' missing minutes shown as gaps.':'',
      last&&(mode==='live'||!data.signals.length||data.status==='incomplete')?data.message:'',
      mode==='history'&&data.signals.length?'Select a signal label to inspect its confirmation. Drag to pan or use the zoom controls.':''].filter(Boolean).join(' ');
    if(mode==='history'){
      el('date').replaceChildren(...data.dates.map(d=>new Option(d,d)));
      el('date').value=data.date;
      el('prev').disabled=data.date===data.dates[0];el('next').disabled=data.date===data.dates.at(-1);
    }else{
      el('count').textContent=data.signals.length+' confirmed';
      el('feed').innerHTML=data.signals.length?`<div class="table-wrap"><table><thead><tr><th>Confirmed IST</th><th>Direction</th><th>Spot level</th><th>Option</th><th>Setup</th><th>Status</th></tr></thead><tbody>
      ${data.signals.map((m,i)=>`<tr><td><button class="text-button" data-point="${i}">${m.known_at.slice(11,19)}</button></td>
        <td class="${direction(m)==='BUY'?'sg-buy':'sg-sell'}">${direction(m)} / ${m.direction==='bullish'?'Long':'Short'}</td><td>${money(m.price)}</td>
        <td>${m.strike} ${esc(m.option_type)}</td><td>${esc(label(m))}${m.levels?.length?'<br>'+levelDetails(m):''}</td><td>${esc(m.status)}</td></tr>`).join('')}</tbody></table></div>`:'No confirmed signal yet.';
    }
    draw();
  }
  el('feed').onclick=e=>{
    const target=e.target.closest('[data-point]');
    if(target){focus(+target.dataset.point);host.scrollIntoView({block:'nearest'});}
  };
  function message(text){
    el('bias').hidden=true;
    data=null;slots.clear();total=0;el('source').textContent='';el('stamp').textContent='';
    el('notice').textContent='';el('feed').textContent='';el('count').textContent='';
    el('empty').hidden=false;el('empty').textContent=text;draw();
  }
  let loading=null,queued=false;
  async function load(day,refresh=false){
    if(refresh&&loading===version){queued=true;return;}
    clearTimeout(timer);
    const request=++version;
    loading=request;queued=false;
    if(!refresh)message('Loading one-minute candles…');
    if(mode==='history'&&!el('run').value){message('Run a Nifty option-buying backtest to see its signals here.');return;}
    try{
      const route=mode==='live'?'/live':'/history/'+encodeURIComponent(el('run').value)+(day?'?day='+encodeURIComponent(day):'');
      const next=await api(root+route);
      if(request!==version)return;
      if(!refresh||!data||JSON.stringify(next)!==JSON.stringify(data))display(next,!refresh||data?.date!==next.date);
    }catch(e){
      if(request!==version)return;
      message(e.message);
    }finally{
      if(request===loading)loading=null;
      if(request===version&&active&&mode==='live'){
        if(queued){queued=false;timer=setTimeout(()=>load(null,true),100);return;}
        timer=setTimeout(()=>load(null,true),data?.status==='closed'?45000:data?.status==='delayed'?2500:window.fastUpdates?.()?20000:data?5000:20000);
      }
    }
  }
  let scheduled;
  window.addEventListener('signal-update',()=>{
    if(!active||mode!=='live'||scheduled||el('live').disabled)return;
    scheduled=setTimeout(()=>{
      scheduled=null;
      if(active&&mode==='live')load(null,true);
    },100);
  });
  function choose(source,day){
    mode=source;
    el('live').setAttribute('aria-pressed',mode==='live');
    el('history').setAttribute('aria-pressed',mode==='history');
    picker.hidden=mode!=='history';el('list').hidden=mode!=='live';
    load(day);
  }
  el('live').onclick=()=>choose('live');
  el('history').onclick=()=>choose('history',el('date').value);
  el('run').onchange=()=>{el('date').replaceChildren();load();};
  el('date').onchange=()=>load(el('date').value);
  function changeDay(offset){
    const target=el('date').options[el('date').selectedIndex+offset];
    if(target){el('date').value=target.value;load(target.value);}
  }
  el('prev').onclick=()=>changeDay(-1);el('next').onclick=()=>changeDay(1);
  async function start(){
    const request=++version;
    el('live').disabled=el('history').disabled=el('run').disabled=el('date').disabled=true;
    el('prev').disabled=el('next').disabled=true;
    const direct=page.dataset.run,requested=page.dataset.day;
    delete page.dataset.run;delete page.dataset.day;
    const prior=el('run').value,day=el('date').value;
    message('Loading signals…');
    try{
      const info=await api(root+'/runs');
      if(request!==version)return;
      el('run').replaceChildren(...info.runs.map(r=>new Option(r.name+' · '+r.created_at.slice(0,16).replace('T',' '),r.id)));
      if(info.runs.some(r=>r.id===(direct||prior)))el('run').value=direct||prior;
      el('live').disabled=el('history').disabled=el('run').disabled=el('date').disabled=false;
      choose(direct?'history':mode||(info.market_hours||!info.runs.length?'live':'history'),direct?requested:day);
    }catch(e){
      if(request===version){
        message(e.message==='Not Found'?'Restart run.py when positions are flat to load the Signals page.':e.message);
        el('live').disabled=false;
      }
    }
  }
  function visibility(){
    const show=!page.hidden&&!$('workspace').hidden&&!document.hidden;
    if(show===active)return;
    active=show;
    if(active)start();
    else{clearTimeout(timer);version++;drag=null;}
  }
  const watch=new MutationObserver(visibility);
  for(const node of [page,$('workspace')])watch.observe(node,{attributes:true,attributeFilter:['hidden']});
  document.addEventListener('visibilitychange',visibility);
  visibility();
})();
