'use strict';

// All chart coordinates use epoch seconds. Session labels and crosshairs use IST.
const marketPlot=(()=>{
  const seconds=t=>Date.parse(t)/1000;
  const clock=t=>new Date((t+19800)*1000).toISOString().slice(11,16);
  const date=new Intl.DateTimeFormat('en-GB',{day:'numeric',month:'short',timeZone:'Asia/Kolkata'});
  const day=t=>date.format(t*1000);
  const stamp=t=>day(t)+' '+clock(t);
  const clamp=(n,lo,hi)=>Math.min(hi,Math.max(lo,n));

  function create(host,opening,nifty=false){
    const L=window.LightweightCharts;
    if(!L)throw Error('Chart library unavailable. Refresh the page to reload local files.');
    const chart=L.createChart(host,{
      autoSize:true,
      layout:{textColor:'#465b73',fontFamily:'system-ui, sans-serif',attributionLogo:true},
      grid:{vertLines:{color:'#eff3f7'},horzLines:{color:'#e9eef4'}},
      localization:{timeFormatter:t=>stamp(t)+' IST'},
      crosshair:{mode:L.CrosshairMode.Normal,
        vertLine:{color:'#718399',labelBackgroundColor:'#233b52'},
        horzLine:{color:'#718399',labelBackgroundColor:'#233b52'}},
      rightPriceScale:{visible:true,borderColor:'#dae2ec',minimumWidth:78,
        scaleMargins:nifty?{top:.22,bottom:.25}:{top:.18,bottom:.18}},
      timeScale:{timeVisible:true,secondsVisible:false,borderColor:'#dae2ec',tickMarkMaxCharacterLength:6,
        tickMarkFormatter:t=>clock(t)===opening||clock(t)==='00:00'?day(t):clock(t),
        minBarSpacing:.2,lockVisibleTimeRangeOnResize:true,shiftVisibleRangeOnNewBar:true},
      handleScale:{axisPressedMouseMove:{time:true,price:true},axisDoubleClickReset:{time:true,price:true},
        mouseWheel:true,pinch:true},
      handleScroll:{mouseWheel:true,pressedMouseMove:true,horzTouchDrag:true,vertTouchDrag:true}
    });
    const series=chart.addSeries(L.CandlestickSeries,{
      upColor:'#008d80',downColor:'#d44a5c',wickUpColor:'#008d80',wickDownColor:'#d44a5c',borderVisible:false,
      priceFormat:{type:'price',precision:2,minMove:.01},priceLineWidth:1
    });
    const timeline=chart.timeScale(),scale=series.priceScale();
    // Lightweight Charts ignores vertical scrolling in auto-fit mode. Unlock the
    // price scale for a vertical pane gesture, leaving axis drags to the library.
    let drag=null;
    host.onpointerdown=e=>{
      const bounds=host.getBoundingClientRect();
      drag=e.button===0 && e.isPrimary && e.clientX-bounds.left<timeline.width() &&
           e.clientY-bounds.top<host.clientHeight-timeline.height()?{id:e.pointerId,y:e.clientY}:null;
    };
    host.onpointermove=e=>{
      if(!drag||e.pointerId!==drag.id||!e.buttons||Math.abs(e.clientY-drag.y)<3)return;
      if(scale.options().autoScale)scale.setAutoScale(false);
      drag=null;
    };
    host.onpointerup=host.onpointercancel=()=>{drag=null;};
    return {chart,series,timeline,scale};
  }

  function frameControls(field,host,minHeight=260){
    const frame=field('frame'),grip=field('grip'),button=field('expand');
    function expand(on){
      frame.classList.toggle('expanded',on);
      button.setAttribute('aria-pressed',on);
      button.textContent=on?'× Exit':'⛶ Expand';
    }
    button.onclick=()=>expand(!frame.classList.contains('expanded'));
    document.addEventListener('keydown',e=>{
      if(e.key==='Escape'&&frame.classList.contains('expanded'))expand(false);
    });
    let drag;
    function changeHeight(height){
      const h=clamp(height,minHeight,1400);
      host.style.height=h+'px';
      grip.setAttribute('aria-valuenow',Math.round(h));
    }
    grip.onpointerdown=e=>{
      if(e.button!==0)return;
      grip.setPointerCapture(e.pointerId);
      drag={height:host.clientHeight,start:e.clientY};
    };
    grip.onpointermove=e=>{
      if(drag&&grip.hasPointerCapture(e.pointerId))changeHeight(drag.height+e.clientY-drag.start);
    };
    grip.onlostpointercapture=()=>{drag=null;};
    grip.ondblclick=()=>host.style.removeProperty('height');
    grip.onkeydown=e=>{
      if(!['ArrowDown','ArrowUp'].includes(e.key))return;
      e.preventDefault();
      changeHeight(host.clientHeight+(e.key==='ArrowDown'?35:-35));
    };
    return expand;
  }
  // Leave room for arrows on the very first and last candles at full zoom.
  function fitSessions(timeline,count){
    const margin=Math.max(1,Math.ceil(9*count/Math.max(100,timeline.width()-18)));
    timeline.setVisibleLogicalRange({from:-margin,to:Math.max(count+margin,13)});
  }
  // Keep the pointer on the candle even when neighbouring labels need separate lanes.
  function entryBox(placed,x,tip,sign,w,width,top,bottom){
    const base=clamp(tip+sign*27,top+11,bottom-11);
    for(const offset of [0,w/2,-w/2,w,-w]){
      const cx=clamp(x+offset,w/2+1,width-w/2-1);
      for(let i=0;i<=2*placed.length+2;i++){
        const cy=base+sign*(i%2?1:-1)*Math.ceil(i/2)*23;
        if(cy<top+10||cy>bottom-10)continue;
        if(placed.some(p=>Math.abs(p.cx-cx)<((p.w||92)+w)/2+3&&Math.abs(p.cy-cy)<22))continue;
        const box={cx,cy,w};
        placed.push(box);
        return box;
      }
    }
    return null;
  }
  // At full-session zoom there can be dozens of zero crosses. Share the
  // caption for close neighbours, never the actual candle or its arrow.
  function groupedMarks(items,width){
    const groups=[],recent=new Map();
    const dense=items.filter(m=>m.cross).length*110>width*1.5;
    for(const m of items){
      const key=m.direction+':'+m.previous;
      let group=dense&&m.cross&&recent.get(key);
      if(!group||m.px-group.points[0].px>133){
        group={...m,points:[]};
        groups.push(group);
        if(m.cross)recent.set(key,group);
      }
      group.points.push(m);
      if((m.py-group.py)*m.direction>0)group.py=m.py;
    }
    for(const group of groups){
      if(group.points.length<2)continue;
      group.px=(group.points[0].px+group.points.at(-1).px)/2;
      group.label+=' ×'+group.points.length;
    }
    return groups;
  }
  return {create,frameControls,seconds,clock,day,stamp,entryBox,groupedMarks,fitSessions};
})();
