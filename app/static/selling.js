'use strict';
const sellingSetups={
 sweep_bullish:'Double bottom',sweep_bearish:'Double top',
 gap_anchor_bullish:'Gap-up anchor retest',gap_anchor_bearish:'Gap-down anchor retest',
 gap_retracement_bullish:'Gap-up retracement',gap_retracement_bearish:'Red day, gap-down green-low break',
 gap_second_bullish:'Gap up, red then green',gap_second_bearish:'Gap down, second red closes below first green low',
 early_low_breakdown:'Red day, PDL break by 09:25 then short reversal',
 early_low_rejection:'Early low / deep sweep by 09:20',early_high_rejection:'Previous high rejection by 09:25'
};
const sellingStrikeModes={otm:'OTM · beyond the session extreme',atm:'ATM · nearest 50',itm:'ITM · one step from ATM',atm_itm:'Automatic · ATM or ITM'};
const strikeOptions=Object.entries(sellingStrikeModes).map(([v,label])=>'<option value="'+v+'">'+label+'</option>').join('');
function sellingReplaySettings(){
 const mode=$('selling-override').value;
 return state.settings.management_mode==='adaptive_oi'&&mode?{...state.settings,auto_strike_mode:mode}:state.settings;
}
const sellingLimits=[
 ['auto_risk','Risk per spread group (INR)',1,1000000],
 ['auto_max_slippage','Max adverse entry slip per leg',0,50],
 ['auto_max_trades','Original trades per day',0,1],
 ['auto_max_adjustments','Filled adjustments per trade',0,1],
 ['auto_gamma_loss_pct','Gamma stress cap (% risk)',0.01,100],
 ['auto_vega_loss_pct','Vega stress cap (% risk)',0.01,100]
];
const sellingCheck=(key,label)=>'<label style="display:flex;align-items:center;gap:8px"><input style="width:auto" type="checkbox" id="sell-'+key+'">'+label+'</label>';
$('setting-management_mode').closest('label').insertAdjacentHTML('afterend',
 '<div id="selling-settings" class="notice" hidden><h3>Automatic Greeks + OI</h3>'+
 '<p>One-minute Nifty cash signals set direction. The saved breakout time does not restrict these entries. Management checks trend from the first available closed candles, independently of the breakout time.</p>'+
 '<div class="field-grid three">'+Object.entries(sellingSetups).map(([k,v])=>sellingCheck(k,v)).join('')+'</div>'+
 '<p class="help">Select at least one setup. Round-number qualification uses the round sweep setting below. Use 09:16 for early signals. The 09:45 shortcut and second-sweep checks still apply.</p>'+
 '<div class="field-grid three">'+sellingLimits.map(([k,v,min,max])=>'<label>'+v+'<input id="setting-'+k+'" type="number" min="'+min+'" max="'+max+'" step="'+(max===1?'1':'any')+'"></label>').join('')+'</div>'+
 '<label>Opening short strike<select id="setting-auto_strike_mode">'+strikeOptions+'</select></label>'+
 '<p class="help">OTM uses 0.15–0.35 absolute delta. ATM and ITM allow 0.25–0.75. ITM is 50 above ATM for puts or 50 below for calls. Automatic considers ITM only with an aligned trend, rising short OI and a falling premium. A higher credit may require more movement in your favour. The optional structure filter can block these strikes.</p>'+
 '<p>Hedge widths are 50 / 100 / 150 / 200 points. Rolls and added spreads still use OTM strikes. Lots and target below are ceilings. The initial credit stop, daily loss, capital, costs, minimum credit and square-off remain in force. Zero disables the respective trade or adjustment.</p>'+
 '<p class="help">Gamma stress uses a 50-point spot move. Vega stress uses +2 IV points. OI needs consecutive samples. Arm before the first signal. Position exits may exceed planned risk. Strike and strategy fields below also define the legacy comparison.</p></div>');
