'use strict';
(() => {
  const names={
    tick:'Tick age at receipt',candle:'Minute close delay',signal:'Signal calculation',
    ranking:'Stock ranking',strike:'Strike selection',risk:'Risk calculation',checks:'Final broker checks',
    submit:'Submission delay from target',ack:'Order acknowledgement',
    paper_fill:'Simulated fill after submission',fill:'Broker fill detected after submission',slippage:'Entry slippage (points)'
  };
  let socket,retry,last=0;
  const visible=()=>!$('workspace').hidden&&!document.hidden;
  function health(h){
    const age=h.last_tick?Math.max(0,(Date.now()-Date.parse(h.last_tick))/1000):null;
    $('latency-feed').textContent=h.connected?
      'Dhan connected · '+h.subscriptions+' instruments'+(age==null?' · waiting for ticks':' · latest tick '+age.toFixed(1)+'s ago'):
      'Dhan stream idle or reconnecting';
    $('latency-feed').className='badge'+(h.connected&&age!=null&&age<5?' teal':'');
    $('latency-account').textContent=h.account_at?'Latest advisory account read at '+new Date(h.account_at).toLocaleTimeString('en-IN',{timeZone:'Asia/Kolkata'})+' IST. Entry uses fresh checks.':'Advisory account reads run while an automatic live session watches for a signal.';
    $('latency-exchange').textContent=h.exchange_at?'Last reported exchange fill at '+new Date(h.exchange_at).toLocaleString('en-IN',{timeZone:'Asia/Kolkata'})+' IST':'No exchange fill timestamp reported yet.';
    const output=Object.entries(names).map(([key,label])=>{
      const s=h.stats[key];
      const display=n=>n==null?'—':Number(n).toFixed(2)+(key==='slippage'?' pts':' ms');
      return '<tr><td>'+label+'</td><td>'+display(s?.last)+'</td><td>'+display(s?.p95)+'</td><td>'+(s?.count||0)+'</td></tr>';
    }).join('');
    if($('latency-rows').innerHTML!==output)$('latency-rows').innerHTML=output;
  }
  function notify({changes,health:stats}){
    last=Date.now();
    health(stats);
    const has=(...keys)=>keys.some(key=>changes.includes(key));
    if(has('ready','settings','session','dataset_summary','job'))refresh();
    if(has('ready','job','stock_session','stock_settings','engine','stock_universe','stock_backtest','stock_dataset'))pollStocks();
    if(has('ready','job','stock_session','stock_settings','nifty_buy_settings','dataset_summary','nifty_buy_summary'))
      window.dispatchEvent(new Event('buy-update'));
    if(has('stock_session','minute','candle','nifty_buy_settings','stock_settings'))
      window.dispatchEvent(new Event('signal-update'));
  }
  function connect(){
    clearTimeout(retry);
    if(!visible()){if(socket)socket.close();return;}
    if(socket)return;
    last=0;
    const ws=socket=new WebSocket((location.protocol==='https:'?'wss://':'ws://')+location.host+'/api/updates');
    ws.onmessage=e=>{if(socket===ws&&visible())notify(JSON.parse(e.data));};
    ws.onclose=()=>{
      if(socket!==ws)return;
      socket=null;
      $('latency-feed').textContent='Dashboard reconnecting · HTTP fallback';
      if(visible())retry=setTimeout(connect,3000);
    };
  }
  window.fastUpdates=()=>socket?.readyState===WebSocket.OPEN&&Date.now()-last<15000;
  new MutationObserver(connect).observe($('workspace'),{attributes:true,attributeFilter:['hidden']});
  document.addEventListener('visibilitychange',connect);
  setInterval(()=>{if(socket&&last&&Date.now()-last>25000)socket.close();},10000);
  connect();
})();
