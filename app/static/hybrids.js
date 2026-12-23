'use strict';
const hybridFields=[['risk_budget','Planned risk budget INR',15000,1,1000000,1],['profit_target_r','Net profit target R',.25,.01,3,.01],
 ['short_delta','Near-expiry short absolute delta',.30,.10,.45,.01],['long_delta','Diagonal far long absolute delta',.60,.50,.85,.01],
 ['delta_tolerance','Delta tolerance',.05,.01,.15,.01],['wing_width','Benchmark hedge width (points)',100,50,1000,50],
 ['stress_spot_pct','Spot stress +/- %',2,.5,10,.1],['stress_iv_pct','Independent expiry IV stress +/- %',25,10,100,1],
 ['min_training_trades','Minimum training trades per strategy',3,1,100,1]];
const hybridRangeFields=[['range_max_width_pct','Maximum observed range %',.6,.01,3,.01],['range_max_drift_pct','Maximum net movement %',.15,.01,2,.01],['range_max_efficiency','Maximum movement efficiency',.25,.01,1,.01]];
function hybridInputs(fields){return fields.map(([key,label,value,min,max,step])=>`<label>${label}<input id="hybrid-${key}" type="number" value="${value}" min="${min}" max="${max}" step="${step}" required></label>`).join('');}
$('hybrid-fields').innerHTML=hybridInputs(hybridFields);$('hybrid-range-fields').innerHTML=hybridInputs(hybridRangeFields);
$('pair-expiry-fields').innerHTML=['near','far'].map((side,i)=>`<fieldset><legend>${i?'Later':'Near'} expiry</legend><label>Actual expiry<input id="pair-${side}-expiry" type="date" required></label><label>Expiry type<select id="pair-${side}-flag"><option>WEEK</option><option>MONTH</option></select></label><label>Rolling series<select id="pair-${side}-code"><option value="1" ${i?'':'selected'}>1 - Near</option><option value="2" ${i?'selected':''}>2 - Next</option><option value="3">3 - Far</option></select></label><label>ATM coverage +/- strikes<input id="pair-${side}-range" type="number" min="1" max="10" value="${i?3:10}" required></label></fieldset>`).join('');
for(const side of ['near','far'])$('pair-'+side+'-code').onchange=()=>{$('pair-'+side+'-range').value=$('pair-'+side+'-code').value==='1'?10:3;};
function renderHybridDatasets(){
 const el=$('hybrid-datasets'),chosen=new Set(Array.from(el.selectedOptions).map(o=>o.value));
 const html=state.datasets.filter(d=>d.source!=='demo').map(d=>`<option value="${esc(d.id)}">${esc(d.name)} (${esc(d.start)} - ${esc(d.end)})</option>`).join('');
 if(el.innerHTML!==html){el.innerHTML=html;Array.from(el.options).forEach(o=>o.selected=chosen.has(o.value));}
}
function hybridRequest(){
 if(settingsDirty)throw Error('Save strategy settings before research');
 const pairs=$('hybrid-pairs').value.trim().split(/\r?\n/).filter(Boolean).map(line=>{
  const values=line.split(',').map(x=>x.trim());
  if(values.length!==3||values.some(v=>!/^\d{4}-\d{2}-\d{2}$/.test(v)))throw Error('Expiry pairs use YYYY-MM-DD,YYYY-MM-DD,YYYY-MM-DD');
  return {session:values[0],near:values[1],far:values[2]};
 });
 const body={dataset_ids:Array.from($('hybrid-datasets').selectedOptions).map(o=>o.value),mode:$('hybrid-mode').value,
  start_date:$('hybrid-start').value,training_end:$('hybrid-split').value,end_date:$('hybrid-end').value,
  range_entry_time:$('hybrid-range_entry_time').value,expiry_pairs:pairs,settings:state.settings};
 for(const [key] of [...hybridFields,...hybridRangeFields])body[key]=Number($('hybrid-'+key).value);
 return body;
}
$('hybrid-coverage-button').onclick=()=>busy($('hybrid-coverage-button'),async()=>{
 if(!$('hybrid-form').reportValidity())return;
 const data=await api('/hybrid/coverage',hybridRequest());
 $('hybrid-coverage').innerHTML='<table><thead><tr><th>Session</th><th>Cached expiries</th><th>Pair status</th></tr></thead><tbody>'+data.sessions.map(d=>`<tr><td>${esc(d.session)}</td><td>${d.expiries.map(esc).join(' / ')||'None'}</td><td>${d.expiries.length===2?'Pair available; candle coverage still requires replay':d.expiries.length<2?'Missing second expiry':'Specify an explicit pair'}</td></tr>`).join('')+'</tbody></table>';
 if(!$('hybrid-pairs').value.trim())$('hybrid-pairs').value=data.sessions.filter(d=>d.expiries.length===2).map(d=>[d.session,...d.expiries].join(',')).join('\n');
});
$('hybrid-form').onsubmit=e=>{e.preventDefault();busy(e.submitter,async()=>{await api('/compare-hybrids',hybridRequest());toast('Cross-expiry research started; no live settings changed');await refresh();});};
$('paired-history-form').onsubmit=e=>{e.preventDefault();busy(e.submitter,async()=>{
 const request={};for(const side of ['near','far'])request[side]={session_date:$('pair-session').value,expiry_date:$('pair-'+side+'-expiry').value,
  historical_lot_size:Number($('pair-lot').value),expiry_flag:$('pair-'+side+'-flag').value,expiry_code:Number($('pair-'+side+'-code').value),
  strike_range:Number($('pair-'+side+'-range').value),mapping_confirmed:$('pair-confirm').checked};
 await api('/data/dhan-pair',request);toast('Downloading both expiry histories; synchronized coverage will be checked during research');await refresh();
});};
function rangeConfirmationHTML(a){return `<div class="notice"><strong>Range qualification at ${esc(a.signal_time)}</strong><p>${esc(a.reason)}. Width ${money(a.range_width_pct)}%, net movement ${money(a.drift_pct)}%, efficiency ${Number(a.efficiency).toFixed(3)}.</p><p>Only candles completed before entry were used. This does not predict that the rest of the session will remain range-bound.</p></div>`;}
function renderHybridResearch(c){
 const metricRows=phase=>Object.entries(c[phase]||{}).map(([k,r])=>`<tr><td>${esc(phase)}</td><td>${esc(r.name)}${c.winner===k?' (training winner)':''}</td><td>${money(r.metrics.net_pnl)}</td><td>${money(r.metrics.max_drawdown)}</td><td>${money(r.metrics.costs)}</td><td>${money(r.metrics.expectancy)}</td><td>${r.metrics.trades} / ${r.metrics.skipped} / ${r.metrics.incomplete}</td></tr>`).join('');
 const sessionRows=Object.entries(c.training).flatMap(([k,r])=>r.days.map((d,i)=>({phase:'training',k,d,i}))).concat(Object.entries(c.validation||{}).flatMap(([k,r])=>r.days.map((d,i)=>({phase:'validation',k,d,i}))));
 $('research-result').innerHTML=`<article class="panel"><h2>${c.mode==='directional'?'Credit spread vs directional diagonal':'Range study: iron condor vs double calendar'}</h2><p>Training ${esc(c.training_start)} to ${esc(c.training_end)}. Later validation ${esc(c.validation_start)} to ${esc(c.validation_end)}.</p><p class="notice ${c.status==='validated'?'':'warning'}">${c.status==='no_eligible_winner'?'No eligible winner: both strategies need complete training data and the minimum trade count. Validation was not run.':c.status==='validation_incomplete'?'Validation contains missing data. Partial totals cannot establish which strategy is better.':c.status==='validation_no_trades'?'Validation had no trades for one or both strategies; there is insufficient evidence to compare performance.':'Validation replay complete. This is historical evidence, not proof of future profitability.'}</p><p>${esc(c.selection)}</p><p>Common planned budget INR ${money(c.risk_budget)}. Fixed stop INR ${money(Math.min(c.risk_budget,c.request.settings.max_daily_loss))}; net target INR ${money(Math.min(c.risk_budget,c.request.settings.max_daily_loss)*c.request.profit_target_r)}. No adjustments. Whole-lot allocations appear in each trade.</p><div class="table-wrap"><table><thead><tr><th>Period</th><th>Strategy</th><th>Net P&amp;L INR</th><th>Drawdown INR</th><th>Costs INR</th><th>Expectancy INR</th><th>Trades / skips / incomplete</th></tr></thead><tbody>${metricRows('training')+metricRows('validation')}</tbody></table></div><h3>Inspect every strategy session</h3><p class="help">Click a row for its contracts, individual expiries, entry Greeks, risk assumptions and P&amp;L timeline. The main equity chart below remains the training winner on later dates.</p><div class="table-wrap"><table><thead><tr><th>Period</th><th>Strategy</th><th>Session</th><th>Status</th><th>Net INR</th><th>Reason</th></tr></thead><tbody>${sessionRows.map((r,i)=>`<tr class="clickable" data-hybrid-row="${i}"><td>${r.phase}</td><td>${esc(c[r.phase][r.k].name)}</td><td>${esc(r.d.date)}</td><td>${esc(r.d.status)}</td><td>${money(r.d.pnl)}</td><td>${esc(r.d.reason)}</td></tr>`).join('')}</tbody></table></div><p class="help">${esc(c.note)}</p><details><summary>Frozen research settings, expiry coverage and risk assumptions</summary><pre>${esc(JSON.stringify({request:c.request,coverage:c.coverage},null,2))}</pre></details></article>`;
 document.querySelectorAll('[data-hybrid-row]').forEach(el=>el.onclick=()=>{const r=sessionRows[Number(el.dataset.hybridRow)];showDay({...r.d,strategy_name:c[r.phase][r.k].name});$('trade-detail').scrollIntoView({behavior:'smooth',block:'start'});});
}
