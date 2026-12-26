'use strict';

// All values are synthetic, in integer cents. No fetch, storage, CLI or database access.
const $ = (selector) => document.querySelector(selector);
const colors = ['#e9ba7a', '#8bcbb5', '#849fc9', '#af9cc4', '#687782'];
const categoryNames = ['餐饮', '购物', '出行', '居住', '其他'];
const categoryIcons = ['◒', '▧', '↗', '⌂', '⋯'];
const icons = {
  overview: '<rect x="3" y="3" width="7" height="7" rx="1.5"/><rect x="14" y="3" width="7" height="7" rx="1.5"/><rect x="3" y="14" width="7" height="7" rx="1.5"/><rect x="14" y="14" width="7" height="7" rx="1.5"/>',
  records: '<rect x="5" y="3" width="14" height="18" rx="2"/><path d="M9 8h6M9 12h6M9 16h4"/>',
  accounts: '<path d="M3 7h18v13H3zM3 7l14-4v4"/><path d="M15 11h6v5h-6z"/><path d="M17 13.5h.1"/>',
  analysis: '<path d="M4 20V12M10 20V5M16 20V9M22 20V2"/>'
};
const navLabels = { overview: '总览', records: '流水', accounts: '账户', analysis: '分析' };
const headings = { overview: '财务总览', records: '流水', accounts: '账户', analysis: '支出分析' };
const state = { book: 'daily', month: '10', currency: 'CNY', view: 'overview', period: 'day', compare: false, category: null, search: '', limit: 20 };