$('backtest-form').insertAdjacentHTML('afterend',
 '<article class="panel"><h2>Adaptive Nifty spread comparison</h2><p id="selling-hint"></p>'+
 '<form id="selling-range" hidden><div class="field-grid three"><label>From<input type="date" id="selling-start" required></label>'+
 '<label>Development through<input type="date" id="selling-split" required></label><label>Validation through<input type="date" id="selling-end" required></label></div>'+
 '<p class="help">Uses the nearest dated NSE expiry and lot size, one-minute Dhan premiums, volume and OI. Allow time for initial downloads. Prior OI is never inferred. Later sessions stay separate.</p>'+
 sellingCheck('refresh','Refresh option history for these dates')+
 '<p id="selling-trial-note" class="help" hidden>Flexible entry test on. Uses the opening strike selected above. This report cannot authorize live trading.</p>'+
 '<button class="primary" id="selling-compare">Download and compare A–E</button></form>'+
 '<p><button class="text-button" id="selling-list">Open saved adaptive reports</button></p><div id="selling-saved"></div></article>');
$('backtest-results').insertAdjacentHTML('afterbegin','<div id="selling-comparison" hidden></div>');
$('backtest-form').insertAdjacentHTML('beforebegin',
 '<div class="notice" id="oi-source" hidden><b>Automatic Greeks + OI</b>'+
 '<label>Opening short strike for this backtest<select id="selling-override"><option value="">Use saved strategy</option>'+strikeOptions+'</select></label>'+
 sellingCheck('trial','Test flexible entries against current rules (backtest only)')+
 '<p class="help">Compare E and F on the same dates. F scores OI and premium changes, uses confirmed price action before 09:36, and permits three one-minute retries. Per-leg slippage limit is 1% (INR 0.50–3). Test risk is capped at INR 3,000 or your lower limit.</p>'+
 '<p class="help">Strike override applies to both single-dataset buttons and to a range comparison when this test is checked. Trading uses saved settings.</p>'+
 '<p>Run backtest keeps the dataset expiry and recovers missing OI from cache or Dhan. Later expiries may have limited strike coverage.</p>'+
 '<button type="submit" form="backtest-form" class="secondary" id="oi-nearest">Run with nearest expiry instead</button>'+
 '<p class="help">Uses the dates above and replaces the option series for this run only. The original dataset stays unchanged.</p></div>');
