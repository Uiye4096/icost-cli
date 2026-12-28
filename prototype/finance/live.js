'use strict';
// Snapshot UI; hosted mode refreshes through the read-only loopback endpoint.
const D = JSON.parse(document.getElementById('finance-data').textContent);
const $ = s => document.querySelector(s);
const esc = v => String(v ?? '').replace(/[&<>"']/g, c => ({'&':'&amp;','<':'&lt;','>':'&gt;','"':'&quot;',"'":'&#39;'}[c]));
const colors = ['#e9ba7a','#8bcbb5','#849fc9','#af9cc4','#687782','#b88d89'];
const books = new Map(D.books.map(b => [b.id,b]));
const categories = new Map(D.categories.map(c => [c.id,c]));
const accounts = new Map(D.accounts.map(a => [a.id,a]));
const missing = (id, label) => id ? `${label}缺失 · ${id}` : `未指定${label}`;
const defaultBookTitle = D.books.find(b => b.isBuiltinDefault || b.id === 'default')?.title || '默认账本';
const bookKey = id => (id == null || id === '' || id === 'default') ? 'default' : id;
const bookName = id => id === 'default' ? defaultBookTitle : books.get(id)?.title || missing(id,'账本');
const catName = r => categories.get(r.categoryId)?.title || missing(r.categoryId,'分类');
const accName = id => accounts.get(id)?.title || missing(id,'账户');
const currencyKey = c => c || '__unknown__';
const currencyLabel = c => c === '__unknown__' ? '未知币种' : c;
const rows = D.records.map(r => ({...r, bookKey:bookKey(r.bookId), currencyKey:currencyKey(r.currency),
  category:catName(r), account:r.type===3 ? `${accName(r.fromAccountId)} → ${accName(r.toAccountId)}` : accName(r.accountId),
  note:r.remark || '', day:Number(r.date.slice(8)), month:r.date.slice(0,7)}));
const bookIds = [...new Set([...D.books.filter(b=>b.status!==2&&!b.archived).map(b=>bookKey(b.id)), ...rows.map(r=>r.bookKey)])];
const currencies = [...new Set([...rows.map(r=>r.currencyKey), ...D.accounts.map(a=>currencyKey(a.currency))])].sort();
if (!currencies.length) currencies.push('__unknown__');
const state = {book:bookIds.find(id=>bookName(id)==='日常') ?? bookIds[0] ?? '', month:D.months.at(-1), currency:currencies.includes('CNY')?'CNY':currencies[0], view:'overview', period:'day', compare:false, category:null, search:'', limit:20, onlyExcluded:false};
const navLabels = {overview:'总览',records:'流水',accounts:'账户',analysis:'分析'};
const headings = {overview:'财务总览',records:'流水',accounts:'账户',analysis:'支出分析'};
const navSymbols = {overview:'▦',records:'☷',accounts:'▤',analysis:'▥'};
const hosted = location.origin === 'http://127.0.0.1:51241';
const restored = hosted ? history.state?.finance : null;
if(restored){
  if(bookIds.includes(restored.book))state.book=restored.book;
  if(D.months.includes(restored.month))state.month=restored.month;
  if(currencies.includes(restored.currency))state.currency=restored.currency;
  if(Object.hasOwn(navLabels,restored.view))state.view=restored.view;
  if(['day','week'].includes(restored.period))state.period=restored.period;
  state.compare=restored.compare===true;state.onlyExcluded=restored.onlyExcluded===true;
  if(typeof restored.search==='string')state.search=restored.search;
  if(typeof restored.category==='string'&&rows.some(r=>(r.categoryId??'')===restored.category))state.category=restored.category;
  if(Number.isInteger(restored.limit)&&restored.limit>=20&&restored.limit<=100000)state.limit=restored.limit;
}
function scale() { return 10 ** (D.currencyDigits[state.currency] ?? 2); }
function money(value, currency=state.currency) {
  if(value===null||!Number.isFinite(value)) return '待核对';
  const digits=D.currencyDigits[currency]??2;
  const prefix={CNY:'¥',USD:'$',JPY:'¥',EUR:'€',GBP:'£',HKD:'HK$'}[currency] || `${currencyLabel(currency)} `;
  return (value<0?'−':'')+prefix+(Math.abs(value)/10**digits).toLocaleString('en-US',{minimumFractionDigits:digits,maximumFractionDigits:digits});
}
function compactMoney(value){return money(value);}
function previousMonth(){const [y,m]=state.month.split('-').map(Number);return m===1?`${y-1}-12`:`${y}-${String(m-1).padStart(2,'0')}`;}
function dataset(month=state.month){
  const [y,m]=month.split('-').map(Number), monthDays=new Date(y,m,0).getDate();
  // Compare current partial month with the same elapsed days of the preceding month.
  const end=new Date(D.range.toExclusive+'T00:00:00+08:00');
  const last=new Date(end.getTime()-86400000).toLocaleDateString('sv-SE',{timeZone:'Asia/Shanghai'});
  const partial=state.month===last.slice(0,7)&&Number(last.slice(8))<new Date(...[Number(state.month.slice(0,4)),Number(state.month.slice(5)),0]).getDate();
  const observedDays=partial?Math.min(Number(last.slice(8)),monthDays):monthDays;
  const selected=rows.filter(r=>r.month===month&&r.bookKey===state.book&&r.currencyKey===state.currency&&r.day<=observedDays);
  const ordinary=selected.filter(r=>!r.excludedReasons.length), expenseRows=ordinary.filter(r=>r.type===0);
  const daily=Array.from({length:observedDays},(_,i)=>expenseRows.filter(r=>r.day===i+1).reduce((s,r)=>s+r.minor,0));
  const groups=new Map();expenseRows.forEach(r=>{const key=r.categoryId??'';groups.set(key,(groups.get(key)||0)+r.minor);});
  const groupsSorted=[...groups].filter(([,value])=>value>0).map(([id,value])=>({id,name:categories.get(id)?.title||missing(id,'分类'),value})).sort((a,b)=>b.value-a.value);
  return {rows:selected,ordinary,expenseRows,groups:groupsSorted,daily,monthDays:observedDays,partial,
    expense:expenseRows.reduce((s,r)=>s+r.minor,0),income:ordinary.filter(r=>r.type===1).reduce((s,r)=>s+r.minor,0)};
}
function renderNavigation(){
  const html=Object.entries(navLabels).map(([view,label])=>`<button class="nav-button ${view===state.view?'active':''}" data-navigate="${view}" aria-label="${label}" aria-current="${view===state.view?'page':'false'}"><span aria-hidden="true">${navSymbols[view]}</span><span class="nav-label">${label}</span></button>`).join('');
  $('.desktop-nav').innerHTML=html;$('.mobile-nav').innerHTML=html;
}
function renderKpis(data, previous){
  const comparable=D.months.includes(previousMonth());
  $('#kpis').innerHTML=[['普通收入',data.income,previous.income,'income','↙'],['普通支出',data.expense,previous.expense,'spending','↗'],['普通收支结余',data.income-data.expense,previous.income-previous.expense,'balance','≈']].map(([name,value,prior,kind,symbol])=>{
    const delta=comparable&&prior>0?(value-prior)/prior*100:null;
    return `<article class="kpi ${kind}"><div class="kpi-top">${name}<span class="kpi-symbol">${symbol}</span></div><div class="kpi-amount">${esc(money(value))}</div><div class="kpi-foot">${delta===null?'暂无可比基数':`${delta>=0?'+':'−'}${Math.abs(delta).toFixed(1)}% · ${data.partial?'较上月同期':'较上月'}`}</div></article>`;
  }).join('');
}
function groupWeekly(values) { const chunks = []; for(let i=0; i<values.length; i+=7) chunks.push(values.slice(i,i+7).reduce((a,b)=>a+b,0)); return chunks; }
let trendKey='',trendSelected=0,trendDisplayed=-1,trendPeak=0,trendValues=[],trendPrior=[],trendDays=31;
function trendDate(index) {
  return state.period==='week'?`${state.month} · ${index*7+1}–${Math.min(index*7+7,trendDays)}日 · 第${index+1}周`:`${state.month} · ${index+1}日`;
}
function selectTrend(index,commit=false) {
  if(!Number.isInteger(index)||index<0||index>=trendValues.length)return;
  if(index===trendDisplayed&&!commit)return;
  trendDisplayed=index;
  if(commit)trendSelected=index;
  document.querySelectorAll('.trend-column').forEach((el,i)=>{
    el.classList.toggle('is-highlighted',i===index);
    el.setAttribute('aria-pressed',String(i===trendSelected));
    el.setAttribute('tabindex',i===trendSelected?'0':'-1');
  });
  $('#trend-date').textContent=trendDate(index)+(index===trendPeak?' · 最高支出':'');
  $('#trend-value').textContent=money(trendValues[index]);
  $('#trend-previous').hidden=!state.compare||!trendPrior.length;
  $('#trend-previous').textContent=`上月${state.period==='week'?'同期':'同日'} ${trendPrior[index]===undefined?'无对应日期':money(trendPrior[index])}`;
}
function renderTrend(data, previous) {
  const mobile=matchMedia('(max-width:600px)').matches;
  const width=mobile?340:600,height=mobile?182:216,left=32,top=12,bottom=28;
  const chartW=width-left-8,chartH=height-top-bottom;
  trendValues=state.period==='week'?groupWeekly(data.daily):data.daily;
  trendPrior=D.months.includes(previousMonth())?(state.period==='week'?groupWeekly(previous.daily):previous.daily):[];
  trendDays=data.monthDays;
  trendPeak=trendValues.indexOf(Math.max(...trendValues));
  const key=[state.book,state.currency,state.month,state.period].join('-');
  if(key!==trendKey){trendKey=key;trendSelected=trendPeak;}
  const comparing=state.compare&&trendPrior.length>0;
  const max=Math.max(...trendValues,...(comparing?trendPrior:[]),scale());
  const magnitude=10**Math.floor(Math.log10(max/3));
  const step=[1,2,2.5,5,10].map(n=>n*magnitude).find(n=>n>=max/3),ceiling=step*3;
  const slot=chartW/trendValues.length,barWidth=Math.min(state.period==='week'?(mobile?32:48):14,slot*.58);
  const x=i=>left+(i+.5)*slot,y=v=>top+chartH*(1-v/ceiling);
  const guides=Array.from({length:4},(_,i)=>{const v=ceiling*i/3;return `<line class="trend-guide" x1="${left}" y1="${y(v)}" x2="${width-8}" y2="${y(v)}"/><text x="${left-6}" y="${y(v)+3}" text-anchor="end">${(v/scale()).toLocaleString('en-US',{maximumFractionDigits:2})}</text>`;}).join('');
  const line=comparing?`<polyline class="trend-prior" points="${trendPrior.map((v,i)=>`${x(i)},${y(v)}`).join(' ')}"/>`:'';
  const bars=trendValues.map((v,i)=>`<g class="trend-column" data-trend-index="${i}" role="button" tabindex="-1" aria-pressed="false" aria-label="${trendDate(i)}，支出${esc(money(v))}"><rect class="trend-hit" x="${left+i*slot}" y="${top}" width="${slot}" height="${chartH}"/><rect class="trend-band" x="${x(i)-barWidth/2-3}" y="${top}" width="${barWidth+6}" height="${chartH}" rx="6"/><rect class="bar" x="${x(i)-barWidth/2}" y="${y(v)}" width="${barWidth}" height="${chartH*v/ceiling}" rx="${Math.min(5,barWidth/2)}"/></g>`).join('');
  const ticks=state.period==='week'||trendValues.length<=7?trendValues.map((_,i)=>i):[...new Set([0,5,10,15,20,25,trendValues.length-1])].filter(i=>i<trendValues.length);
  const labels=ticks.map(i=>`<text x="${x(i)}" y="${height-6}" text-anchor="middle">${state.period==='week'?'第'+(i+1)+'周':String(i+1).padStart(2,'0')}</text>`).join('');
  $('#trend-chart').innerHTML=`<svg viewBox="0 0 ${width} ${height}" role="group" aria-label="${state.month} · ${state.period==='week'?'每周':'每日'}支出，合计${esc(money(data.expense))}；方向键选择日期。">${guides}${line}${bars}${labels}</svg>`;
  $('#trend-compare').hidden=!trendPrior.length;
  $('#trend-compare').setAttribute('aria-pressed',String(Boolean(comparing)));
  $('#trend-unit').textContent='单位：'+currencyLabel(state.currency);
  $('#trend-caption').textContent=`日均 ${money(Math.round(data.expense/data.monthDays))} · ${data.expenseRows.length} 笔消费`;
  trendDisplayed=-1;
  selectTrend(trendSelected);
}
function renderCategories(data){
  $('#category-count').textContent=data.groups.length+' 个分类';
  if(!data.expense){$('#category-chart').innerHTML='<div class="empty-state">本月没有纳入统计的普通支出</div>';return;}
  const shown=data.groups.slice(0,5), rest=data.groups.slice(5).reduce((s,g)=>s+g.value,0);
  if(rest)shown.push({id:null,name:'其余分类',value:rest});
  let offset=0;const circumference=2*Math.PI*52;
  const circles=shown.map((g,i)=>{const f=g.value/data.expense;const svg=`<circle cx="66" cy="66" r="52" fill="none" stroke="${colors[i]}" stroke-width="12" stroke-dasharray="${Math.max(0,f*circumference-2)} ${circumference}" stroke-dashoffset="${-offset*circumference}"/>`;offset+=f;return svg;}).join('');
  $('#category-chart').innerHTML=`<div class="donut-layout"><div class="donut"><svg viewBox="0 0 132 132" role="img" aria-label="普通支出分类占比">${circles}</svg><div class="donut-center"><span>普通支出</span><strong>${esc(money(data.expense))}</strong><small>${esc(currencyLabel(state.currency))}</small></div></div><div class="category-list">${shown.map((g,i)=>`<button class="category-row" style="--row-color:${colors[i]}" ${g.id===null?'data-navigate="analysis"':`data-category="${esc(g.id)}"`}><i class="color-dot"></i><span>${esc(g.name)}</span><span class="category-percent">${(g.value/data.expense*100).toFixed(1)}%</span><span class="category-amount">${esc(money(g.value))}</span></button>`).join('')}</div></div>`;
}
function renderInsight(data,previous){
  const top=data.groups[0], prior=top&&previous.groups.find(g=>g.id===top.id);
  $('#insight').innerHTML=`<div class="insight-body"><div class="insight-copy"><strong>${top?'最大普通支出分类：'+esc(top.name):'本月没有普通支出'}</strong><p>${top?esc(money(top.value))+' · '+(top.value/data.expense*100).toFixed(1)+'%':''}${prior?'；上月'+(data.partial?'同期':'')+' '+esc(money(prior.value)):''}</p>${top?`<button class="text-button" data-category="${esc(top.id)}">查看相关流水 ↗</button>`:''}</div></div>`;
}
function renderAccounts(){
  const selected=D.accounts.filter(a=>a.status===1&&!a.hidden&&!a.archived&&currencyKey(a.currency)===state.currency);
  const raw=a=>a.rawPrice===null?'缺失':a.rawPrice;
  $('#account-preview').innerHTML=selected.length?'<div class="account-items">'+selected.slice(0,3).map(a=>`<div class="account-item"><div class="account-name">${esc(a.title)}</div><div class="account-money">${esc(raw(a))}</div><small>库内原值 · ${esc(currencyLabel(state.currency))}</small></div>`).join('')+'</div>':'<div class="empty-state">此币种没有可见活动账户</div>';
  $('#account-grid').innerHTML=selected.map(a=>`<article class="panel asset-card"><div class="account-name">${esc(a.title)}</div><div class="account-money">${esc(raw(a))}</div><small>${esc(currencyLabel(state.currency))} · 库内原值，未核实余额</small><p class="account-scope">账户范围：${esc(a.preferBookKey?a.preferBookKey.split(',').map(bookName).join('、'):'未限定账本')}</p></article>`).join('')||'<div class="empty-state">此币种没有可见活动账户</div>';
}
function typeName(r){return ({0:'支出',1:'收入',3:'转账'})[r.type]||'类型 '+r.type;}
function rowAmount(r){return `${r.amount??'金额缺失'} ${r.currency||'未知币种'}`;}
function rowStatus(r){return r.excludedReasons.length?r.excludedReasons.join(' / '):'纳入普通收支';}
function recordsHtml(items){
  if(!items.length)return '<div class="empty-state">没有符合当前条件的流水</div>';
  const table=`<table class="transaction-table"><thead><tr><th>日期</th><th>分类 / 统计</th><th>账户</th><th class="amount-cell">原始金额</th><th>备注</th></tr></thead><tbody>${items.map(r=>`<tr data-record="${esc(r.id)}" tabindex="0" role="button" aria-label="查看${esc(r.date+' '+typeName(r)+' '+rowAmount(r))}详情"><td>${esc(r.date)}</td><td class="category-cell">${esc(typeName(r)+' · '+r.category)}<small class="row-status">${esc(rowStatus(r))}</small></td><td>${esc(r.account)}</td><td class="amount-cell ${r.type===1?'income':''}">${esc(rowAmount(r))}</td><td class="note-cell">${esc(r.note)}</td></tr>`).join('')}</tbody></table>`;
  const cards=`<div class="record-list">${items.map(r=>`<button class="record-button" data-record="${esc(r.id)}"><span class="record-copy"><strong>${esc(typeName(r)+' · '+r.category)}</strong><small>${esc(r.date+' · '+r.account)}</small><small>${esc(r.note||rowStatus(r))}</small><small>${esc(rowStatus(r))}</small></span><span class="record-value ${r.type===1?'income':''}">${esc(rowAmount(r))}</span></button>`).join('')}</div>`;
  return table+cards;
}
function renderRecords(data){
  $('#recent-count').textContent='本月 '+data.rows.length+' 笔';$('#recent-records').innerHTML=recordsHtml(data.rows.slice(0,3));
  const filtered=data.rows.filter(r=>(state.category===null||(r.categoryId??'')===state.category)&&(!state.onlyExcluded||r.excludedReasons.length)&&(!state.search||[r.note,r.category,r.account,r.date,rowStatus(r)].some(v=>v.toLowerCase().includes(state.search.toLowerCase()))));
  $('#record-summary').textContent=`${state.month} · ${currencyLabel(state.currency)} · ${filtered.length} 笔${state.onlyExcluded?' · 仅未计入统计':''}`;
  $('#all-records').innerHTML=recordsHtml(filtered.slice(0,state.limit));$('#load-more').hidden=filtered.length<=state.limit;$('#clear-filter').hidden=state.category===null&&!state.onlyExcluded;
}
function renderAnalysis(data){
  const largest=[...data.expenseRows].sort((a,b)=>b.minor-a.minor)[0];
  $('#analysis-cards').innerHTML=(largest?`<article class="panel analysis-card"><div><h3>最高单笔普通支出</h3><p>${esc(largest.date+' · '+largest.category)}</p><button class="text-button" data-record="${esc(largest.id)}">查看详情 ↗</button></div><strong>${esc(money(largest.minor))}</strong></article>`:'')+data.groups.map(g=>`<article class="panel analysis-card"><div><h3>${esc(g.name)}</h3><p>${(g.value/data.expense*100).toFixed(1)}% 的普通支出</p><button class="text-button" data-category="${esc(g.id)}">查看相关流水 ↗</button></div><strong>${esc(money(g.value))}</strong></article>`).join('')+(data.groups.length?'':'<div class="empty-state">没有纳入统计的普通支出</div>');
}
function render(){
  const data=dataset(),previous=dataset(previousMonth());
  renderNavigation();renderKpis(data,previous);renderTrend(data,previous);renderCategories(data);renderInsight(data,previous);renderAccounts();renderRecords(data);renderAnalysis(data);
  for(const id of Object.keys(navLabels))$('#'+id).hidden=id!==state.view;
  $('#page-title').textContent=headings[state.view];$('#page-subtitle').textContent=`${state.month} · ${bookName(state.book)} · ${currencyLabel(state.currency)}${data.partial?' · 截至快照日期':''}`;
  $('#scope-count').textContent=`本月 ${data.rows.length} 笔中，${data.ordinary.length} 笔纳入普通收支，${data.rows.length-data.ordinary.length} 笔单列。`;
  $('#excluded-link').hidden=data.ordinary.length===data.rows.length;
  animateChart();
}
function navigate(view){state.view=view;state.limit=20;render();window.scrollTo({top:0,behavior:'instant'});}
function openRecord(id){
  const r=rows.find(row=>row.id===id);if(!r)return;
  const fields=[['日期（上海时区）',r.date],['原始金额',r.amount],['类型 / 状态',r.type+' / '+r.status],['账本',bookName(r.bookKey)],['分类',r.category],['账户',r.account],['统计处理',rowStatus(r)],['备注',r.note],['记录 ID',r.id]];
  $('#record-detail').innerHTML=`<div class="detail-amount">${esc(rowAmount(r))}</div>`+fields.map(([k,v])=>`<div class="detail-row"><span>${esc(k)}</span><span>${esc(v)}</span></div>`).join('')+`<details><summary>原始字段与业务上下文</summary><pre>${esc(JSON.stringify(D.records.find(x=>x.id===id),null,2))}</pre></details>`;
  $('#record-dialog').showModal();
}
function closeRecord(){$('#record-dialog').close();}
function animateChart(){if(matchMedia('(prefers-reduced-motion: reduce)').matches)return;document.querySelectorAll('#trend-chart .bar').forEach((el,i)=>el.animate([{transform:'scaleY(.05)',opacity:.4},{transform:'scaleY(1)',opacity:1}],{duration:320,delay:i*4,easing:'ease-out'}));}
function options(id,items,value){const select=$('#'+id);select.replaceChildren(...items.map(([v,t])=>new Option(t,v)));select.value=value;}
options('book',bookIds.map(id=>[id,bookName(id)+(books.get(id)?.archived?'（归档）':'')+(id&&id!=='__null_book__'?' · '+String(id).slice(0,6):'')]),state.book);
if(!bookIds.length)options('book',[['','无账本']],'');
options('month',[...D.months].reverse().map(m=>[m,m]),state.month);
options('currency',currencies.map(c=>[c,currencyLabel(c)]),state.currency);
$('.sidebar-bottom').innerHTML='本机快照<div>iCloud 新鲜度未知</div>';$('.demo-badge').textContent='真实账本快照';
$('#refresh').setAttribute('aria-label',hosted?'刷新数据':'打开可刷新页面');$('#refresh').title=hosted?'刷新数据':'打开可刷新页面';
$('#data-updated').textContent='快照 '+new Date(D.meta.capturedAt).toLocaleString('zh-CN',{timeZone:'Asia/Shanghai',hour12:false});$('.data-status > span:last-child').textContent='iCloud 新鲜度未知';
$('.section-intro').textContent='当前币种的全部可见活动账户；不受月份、账本筛选限制。';
$('.note-strip').textContent='金额为账户 price 字段原文，可能是初始值或缓存值；尚未核实为 App 当前余额，不汇总总资产。';
$('.account-panel h2').textContent='账户原值';$('.dialog-note').textContent='本机只读快照。原始字段用于核对，不修改记录。';
$('.page-footer').innerHTML='<span>只读本机快照 · Asia/Shanghai</span><span>原币种统计 · 特殊记录单列</span>';
$('.trend-panel .panel-heading p').textContent='普通支出 · 按记账日期';$('.category-panel .panel-heading p').textContent='普通支出 · 点击查看流水';
$('.toolbar').insertAdjacentHTML('afterend',`<div class="scope-note"><span id="scope-count"></span> <button class="text-button" id="excluded-link">查看单列记录 ↗</button><details><summary>统计口径与快照范围</summary><p>${esc(D.range.from)} 至 ${esc(D.range.toExclusive)}（结束日不含），共 ${D.total} 笔 status=0/1 记录。${D.meta.sourceChangedAfterCapture?'读取后源库已变化；此页保留捕获时的旧快照。':''}</p><p>仅按原币种累计普通收入与支出。转账、不计收支、报销、退款、优惠、手续费、分期、组合、资产调整及异常金额不计入，原记录仍可查。没有套用汇率，也不代表 iCost 报表的最终净额。noBudget 仅影响预算，不影响此处收支。</p><p>本月尚未结束时，环比仅比较上月相同天数。更早月份比较完整月。刷新仅重新读取 Mac 本机快照，不触发 iCloud 同步，也不能确认手机数据是否最新。</p></details></div>`);
$('#excluded-link').addEventListener('click',()=>{state.onlyExcluded=true;state.category=null;state.search='';$('#search').value='';navigate('records');});
$('.toolbar').insertAdjacentHTML('afterend','<div id="refresh-status" class="refresh-status" role="status" hidden></div>');
function refreshStatus(message,error=false){const el=$('#refresh-status');el.hidden=false;el.textContent=message;el.classList.toggle('error',error);}
if(hosted&&history.state?.refreshed){
  refreshStatus('已读取最新本机快照');history.replaceState({...history.state,refreshed:false},'');
}
$('#refresh').addEventListener('click',async()=>{
  if(!hosted){location.assign('http://127.0.0.1:51241/');return;}
  const button=$('#refresh');if(button.disabled)return;
  button.disabled=true;button.classList.add('refreshing');button.setAttribute('aria-busy','true');refreshStatus('正在读取最新快照…');
  try{
    const response=await fetch('/refresh',{method:'POST',headers:{'X-Icost-Refresh':'1'},cache:'no-store',signal:AbortSignal.timeout(90000)});
    const result=await response.json();
    if(!response.ok)throw new Error(result.error||'读取未完成，已保留原快照。');
    history.replaceState({finance:{...state},scrollY,refreshed:true},'');
    location.reload();
  }catch(error){
    refreshStatus(error.name==='TimeoutError'?'读取超时，当前仍显示原快照。稍后可重试。':error instanceof TypeError?'本机读取接口未连接。请双击“iCost 财务”重新打开；当前快照已保留。':error.message,true);
  }finally{button.disabled=false;button.classList.remove('refreshing');button.removeAttribute('aria-busy');}
});
document.addEventListener('click',e=>{
  const nav=e.target.closest('[data-navigate]');if(nav){state.category=null;state.onlyExcluded=false;state.search='';$('#search').value='';navigate(nav.dataset.navigate);return;}
  const cat=e.target.closest('[data-category]');if(cat){state.category=cat.dataset.category;state.onlyExcluded=false;state.search='';$('#search').value='';navigate('records');return;}
  const row=e.target.closest('[data-record]');if(row){openRecord(row.dataset.record);return;}
  const period=e.target.closest('[data-period]');if(period){state.period=period.dataset.period;document.querySelectorAll('[data-period]').forEach(el=>el.setAttribute('aria-pressed',String(el===period)));renderTrend(dataset(),dataset(previousMonth()));animateChart();}
});
document.addEventListener('keydown',e=>{if(['Enter',' '].includes(e.key)&&e.target.matches('tr[data-record]')){e.preventDefault();openRecord(e.target.dataset.record);}});
for(const key of ['book','month','currency'])$('#'+key).addEventListener('change',e=>{state[key]=e.target.value;state.category=null;state.onlyExcluded=false;state.limit=20;state.search='';$('#search').value='';render();});
$('#search').addEventListener('input',e=>{state.search=e.target.value;state.limit=20;renderRecords(dataset());});
$('#clear-filter').addEventListener('click',()=>{state.category=null;state.onlyExcluded=false;renderRecords(dataset());});
$('#load-more').addEventListener('click',()=>{state.limit+=20;renderRecords(dataset());});
$('#close-dialog').addEventListener('click',closeRecord);
$('#record-dialog').addEventListener('click',e=>{if(e.target===$('#record-dialog')){const r=e.target.getBoundingClientRect();if(e.clientX<r.left||e.clientX>r.right||e.clientY<r.top||e.clientY>r.bottom)closeRecord();}});
matchMedia('(max-width:600px)').addEventListener('change',()=>renderTrend(dataset(),dataset(previousMonth())));
function upgradeFilters() {
  let current=null;
  function close(restore=false) {
    if(!current)return;
    const {trigger,menu}=current;menu.hidden=true;trigger.setAttribute('aria-expanded','false');current=null;
    if(restore)trigger.focus();
  }
  for(const select of document.querySelectorAll('.select-wrap select')) {
    const wrapper=select.parentElement,trigger=document.createElement('button'),menu=document.createElement('div');
    wrapper.classList.add('native-upgraded');
    trigger.type='button';trigger.className='filter-trigger';trigger.id=select.id+'-trigger';
    trigger.setAttribute('aria-haspopup','listbox');trigger.setAttribute('aria-expanded','false');trigger.setAttribute('aria-controls',select.id+'-options');
    menu.id=select.id+'-options';menu.className='filter-options';menu.hidden=true;menu.setAttribute('role','listbox');menu.setAttribute('aria-label',select.getAttribute('aria-label'));
    menu.innerHTML=[...select.options].map(o=>`<button type="button" class="filter-option" role="option" data-value="${esc(o.value)}" tabindex="-1"><span>${esc(o.textContent)}</span><span class="filter-check" aria-hidden="true"></span></button>`).join('');
    wrapper.append(trigger,menu);
    function sync() {
      trigger.innerHTML=`<span>${esc(select.selectedOptions[0].textContent)}</span><svg viewBox="0 0 12 12" fill="none" stroke="currentColor"><path d="m3 4 3 3 3-3"/></svg>`;
      trigger.setAttribute('aria-label',`${select.getAttribute('aria-label')}：${esc(select.selectedOptions[0].textContent)}`);
      menu.querySelectorAll('button').forEach(b=>{const selected=b.dataset.value===select.value;b.setAttribute('aria-selected',String(selected));b.lastElementChild.textContent=selected?'✓':'';});
    }
    function open() {close();current={trigger,menu};menu.hidden=false;menu.classList.remove('is-opening');void menu.offsetWidth;menu.classList.add('is-opening');trigger.setAttribute('aria-expanded','true');menu.querySelector('[aria-selected="true"]').focus();}
    trigger.addEventListener('click',()=>current?.trigger===trigger?close(true):open());
    trigger.addEventListener('keydown',e=>{if(['ArrowDown','ArrowUp'].includes(e.key)){e.preventDefault();open();}});
    menu.addEventListener('click',e=>{const option=e.target.closest('.filter-option');if(!option)return;select.value=option.dataset.value;select.dispatchEvent(new Event('change',{bubbles:true}));close(true);});
    menu.addEventListener('keydown',e=>{
      const options=[...menu.querySelectorAll('button')],index=options.indexOf(document.activeElement);
      if(['ArrowDown','ArrowUp','Home','End'].includes(e.key)){e.preventDefault();const next=e.key==='Home'?0:e.key==='End'?options.length-1:(index+(e.key==='ArrowDown'?1:-1)+options.length)%options.length;options[next].focus();}
      if(e.key==='Escape'){e.preventDefault();e.stopPropagation();close(true);}
      if(e.key==='Tab')close();
    });
    select.addEventListener('change',sync);sync();
  }
  document.addEventListener('click',e=>{if(current&&!current.trigger.parentElement.contains(e.target))close();});
  document.addEventListener('focusin',e=>{if(current&&!current.trigger.parentElement.contains(e.target))close();});
}
const chart=$('#trend-chart');
chart.addEventListener('pointermove',event=>{if(event.pointerType==='touch')return;const column=event.target.closest('[data-trend-index]');if(column)selectTrend(Number(column.dataset.trendIndex));});
chart.addEventListener('pointerleave',()=>selectTrend(trendSelected));
chart.addEventListener('click',event=>{const column=event.target.closest('[data-trend-index]');if(column)selectTrend(Number(column.dataset.trendIndex),true);});
chart.addEventListener('focusin',event=>{const column=event.target.closest('[data-trend-index]');if(column)selectTrend(Number(column.dataset.trendIndex),true);});
chart.addEventListener('keydown',event=>{
  const column=event.target.closest('[data-trend-index]');if(!column)return;
  const index=Number(column.dataset.trendIndex);
  const next=event.key==='ArrowRight'?Math.min(index+1,trendValues.length-1):event.key==='ArrowLeft'?Math.max(index-1,0):event.key==='Home'?0:event.key==='End'?trendValues.length-1:['Enter',' '].includes(event.key)?index:null;
  if(next===null)return;event.preventDefault();selectTrend(next,true);chart.querySelector(`[data-trend-index="${next}"]`).focus({preventScroll:true});
});
$('#trend-compare').addEventListener('click',()=>{state.compare=!state.compare;renderTrend(dataset(state.month),dataset(previousMonth()));animateChart();});

upgradeFilters();
$('#search').value=state.search;
document.querySelectorAll('[data-period]').forEach(el=>el.setAttribute('aria-pressed',String(el.dataset.period===state.period)));
render();
if(restored&&Number.isFinite(history.state?.scrollY))requestAnimationFrame(()=>window.scrollTo(0,history.state.scrollY));
