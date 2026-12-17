// 只保存界面偏好，资料、草稿和权限仍由各自模块管理。
window.WorkspacePrefs = (() => {
'use strict';
const $ = id => document.getElementById(id);
const esc = escapeHtml;
const sections = {
  active:['在办事项','inbox','Workbench'], schedule:['日程安排','calendar','Schedule'],
  archives:['资料库','book','Archives'],
  library:['全部文件','files','Library'], archived:['已办结事项','done','Archived'],
  recurring:['定期报送','clock','Recurring'],
  summary:['统计与总结','chart','Summary'],
  all:['全部事项','list','All'], memories:['记忆与规则','book','Memories']
};
const views = {queue:'清单',card:'卡片'};
const creates = {intake:'收文登记',schedule:'新建日程',quick:'随手存',archives:'存资料'};
const tools = {day:'日期',refresh:'刷新',zoom:'大字阅读',theme:'护眼模式',quick:'随手存',sync:'同步资料',root:'本地资料库'};
const keys = Object.keys(sections);
const choices = {
  start: Object.fromEntries(keys.filter(k=>k!=='memories').map(k=>[k,sections[k][0]])),
  view: views, primary: creates, width:{'178':'窄','198':'标准','232':'宽'},
  split:{'35':'偏重详情','40':'均衡','47':'偏重清单'},
  tone:{jade:'松绿',blue:'靛蓝',plum:'紫藤',umber:'栗棕'},
  range:{today:'今天',week:'近 7 天',upcoming:'近 15 天',all:'全部'},
  drop:{intake:'收文登记',quick:'随手存'},
  sort: SORT_LABELS
};
const defaults = {
  order:keys, hidden:['memories'], names:{}, tools:['day','refresh','zoom','theme','quick'],
  start:'active', view:'queue', primary:'intake', width:'198', split:'40', tone:'jade',
  range:'upcoming', drop:'intake', sort:'deadline_asc', large:false, dense:false, counts:true,
  cats:true, collapsed:false, calendar:true, short:true, logs:true, allUnhiddenV43:true
};
const storage='gw_workspace_prefs_36';
function normalize(value){
  const v={...value}, p={...defaults,names:{}};
  // 合并旧入口，同时迁移启动页、常用操作及排在前面的导航位置。
  if(Array.isArray(v.order)&&v.order.includes('records')){
    v.order=v.order.map(k=>k==='records'?'archives':k);
    if(Array.isArray(v.hidden)&&!v.hidden.includes('records'))v.hidden=v.hidden.filter(k=>k!=='archives');
    if(v.names?.records&&!v.names.archives)v.names={...v.names,archives:v.names.records};
  }
  for(const key of ['start','primary'])if(v[key]==='records')v[key]='archives';
  if(v.start==='quick')v.start='archives';
  if(v.view==='table'||v.view==='files')v.view='queue';
  for(const [key,opts] of Object.entries(choices)){
    if(Object.prototype.hasOwnProperty.call(opts,v[key]))p[key]=String(v[key]);
  }
  for(const [key,d] of Object.entries(defaults)){
    if(typeof d==='boolean'&&typeof v[key]==='boolean')p[key]=v[key];
  }
  if(Array.isArray(v.order))p.order=Array.from(new Set([...v.order.filter(k=>keys.includes(k)),...keys]));
  if(Array.isArray(v.hidden))p.hidden=keys.filter(k=>v.hidden.includes(k));
  if(!v.allUnhiddenV43&&p.hidden.includes('all')){p.hidden=p.hidden.filter(k=>k!=='all');p.allUnhiddenV43=true;}
  if(Array.isArray(v.tools))p.tools=Object.keys(tools).filter(k=>v.tools.includes(k));
  for(const k of keys){
    const name=v.names?.[k];
    if(typeof name==='string'&&name.trim()&&name.trim()!==sections[k][0])p.names[k]=name.trim().slice(0,16);
  }
  return p;
}
function load(){
  try{
    const json=localStorage.getItem(storage);
    if(json){
      const parsed=JSON.parse(json);
      const norm=normalize(parsed);
      if(!parsed.allUnhiddenV43){try{localStorage.setItem(storage,JSON.stringify(norm));}catch(_){}}
      return norm;
    }
    return normalize({sort:localStorage.getItem('gw_task_sort'),large:localStorage.getItem('gw_large')==='1',
      dense:localStorage.getItem('gw_dense')==='1'});
  }catch(_){return normalize();}
}
const prefs=load();
function save(changes){
  Object.assign(prefs,normalize({...prefs,...changes}));
  try{localStorage.setItem(storage,JSON.stringify(prefs));return true;}
  catch(_){showToast('浏览器未允许保存偏好，本次调整仅在当前页面生效');return false;}
}
const label=k=>prefs.names[k]||sections[k][0];
const panel=$('prefsBackdrop');
const list=$('prefNav');
let draft, drag;
function navItems(){
  list.innerHTML=draft.order.map((k,i)=>`<div class="pref-item" draggable="true" data-key="${k}">
    <span class="grip" aria-hidden="true">⠿</span>
    <label><input type="checkbox" aria-label="显示${sections[k][0]}" ${draft.hidden.includes(k)?'':'checked'}>${sections[k][0]}</label>
    <input type="text" maxlength="16" aria-label="${sections[k][0]}的显示名称" placeholder="${sections[k][0]}" value="${esc(draft.names[k]||'')}">
    <button class="btn" aria-label="上移${sections[k][0]}" data-shift="-1" ${i?'':'disabled'}>↑</button>
    <button class="btn" aria-label="下移${sections[k][0]}" data-shift="1" ${i===keys.length-1?'disabled':''}>↓</button>
    </div>`).join('');
}
function move(key,index){
  draft.order.splice(draft.order.indexOf(key),1);
  draft.order.splice(index,0,key);
  navItems();
}
list.oninput=e=>{
  const k=e.target.closest('[data-key]').dataset.key;
  if(e.target.type==='text')draft.names[k]=e.target.value;
  else draft.hidden=e.target.checked?draft.hidden.filter(x=>x!==k):draft.hidden.concat(k);
};
list.onclick=e=>{
  const btn=e.target.closest('[data-shift]');
  if(!btn)return;
  const k=btn.parentNode.dataset.key, dir=Number(btn.dataset.shift);
  move(k,draft.order.indexOf(k)+dir);
  const row=list.querySelector('[data-key="'+k+'"]');
  (row.querySelector('[data-shift="'+dir+'"]:enabled')||row.querySelector('button:enabled')).focus();
};
list.ondragstart=e=>{
  if(e.target.tagName==='INPUT')return;
  drag=e.target.closest('[data-key]').dataset.key;
  e.dataTransfer.setData('text/plain',drag);
  e.dataTransfer.effectAllowed='move';
};
list.ondragover=e=>{
  if(!drag)return;
  e.preventDefault();
  list.querySelector('.target')?.classList.remove('target');
  e.target.closest('[data-key]')?.classList.add('target');
};
list.ondragend=()=>{drag=null;list.querySelector('.target')?.classList.remove('target');};
list.ondrop=e=>{
  e.preventDefault();
  const k=e.target.closest('[data-key]')?.dataset.key;
  if(k&&drag)move(drag,draft.order.indexOf(k));
  list.ondragend();
};
function fill(values){
  draft=normalize(values);
  navItems();
  const select=(k,name)=>`<label>${name}<select class="form-control" data-pref="${k}">${Object.entries(choices[k]).map(([v,title])=>
    `<option value="${v}" ${draft[k]===v?'selected':''}>${esc(title)}</option>`).join('')}</select></label>`;
  const check=(k,name,tool=false)=>`<label><input type="checkbox" ${tool?'data-tool':'data-pref'}="${k}" ${(tool?draft.tools.includes(k):draft[k])?'checked':''}>${name}</label>`;
  $('prefOptions').innerHTML=`<h3>打开工作台时</h3><div class="pref-fields">
    ${select('start','启动栏目')}${select('view','事项视图')}${select('sort','事项排序')}${select('range','日程默认范围')}</div>
    <h3>常用操作</h3><div class="pref-fields">${select('primary','右上主按钮')}${select('drop','拖到办理区时')}</div>
    <p>顶栏快捷操作</p><div class="pref-checks">${Object.entries(tools).map(([k,name])=>check(k,name,true)).join('')}</div>
    <h3>排版与阅读</h3><div class="pref-fields">${select('tone','主题色')}${select('width','导航宽度')}${select('split','清单宽度')}</div>
    <div class="pref-checks">${check('large','大字阅读')}${check('dense','紧凑清单')}${check('counts','显示导航数量')}
    ${check('cats','展开栏目分类')}${check('collapsed','仅显示导航图标')}${check('calendar','议程旁显示月历')}
    ${check('short','优先显示事项简称')}${check('logs','显示办理进展')}</div>`;
}
function tab(key){
  panel.querySelectorAll('[data-pref-tab]').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.prefTab===key)));
  panel.querySelectorAll('[data-pref-page]').forEach(p=>p.hidden=p.dataset.prefPage!==key);
  $('prefBody').scrollTop=0;
}
function open(key){
  $('prefStatus').textContent='仅保存在此浏览器';
  fill(prefs);
  tab(key||'navigation');
  panel.style.display='flex';
}
function readForm(){
  panel.querySelectorAll('[data-pref]').forEach(el=>draft[el.dataset.pref]=el.type==='checkbox'?el.checked:el.value);
  draft.tools=Array.from(panel.querySelectorAll('[data-tool]:checked'),el=>el.dataset.tool);
  return normalize(draft);
}
// 只传递白名单字段，不读取业务数据、草稿或系统配置。
$('prefFile').onchange=async e=>{
  const file=e.target.files[0];
  e.target.value='';
  if(!file)return;
  try{
    if(file.size>65536)throw new Error();
    const data=JSON.parse(await file.text());
    if(data?.format!=='gw-workspace-1'||!Array.isArray(data.preferences?.order))throw new Error();
    fill(data.preferences);
    $('prefStatus').textContent='已导入，保存后生效';
  }catch(_){$('prefStatus').textContent='请选择工作台导出的偏好文件';}
};
function exportPrefs(){
  const blob=new Blob([JSON.stringify({format:'gw-workspace-1',preferences:readForm()},null,2)],{type:'application/json'});
  const a=document.createElement('a');
  a.download='公文工作台-我的偏好.json';
  a.href=URL.createObjectURL(blob);
  a.click();
  setTimeout(()=>URL.revokeObjectURL(a.href),10000);
  $('prefStatus').textContent='已导出界面偏好';
}
panel.onclick=e=>{
  const b=e.target.closest('button');
  if(!b)return;
  if(b.dataset.prefTab)tab(b.dataset.prefTab);
  if(b.id==='prefImport')$('prefFile').click();
  if(b.id==='prefExport')exportPrefs();
  if(b.id==='prefCancel')panel.style.display='none';
  if(b.id==='prefReset'){fill(defaults);$('prefStatus').textContent='已恢复默认，保存后生效';}
  if(b.id==='prefSave'){
    readForm();
    const old={...prefs};
    const ok=save(draft);
    panel.style.display='none';
    Desk.applyPreferences(old);
    if(ok)showToast('偏好已保存，启动栏目将在下次打开时生效');
  }
};
return {sections,views,creates,prefs,save,label,open};
})();