function money(cents, signed = false) {
  const prefix = state.currency === 'CNY' ? '¥' : '$';
  return (cents < 0 ? '−' : signed ? '+' : '') + prefix + (Math.abs(cents) / 100).toLocaleString('en-US', {minimumFractionDigits: 2, maximumFractionDigits: 2});
}
function compactMoney(cents) {
  return (state.currency === 'CNY' ? '¥' : '$') + (cents / 100).toLocaleString('en-US', {maximumFractionDigits: 0});
}
function percentChange(current, previous) { return previous ? ((current - previous) / previous * 100) : 0; }
function percentage(value) { return Math.abs(value).toFixed(1) + '%'; }
function allocate(total, count, seed) {
  const weights = Array.from({length: count}, (_, i) => 3 + ((i * 7 + seed * 3) % 11));
  const divisor = weights.reduce((a, b) => a + b, 0);
  const amounts = weights.map(w => Math.floor(total * w / divisor));
  amounts[amounts.length - 1] += total - amounts.reduce((a, b) => a + b, 0);
  return amounts;
}
function dataset(month, book = state.book, currency = state.currency) {
  const isOctober = month === '10';
  let totals = isOctober ? [113400, 81000, 48600, 48600, 32400] : [101250, 117700, 62400, 55000, 30650];
  let income = isOctober ? 860000 : 800000;
  if (book === 'travel') { totals = isOctober ? [45600, 15800, 78400, 96000, 6300] : [22000, 8800, 42300, 58000, 3100]; income = 0; }
  // Independent USD example, not a converted version of CNY records.
  if (currency === 'USD') { totals = isOctober ? [12800, 6500, 3200, 18000, 1400] : [11300, 7800, 4200, 18000, 2100]; income = isOctober ? 180000 : 170000; if (book === 'travel') { totals = totals.map(v => Math.floor(v / 2)); income = 0; } }
  const counts = book === 'daily' ? [18, 6, 12, 2, 5] : [8, 3, 6, 3, 2];
  const monthDays = isOctober ? 31 : 30;
  const rows = [];
  const notes = ['日常用餐', '生活好物', '城市出行', '居住支出', '生活杂项'];
  totals.forEach((total, category) => allocate(total, counts[category], category + Number(month)).forEach((cents, i) => {
    const day = 1 + ((i * 11 + category * 7 + 2) % monthDays);
    rows.push({id: `demo-${book}-${currency}-${month}-${category}-${i}`, date: `2026-${month.padStart(2,'0')}-${String(day).padStart(2, '0')}`, day, category: categoryNames[category], categoryIndex: category, amount: -cents, account: category === 3 ? '储蓄账户' : '日常零钱', note: notes[category], icon: categoryIcons[category]});
  }));
  if (income) rows.push({id: `demo-${book}-${currency}-${month}-income`, date: `2026-${month.padStart(2,'0')}-10`, day: 10, category: '收入', categoryIndex: -1, amount: income, account: '储蓄账户', note: '月度收入', icon: '↙'});
  rows.sort((a,b) => b.date.localeCompare(a.date) || a.id.localeCompare(b.id));
  const daily = Array.from({length: monthDays}, (_, i) => rows.filter(r => r.day === i + 1 && r.amount < 0).reduce((sum, r) => sum - r.amount, 0));
  return { rows, totals, income, expense: totals.reduce((a,b) => a+b, 0), daily, monthDays };
}
function accountData() {
  return state.currency === 'CNY' ? [{name:'日常零钱',balance:248000,kind:'日常消费',icon:'◈'}, {name:'储蓄账户',balance:1820000,kind:'储蓄与备用金',icon:'▤'}, {name:'信用账户',balance:-64000,kind:'待偿还余额',icon:'▭'}] : [{name:'日常零钱',balance:32000,kind:'日常消费',icon:'◈'}, {name:'储蓄账户',balance:480000,kind:'储蓄与备用金',icon:'▤'}, {name:'信用账户',balance:-12600,kind:'待偿还余额',icon:'▭'}];
}
function renderNavigation() {
  const html = Object.entries(navLabels).map(([view,label]) => `<button class="nav-button ${state.view === view ? 'active' : ''}" data-navigate="${view}" aria-label="${label}" aria-current="${state.view === view ? 'page' : 'false'}"><svg viewBox="0 0 24 24" aria-hidden="true">${icons[view]}</svg><span class="nav-label">${label}</span></button>`).join('');
  $('.desktop-nav').innerHTML = html;
  $('.mobile-nav').innerHTML = html;
}
function renderKpis(data, previous) {
  const series = [{label:'本月收入',value:data.income,previous:previous.income,kind:'income',symbol:'↙',color:'var(--green)',path:'0,25 10,21 20,23 30,12 40,14 50,9 60,11 70,4 80,5'}, {label:'本月支出',value:data.expense,previous:previous.expense,kind:'spending',symbol:'↗',color:'var(--accent)',path:'0,8 10,12 20,9 30,16 40,12 50,22 60,17 70,24 80,22'}, {label:'收支结余',value:data.income-data.expense,previous:previous.income-previous.expense,kind:'balance',symbol:'≈',color:'var(--blue)',path:'0,27 10,21 20,24 30,17 40,18 50,14 60,14 70,7 80,3'}];
  $('#kpis').innerHTML = series.map(item => {
    const delta = percentChange(item.value,item.previous);
    const comparable = state.month === '10' && item.previous > 0;
    return `<article class="kpi ${item.kind}"><div class="kpi-top">${item.label}<span class="kpi-symbol" aria-hidden="true">${item.symbol}</span></div><div class="kpi-amount" data-cents="${item.value}">${money(item.value).replace(/([¥$])/, '<span class="money-symbol">$1</span>')}</div><div class="kpi-foot">${comparable ? `<span class="delta ${item.kind === 'spending' && delta > 0 ? 'bad' : ''}">${delta >= 0 ? '↗' : '↘'} ${percentage(delta)}</span><span class="comparison-label">较上月</span>` : '<span>暂无可比上月数据</span>'}</div><svg class="sparkline" viewBox="0 0 84 34" aria-hidden="true"><polyline points="${item.path}" fill="none" stroke="${item.color}" stroke-width="1.4"/></svg></article>`;
  }).join('');
}
function groupWeekly(values) { const chunks = []; for(let i=0; i<values.length; i+=7) chunks.push(values.slice(i,i+7).reduce((a,b)=>a+b,0)); return chunks; }
let trendKey='',trendSelected=0,trendDisplayed=-1,trendPeak=0,trendValues=[],trendPrior=[],trendDays=31;
function trendDate(index) {
  return state.period==='week'?`${state.month}月${index*7+1}–${Math.min(index*7+7,trendDays)}日 · 第${index+1}周`:`${state.month}月${index+1}日`;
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
  trendPrior=state.month==='10'?(state.period==='week'?groupWeekly(previous.daily):previous.daily):[];
  trendDays=data.monthDays;
  trendPeak=trendValues.indexOf(Math.max(...trendValues));
  const key=[state.book,state.currency,state.month,state.period].join('-');
  if(key!==trendKey){trendKey=key;trendSelected=trendPeak;}
  const comparing=state.compare&&trendPrior.length>0;
  const max=Math.max(...trendValues,...(comparing?trendPrior:[]),100);
  const magnitude=10**Math.floor(Math.log10(max/3));
  const step=[1,2,2.5,5,10].map(n=>n*magnitude).find(n=>n>=max/3),ceiling=step*3;
  const slot=chartW/trendValues.length,barWidth=Math.min(state.period==='week'?(mobile?32:48):14,slot*.58);
  const x=i=>left+(i+.5)*slot,y=v=>top+chartH*(1-v/ceiling);
  const guides=Array.from({length:4},(_,i)=>{const v=ceiling*i/3;return `<line class="trend-guide" x1="${left}" y1="${y(v)}" x2="${width-8}" y2="${y(v)}"/><text x="${left-6}" y="${y(v)+3}" text-anchor="end">${(v/100).toLocaleString('en-US',{maximumFractionDigits:2})}</text>`;}).join('');
  const line=comparing?`<polyline class="trend-prior" points="${trendPrior.map((v,i)=>`${x(i)},${y(v)}`).join(' ')}"/>`:'';
  const bars=trendValues.map((v,i)=>`<g class="trend-column" data-trend-index="${i}" role="button" tabindex="-1" aria-pressed="false" aria-label="${trendDate(i)}，支出${money(v)}"><rect class="trend-hit" x="${left+i*slot}" y="${top}" width="${slot}" height="${chartH}"/><rect class="trend-band" x="${x(i)-barWidth/2-3}" y="${top}" width="${barWidth+6}" height="${chartH}" rx="6"/><rect class="bar" x="${x(i)-barWidth/2}" y="${y(v)}" width="${barWidth}" height="${chartH*v/ceiling}" rx="${Math.min(5,barWidth/2)}"/></g>`).join('');
  const ticks=state.period==='week'?trendValues.map((_,i)=>i):[0,5,10,15,20,25,trendValues.length-1];
  const labels=ticks.map(i=>`<text x="${x(i)}" y="${height-6}" text-anchor="middle">${state.period==='week'?'第'+(i+1)+'周':String(i+1).padStart(2,'0')}</text>`).join('');
  $('#trend-chart').innerHTML=`<svg viewBox="0 0 ${width} ${height}" role="group" aria-label="${state.month}月${state.period==='week'?'每周':'每日'}支出，合计${money(data.expense)}；方向键选择日期。">${guides}${line}${bars}${labels}</svg>`;
  $('#trend-compare').hidden=!trendPrior.length;
  $('#trend-compare').setAttribute('aria-pressed',String(Boolean(comparing)));
  $('#trend-unit').textContent=state.currency==='CNY'?'单位：元':'单位：美元';
  $('#trend-caption').textContent=`日均 ${money(Math.round(data.expense/data.monthDays))} · ${data.rows.filter(r=>r.amount<0).length} 笔消费`;
  trendDisplayed=-1;
  selectTrend(trendSelected);
}
function renderCategories(data) {
  let offset=0;
  const circumference=2*Math.PI*52;
  const segments=data.totals.map((value,i)=>{const fraction=value/data.expense;const arc=`<circle cx="66" cy="66" r="52" fill="none" stroke="${colors[i]}" stroke-width="12" stroke-dasharray="${Math.max(0,fraction*circumference-3)} ${circumference}" stroke-dashoffset="${-offset*circumference}"/>`;offset+=fraction;return arc;}).join('');
  $('#category-count').textContent='5 个分类';
  $('#category-chart').innerHTML=`<div class="donut-layout"><div class="donut"><svg viewBox="0 0 132 132" role="img" aria-label="支出分类占比环形图">${segments}</svg><div class="donut-center"><span>本月支出</span><strong>${compactMoney(data.expense)}</strong><small>${state.currency}</small></div></div><div class="category-list">${data.totals.map((value,i)=>`<button class="category-row" style="--row-color:${colors[i]}" data-category="${categoryNames[i]}" aria-label="查看${categoryNames[i]}流水，占比${Math.round(value/data.expense*100)}%"><i class="color-dot"></i><span>${categoryNames[i]}</span><span class="category-percent">${Math.round(value/data.expense*100)}%</span><span class="category-amount">${compactMoney(value)}</span></button>`).join('')}</div></div><div class="category-summary"><span>最大支出分类</span><strong>${categoryNames[data.totals.indexOf(Math.max(...data.totals))]}</strong></div>`;
}
function renderInsight(data,previous) {
  const increase=percentChange(data.totals[0],previous.totals[0]);
  $('#insight').innerHTML=state.month==='10'?`<div class="insight-body"><div class="insight-figure">${increase>=0?'+':'−'}${percentage(increase)}</div><div class="insight-copy"><strong>餐饮支出比上个月${increase>=0?'增加':'减少'}了</strong><p>从 ${compactMoney(previous.totals[0])} 到 ${compactMoney(data.totals[0])}。</p><button class="text-button" data-category="餐饮">查看 ${data.rows.filter(r=>r.category==='餐饮').length} 笔相关流水 ↗</button></div></div>`:'<div class="insight-body"><div class="insight-copy"><strong>暂无上月数据</strong><p>演示数据尚未提供 8 月记录，暂不展示环比。</p><button class="text-button" data-navigate="records">查看本月流水 ↗</button></div></div>';
}
function renderAccounts() {
  const accounts=accountData();
  $('#account-preview').innerHTML='<div class="account-items">'+accounts.map(a=>`<div class="account-item"><div class="account-name"><span class="account-dot">${a.icon}</span>${a.name}</div><div class="account-money">${money(a.balance)}</div></div>`).join('')+'</div>';
  $('#account-grid').innerHTML=accounts.map(a=>`<article class="panel asset-card"><div class="account-name"><span class="account-dot">${a.icon}</span>${a.name}</div><div class="account-money">${money(a.balance)}</div><small>${state.currency} · ${a.kind} · 演示余额</small></article>`).join('');
}
function recordsHtml(rows) {
  if(!rows.length) return '<div class="empty-state">没有找到符合条件的流水<br><small>试试其他关键词或清除分类筛选</small></div>';
  const table=`<table class="transaction-table"><thead><tr><th>日期</th><th>分类</th><th>账户</th><th class="amount-cell">金额</th><th>备注</th></tr></thead><tbody>${rows.map(r=>`<tr data-record="${r.id}" tabindex="0" role="button" aria-label="${r.date} ${r.category} ${money(r.amount,true)}，查看详情"><td>${r.date.slice(5).replace('-',' / ')}</td><td class="category-cell"><span class="row-icon">${r.icon}</span>${r.category}</td><td>${r.account}</td><td class="amount-cell ${r.amount>0?'income':''}">${money(r.amount,true)}</td><td class="note-cell">${r.note}</td></tr>`).join('')}</tbody></table>`;
  const cards=`<div class="record-list">${rows.map(r=>`<button class="record-button" data-record="${r.id}"><span class="record-icon">${r.icon}</span><span class="record-copy"><strong>${r.category} · ${r.note}</strong><small>${r.date.slice(5).replace('-','/')} · ${r.account}</small></span><span class="record-value ${r.amount>0?'income':''}">${money(r.amount,true)}</span></button>`).join('')}</div>`;
  return table+cards;
}
function renderRecords(data) {
  $('#recent-count').textContent='本月 '+data.rows.length+' 笔';
  $('#recent-records').innerHTML=recordsHtml(data.rows.slice(0,3));
  const rows=data.rows.filter(r=>(!state.category || r.category===state.category) && (!state.search || [r.note,r.category,r.account,r.date].some(v=>v.toLowerCase().includes(state.search.toLowerCase()))));
  $('#record-summary').textContent=`${state.month} 月 · ${state.currency} · ${state.category?state.category+' · ':''}共 ${rows.length} 笔`;
  $('#all-records').innerHTML=recordsHtml(rows.slice(0,state.limit));
  $('#clear-filter').hidden=!state.category;
  $('#load-more').hidden=rows.length<=state.limit;
}
function renderAnalysis(data, previous) {
  const maxCategory=data.totals.indexOf(Math.max(...data.totals));
  const largest=data.rows.filter(r=>r.amount<0).sort((a,b)=>a.amount-b.amount)[0];
  $('#analysis-cards').innerHTML=`<article class="panel analysis-card"><div><h3>支出最多的分类：${categoryNames[maxCategory]}</h3><p>本月支出 ${money(data.totals[maxCategory])}，占全部支出的 ${Math.round(data.totals[maxCategory]/data.expense*100)}%。</p><button class="text-button" data-category="${categoryNames[maxCategory]}">查看相关流水 ↗</button></div><strong>${Math.round(data.totals[maxCategory]/data.expense*100)}%</strong></article><article class="panel analysis-card"><div><h3>本月单笔最高支出</h3><p>${largest.date} · ${largest.category} · ${largest.account}</p><button class="text-button" data-record="${largest.id}">查看记录详情 ↗</button></div><strong>${money(-largest.amount)}</strong></article><article class="panel analysis-card"><div><h3>收支结余</h3><p>按本月演示收入减去支出计算。转账不计入收支，未做跨币种折算。</p></div><strong>${money(data.income-data.expense)}</strong></article>`;
}
function render() {
  const oldAmounts=[...document.querySelectorAll('.kpi-amount')].map(el=>Number(el.dataset.cents));
  const data=dataset(state.month),previous=dataset('9');
  renderKpis(data,previous);renderTrend(data,previous);renderCategories(data);renderInsight(data,previous);renderAccounts();renderRecords(data);renderAnalysis(data,previous);renderNavigation();
  for(const id of Object.keys(navLabels)) $('#'+id).hidden=id!==state.view;
  $('#page-title').textContent=headings[state.view];
  $('#page-subtitle').textContent=`2026 年 ${state.month} 月 · ${state.book==='daily'?'日常':'旅行'}账本 · ${state.currency}`;
  animateView(oldAmounts);
}
function navigate(view) { state.view=view;state.limit=20;render();window.scrollTo({top:0,behavior:'instant'}); }
function openRecord(id) {
  const row=dataset(state.month).rows.find(r=>r.id===id);if(!row)return;
  $('#record-detail').innerHTML=`<div class="detail-amount">${money(row.amount,true)}</div>${[['日期',row.date],['分类',row.category],['账户',row.account],['币种',state.currency],['备注',row.note],['数据来源','合成演示记录']].map(([label,value])=>`<div class="detail-row"><span>${label}</span><span>${value}</span></div>`).join('')}`;
  $('#record-dialog').showModal();
}
document.addEventListener('click',event=>{
  const nav=event.target.closest('[data-navigate]');if(nav){state.category=null;state.search='';$('#search').value='';navigate(nav.dataset.navigate);return;}
  const category=event.target.closest('[data-category]');if(category){state.category=category.dataset.category;state.search='';$('#search').value='';navigate('records');return;}
  const record=event.target.closest('[data-record]');if(record){openRecord(record.dataset.record);return;}
  const period=event.target.closest('[data-period]');if(period){state.period=period.dataset.period;document.querySelectorAll('[data-period]').forEach(el=>el.setAttribute('aria-pressed',String(el===period)));renderTrend(dataset(state.month),dataset('9'));animateChart();}
});
document.addEventListener('keydown',event=>{if((event.key==='Enter'||event.key===' ')&&event.target.matches('tr[data-record]')){event.preventDefault();openRecord(event.target.dataset.record);}});
for(const key of ['book','month','currency']) $('#'+key).addEventListener('change',event=>{state[key]=event.target.value;state.limit=20;render();});
$('#search').addEventListener('input',event=>{state.search=event.target.value;state.limit=20;renderRecords(dataset(state.month));reveal($('#all-records'));});
$('#clear-filter').addEventListener('click',()=>{state.category=null;renderRecords(dataset(state.month));reveal($('#all-records'));});
$('#load-more').addEventListener('click',()=>{const before=state.limit;state.limit+=20;renderRecords(dataset(state.month));for(const selector of ['#all-records tbody tr','#all-records .record-button'])document.querySelectorAll(selector).forEach((el,i)=>{if(i>=before)reveal(el);});});
$('#close-dialog').addEventListener('click',closeRecord);
$('#record-dialog').addEventListener('cancel',event=>{event.preventDefault();closeRecord();});
$('#record-dialog').addEventListener('click',event=>{if(event.target===$('#record-dialog')){const r=event.target.getBoundingClientRect();if(event.clientX<r.left||event.clientX>r.right||event.clientY<r.top||event.clientY>r.bottom)closeRecord();}});
let toastTimer;
$('#refresh').addEventListener('click',()=>{render();const button=$('#refresh');button.classList.remove('refreshing');void button.offsetWidth;button.classList.add('refreshing');$('#data-updated').textContent='演示刷新 '+new Date().toLocaleTimeString('zh-CN',{hour:'2-digit',minute:'2-digit'});$('#toast').textContent='演示数据已刷新';$('#toast').classList.add('visible');clearTimeout(toastTimer);toastTimer=setTimeout(()=>$('#toast').classList.remove('visible'),2500);});
matchMedia('(max-width:600px)').addEventListener('change',()=>renderTrend(dataset(state.month),dataset('9')));
const reducedMotion=matchMedia('(prefers-reduced-motion: reduce)');
function reveal(el,delay=0) {
  if(!el || reducedMotion.matches)return;
  el.getAnimations().forEach(a=>a.cancel());
  el.animate([{opacity:0,transform:'translateY(8px)'},{opacity:1,transform:'translateY(0)'}],{duration:300,delay,easing:'cubic-bezier(.22,1,.36,1)',fill:'backwards'});
}
function animateChart() {
  if(reducedMotion.matches)return;
  document.querySelectorAll('#trend-chart .bar').forEach((el,i)=>el.animate([{transform:'scaleY(.05)',opacity:.4},{transform:'scaleY(1)',opacity:1}],{duration:430,delay:i*7,easing:'cubic-bezier(.22,1,.36,1)',fill:'backwards'}));
}
function animateView(oldAmounts) {
  if(reducedMotion.matches)return;
  document.querySelectorAll('.page-view:not([hidden]) .panel,.page-view:not([hidden]) .kpi').forEach((el,i)=>reveal(el,Math.min(i*25,125)));
  if(state.view!=='overview')return;
  animateChart();
  document.querySelectorAll('.donut circle').forEach(el=>el.animate([{strokeDasharray:`0 ${2*Math.PI*52}`},{strokeDasharray:el.getAttribute('stroke-dasharray')}],{duration:550,easing:'cubic-bezier(.22,1,.36,1)'}));
  document.querySelectorAll('.kpi-amount').forEach((el,i)=>{
    const end=Number(el.dataset.cents),start=oldAmounts[i]??end;
    if(start===end)return;
    const began=performance.now();
    function frame(now) {
      if(!el.isConnected)return;
      const t=reducedMotion.matches?1:Math.min(1,(now-began)/420),value=Math.round(start+(end-start)*(1-(1-t)**3));
      el.innerHTML=money(value).replace(/([¥$])/,'<span class="money-symbol">$1</span>');
      if(t<1)requestAnimationFrame(frame);
    }
    requestAnimationFrame(frame);
  });
}
function closeRecord() {
  const dialog=$('#record-dialog');
  if(!dialog.open||dialog.classList.contains('closing'))return;
  if(reducedMotion.matches){dialog.close();return;}
  dialog.classList.add('closing');
  // A fixed bound also covers a motion-preference change during the transition.
  setTimeout(()=>{dialog.close();dialog.classList.remove('closing');},170);
}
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
    menu.innerHTML=[...select.options].map(o=>`<button type="button" class="filter-option" role="option" data-value="${o.value}" tabindex="-1"><span>${o.textContent}</span><span class="filter-check" aria-hidden="true"></span></button>`).join('');
    wrapper.append(trigger,menu);
    function sync() {
      trigger.innerHTML=`<span>${select.selectedOptions[0].textContent}</span><svg viewBox="0 0 12 12" fill="none" stroke="currentColor"><path d="m3 4 3 3 3-3"/></svg>`;
      trigger.setAttribute('aria-label',`${select.getAttribute('aria-label')}：${select.selectedOptions[0].textContent}`);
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
$('#trend-compare').addEventListener('click',()=>{state.compare=!state.compare;renderTrend(dataset(state.month),dataset('9'));animateChart();});
reducedMotion.addEventListener('change',()=>{if(reducedMotion.matches)document.getAnimations().forEach(a=>a.finish());});
upgradeFilters();
render();
