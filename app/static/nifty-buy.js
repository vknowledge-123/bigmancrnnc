'use strict';
(() => {
  const form=$('buy-settings'), root='/nifty-buy';
  let saved, dirty=false, pending=false;
  const amount=v=>v==null?'&mdash;':money(v);
  const clock=t=>esc(t?.slice(11,19));
  const setupLabel=key=>stockEntrySetups.find(([id])=>id===key)?.[1]||
    ({round_sweep_bullish:'Round sweep low reversal (call)',round_sweep_bearish:'Round sweep high reversal (put)',single_sweep_bullish:'Single sweep from 09:45 (call)',single_sweep_bearish:'Single sweep from 09:45 (put)',round_bullish:'Round opening low reversal (call)',round_bearish:'Round opening high reversal (put)',nifty_stop_reentry:'Fresh Nifty reversal after stop',forced_bullish:'Forced call',forced_bearish:'Forced put'})[key]||key;
  function riskFields() {
    const swing=form.elements.stop_mode.value==='swing_premium';
    const capped=form.elements.sizing_mode.value==='manual';
    $('buy-stop-label').hidden=swing;
    $('buy-lots-label').hidden=!capped;
    $('buy-buffer-label').hidden=!swing;
    form.elements.option_lots.disabled=!capped;
    form.elements.stop_points.disabled=swing;
    form.elements.swing_buffer.disabled=!swing;
    $('buy-sizing-help').textContent='Both calls and puts use the same premium stop for sizing and exit. Risk per lot equals (entry premium minus stop) times lot size. Whole lots round down, subject to the premium budget and 50-lot limit. Fees, slippage and gaps can increase losses.';
    $('buy-risk-help').textContent=swing?
      'Use the selected option low at the setup extreme or confirmed swing, less the buffer. For a previous-day high (PDH) rejection, take the highest Nifty high from the first PDH touch through the red confirmation candle. Use the selected put low at that minute minus the buffer. Equal highs use the latest minute. For an opening two-low sweep, use the selected call low in the first completed green Nifty candle, minus the buffer. This applies even with a 100-point gap down. For re-entry, use the lowest Nifty low for a call or highest high for a put from the latest opposite candle through the breakout. Round-number and single-sweep windows start at the opening sweep. For double tops, double bottoms and gap retracements, it starts at the retest. It ends at confirmation. A missing or invalid stop blocks entry.':
      'The initial stop is the paid option premium minus the selected INR distance.';
  }
  function rule(s) {
    return ({spot:`${s.stop_points} Nifty points`,premium:`INR ${s.stop_points} premium distance`,
      swing_spot:'Nifty swing',swing_premium:`reference premium low minus INR ${s.swing_buffer}`})[s.stop_mode||'spot'];
  }
  const stopText=(price,basis)=>`${basis==='premium'?'Premium INR':'Nifty'} ${amount(price)}`;
  function sizeLabel(s) {
    if(s.sizing_mode==='manual' && ['premium','swing_premium'].includes(s.stop_mode) && s.premium_risk_version===1)return `INR ${money(s.risk_per_trade)} risk / up to ${s.option_lots} lots`;
    return s.sizing_mode==='risk'?`INR ${money(s.risk_per_trade)} risk / INR ${money(s.option_premium_budget)} premium cap`:`${s.option_lots} fixed lot(s)`;
  }
  function trailText(t) {
    if(!t.initial_stop_basis)return '';
    const windowLabel={session_high:'Session high through short confirmation',pdh_sweep:'Previous-day high sweep to rejection',spot_reversal:'Opposite candle to breakout',round_extreme:'Round sweep extreme',round_sweep:'Round opening sweep to confirmation',opening_two_low_sweep:t.stop_reference==='first_green_confirmation'?'Deep sweep, first green confirmation candle':'Opening sweep to first green close',single_sweep:'Opening sweep to confirmation',setup_sweep:'Retest to confirmation',gap_anchor_retest:'Gap double bottom or top, retest to confirmation',gap_retracement:'Gap retracement to confirmation',gap_second_retracement:'Second candle retraced and confirmed'}[t.swing_source];
    const source=windowLabel?windowLabel+' &middot; Nifty '+(t.option_type==='CE'?'low':'high'):'Swing';
    const swing=t.swing_time?`<p>${source} ${clock(t.swing_time)} at ${amount(t.swing_level)}, known ${clock(t.swing_known_at)}${t.swing_option_low!=null?', option low INR '+amount(t.swing_option_low)+' minus INR '+amount(t.swing_buffer):''}.</p>`:'';
    const cost=t.cost_sl_active?'entry premium from '+clock(t.cost_sl_activated_at):'inactive';
    const reversal=t.trail_active?'armed at '+clock(t.trail_activated_at):'inactive';
    const size=t.sizing_stop!=null?`<p><strong>${t.lots} ${t.lots===1?'lot':'lots'} &times; ${t.lot_size} = ${t.quantity} planned units</strong> &middot; ${esc(t.sizing_limit)} limit. Sizing stop INR ${amount(t.sizing_stop)}${t.sizing_estimate?' (estimate for spot exit)':''}, INR ${amount(t.risk_per_lot)} risk per lot, INR ${amount(t.planned_risk)} planned of INR ${amount(t.risk_budget)} before exit slippage and costs.${t.filled_risk!=null?' At actual fills, initial risk is INR '+amount(t.filled_risk)+'.':''}</p>`:'';
    return `${size}${swing}<p>Initial SL ${stopText(t.initial_stop,t.initial_stop_basis)} &middot; Cost SL ${cost} &middot; 3-min trail ${reversal}${t.trail_reference?' &middot; reference '+clock(t.trail_reference.timestamp)+' at '+amount(t.trail_level):''}${t.trail_candle?' &middot; reversal close '+amount(t.trail_candle.close)+' at '+clock(t.trail_exit_known):''}</p>`;
  }
  function updateForm(s) {
    for(const input of form.elements) if(input.name)input.value=s[input.name];
    form.elements.backtest_entry_time.disabled=s.backtest_direction==='auto';
    riskFields();
    dirty=false;
    saved=s;
  }
  form.oninput=()=>{
    riskFields();
    dirty=true;
    $('buy-saved').textContent='Unsaved changes';
    form.elements.backtest_entry_time.disabled=form.elements.backtest_direction.value==='auto';
  };
  function controls() {
    const payload={};
    for(const i of form.elements) if(i.name)payload[i.name]=i.type==='number'?Number(i.value):i.value;
    return payload;
  }
  function settings() {
    if(!saved||dirty||stockDirty)throw Error('Save or reload buying and cash settings before starting.');
    return saved;
  }
  form.onsubmit=e=>{
    e.preventDefault();
    busy(e.submitter,async()=>{
      updateForm(await api(root+'/settings',controls()));
      $('buy-saved').textContent='Saved';
      await refreshBuy();
    });
  };
  $('buy-cash').onclick=()=>busy($('buy-cash'),async()=>{
    await switchStockProfile('nifty50');
    $('stock-settings-form').scrollIntoView();
  });
  $('buy-mode').onchange=()=>{
    $('buy-confirm-label').hidden=$('buy-mode').value!=='live';
    $('buy-confirm').value='';
  };
  $('buy-arm').onsubmit=e=>{
    e.preventDefault();
    busy(e.submitter,async()=>{
      await api(root+'/sessions',{mode:$('buy-mode').value,settings:settings(),live_confirmation:$('buy-confirm').value});
      $('buy-confirm').value='';
      await refreshBuy();
    });
  };
  const period=$('buy-period'),from=$('buy-from'),through=$('buy-through');
  // Mirror the API's calendar-month calculation without browser timezone shifts.
  function rangeStart(months){
    const next=new Date(through.valueAsNumber+86400000);
    const year=next.getUTCFullYear(),month=next.getUTCMonth()-months;
    const last=new Date(Date.UTC(year,month+1,0)).getUTCDate();
    return new Date(Date.UTC(year,month,Math.min(next.getUTCDate(),last))).toISOString().slice(0,10);
  }
  function syncPeriod(){
    if(!through.value)return;
    from.min=rangeStart(60);
    from.max=through.value;
    const months={'1m':1,'3m':3,'6m':6,'1y':12}[period.value];
    if(months)from.value=rangeStart(months);
  }
  period.onchange=syncPeriod;
  through.oninput=syncPeriod;
  from.oninput=()=>{period.value='custom';};
  const sweep=$('buy-round-sweep'),sweepHelp=$('buy-round-help');
  const restartHint='Restart the app and refresh this page to run a backtest with round-number sweeps.';
  // The three-second settings refresh must not overwrite a backtest-only choice.
  let sweepRequested=false;
  function updateSweep(s) {
    const forced=s.backtest_direction!=='auto';
    const inherited=s.nifty.round_sweep_enabled===true;
    const available='round_sweep_enabled' in s.nifty;
    sweep.disabled=forced||inherited;
    sweep.checked=!forced&&(inherited||sweepRequested);
    const waiting=sweepRequested&&!available&&!forced;
    sweepHelp.className=waiting?'notice warn':'help';
    const hint=forced?'Choose Cash setups under Backtest entry and save to use reversal signals.':
      inherited?'Enabled in saved Nifty 50 cash settings.':
      !available?(waiting?'Selected. '+restartHint:restartHint):
      'For this replay only, allow the first reversal before 09:45 if the sweep reaches within 10 points of a multiple of 100 and the close breaks the latest opposite candle. Paper and live settings stay unchanged.';
    if(sweepHelp.textContent!==hint)sweepHelp.textContent=hint;
  }
  sweep.onchange=()=>{
    sweepRequested=sweep.checked;
    if(saved)updateSweep(saved);
  };
  $('buy-range').onsubmit=e=>{
    e.preventDefault();
    busy(e.submitter,async()=>{
      const file=$('buy-supplement').files[0];
      if(file&&(!file.size||file.size>2000000))throw Error('Select a non-empty CSV up to 2 MB');
      const payload={period:period.value,start_date:from.value,end_date:through.value,settings:settings(),
        allow_entry_delay:$('buy-delay').checked,include_early_long:!$('buy-early-long').disabled&&$('buy-early-long').checked};
      if($('buy-intraday-gap').checked)payload.use_intraday_gap_range=true;
      if(!sweep.disabled&&sweep.checked){
        if(!('round_sweep_enabled' in payload.settings.nifty))throw Error(restartHint);
        payload.include_round_sweep=true;
      }
      if(file)payload.supplement_csv=await file.text();
      await api(root+'/backtests',payload);
      $('buy-supplement').value='';
      await refreshBuy();
    });
  };
  $('buy-test').onsubmit=e=>{
    e.preventDefault();
    busy(e.submitter,async()=>{
      await api(root+'/backtests',{dataset_id:$('buy-data').value,settings:settings()});
      await refreshBuy();
    });
  };
  function rejectedSignals(r) {
    const rejected=(r.entry_rejections||[]).map(x=>{
      const size=x.size;
      const reference=size?.swing_time?
        `Option low INR ${amount(size.option_low)} at ${clock(size.swing_time)} IST. `:'';
      const calculation=size?
        `<br>${reference}Entry estimate INR ${amount(size.premium)}, stop INR ${amount(size.stop)}. One lot of ${size.lot_size} units risks INR ${amount(size.risk_per_lot)} against INR ${amount(size.risk_budget)} allowed.`:'';
      return `<li>${clock(x.signal_time)} IST &middot; ${esc(setupLabel(x.setup))} &middot; ${esc(x.strike)} ${esc(x.option_type)} &middot; ${esc(x.reason)}${calculation}</li>`;
    }).join('');
    const initial=rejected?`<h3>Skipped first-entry setups</h3><ul>${rejected}</ul>`:'';
    const skipped=r.reentry_rejections;
    if(!skipped?.length)return initial+(r.reentry_rejected?`<p>Re-entry rejected. ${esc(r.reentry_rejected)}</p>`:'');
    return initial+`<h3>Skipped re-entry signals</h3>
      <p>Re-entry deadline ${clock(skipped[0].reentry_deadline)} IST. Each skipped signal requires a new reversal and leaves the trade count unchanged.</p>
      <ul>${skipped.map(x=>`<li>${clock(x.signal_time)} IST &middot; ${esc(x.strike)} ${esc(x.option_type)} &middot; ${esc(x.reason)}</li>`).join('')}</ul>`;
  }
  function session(r) {
    const t=r.current,active=!['closed','skipped'].includes(r.status);
    const ticket=t?`<p><b>BUY ${t.strike} ${esc(t.option_type)} / ${esc(t.expiry)}</b> &middot; ${t.qty} filled units &middot; premium ${amount(t.entry_qty?t.entry_value/t.entry_qty:t.entry)}</p>
      <p>Nifty at entry ${amount(t.underlying_entry)} &middot; SL ${stopText(t.stop,t.stop_basis)} &middot; Nifty target ${amount(t.target)} &middot; Last spot ${amount(t.last_underlying_quote?.ltp)}</p>
      ${trailText(t)}<p>Last premium INR ${amount(t.last_quote?.ltp)}${t.last_option_minute?' &middot; '+clock(t.last_option_minute.timestamp)+' candle close INR '+amount(t.last_option_minute.close):''}</p>`:'';
    return `<article class="panel"><h2>${esc(r.date)} / ${esc(r.mode)} / ${esc(r.status)}</h2>
      <p>${esc(r.message)}</p>${reconciliationHTML(r.reconciliation)}${indexRulesHTML(r.nifty_confirmation)}${ticket}${rejectedSignals(r)}
      <p>Net INR <strong class="${klass(r.pnl)}">${amount(r.pnl)}</strong> &middot; ${r.trades.length} closed</p>
      ${r.trades.map(t=>`<p>${clock(t.entry_time)} &ndash; ${clock(t.exit_time)} / ${t.strike} ${esc(t.option_type)} / ${esc(t.reason)} / INR ${amount(t.pnl)}</p>${trailText(t)}`).join('')}
      ${r.status==='recovery'?`<button class="secondary" data-buy-action="resume" data-id="${r.id}">Reconcile and resume</button>`:''}
      ${active?`<button class="secondary danger" data-buy-action="exit" data-id="${r.id}">Exit and stop session</button>`:''}
      <button class="text-button" data-buy-log="${r.id}">Events</button><div id="buy-log-${r.id}"></div></article>`;
  }
  const resultButton=id=>`<button class="text-button" data-buy-result="${id}">View result</button>`;
  async function refreshBuy() {
    if(pending||$('workspace').hidden||$('view-nifty-buy').hidden)return;
    pending=true;
    try{
      const state=await api(root+'/state'),s=state.settings;
      if(!through.max){
        through.value=state.latest_completed_date;
        syncPeriod();
      }
      through.max=state.latest_completed_date;
      if(!dirty&&JSON.stringify(saved)!==JSON.stringify(s))updateForm(s);
      const early=$('buy-early-long'),alreadyEnabled=state.enabled.includes('early_low_rejection');
      early.disabled=alreadyEnabled||s.backtest_direction!=='auto';
      if(early.disabled)early.checked=false;
      $('buy-early-help').textContent=s.backtest_direction!=='auto'?'Forced direction bypasses Nifty setups.':alreadyEnabled?'Early Long is already enabled in the saved cash settings.':'Early Long is off in cash settings. Check above to include the 09:15 two-low sweep in this replay without changing paper or live settings.';
      updateSweep(s);
      const gap=$('buy-intraday-gap');
      gap.disabled=s.backtest_direction!=='auto';
      if(gap.disabled)gap.checked=false;
      const setupBox=$('buy-source');
      const info=`<strong>${state.enabled.length} enabled cash setups</strong> &middot; Round sweep ${s.nifty.round_sweep_enabled?'on':'off'} &middot; Early long by 09:20 ${state.enabled.includes('early_low_rejection')?'enabled':'disabled'} &middot; ${s.nifty.pa_timeframe_minutes} min &middot; ${s.nifty.entry_time} to ${s.nifty.exit_time} IST.
       <details><summary>Signal and exit rules</summary>${state.enabled.map(k=>esc(setupLabel(k))).join('<br>')}
       <p>Direct Nifty signal, no stock ranking. If a setup fails before entry, the scanner keeps checking other enabled setups. Gap double bottoms and tops use the Nifty extreme from the retest through confirmation for the premium stop. Before entry, breaking the 09:15 low cancels the gap-up 50-60% retracement for the day. A wick counts and an exact touch is allowed. After a red day, a first candle strictly below the previous low needs only a later red close below the latest green low. If Nifty opens above that level, it must first break below it by 09:25. An opening extreme within 10 points of a full hundred allows the first reversal after a sweep. With round sweeps on, the actual low or high through the first reversal before 09:45 can also qualify within 10 points of a full hundred. The close must break the latest opposite candle. Otherwise the first reversal at a non-round opening level stays virtual. Its spot extreme must be broken, followed by a separate reversal. From 09:45 IST, the single-sweep shortcut requires no earlier reversal in that direction. Both the reversal close and Nifty entry price must be strictly below the opening low for calls or above the opening high for puts. Two red days give mixed bias on a higher high. Other pairs give mixed bias on a lower low. A daily breakout in either Nifty spot or futures also permits both directions. Both markets must pass the same middle-candle test for at least two intervening sessions. Every high must stay below its own reference-day high for resistance, or every low above its own reference-day low for support. A touch in either market invalidates the level. Maximum ${s.max_trades} trade(s) and ${s.max_holding_minutes??'no'} minute holding limit. A second entry requires a stop and fresh Nifty reversal in the same direction within 60 minutes of the first entry. If the stop or size fails validation, the engine waits for a new opposite candle and breakout within that same window.</p></details>`;
      if(setupBox.dataset.info!==info){setupBox.innerHTML=info;setupBox.dataset.info=info;}
      $('buy-arm-summary').textContent=`${s.live_direction==='auto'?'Cash setups / Round sweep '+(s.nifty.round_sweep_enabled?'on':'off'):s.live_direction==='bullish'?'FORCED CALL':'FORCED PUT'} / ${sizeLabel(s)} / SL ${rule(s)} / Target ${s.target_points} Nifty points / Cost SL ${s.cost_trigger_points||"off"} / 3-min trail ${s.trail_trigger_points||"off"}`;
      const select=$('buy-data'),old=select.value;
      const list=state.datasets.map(d=>`<option value="${d.id}">${esc(d.name)} / ${esc(d.source)} / ${d.option_bars} bars</option>`).join('')||'<option value="">Download Nifty history first</option>';
      if(select.dataset.list!==list){select.innerHTML=list;select.dataset.list=list;if(state.datasets.some(d=>d.id===old))select.value=old;}
      $('buy-jobs').innerHTML=state.jobs.slice(0,2).map(j=>`<div class="job"><div><strong>${esc(j.status)}</strong><small>${esc(j.message)} ${j.total?j.processed+'/'+j.total:''}</small></div>${j.status==='running'?`<button class="text-button" data-buy-cancel="${j.id}">Cancel</button>`:''}${j.result?.nifty_buy_id?resultButton(j.result.nifty_buy_id):''}</div>`).join('');
      $('buy-results').innerHTML=state.results.map(r=>`<div class="job"><div><strong>${esc(r.name)}</strong><small>${esc(r.created_at.slice(0,19))} IST / ${r.metrics.trades} trades / Net INR ${amount(r.metrics.net_pnl)}${r.metrics.incomplete?' / Partial ('+r.metrics.incomplete+' incomplete)':''}</small></div>${resultButton(r.id)}</div>`).join('')||'<p>No saved runs yet.</p>';
      const box=$('buy-sessions'),html=state.sessions.map(session).join('');
      if(box.dataset.last!==html){box.dataset.last=html;box.innerHTML=html;}
    }catch(e){toast(e.message,true);}finally{pending=false;}
  }
  function trade(t) {
    return `<h3>BUY ${t.strike} ${esc(t.option_type)} / ${esc(t.expiry)} / ${t.quantity} units ${t.reentry?'(re-entry)':''}</h3>
      ${t.entry_delay_minutes?`<p class="notice warn">Delayed entry from ${clock(t.scheduled_entry_time)} to ${clock(t.entry_time)} IST using the same contract. Missing candles at ${t.entry_missing_minutes.map(clock).join(', ')}. ${t.sizing_proxy?'Sizing assumes INR 1 of premium risk per Nifty stop point. The actual exit uses the spot stop.':''}</p>`:''}
      <p>Signal close ${amount(t.reference_close)}. Nifty entry ${amount(t.underlying_entry)}, final SL ${stopText(t.stop,t.stop_basis)}, Nifty target ${amount(t.target)}.</p>${trailText(t)}
      <p>${clock(t.entry_time)} premium ${amount(t.entry)} &rarr; ${clock(t.exit_time)} premium ${amount(t.exit)} / ${esc(t.reason)} / ${esc(t.exit_source)}. Gross INR ${amount(t.gross_pnl)}, costs ${amount(t.fees)}, net <b class="${klass(t.pnl)}">${amount(t.pnl)}</b>.</p>
      <details><summary>${t.nifty_confirmation.single_sweep_entry?'Single sweep from 09:45':t.nifty_confirmation.round_sweep_entry?'Round sweep reversal':t.nifty_confirmation.round_entry?'Round opening reversal':esc(setupLabel(t.nifty_confirmation.entry_setup))} &middot; confirmation</summary>${t.reentry?`<p>Confirmed at ${clock(t.nifty_confirmation.known_at)} IST. The ${clock(t.nifty_confirmation.candle?.timestamp)} Nifty candle closed at ${amount(t.reference_close)}, ${t.option_type==='CE'?'above the high':'below the low'} of the ${clock(t.nifty_confirmation.opposite?.timestamp)} candle (${amount(t.nifty_confirmation.level)}).</p>`:confirmationHTML(t.nifty_confirmation)}</details>
      <details><summary>Minute P&amp;L</summary><div style="overflow:auto;max-height:340px"><table><thead><tr><th>IST</th><th>Nifty</th><th>Option O / H / L / C</th><th>SL</th><th>3-min trail</th><th>Exit premium</th><th>Net INR</th></tr></thead><tbody>
      ${t.intraday_curve.map(p=>`<tr><td>${clock(p.time)}</td><td>${amount(p.spot)}</td><td>${p.premium_open!=null?[p.premium_open,p.premium_high,p.premium_low,p.premium_close].map(amount).join(' / '):'&mdash;'}</td><td>${p.stop!=null?(p.cost_sl_active?'Cost / ':'')+stopText(p.stop,p.stop_basis):'&mdash;'}</td><td>${p.trail_active?'Armed / '+amount(p.trail_level):'&mdash;'}</td><td>${amount(p.premium)}</td><td>${amount(p.pnl)}</td></tr>`).join('')}</tbody></table></div></details>`;
  }
  function setupTable(groups){
    if(!groups?.length)return '<p>No completed trades to group by setup.</p>';
    const rows=groups.map(g=>`<tr><td>${esc(setupLabel(g.setup))}</td><td>${g.trades}</td><td>${g.reentries}</td>
      <td>${g.wins}</td><td>${g.losses}</td><td>${g.flat}</td><td>${g.win_rate}%</td>
      <td class="${klass(g.net_pnl)}">${amount(g.net_pnl)}</td><td>${amount(g.avg_net_pnl)}</td><td>${amount(g.max_drawdown)}</td></tr>`).join('');
    return `<h3>Performance by setup</h3>
      <p class="help">Win rate counts trades with positive net P&amp;L after costs. Re-entries count under the original setup. Each drawdown uses only that setup's trades and intraday valuations.</p>
      <div class="table-wrap" style="overflow:auto"><table id="buy-setup-summary"><thead><tr>
        <th>Setup</th><th>Trades</th><th>Re-entries</th><th>Wins</th><th>Losses</th><th>Flat</th><th>Win rate</th>
        <th>Net INR</th><th>Avg INR</th><th>Max drawdown INR</th>
      </tr></thead><tbody>${rows}</tbody></table></div>`;
  }
  function dailyTable(days) {
    let total=0;
    const rows=days.map((d,i)=>{
      const complete=d.pnl!=null;
      if(complete)total+=d.pnl;
      const wins=d.trades.filter(t=>t.pnl>0).length;
      const check=d.reconciliation;
      const flag=check&&(check.warnings.length||check.differences?.length)?' &middot; Prior prices '+esc(check.status):'';
      return `<tr><td><button class="text-button" data-day="${i}">${esc(d.date)}</button>${flag}</td>
        <td>${esc(d.expiry||d.trades[0]?.expiry||'--')}</td><td>${d.lot_size??d.trades[0]?.lot_size??'--'}</td>
        <td>${complete?d.trades.length:'--'}</td><td>${complete?wins:'--'}</td>
        <td class="${complete?klass(d.pnl):''}">${amount(d.pnl)}</td><td>${complete?amount(total):'&mdash;'}</td>
        <td>${esc(d.status)} &middot; ${esc(d.reason)}${d.trades.some(t=>t.entry_delay_minutes)?' &middot; delayed entry (+1 min)':''}${d.reentry_rejections?.length?` &middot; Skipped re-entry signals (${d.reentry_rejections.length})`:d.reentry_rejected?' &middot; Re-entry rejected':''}</td></tr>`;
    }).join('');
    return `<h3>Daily P&amp;L</h3><p class="help">Choose a session to inspect its signal, prices and exit.</p>
      <div class="table-wrap" style="max-height:380px;overflow:auto"><table><thead><tr>
      <th>Session</th><th>Expiry</th><th>Lot size</th><th>Trades</th><th>Wins</th><th>Net INR</th><th>Cumulative INR</th><th>Status and reason</th>
      </tr></thead><tbody>${rows}</tbody></table></div><div id="buy-day"></div>`;
  }
  function dayDetail(d){
    return `<h2>${esc(d.date)} / ${esc(d.status)} / ${esc(d.reason)}</h2>
      ${reconciliationHTML(d.reconciliation)}
      ${rejectedSignals(d)}
      ${d.catalog?`<p>NSE master dated ${esc(d.catalog.master_date)} &middot; expiry ${esc(d.expiry)} &middot; ${esc(d.history_source)}</p>`:''}
      ${d.trades.map(trade).join('')}${!d.trades.length&&d.signal?confirmationHTML(
        d.signal.gap_invalidation && d.reason?.includes(d.signal.gap_invalidation.reason)
          ? {...d.signal,gap_invalidation:null} : d.signal):''}`;
  }
  async function show(id) {
    const r=await api(root+'/backtests/'+id),m=r.metrics,s=r.settings,box=$('buy-result');
    box.innerHTML=`<div class="panel-heading"><h2>${esc(r.dataset_name)}</h2><a href="/api/nifty-buy/backtests/${r.id}/csv">Trades CSV</a><a href="/api/nifty-buy/backtests/${r.id}/daily.csv">Daily P&amp;L CSV</a><a href="/api/nifty-buy/backtests/${r.id}/setups.csv">Setups CSV</a></div>
      <p>${esc(r.source)} / ${esc(s.backtest_direction)} / Round sweep ${s.nifty?.round_sweep_enabled?'on':'off'} / ${sizeLabel(s)} / ${s.target_points} target / SL ${rule(s)} / Cost SL ${s.cost_trigger_points||"off"} / 3-min trail ${s.trail_trigger_points||"off"} / ${s.max_holding_minutes??'no'} minute holding limit / INR ${amount(s.daily_loss_limit)} daily loss limit</p>
      ${r.early_long_enabled!=null?`<p>Early Long by 09:20 ${s.backtest_direction!=='auto'?'bypassed by forced direction':r.early_long_enabled?'enabled':'disabled'} &middot; ${r.allow_entry_delay?'One-minute entry delay allowed':'Exact entry timing required'}</p>`:''}
      ${r.delayed_entries?`<p class="notice warn">Results include ${r.delayed_entries} delayed first entr${r.delayed_entries===1?'y':'ies'}. Inspect the marked sessions for fill and sizing assumptions.</p>`:''}
      ${m.incomplete?'<p class="notice warn">Partial results. Incomplete sessions are excluded from all totals.</p>':''}
      <div class="notice"><strong>Net INR ${amount(m.net_pnl)}</strong> &middot; ${m.trades} trade${m.trades===1?'':'s'} &middot; ${m.wins} win${m.wins===1?'':'s'} &middot; win rate ${m.win_rate==null?'&mdash;':m.win_rate+'%'} &middot; max drawdown INR ${amount(m.max_drawdown)}<br>${m.skipped} skipped / ${m.incomplete} incomplete sessions excluded.</div>
      ${r.resolved_sessions!=null?`<p>Expiry and lot size verified for <strong>${r.resolved_sessions} / ${r.sessions.length}</strong> returned sessions.</p>`:''}
      ${r.sessions.some(d=>d.missing_premiums?.length)?`<p class="notice warn"><a href="/api/nifty-buy/backtests/${r.id}/missing.csv">Download missing premiums CSV</a> &middot; Fill the listed minutes with verified OHLC, attach it under <b>Supply missing option minutes</b> and rerun this range.</p>`:''}
      ${r.sessions.some(d=>d.supplemental_premiums?.length)?`<p class="notice">This result uses ${r.sessions.reduce((n,d)=>n+(d.supplemental_premiums?.length||0),0)} user-supplied option candle(s). Contract details were checked against NSE. Prices are user supplied.</p>`:''}
      ${setupTable(r.setup_performance)}
      ${dailyTable(r.sessions)}
      <p class="help">${r.start?'Sessions follow Dhan daily Nifty history. The prior session NSE file sets the nearest expiry. Verified fixed prices are reused after expiry. Other expired contracts use WEEK 1 prices matched by actual strike. Dhan rolling data omits absolute expiry.':'The nearest expiry in the dataset is used.'} Signal close plus one second uses the next minute open as a proxy. Intraminute spot triggers use the option minute close, with stop first if both levels are touched. Gaps and timed exits use the option open. Premium stops already active at the minute open use their stop price on a touch. A new intraminute threshold becomes known at minute close, after existing stop and target checks. The new cost stop checks the closing premium, never an earlier low. Reversals use only completed Nifty candles aligned to 09:15 IST. Estimated costs include ${s.slippage_bps} bps slippage per side, INR ${s.fee_per_order} per order and ${s.turnover_cost_bps} bps of turnover.</p>`;
    const selectDay=i=>{
      const day=r.sessions[i];
      $('buy-day').innerHTML='<button class="secondary" id="buy-signals">View 1-minute signal chart</button>'+dayDetail(day);
      $('buy-signals').onclick=()=>{
        const page=$('view-signals');
        page.dataset.run=id;page.dataset.day=day.date;
        view('signals');window.scrollTo(0,0);
      };
    };
    if(r.sessions.length)selectDay(Math.max(0,r.sessions.findIndex(d=>d.trades.length)));
    box.onclick=e=>{
      const choice=e.target.closest('[data-day]');
      if(choice){selectDay(Number(choice.dataset.day));$('buy-day').scrollIntoView({block:'nearest'});}
    };
    box.hidden=false;box.scrollIntoView();
  }
  $('view-nifty-buy').addEventListener('click',e=>{
    const b=e.target.closest('button');if(!b)return;
    const d=b.dataset;
    if(d.buyCancel)busy(b,()=>api('/jobs/'+d.buyCancel+'/cancel',{}));
    if(d.buyResult)busy(b,()=>show(d.buyResult));
    if(d.buyAction)busy(b,async()=>{await api('/stocks/sessions/'+d.id+'/'+d.buyAction,{});await refreshBuy();});
    if(d.buyLog)busy(b,async()=>{
      const rows=await api('/stocks/sessions/'+d.buyLog+'/events');
      $('buy-log-'+d.buyLog).innerHTML=rows.map(x=>`<p>${esc(x.at)} UTC / ${esc(x.event)} ${esc(x.message)}</p>`).join('');
    });
  });
  window.addEventListener('hashchange',refreshBuy);
  window.addEventListener('buy-update',refreshBuy);
  setInterval(()=>{if(!window.fastUpdates?.())refreshBuy();},3000);
  refreshBuy();
})();
