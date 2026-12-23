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
  let mode='',data=null,total=0,geom=null,both=true,split=0;
  let active=false,timer,version=0,focusIndex=0,pinned=null;
  const slots=new Map(), positions=new Map();
  const gapPanel=createGapPanel('nifty',page,host,()=>load(el('date').value));
  const expand=marketPlot.frameControls(el,host,340);
  const {seconds,stamp}=marketPlot;
  const index=t=>positions.get(seconds(t))??-1;
  let chart,series,scale,timeline,lastLayout='',bars=[],gaps=[];
  function info(bar){
    el('info').innerHTML=bar?`<strong>${stamp(seconds(bar.time))} IST</strong>
      ${['open','high','low','close'].map(k=>`<span>${k[0].toUpperCase()} <strong>${money(bar[k])}</strong></span>`).join('')}
      <b class="${bar.close>=bar.open?'sg-buy':'sg-sell'}">${bar.close>=bar.open?'+':''}${money(bar.close-bar.open)}</b>`:'';
  }
  function histogram(){
    if(!timeline||!total)return;
    gapPanel.draw(t=>timeline.timeToCoordinate(seconds(t)),timeline.width(),timeline.options().barSpacing*3);
  }
  function init(){
    ({chart,series,scale,timeline}=marketPlot.create(el('plot'),'09:15',true));
    timeline.subscribeVisibleLogicalRangeChange(histogram);
    timeline.subscribeSizeChange(histogram);
    chart.subscribeCrosshairMove(p=>inspect(positions.get(p.time)));
    const previousLayer={draw:target=>target.useMediaCoordinateSpace(({context:ctx,mediaSize:{width,height}})=>{
      if(!total)return;
      const spacing=timeline.options().barSpacing;
      ctx.save();
      if(split){
        const edge=timeline.logicalToCoordinate(split)-spacing/2;
        ctx.fillStyle='#f5f8fc';
        ctx.fillRect(0,0,Math.max(0,edge),height);
        if(edge>=0&&edge<=width){
          ctx.strokeStyle='#7089a8';
          ctx.setLineDash([5,4]);
          ctx.beginPath();ctx.moveTo(edge,0);ctx.lineTo(edge,height);ctx.stroke();
        }
      }
      ctx.fillStyle='#fff0dc';
      for(const i of gaps)ctx.fillRect(timeline.logicalToCoordinate(i)-spacing/2,0,spacing,height);
      ctx.restore();
    })};
    const labels={draw:target=>target.useMediaCoordinateSpace(({mediaSize:{width,height}})=>draw(width,height))};
    const views=[{renderer:()=>previousLayer,zOrder:()=>'bottom'},{renderer:()=>labels,zOrder:()=>'top'}];
    series.attachPrimitive({paneViews:()=>views});
  }

  // Anchor the SVG signal cards and stepped risk lines to the library's
  // actual pane coordinates, including manual price and time scaling.
  function draw(W,H){
    if(!total||!W||!H||!data)return;
    const range=timeline.getVisibleLogicalRange();
    if(!range)return;
    const first=Math.max(0,Math.ceil(range.from)),span=Math.min(total,Math.floor(range.to)+1)-first;
    const L=0,R=W,step=timeline.options().barSpacing;
    const x=i=>timeline.logicalToCoordinate(i),y=p=>series.priceToCoordinate(p);
    const layoutKey=[W,H,range.from,range.to,y(bars.find(b=>b.close!=null).close),series.coordinateToPrice(0),series.coordinateToPrice(H)].join('|');
    if(layoutKey===lastLayout)return;
    lastLayout=layoutKey;
    svg.style.width=W+'px';svg.style.height=H+'px';
    el('tip').hidden=true;
    geom={x,W,H};
    const visible=[...data.signals,...(data.watching||[])].filter(m=>index(m.time)>=first&&index(m.time)<first+span);
    el('plus').disabled=span<=6;
    el('minus').disabled=span>=total;
    const low=series.coordinateToPrice(H),high=series.coordinateToPrice(0);
    const segments=[],hits=[];
    for(const m of data.signals) {
      if(m.stop==null)continue;
      const until=index(m.events[0]?.time||m.through);
      const segment=(start,end,level,color,name,previous,active)=>{
        if(end>=first&&start<first+span) segments.push({start,end,level,color,name,previous,active});
      };
      segment(index(m.time),until,m.stop,down,'SL');
      segment(index(m.time),until,m.target,up,'TG');
      const exit=m.events.find(e=>e.event==='TSL');
      m.trail.forEach((t,i)=>{
        const end=index(m.trail[i+1]?.time||exit?.time||m.through);
        const active=end>=first+span || (!exit && i===m.trail.length-1);
        segment(index(t.time),end,t.price,'#6943ad','TSL',m.trail[i-1]?.price,active);
      });
      for(const e of m.events)if(index(e.time)>=first&&index(e.time)<first+span)hits.push(e);
    }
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
      const levels=m.levels||[],height=43+levels.length*16+(m.stop!=null?17:0);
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
    const top=Math.min(H*.4,14+layout(lanes.SELL)),bottom=Math.max(H*.6,H-16-layout(lanes.BUY));
    // Stop at confirmation so the reference never looks like a later trading signal.
    const dots=[];
    for(const {m,levels} of chips){
      for(const l of levels){
        const pos=index(l.time),at=x(pos),end=x(index(m.time));
        if(pos<0||at<L||l.price>high||l.price<low)continue;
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
    for(const {start,end,level,color,name,previous,active} of segments){
      const a=Math.max(L,x(start)),b=Math.min(R,Math.max(a+4,x(end)));
      parts.push(line(a,y(level),b,y(level),color,name==='TSL'?'':'5 3'));
      if(previous!=null && start>=first)parts.push(line(a,y(previous),a,y(level),color));
      if(active){
        const mid=clamp(b-48,L+48,R-48);
        dots.push(rect(mid-48,y(level)-10,96,19,color,4),txt(mid,y(level)+4,'TSL '+money(level),'middle','sg-chip'));
      }
    }
    // Keep the first candle's labels clear of the attribution at lower left.
    const placed=[{cx:26,cy:H-26,w:52}];
    for(const e of hits) {
      if(e.price<low||e.price>high)continue;
      const i=index(e.time),at=x(i),py=y(e.price),cx=clamp(at,L+46,R-46);
      const color=e.event==='SL'?down:e.event==='TG'?up:'#6943ad';
      let cy=py<top+27?py+19:py-19;
      const shift=py<(top+bottom)/2?22:-22;
      while(placed.some(p=>Math.abs(p.cx-cx)<94&&Math.abs(p.cy-cy)<21))cy+=shift;
      placed.push({cx,cy});
      dots.push('<g data-index="'+i+'" style="cursor:pointer">',line(at,py,cx,cy,color),
        '<circle cx="'+at+'" cy="'+py+'" r="4" fill="'+color+'" stroke="white"/>',
        rect(cx-46,cy-10,92,20,color,4),txt(cx,cy+4,e.event+' '+money(e.price),'middle','sg-chip'),'</g>');
    }
    for(const m of visible){
      const i=index(m.time),bar=slots.get(i);
      if(!bar)continue;
      const long=m.direction==='bullish';
      placed.push({cx:x(i),cy:y(long?bar.low:bar.high)+(long?9:-9),w:14});
    }
    const anchors=[];
    const marks=gapPanel.marks();
    for(const m of marks){
      const i=index(m.time),b=slots.get(i);
      if(!b||i<first||i>=first+span)continue;
      const at=x(i),sign=m.direction>0?1:-1;
      const stacked=m.cross&&(chips.some(c=>index(c.m.time)===i&&c.m.known_at&&(c.side==='BUY')===(sign>0))||
        marks.some(e=>e.setup&&index(e.time)===i&&e.direction===sign));
      const py=y(sign>0?b.low:b.high)+sign*(stacked?17:5);
      if(py<0||py>H)continue;
      anchors.push({...m,px:at,py,index:i,previous:i<split});
      if(m.cross||m.setup)placed.push({cx:at,cy:py+sign*5,w:10});
    }
    for(const m of marketPlot.groupedMarks(anchors,R)){
      const {px:at,py,index:i,direction:sign}=m;
      const title=esc(m.label+' · '+stamp(seconds(m.known_at||m.time))+' IST');
      const w=m.label.length*6.2+16;
      const box=marketPlot.entryBox(placed,at,py,sign,w,R,top,bottom);
      if(box){
        const {cx,cy}=box;
        for(const p of m.points)parts.push(line(p.px,p.py+sign*6,cx,cy,m.color,'2 2'));
        parts.push('<g data-index="'+i+'" style="cursor:pointer"><title>'+title+'</title>',
          rect(cx-w/2,cy-10,w,20,m.color,4),txt(cx,cy+4,m.label,'middle','sg-chip'),'</g>');
      }
    }
    for(const m of anchors){
      if(m.cross||m.setup)parts.push('<path d="M'+m.px+' '+m.py+'l-5 '+(m.direction*9)+'h10Z" fill="'+m.color+'" stroke="white"><title>'+esc(m.label)+'</title></path>');
    }
    parts.push(...dots);
    for(const {m,side,center,lane,levels,height} of chips){
      const waiting=!m.known_at,buy=side==='BUY',color=waiting?'#59697d':buy?'#007568':'#ba344b',sign=buy?1:-1;
      const i=index(m.time),bar=slots.get(i),at=x(i);
      const cy=buy?H-25-lane.offset-height:3+lane.offset;
      const header=waiting?'Unconfirmed · '+(buy?'Long':'Short'):side+' '+(m.number||1)+'  '+money(m.price)+'  ·  '+m.time.slice(11,16);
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
      if(m.stop!=null)parts.push(txt(center,cy+height-6,'SL '+money(m.stop)+'  ·  TG '+money(m.target),'middle','sg-setup'));
      parts.push('</g>');
    }
    svg.innerHTML=parts.join('');
  }

  function inspect(i){
    if(!geom||!data)return;
    const {x,W,H}=geom,bar=slots.get(i),tip=el('tip');
    pinned=i??null;
    tip.hidden=true;
    info(bar||data.candles.at(-1));
    gapPanel.inspect(bar?.time);
    if(!bar)return;
    const mark=[...data.signals,...(data.prior_signals||[])].find(m=>index(m.time)===i);
    const hit=data.signals.flatMap(m=>m.events||[]).find(e=>index(e.time)===i);
    if(!mark&&!hit)return;
    if(hit)tip.textContent=hit.event+' '+money(hit.price)+' · '+hit.known_at.slice(11,16)+' IST'+(hit.close!=null?' · Close '+money(hit.close):'');
    else tip.innerHTML=`<b>${direction(mark)} · ${money(mark.price)} · ${mark.strike} ${esc(mark.option_type)}</b><br>
      ${esc(label(mark))}<br>${mark.levels?.length?levelDetails(mark)+'<br>':''}Candle ${mark.time.slice(11,16)} · Confirmed ${mark.known_at.slice(11,16)} IST<br>
      ${esc(mark.status)}${mark.entry_time?' · '+esc(mark.entry_time.slice(11,19))+' IST':''}`;
    tip.hidden=false;
    tip.style.left=(x(i)<W/2?Math.max(4,W-tip.offsetWidth-8):8)+'px';
    tip.style.top=(mark?.direction==='bearish'?Math.max(8,H-tip.offsetHeight-26):8)+'px';
  }
  function fit(){
    if(!total)return;
    scale.setAutoScale(true);
    marketPlot.fitSessions(timeline,total);
    chart.clearCrosshairPosition();
    inspect(null);
  }
  function zoom(scaleBy){
    const range=timeline?.getVisibleLogicalRange();
    if(!range||!total)return;
    const size=clamp((range.to-range.from)*scaleBy,6,Math.max(total+2,14));
    const mid=(range.from+range.to)/2;
    timeline.setVisibleLogicalRange({from:mid-size/2,to:mid+size/2});
  }
  function locate(i,size){
    if(!slots.has(i))return;
    if(size){
      const span=Math.min(total,size);
      const left=clamp(i-Math.round(span*.42),-1,Math.max(total+1-span,-1));
      timeline.setVisibleLogicalRange({from:left,to:left+span});
      scale.setAutoScale(true);
    }
    const b=bars[i];
    requestAnimationFrame(()=>requestAnimationFrame(()=>{
      if(!data||bars[i]!==b)return;
      chart.setCrosshairPosition(b.close,b.time,series);
      inspect(i);
    }));
  }
  function focusTimes(){
    const extra=gapPanel.marks().filter(m=>(m.setup||m.cross)&&index(m.time)>=0);
    return [...new Set([...data.signals,...extra].map(m=>m.time))];
  }
  function focus(n){
    const times=focusTimes();
    if(!times.length)return;
    n%=times.length;
    locate(index(times[n]),host.clientWidth<550?32:75);
    focusIndex=(n+1)%times.length;
  }
  el('focus').onclick=()=>focus(focusIndex);
  el('all').onclick=fit;
  el('auto').onclick=()=>scale?.setAutoScale(true);
  el('plus').onclick=()=>zoom(.7);
  el('minus').onclick=()=>zoom(1/.7);
  for(const name of ['both','current'])el(name).onclick=()=>{
    both=name==='both';
    if(data)display(data,true);
  };
  svg.onclick=e=>{
    const chip=e.target.closest('[data-index]');
    if(chip)locate(Number(chip.dataset.index));
  };
  host.onkeydown=e=>{
    if(!total||e.ctrlKey||e.metaKey||e.altKey)return;
    if(['+','=','-'].includes(e.key))zoom(e.key==='-'?1.5:.65);
    else if(e.key==='Home')fit();
    else if(['ArrowRight','ArrowLeft'].includes(e.key)){
      const range=timeline.getVisibleLogicalRange();
      const direction=e.key==='ArrowLeft'?-1:1;
      let i=clamp((pinned??Math.floor(range.to))+direction,0,total-1);
      while(i>=0&&i<total&&!slots.has(i))i+=direction;
      locate(i,i<range.from||i>range.to?range.to-range.from:0);
    }else return;
    e.preventDefault();
  };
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
    const range=timeline?.getVisibleLogicalRange();
    const oldPrice=scale&&!scale.options().autoScale?scale.getVisibleRange():null;
    const oldCount=total;
    data=next;slots.clear();positions.clear();bars=[];gaps=[];lastLayout='';
    if(!data.candles.length)both=true;
    const prior=both?data.prior_candles||[]:[];
    split=prior.length;
    const add=bar=>{
      const time=seconds(bar.time);
      positions.set(time,bars.length);
      slots.set(bars.length,bar);
      bars.push({...bar,time});
    };
    prior.forEach(add);
    for(const bar of data.candles){
      // Only actual intraday gaps get whitespace, never nights or holidays.
      if(bars.length>split){
        for(let t=bars.at(-1).time+60;t<seconds(bar.time);t+=60){
          gaps.push(bars.length);bars.push({time:t});
        }
      }
      add(bar);
    }
    total=bars.length;
    if(reset)focusIndex=0;
    const two=!!split;
    el('both').disabled=!data.prior_candles?.length;
    el('both').setAttribute('aria-pressed',two);
    el('current').setAttribute('aria-pressed',!two);
    for(const name of ['plus','minus','auto','all'])el(name).disabled=!total;
    el('current').disabled=!data.candles.length;
    gapPanel.update(data,el('run').value);
    gapPanel.render(data,t=>{
      if(index(t)<0&&data.prior_candles?.length){both=true;display(data,true);}
      locate(index(t),55);
      host.scrollIntoView({block:'nearest'});
    });
    el('focus').disabled=!focusTimes().length;
    if(total){
      if(!chart)init();
      series.setData(bars);
      if(reset||!range||!oldCount)fit();
      else{
        const shift=range.to>=oldCount-1?total-oldCount:0;
        const full=range.from<=0&&range.to>=oldCount-1;
        timeline.setVisibleLogicalRange({from:range.from+(full?0:shift),to:range.to+shift});
        if(oldPrice)scale.setVisibleRange(oldPrice);
      }
      requestAnimationFrame(histogram);
    }else if(series)series.setData([]);
    info(data.candles.at(-1)||prior.at(-1));
    showBias(data.daily_bias);
    el('source').textContent=[two?prior[0].time.slice(0,10)+' → '+data.date:data.date,data.source,data.status].join('  ·  ');
    const last=data.candles.at(-1);
    el('stamp').textContent=last?slots.size+' candles · Last close '+time(minute(last.time)+1)+' IST':'';
    el('empty').hidden=!!total;
    el('empty').textContent=data.message||'No completed candles yet';
    const note=el('notice');
    note.className=data.missing||['incomplete','delayed'].includes(data.status)?'warn':'';
    note.textContent=[data.missing?data.missing+' missing minutes shown as gaps.':'',
      data.chart_issue||'',data.prior_issue||'',
      data.saved_first?'Uses the first saved signal. Rerun the backtest to scan the full session with the updated rules.':'',
      last&&(mode==='live'||!data.signals.length||data.status==='incomplete')?data.message:'',
      mode==='history'&&data.signals.length?'Select a signal label to inspect its confirmation. Drag to pan or use the zoom controls.':''].filter(Boolean).join(' ');
    if(mode==='history'){
      el('date').replaceChildren(...data.dates.map(d=>new Option(d,d)));
      el('date').value=data.date;
      el('prev').disabled=data.date===data.dates[0];el('next').disabled=data.date===data.dates.at(-1);
    }
    {
      el('count').textContent=data.signals.length+' liquidity signals';
      el('feed').innerHTML=data.signals.length?`<div class="table-wrap"><table><thead><tr><th>Confirmed IST</th><th>Direction</th><th>Spot level</th><th>Option</th><th>Setup</th><th>Initial SL / TG</th><th>Spot events · IST</th><th>Option status</th></tr></thead><tbody>
      ${data.signals.map((m,i)=>`<tr><td><button class="text-button" data-point="${i}">${m.known_at.slice(11,19)}</button></td>
        <td class="${direction(m)==='BUY'?'sg-buy':'sg-sell'}">${direction(m)} / ${m.direction==='bullish'?'Long':'Short'}</td><td>${money(m.price)}</td>
        <td>${m.strike} ${esc(m.option_type)}</td><td>${esc(label(m))}${m.levels?.length?'<br>'+levelDetails(m):''}</td>
        <td>${m.stop==null?'Incomplete':money(m.stop)+' / '+money(m.target)+'<br>'+m.stop_basis+' · '+m.stop_time.slice(11,16)}</td>
        <td>${(m.events||[]).map(e=>'<button class="text-button" data-event="'+index(e.time)+'">'+e.event+' '+money(e.price)+' · '+e.known_at.slice(11,16)+'</button>'+(e.close==null?'':' · Close '+money(e.close))).join('<br>')||'—'}
        ${m.phase==='trailing'?'<br>TSL '+(m.trail.length?money(m.trail.at(-1).price):'awaiting reference'):''}</td><td>${esc(m.status)}</td></tr>`).join('')}</tbody></table></div>`:'No confirmed signal yet.';
    }
  }
  el('feed').onclick=e=>{
    const event=e.target.closest('[data-event]');
    if(event){
      const i=+event.dataset.event;
      locate(i,45);host.scrollIntoView({block:'nearest'});return;
    }
    const target=e.target.closest('[data-point]');
    if(target){focus(+target.dataset.point);host.scrollIntoView({block:'nearest'});}
  };
  function message(text){
    el('bias').hidden=true;gapPanel.clear();
    data=null;slots.clear();total=0;el('source').textContent='';el('stamp').textContent='';
    el('notice').textContent='';el('feed').textContent='';el('count').textContent='';
    el('empty').hidden=false;el('empty').textContent=text;
    bars=[];svg.replaceChildren();geom=null;el('tip').hidden=true;info(null);
    series?.setData([]);
    for(const id of ['plus','minus','all','focus','auto','both','current'])el(id).disabled=true;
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
      const next=await api(gapPanel.root+(mode==='live'?'/live':'/backtest'),mode==='live'?{}:{run:el('run').value,day:day||null});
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
    picker.hidden=mode!=='history';el('list').hidden=false;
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
    else{clearTimeout(timer);version++;expand(false);}
  }
  const watch=new MutationObserver(visibility);
  for(const node of [page,$('workspace')])watch.observe(node,{attributes:true,attributeFilter:['hidden']});
  document.addEventListener('visibilitychange',visibility);
  visibility();
})();
