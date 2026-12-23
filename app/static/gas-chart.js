'use strict';

// The data source supplies ISO timestamps in IST. Chart coordinates are UTC
// seconds and only the two axis formatters convert them for display.
function createGasChart(field, eventNames, bitcoin, gapPanel) {
  const host=field('chart');
  const {seconds,clock,stamp}=marketPlot;
  const expand=marketPlot.frameControls(field,host);
  const clamp=(v,a,b)=>Math.min(b,Math.max(a,v));
  const up='#008d80', down='#d44a5c';
  let chart, series, pivots, scale, timeline, model, key, bars=[], events=[], lines=[];
  let selected=null, split=0, windowStart=0, references=[], primary=null;

  function inspect(t) {
    const bar=bars.find(b=>b.time===t) || bars.at(-1);
    if(!bar) return;
    gapPanel.inspect(t?new Date(t*1000).toISOString():null);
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
    if(!events.length && !primary && !maMarks.length) return;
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
      // Reserve the attribution and stop labels before placing signal captions.
      const occupied=[{cx:24,cy:height-17,w:48}];
      for(const e of events.filter(e=>e.stop!=null)) {
        const hit=events.find(h=>h.event===(e.event==='signal'?'stop':'second_stop'));
        const start=x(e.index),end=x(hit?.index??bars.length-1),level=y(e.stop);
        if(start==null || end==null || level==null || end<0 || start>width || level<0 || level>height) continue;
        ctx.strokeStyle=ctx.fillStyle=down;
        ctx.setLineDash([5,3]);
        ctx.beginPath();ctx.moveTo(start,level);ctx.lineTo(end,level);ctx.stroke();
        ctx.setLineDash([]);
        ctx.font='600 12px system-ui';
        const label=(e.event==='signal'?'SL 1 · ':'SL 2 · ')+money(e.stop);
        ctx.textAlign='left';
        const w=ctx.measureText(label).width;
        const left=clamp(start+9,4,width-w-4),baseline=Math.max(13,level-5);
        ctx.textBaseline='alphabetic';
        ctx.fillText(label,left,baseline);
        occupied.push({cx:left+w/2,cy:baseline-5,w});
      }
      ctx.font='600 12px system-ui, sans-serif';
      ctx.textBaseline='middle';
      ctx.textAlign='center';
      for(const e of primary?[primary,...events]:events) {
        if(e.arrow)continue;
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
      const anchors=[];
      for(const m of maMarks){
        const px=x(m.index),sign=m.direction;
        if(px==null||px<0||px>width)continue;
        const stacked=m.cross&&maMarks.some(e=>!e.cross&&e.index===m.index&&e.direction===sign);
        const py=y(sign>0?bars[m.index].low:bars[m.index].high)+sign*(stacked?17:5);
        if(py<0||py>height)continue;
        anchors.push({...m,px,py,previous:m.index<split});
        occupied.push({cx:px,cy:py+sign*5,w:10});
      }
      for(const m of marketPlot.groupedMarks(anchors,width)){
        const {px,py,direction:sign}=m;
        const w=Math.ceil(ctx.measureText(m.label).width)+16;
        const box=marketPlot.entryBox(occupied,px,py,sign,w,width,1,height-1);
        if(box){
          const {cx,cy}=box;
          ctx.strokeStyle=m.color;ctx.setLineDash([2,2]);ctx.globalAlpha=.55;
          for(const point of m.points){
            ctx.beginPath();ctx.moveTo(point.px,point.py+6*sign);ctx.lineTo(cx,cy);ctx.stroke();
          }
          ctx.setLineDash([]);ctx.globalAlpha=1;
          ctx.fillStyle=m.color;ctx.beginPath();ctx.roundRect(cx-w/2,cy-10,w,20,4);ctx.fill();
          ctx.fillStyle='white';ctx.fillText(m.label,cx,cy);
        }
      }
      for(const {px,py,direction:sign,color} of anchors){
        ctx.fillStyle=color;ctx.strokeStyle='#fff';ctx.beginPath();
        ctx.moveTo(px,py);ctx.lineTo(px-5,py+9*sign);ctx.lineTo(px+5,py+9*sign);ctx.closePath();ctx.fill();ctx.stroke();
      }
      ctx.restore();
    });
  }

  let maMarks=[];
  function histogram(){
    if(!timeline || !bars.length)return;
    gapPanel.draw(t=>timeline.timeToCoordinate(seconds(t)),timeline.width(),timeline.options().barSpacing);
  }
  function init() {
    host.replaceChildren();
    ({chart,series,timeline,scale}=marketPlot.create(host,bitcoin?'05:30':'09:00'));
    timeline.subscribeVisibleLogicalRangeChange(histogram);
    timeline.subscribeSizeChange(histogram);
    const background={draw:referenceLayer};
    const backdrop={renderer:()=>background,zOrder:()=>'bottom'};
    const renderer={draw:annotations};
    const view={renderer:()=>renderer,zOrder:()=>'top'};
    series.attachPrimitive({paneViews:()=>[backdrop,view]});
    pivots=LightweightCharts.createSeriesMarkers(series,[]);
    chart.subscribeCrosshairMove(param=>inspect(param.time));
  }

  function fit() {
    if(!bars.length) return;
    selected=null;
    markSelection();
    scale.setAutoScale(true);
    marketPlot.fitSessions(timeline,bars.length);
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
    const history=prior||both?s.prior_candles:[];
    const source=prior?history:history.concat(s.candles);
    const id=prior?s.previous.date:both && s.candles.length?s.previous.date+' → '+s.date:
      both?s.previous.date:s.date;
    const nextKey=[id,mode,hours,field('contract').textContent].join('|');
    const changes=key!==nextKey;
    for(const name of ['current','prior','both']) field(name).setAttribute('aria-pressed',mode===name);
    field('instrument').textContent=`${bitcoin?'BTC/USDT':'NATURALGAS'} · 5m · ${id}`;
    field('prior').textContent='Previous session';
    if(bitcoin) field('caption').textContent='Shaded area · Previous '+hours+' hours. Gray markers were already swept. Select an event to focus its candle. Times on the axis mark candle starts in IST. Drag the plot in any direction or stretch either axis.';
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
    const colors={sweep:'#996111',virtual:'#5267ac',virtual_stop:down,stop:down,second_stop:down,second_signal:s.bias==='long'?up:down,signal:s.bias==='long'?up:down};
    events=prior?[]:s.events.map(e=>({...e,index:bars.findIndex(b=>b.time===seconds(e.time)),
      label:eventNames(s)[e.event],color:colors[e.event]})).filter(e=>e.index>=0);
    const marks=gapPanel.marks().map(m=>({...m,index:bars.findIndex(b=>b.time===seconds(m.time))})).filter(m=>m.index>=0);
    maMarks=marks.filter(m=>m.cross||m.setup);
    for(const m of marks.filter(m=>!m.cross&&!m.setup))events.push({...m,known_at:m.known_at||m.time,label:'Model '+m.label});
    for(const e of events.filter(e=>e.event==='signal'||e.event==='second_signal')){
      maMarks.push({...e,direction:s.bias==='long'?1:-1});
      e.arrow=true;
    }
    requestAnimationFrame(histogram);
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

  function clear() {
    gapPanel.clear();maMarks=[];
    expand(false);
    host.onpointermove=host.onpointerdown=host.onpointerup=host.onpointercancel=null;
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
  host.onkeydown=e=>{
    if(e.ctrlKey || e.metaKey || e.altKey) return;
    if(e.key==='+' || e.key==='=') zoom(.72);
    else if(e.key==='-') zoom(1/.72);
    else if(e.key==='Home') fit();
    else return;
    e.preventDefault();
  };

  return {update,focus,fit,expand,clear};
}