$('trade-form').insertAdjacentHTML('beforeend','<div id="selling-arm" class="notice" hidden><b>Automatic Greeks + OI</b><p>Choose the nearest expiry. Paper uses live snapshots. Live needs a matching comparison with completed E trades in both periods. Review the results before arming. A replay alone cannot establish profitability.</p><label>Reviewed report ID for live<input id="selling-validation" autocomplete="off"></label></div>');
$('setting-management_mode').addEventListener('change',()=>{
 $('selling-settings').hidden=$('setting-management_mode').value!=='adaptive_oi';
});
$('sell-trial').onchange=()=>{
 const test=$('sell-trial').checked;
 $('selling-trial-note').hidden=!test;
 $('selling-compare').textContent=test?'Download and compare A–F':'Download and compare A–E';
};
function sellingForm(s){
 const supported='auto_risk' in s;
 $('setting-management_mode').querySelector('[value="adaptive_oi"]').disabled=!supported;
 $('selling-list').disabled=!supported;
 $('setting-auto_strike_mode').disabled=$('selling-override').disabled=!('auto_strike_mode' in s);
 $('selling-override').value='';
 $('sell-trial').disabled=!state.selling_entry_trial;
 $('sell-trial').checked=false;
 $('sell-trial').onchange();
 $('selling-override').options[0].textContent='Use saved strategy · '+sellingStrikeModes[s.auto_strike_mode||'otm'];
 const active=s.management_mode==='adaptive_oi';
 $('oi-source').hidden=!active||!state.selling_oi_recovery;
 $('selling-settings').hidden=$('selling-range').hidden=$('selling-arm').hidden=!active;
 $('selling-hint').textContent=active?'A compares your legacy settings. B uses unified Nifty setups. C adds dynamic Greeks, D adds OI, E adds automatic management.':'Select Automatic Greeks + OI in Strategy settings and save to run a comparison.';
 if(!supported)$('selling-hint').textContent='The running server predates Automatic Greeks + OI. Restart after verifying all positions are flat, then reload this page.';
 for(const k in sellingSetups)$('sell-'+k).checked=s.auto_setups==null||s.auto_setups.includes(k);
}
function sellingSettings(){
 if(!('auto_risk' in state.settings))return {};
 const auto_setups=Object.keys(sellingSetups).filter(k=>$('sell-'+k).checked);
 return {auto_setups,auto_strike_mode:$('setting-auto_strike_mode').disabled?undefined:$('setting-auto_strike_mode').value,...Object.fromEntries(sellingLimits.map(([k])=>[k,Number($('setting-'+k).value)]))};
}
$('selling-range').onsubmit=e=>{
 e.preventDefault();
 busy(e.submitter,async()=>{
  if(settingsDirty)throw Error('Save strategy changes before comparing');
  const trial=$('sell-trial').checked;
  await api('/selling/compare',{settings:trial?sellingReplaySettings():state.settings,test_flexible_entry:trial||undefined,start:$('selling-start').value,split:$('selling-split').value,end:$('selling-end').value,refresh:$('sell-refresh').checked});
  toast('Comparison started. Open its result under jobs.');await refresh();
 });
};
$('selling-list').onclick=e=>busy(e.target,async()=>{
 const reports=await api('/selling/reports');
 $('selling-saved').innerHTML=reports.map(r=>'<p><button class="text-button" data-selling="'+esc(r.id)+'">'+esc(r.dataset_name)+'</button></p>').join('')||'No saved reports.';
 $('selling-saved').querySelectorAll('[data-selling]').forEach(b=>b.onclick=()=>busy(b,()=>showResult(b.dataset.selling)));
});
function sellingTable(head,rows){
 return '<div class="table-wrap"><table><thead><tr>'+head.map(h=>'<th>'+esc(h)+'</th>').join('')+'</tr></thead><tbody>'+rows.map(row=>'<tr>'+row.map(v=>'<td>'+esc(v??'—')+'</td>').join('')+'</tr>').join('')+'</tbody></table></div>';
}
function renderSellingReport(r,id){
 const el=$('selling-comparison');
 const trial=r.entry_trial;
 el.hidden=!r.scores?.development&&!trial;
 el.innerHTML=trial?'<article class="panel"><h2>Current vs flexible entries</h2><p>Backtest only · Same Nifty signals, expiry and risk limits. F is shown in the chart, session details and CSV.</p>'+
 sellingTable(['Entry rules','Sessions','Trades','Win %','Net INR','Drawdown INR','Fees INR'],
 Object.entries(trial.metrics).map(([k,m])=>[k==='E'?'E · Current':'F · Flexible',m.sessions,m.trades,m.win_rate,money(m.net_pnl),money(m.max_drawdown),money(m.fees)]))+
 '<p>Dates excluded from both · '+esc(trial.excluded.join(', ')||'None')+'</p></article>':'';
 if(!r.scores?.development)return;
 el.innerHTML+='<article class="panel"><h2>Matched sessions · '+(trial?'A–F':'A–E')+'</h2><p>Report ID <code>'+esc(id)+'</code></p><p>Development through '+esc(r.split)+'. A session with a data issue in any version is excluded from all versions in this table. Net amounts include estimated costs.</p>'+
 Object.entries(r.scores).map(([phase,part])=>'<h3>'+esc(phase.toUpperCase())+'</h3>'+
 sellingTable(['Profile','Sessions','Trades','Win %','Net INR','Drawdown','Profit factor','Avg loss','Costs','Worst day'],
 Object.entries(part.metrics).map(([k,m])=>[k+' · '+r.versions[k],m.sessions,m.trades,m.win_rate,money(m.net_pnl),money(m.max_drawdown),m.profit_factor,money(m.average_loss),money(m.fees),money(m.worst_day)]))+
 '<p class="help">Excluded dates · '+esc(part.excluded.join(', ')||'None')+'</p>').join('')+
 '<details><summary>All daily results including excluded dates</summary>'+
 sellingTable(['Session',...Object.keys(r.versions)],r.comparisons.map(row=>[row.E.date,...Object.values(row).map(x=>x.status==='closed'?money(x.pnl):x.status+' · '+x.reason)]))+
 '</details><h3>Profile '+(trial?'F':'E')+' independently</h3><p>The chart, daily results and CSV below include all available sessions for this profile.</p></article>';
}
function sellingLog(rows){
 return sellingTable(['IST','Decision','Reason','Net INR','Delta','Gamma','Theta','Vega','OI change','Trend'],rows.map(a=>{
 const d=a.decision||a,g=d.greeks||{};
 return [(a.asof||'').slice(11,19),d.action,d.rejection||d.reason,money(d.net??a.pnl),money(g.delta),g.gamma?.toFixed(4),money(g.theta),money(g.vega),d.oi_change,d.context?.trend];
 }));
}
function sellingAudit(d){
 const p=d.selection?.chosen||d.auto_original||d.auto_plan;
 const l=d.locked||d.auto_limits;
 const ctx=d.selection?.context;
 return '<div class="notice"><b>Automatic Greeks + OI</b>'+
 (d.entry_attempts?.length?'<h3>Flexible entry checks</h3><p>Each check uses the previous completed minute. The entry proxy uses the new minute open. A dash means unavailable.</p>'+
 sellingTable(['Check IST','Nifty','Trend source','Short / hedge','Short OI change','Premium move','Short / hedge limits','Decision'],
 d.entry_attempts.map(a=>[a.at.slice(11,16),money(a.spot),a.trend_source,a.strike?a.strike+' / '+a.hedge:null,a.oi_change,a.evidence?money(a.evidence.premium_move)+' ('+a.evidence.premium_basis+')':null,a.limits?[a.limits.short_call??a.limits.short_put,a.limits.call_hedge??a.limits.put_hedge].map(v=>money(v)).join(' / '):null,a.reason])):'')+
 (d.oi_history?'<p>'+esc(d.oi_history.mode==='nearest'?'Nearest expiry':'Selected expiry')+' · '+esc(d.oi_history.expiry)+' · '+esc(d.oi_history.mapping)+(d.oi_history.added!=null?' · OI added to '+d.oi_history.added+' candles':'')+'</p>':'')+
 (d.selection?.strike_mode?'<p>Opening rule · '+esc(sellingStrikeModes[d.selection.strike_mode])+' · Nifty '+money(ctx?.spot)+' · trend '+esc(ctx?.trend||'unconfirmed')+'</p>':'')+
 (p?'<p>'+esc(p.bias)+(p.moneyness?' · '+esc(p.moneyness.toUpperCase()):'')+' · short '+esc(p.strike)+' · width '+esc(p.width)+' · '+p.quantity/p.lot_size+' lots · reference '+money(p.level)+' · target '+p.target_pct+'%</p>'+
 '<p>Short OI '+money(p.short.oi)+' · change '+money(p.short.change)+' · IV '+money(p.short.iv)+'% · paired PCR '+money(ctx?.pcr)+' across '+esc(ctx?.paired_strikes)+' strikes</p>':'')+
 (l?'<p>Frozen target INR '+money(l.target)+' · stop INR '+money(l.stop)+' · estimated risk INR '+money(l.risk)+'</p>':'')+
 '<details><summary>Selection and risk checks</summary><pre>'+esc(JSON.stringify({selection:d.selection,plan:p,limits:l,adjustments:d.adjustments||d.auto_fills,latest:d.auto_last},null,2))+'</pre></details>'+
 (d.id?'<button class="text-button" data-sell-log="'+esc(d.id)+'">Load decisions</button><div></div>':
 '<details><summary>Minute decisions</summary>'+sellingLog(d.management_log||[])+'</details>')+'</div>';
}
document.addEventListener('click',e=>{
 const b=e.target.closest('[data-sell-log]');
 if(b)busy(b,async()=>{b.nextElementSibling.innerHTML=sellingLog(await api('/selling/log/'+b.dataset.sellLog));});
});
