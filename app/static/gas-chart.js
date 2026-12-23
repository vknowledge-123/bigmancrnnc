'use strict';

// The data source supplies ISO timestamps in IST. Chart coordinates are UTC
// seconds and only the two axis formatters convert them for display.
function createGasChart(field, eventNames, bitcoin=false) {
  const host=field('chart'), frame=field('frame'), grip=field('grip');
  const seconds=t=>Date.parse(t)/1000;
  const clock=t=>new Date((t+19800)*1000).toISOString().slice(11,16);
  const dayLabel=new Intl.DateTimeFormat('en-GB',{day:'numeric',month:'short',timeZone:'Asia/Kolkata'});
  const day=t=>dayLabel.format(t*1000);
  const stamp=t=>day(t)+' '+clock(t);
  const clamp=(v,a,b)=>Math.min(b,Math.max(a,v));
  const up='#008d80', down='#d44a5c';
  let chart, series, pivots, scale, timeline, model, key, bars=[], events=[], lines=[];
  let selected=null, split=0, windowStart=0, references=[], primary=null;

  function inspect(t) {
    const bar=bars.find(b=>b.time===t) || bars.at(-1);
    if(!bar) return;
    const pivot=model.levels.filter(p=>seconds(p.time)===bar.time)
      .map(p=>' · Swing '+p.kind+' '+money(p.price)+(p.swept_at?' · Already swept':'')).join('');
    field('ohlc').textContent=`${stamp(bar.time)} IST   O ${money(bar.open)}   H ${money(bar.high)}   L ${money(bar.low)}   C ${money(bar.close)}${pivot}`;
    field('ohlc').style.color=bar.close>=bar.open ? up : down;
  }

  // The exchange is closed between sessions. Use bar indexes to draw the
  // boundary even across weekends, without creating any overnight candles.
  function referenceLayer(target) {
    if(!split) return;
    target.useMediaCoordinateSpace(({context:ctx,mediaSize:{width,height}})=>{
      const x=i=>timeline.logicalToCoordinate(i);
      // logicalToCoordinate accepts candle indexes, not fractional edges.
      const halfStep=(x(1)-x(0))/2;
      const edge=x(split-1)+halfStep, start=x(windowStart)-halfStep;
      ctx.save();
      ctx.fillStyle='#eef5fc';
      ctx.fillRect(start,0,edge-start,height);
      if(split<bars.length && edge>=0 && edge<=width) {
        ctx.strokeStyle='#7089a8';
        ctx.setLineDash([4,3]);
        ctx.beginPath();ctx.moveTo(edge,0);ctx.lineTo(edge,height);ctx.stroke();
      }
      for(const p of references) {
        const px=x(p.index), stop=x(p.end), py=series.priceToCoordinate(p.price);
        if(px===null || stop===null || py===null || px>width || stop<0) continue;
        ctx.strokeStyle=p===primary?'#a46308':'#bc8a4080';
        ctx.lineWidth=p===primary?1.7:1;
        ctx.setLineDash(p===primary?[6,3]:[3,4]);
        ctx.beginPath();ctx.moveTo(px,py);ctx.lineTo(stop,py);ctx.stroke();
      }
      ctx.restore();
    });
  }

  // Render annotations in the chart pane so their anchors follow either axis.
  function annotations(target) {
    if(!events.length && !primary) return;
    target.useMediaCoordinateSpace(({context:ctx, mediaSize:{width,height}})=>{
      ctx.save();
      const x=i=>timeline.logicalToCoordinate(i);
      const y=price=>series.priceToCoordinate(price);
      const virtual=events.find(e=>e.event==='virtual');
      if(virtual) {
        const stop=events.find(e=>e.event==='virtual_stop');
        const start=x(virtual.index), finish=x(stop?.index ?? bars.length-1);
        const level=y(model.virtual_stop);
        if(start!==null && finish!==null && level!==null) {
          ctx.strokeStyle=down;
          ctx.setLineDash([5,4]);
          ctx.beginPath();ctx.moveTo(start,level);ctx.lineTo(finish,level);ctx.stroke();
          ctx.setLineDash([]);
        }
      }
      // Reserve the lower left corner for the TradingView attribution.
      const occupied=[{cx:24,cy:height-17,w:48}];
      ctx.font='600 12px system-ui, sans-serif';
      ctx.textBaseline='middle';
      ctx.textAlign='center';
      for(const e of primary?[primary,...events]:events) {
        const px=x(e.index), py=y(e.price);
        if(px===null || py===null || px<0 || px>width || py<0 || py>height) continue;
        const w=Math.ceil(ctx.measureText(e.label).width)+18;
        const cx=clamp(px,w/2+3,width-w/2-3);
        // Use the empty margin above or below the price action. Separate
        // nearby labels even when a sweep and reversal share one candle.
        let cy=py<height/2 ? 16 : height-16;
        const step=cy===16?25:-25;
        while(occupied.some(r=>Math.abs(cx-r.cx)<(w+r.w)/2+4 && Math.abs(cy-r.cy)<24)) cy+=step;
        occupied.push({cx,cy,w});
        ctx.strokeStyle=e.color;
        ctx.globalAlpha=.58;
        ctx.beginPath();ctx.moveTo(cx,cy);ctx.lineTo(px,py);ctx.stroke();
        ctx.globalAlpha=1;
        ctx.fillStyle=e.color;
        ctx.beginPath();ctx.arc(px,py,4.5,0,Math.PI*2);ctx.fill();
        ctx.strokeStyle='white';ctx.stroke();
        ctx.beginPath();ctx.roundRect(cx-w/2,cy-10,w,20,5);ctx.fill();
        ctx.fillStyle='white';ctx.fillText(e.label,cx,cy);
      }
      ctx.restore();
    });
  }

  function init() {
    const L=window.LightweightCharts;
    if(!L) throw Error('Chart library unavailable. Refresh the page to reload local files.');
    host.replaceChildren();
    chart=L.createChart(host,{
      autoSize:true,
      layout:{textColor:'#52667c',fontFamily:'system-ui, sans-serif',attributionLogo:true},
      grid:{vertLines:{color:'#f0f3f7'},horzLines:{color:'#e9eef4'}},
      localization:{timeFormatter:stamp},
      crosshair:{mode:L.CrosshairMode.Normal,
        vertLine:{color:'#718399',labelBackgroundColor:'#233b52'},
        horzLine:{color:'#718399',labelBackgroundColor:'#233b52'}},
      rightPriceScale:{visible:true,borderColor:'#dae2ec',minimumWidth:66,
        scaleMargins:{top:.18,bottom:.18}},
      timeScale:{timeVisible:true,secondsVisible:false,borderColor:'#dae2ec',
        tickMarkFormatter:t=>clock(t)===(bitcoin?'05:30':'09:00')?day(t):clock(t),minBarSpacing:.25,lockVisibleTimeRangeOnResize:true,
        shiftVisibleRangeOnNewBar:true},
      handleScale:{axisPressedMouseMove:{time:true,price:true},axisDoubleClickReset:{time:true,price:true},
        mouseWheel:true,pinch:true},
      handleScroll:{mouseWheel:true,pressedMouseMove:true,horzTouchDrag:true,vertTouchDrag:true}
    });
    series=chart.addSeries(L.CandlestickSeries,{
      upColor:up,downColor:down,wickUpColor:up,wickDownColor:down,borderVisible:false,
      priceFormat:{type:'price',precision:2,minMove:.01},priceLineWidth:1
    });
    timeline=chart.timeScale();
    scale=series.priceScale();
    const background={draw:referenceLayer};
    const backdrop={renderer:()=>background,zOrder:()=>'bottom'};
    const renderer={draw:annotations};
    const view={renderer:()=>renderer,zOrder:()=>'top'};
    series.attachPrimitive({paneViews:()=>[backdrop,view]});
    pivots=L.createSeriesMarkers(series,[]);
    chart.subscribeCrosshairMove(param=>inspect(param.time));
  }

  function fit() {
    if(!bars.length) return;
    selected=null;
    markSelection();
    scale.setAutoScale(true);
    timeline.setVisibleLogicalRange({from:-1,to:Math.max(bars.length+1,13)});
    chart.clearCrosshairPosition();
    inspect();
  }

  function markSelection() {
    for(const button of field('jumps').querySelectorAll('button')) {
      button.setAttribute('aria-pressed',Number(button.dataset.time)===selected);
    }
  }

  function zoom(factor) {
    const range=timeline?.getVisibleLogicalRange();
    if(!range || !bars.length) return;
    const center=(range.from+range.to)/2;
    const span=clamp((range.to-range.from)*factor,5,Math.max(14,bars.length+2));
    timeline.setVisibleLogicalRange({from:center-span/2,to:center+span/2});
  }

  function focus(time) {
    const index=bars.findIndex(b=>b.time===seconds(time));
    if(index<0) return;
    selected=bars[index].time;
    markSelection();
    const span=Math.min(Math.max(bars.length,10),host.clientWidth<560?12:24);
    const left=clamp(index-span*.6,-1,Math.max(-1,bars.length+1-span));
    timeline.setVisibleLogicalRange({from:left,to:left+span});
    scale.setAutoScale(true);
    // Let the chart commit both axes before positioning the crosshair.
    requestAnimationFrame(()=>requestAnimationFrame(()=>{
      if(bars[index]?.time!==selected || !selected) return;
      chart.setCrosshairPosition(bars[index].close,selected,series);
      inspect(selected);
    }));
  }

  function update(s, mode) {
    const prior=mode==='prior', both=mode==='both';
    const hours=s.window_hours || 5;
    const history=prior?s.prior_candles.slice(-12*hours):both?s.prior_candles:[];
    const source=prior?history:history.concat(s.candles);
    const id=prior?s.previous.date:both && s.candles.length?s.previous.date+' → '+s.date:
      both?s.previous.date:s.date;
    const nextKey=[id,mode,hours,field('contract').textContent].join('|');
    const changes=key!==nextKey;
    for(const name of ['current','prior','both']) field(name).setAttribute('aria-pressed',mode===name);
    field('instrument').textContent=`${bitcoin?'BTC/USDT':'NATURALGAS'} · 5m · ${id}`;
    field('prior').textContent='Previous '+hours+' hours';
    if(bitcoin) field('caption').textContent='Shaded area · Previous '+hours+' hours. Gray markers were already swept. Select an event to focus its candle. Event times show the close, and the time axis shows the start in IST.';
    field('reference').hidden=!history.length;
    field('compare').hidden=true;
    field('jumps').replaceChildren();
    for(const control of field('tools').querySelectorAll('button')) control.disabled=!source?.length;
    if(!source?.length) {
      clear();
      host.textContent='No completed candles in this window.';
      return;
    }
    if(!chart) init();
    const oldRange=timeline.getVisibleLogicalRange();
    const oldPrice=scale.options().autoScale?null:scale.getVisibleRange();
    const oldCount=bars.length;
    key=nextKey;
    model=s;
    split=history.length;
    windowStart=Math.max(0,split-12*hours);
    bars=source.map(b=>({time:seconds(b.timestamp),open:b.open,high:b.high,low:b.low,close:b.close}));
    const colors={sweep:'#996111',virtual:'#5267ac',virtual_stop:down,signal:s.bias==='long'?up:down};
    events=prior?[]:s.events.map(e=>({...e,index:bars.findIndex(b=>b.time===seconds(e.time)),
      label:eventNames(s)[e.event],color:colors[e.event]})).filter(e=>e.index>=0);
    for(const line of lines) series.removePriceLine(line);
    lines=[];
    pivots.setMarkers([]);
    series.setData(bars);
    references=[];
    primary=null;
    const side={long:'low',short:'high'}[s.bias];
    const sweep=events.find(e=>e.event==='sweep');
    if(split) {
      const p=s.previous;
      const windowEnd=p.window_start.slice(0,10)===p.window_end.slice(0,10)?clock:stamp;
      field('window').textContent=`Swing window · ${stamp(seconds(p.window_start))}–${windowEnd(seconds(p.window_end))} IST`;
      if(both) {
        for(const level of s.levels.filter(p=>p.kind===side && p.eligible!==false)) {
          const index=bars.findIndex(b=>b.time===seconds(level.time));
          if(index<0) continue;
          const swept=sweep?.swept?.some(ref=>ref.time===level.time && ref.kind===level.kind);
          const ref={...level,index,end:swept?sweep.index:bars.length-1};
          references.push(ref);
          if(swept && ref.price===s.sweep_level) primary=ref;
        }
        if(primary) {
          primary.label='Swing '+side+' '+money(primary.price);
          primary.color='#996111';
          const compare=field('compare');
          compare.hidden=false;
          compare.textContent=`${primary.label} · ${clock(seconds(primary.time))} → Sweep ${clock(seconds(sweep.time))}`;
          compare.onclick=()=>{
            selected=null;
            markSelection();
            chart.clearCrosshairPosition();
            timeline.setVisibleLogicalRange({from:primary.index-5,to:sweep.index+5});
            scale.setAutoScale(true);
            inspect(seconds(sweep.time));
          };
        }
      }
      pivots.setMarkers(s.levels.filter(p=>!both || p.kind===side || !side).map(p=>({
        time:seconds(p.time),position:p.kind==='high'?'aboveBar':'belowBar',
        shape:p.swept_at?'circle':p.kind==='high'?'arrowDown':'arrowUp',
        color:p.swept_at?'#94a3b8':p.kind==='high'?down:up,size:both ? .55 : .75
      })));
    }
    if(!prior) {
      for(const price of new Set(s.levels.filter(p=>p.kind===side && p.eligible!==false).map(p=>p.price))) {
        const swept=price===s.sweep_level;
        if(both && !swept) continue;
        lines.push(series.createPriceLine({price,color:swept?'#996111':'#bc8a405e',
          lineVisible:!both,lineWidth:1,lineStyle:LightweightCharts.LineStyle.Dashed,axisLabelVisible:swept}));
      }
      for(const e of events) {
        const btn=document.createElement('button');
        btn.type='button';
        btn.dataset.time=seconds(e.time);
        btn.style.setProperty('--event',e.color);
        btn.textContent=`${e.label} · ${clock(seconds(e.known_at))}`+(bitcoin && e.known_at.slice(0,10)!==s.date?' (+1d)':'');
        btn.title=`Focus on ${clock(seconds(e.time))} candle · ${money(e.price)}`;
        btn.onclick=()=>focus(e.time);
        field('jumps').append(btn);
      }
    }
    if(changes || !oldRange) fit();
    else {
      // Keep a historical inspection pinned during refresh. Follow new
      // candles only when the user was already looking at the right edge.
      const shift=oldRange.to>=oldCount-1 ? bars.length-oldCount : 0;
      const full=oldRange.from<=0 && oldRange.to>=oldCount-1;
      timeline.setVisibleLogicalRange({from:oldRange.from+(full?0:shift),to:oldRange.to+shift});
      if(oldPrice) scale.setVisibleRange(oldPrice);
      markSelection();
      inspect(selected);
    }
  }

  function expand(on) {
    frame.classList.toggle('expanded',on);
    field('expand').setAttribute('aria-pressed',on);
    field('expand').textContent=on?'× Exit':'⛶ Expand';
  }

  function clear() {
    expand(false);
    chart?.remove();
    chart=timeline=scale=series=pivots=key=model=selected=null;
    bars=[];events=[];lines=[];
    field('ohlc').textContent='';
    host.replaceChildren();
  }

  field('plus').onclick=()=>zoom(.72);
  field('minus').onclick=()=>zoom(1/.72);
  field('auto').onclick=()=>scale?.setAutoScale(true);
  field('fit').onclick=fit;
  field('expand').onclick=()=>expand(!frame.classList.contains('expanded'));
  document.addEventListener('keydown',e=>{
    if(e.key==='Escape' && frame.classList.contains('expanded')) expand(false);
  });
  host.onkeydown=e=>{
    if(e.ctrlKey || e.metaKey || e.altKey) return;
    if(e.key==='+' || e.key==='=') zoom(.72);
    else if(e.key==='-') zoom(1/.72);
    else if(e.key==='Home') fit();
    else return;
    e.preventDefault();
  };

  let drag;
  function changeHeight(height) {
    const h=clamp(height,260,1400);
    host.style.height=h+'px';
    grip.setAttribute('aria-valuenow',Math.round(h));
  }
  grip.onpointerdown=e=>{
    if(e.button!==0) return;
    grip.setPointerCapture(e.pointerId);
    drag={height:host.clientHeight,start:e.clientY};
  };
  grip.onpointermove=e=>{
    if(drag && grip.hasPointerCapture(e.pointerId)) changeHeight(drag.height+e.clientY-drag.start);
  };
  grip.onlostpointercapture=()=>{drag=null;};
  grip.ondblclick=()=>host.style.removeProperty('height');
  grip.onkeydown=e=>{
    if(e.key!=='ArrowDown' && e.key!=='ArrowUp') return;
    e.preventDefault();
    changeHeight(host.clientHeight+(e.key==='ArrowDown'?35:-35));
  };
  return {update,focus,fit,expand,clear};
}
