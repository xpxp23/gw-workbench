// 三栏办理视图复用原来的分页、抽屉、选中范围及写入接口。
window.Desk = (() => {
'use strict';
const $ = id => document.getElementById(id);
const esc = escapeHtml;
const {sections,views,creates,prefs,save,label} = WorkspacePrefs;
document.body.insertAdjacentHTML('afterbegin', `<div id="desk">
<header>
<button id="menu" class="icon" aria-label="打开导航" data-a="menu" data-icon="menu"></button>
<div class="brand">
<svg style="stroke:none" viewBox="0 0 36 36" aria-hidden="true" stroke="none"><rect width="36" height="36" rx="9" fill="#00665e"/><path d="M8 8h13l7 7v13H8z" fill="#fff"/><path d="M21 8v7h7" fill="#8dc9b8"/><path d="M12 18h11M12 22h7" style="stroke:#00665e;stroke-width:2"/></svg>公文工作台</div>
<button id="openSearch" class="btn" data-a="search" data-icon="search" aria-label="搜索全部事项和文件"><span class="trim">搜索事项、资料、文件</span><kbd class="right">Ctrl K</kbd></button>
<span class="day small right" data-tool="day"></span>
<div class="utilities">
<button class="icon" data-a="refresh" data-tool="refresh" data-icon="refresh" title="刷新数据" aria-label="刷新数据"></button>
<button class="icon" id="zoom" data-a="zoom" data-tool="zoom" title="大字阅读" aria-label="大字阅读">Aa</button>
<button class="icon" id="themeBtn" data-a="theme" data-tool="theme" title="护眼模式" aria-label="护眼模式"></button>
<button class="icon" data-a="sync" data-tool="sync" data-icon="sync" title="同步本地资料" aria-label="同步本地资料"></button>
<button class="icon" data-a="root" data-tool="root" data-icon="files" title="本地资料库" aria-label="本地资料库"></button>
<button class="icon" id="settingsBtn" data-a="options" data-icon="gear" title="设置与工具" aria-label="设置与工具" aria-expanded="false"></button>
</div>
<button class="btn border" id="quickSave" data-a="create" data-v="quick" data-tool="quick" data-icon="save" title="随手存">随手存</button>
<div class="split-new">
<button class="btn primary" id="btnToggleOmnibox" data-a="new" data-icon="plus">收文登记</button>
<button class="btn primary" id="moreNew" data-a="newMenu" data-icon="down" aria-label="更多新建方式" aria-expanded="false"></button>
</div></header>
<aside id="rail"><nav id="nav" aria-label="工作区"></nav>
<div class="foot"><button class="railbtn" data-a="custom" data-icon="sliders" title="自定义导航" aria-label="自定义导航"><span>自定义导航</span></button>
<button class="icon" data-a="collapse" id="collapseNav" aria-label="收起导航" title="收起导航" data-icon="sidebar"></button></div>
</aside>
<div id="taskBar">
<h1 id="heading"></h1>
<div id="taskStatusSeg" class="task-status-seg" role="group" aria-label="事项状态">
<button type="button" data-a="statusSeg" data-v="active" aria-pressed="true">在办</button>
<button type="button" data-a="statusSeg" data-v="archived" aria-pressed="false">已办结</button>
<button type="button" data-a="statusSeg" data-v="all" aria-pressed="false">全部</button>
</div>
<div class="row right" id="taskActions">
<button class="btn" id="batchMode" data-a="batch">批量</button>
<button class="btn" id="taskFilter" data-a="quick" data-icon="filter" aria-expanded="false">筛选</button>
<button class="btn" id="dense" aria-pressed="false" data-a="density" title="切换清单密度">紧凑</button>
<label class="row sort" data-icon="sort"><select aria-label="排序" id="sort"><option value="deadline_asc">按期限</option><option value="received_desc">最新收文</option><option value="received_asc">最早收文</option><option value="updated_desc">最近更新</option><option value="title_asc">按标题</option></select></label>
</div>
<div id="views" role="group" aria-label="事项视图"></div>
</div>
<div id="deskPop" hidden></div>
<main id="main">
<div id="queue">
<div id="qhead">
<label id="queueFind" data-icon="search"><input type="search" id="queueQuery" autocomplete="off" maxlength="256" aria-label="在当前事项中查找" placeholder="搜事项、文号、进展或附件"><span id="queryState" class="small" role="status" aria-live="polite"></span></label>
<div id="dQuick" hidden></div><div id="tabs"></div><div id="queueCatRow" class="queue-cat-row"><label class="queue-cat-label">分类<select id="queueCatSelect" aria-label="按业务分类筛选"><option value="">全部分类</option></select></label></div></div>
<div id="list"></div><div class="page-nav"></div></div>
<article id="detail" aria-label="事项详情">
<div id="deadlineEditorNotice" class="desk-editor-notice" role="status" hidden></div>
<div id="read"></div>
<div id="entry"></div>
</article>
</main>
<div id="navCover" hidden data-a="menu"></div>
</div>`);
const root = $('desk');
const paths={
 more:'M4 12h1M11.5 12h1M19 12h1',trash:'M3 6h18M9 6V3h6v3M6 6l1 15h10l1-15M10 10v7M14 10v7',
 copy:'M9 9h11v12H9zM15 6V3H4v12h2',pin:'M14 3l7 7-3 1-4 5-1 4-9-9 4-1 5-4zM4 20l5-5',
 launch:'M14 4h6v6M20 4L10 14M10 5H4v15h15v-6',
 gear:'M4 8l2-4 3 1 1-3h4l1 3 3-1 2 4-2 2 3 1v3l-3 1 2 2-2 3-3-1-1 3h-4l-1-3-3 1-2-3 2-2-3-1v-3l3-1zM15 12a3 3 0 1 1-6 0 3 3 0 1 1 6 0',
 down:'M6 9l6 6 6-6',sidebar:'M3 4h18v16H3zM9 4v16',list:'M3 6h2M9 6h12M3 12h2M9 12h12M3 18h2M9 18h12',
 sliders:'M4 7h4m4 0h8M4 17h8m4 0h4M12 7a2 2 0 1 1-4 0 2 2 0 1 1 4 0M16 17a2 2 0 1 1-4 0 2 2 0 1 1 4 0',
 save:'M4 3h16v18H4zM8 3v9l3-2 3 2V3M8 17h8',chart:'M3 3v18h18M7 16v-4M13 16V6M19 16V9',
 refresh:'M20 5v6h-6m6-1a8 8 0 1 0-1 7',sync:'M3 7h17l-4-4M21 17H4l4 4',
 folder:'M3 5h7l2 3h9v12H3z',filter:'M3 5h18l-7 8v6l-4 2v-8z',book:'M12 6Q7 3 2 5v14q5-2 10 1 5-3 10-1V5q-5-2-10 1v14',
 moon:'M21 14A9 9 0 0 1 10 3a9 9 0 1 0 11 11z',sun:'M16 12a4 4 0 1 1-8 0 4 4 0 1 1 8 0M12 2v2m0 16v2M2 12h2m16 0h2M5 5l1 1m12 12 1 1M5 19l1-1M18 6l1-1',
 menu:'M3 6h18M3 12h18M3 18h18',plus:'M12 5v14M5 12h14',search:'M17 17l4 4M18 10.5a7.5 7.5 0 1 1-15 0 7.5 7.5 0 1 1 15 0',
 inbox:'M3 14l3-10h12l3 10v6H3z M3 14h5l2 3h4l2-3h5',
 files:'M3 6V4h6l3 3h9v13H3V6M3 10h18',check:'M4 12l5 5L20 6',done:'M21 12a9 9 0 1 1-18 0 9 9 0 1 1 18 0M8 12l3 3 5-6',
 clip:'M20 11l-8 8a6 6 0 0 1-8-8l9-9a4 4 0 0 1 6 6l-9 9a2 2 0 0 1-3-3l8-8',
 arrow:'M9 5l7 7-7 7',back:'M20 12H4m7-7-7 7 7 7',close:'M5 5l14 14M5 19 19 5',sort:'M7 4v16M3 8l4-4 4 4M17 20V4M13 16l4 4 4-4',
 help:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M9 9a3 3 0 1 1 5 2l-2 2v1m0 3h.01',
 font:'M2 19l6-15 6 15M4.6 13h6.8M16 8h6M19 5v6',
 calendar:'M3 5h18v16H3zM3 10h18M7 3v4M17 3v4M8 15h2M14 15h2',
 clock:'M22 12a10 10 0 1 1-20 0 10 10 0 1 1 20 0M12 6v6l4 2',
 edit:'M4 16L17 3l4 4L8 20l-5 1zM14 6l4 4'
};
const ico=n=>'<svg viewBox="0 0 24 24" aria-hidden="true"><path d="'+paths[n]+'"/></svg>';
root.querySelectorAll('[data-icon]').forEach(e=>e.insertAdjacentHTML('afterbegin',ico(e.dataset.icon)));

const requestedView=new URLSearchParams(location.search).get('view');
let view=Object.keys(views).includes(requestedView)?requestedView:prefs.view;
const isTask=()=>STATE.activeMainTab==='workbench';
const wide = matchMedia('(min-width:801px)');
let selected = 0, reading = false, multi = false, saved = null, lastPage = '', lastKey = '';
let groupByCat=false, renderedTaskIds=[];
try{groupByCat=localStorage.getItem('gw_desk_group_cat')==='1';}catch(_){}
const current = () => STATE.tasks.find(t => t.id === selected);
const active = () => isTask() && view==='queue';
const category = name => String(name || '未分类').replace(/^\d+_/, '');
const colors = ['#408479','#c2874f','#6485ac','#9077aa','#5b8192'];
const button = (a,label,v='',cls='link') =>
  `<button type="button" class="${cls}" data-a="${a}" data-v="${esc(String(v))}">${label}</button>`;
const taskViews=['active','archived','all'];
const catSections=['active','archives','library','archived','all'];
const positions = new Map();
const pop=$('deskPop');
let trigger, lastFilter='active', lastCat='', navSignature='', expandedGroup='active', lastActiveGroup='';
function leave(tab){
  positions.set(tab,window.scrollY);
  hideRail();
  closePop();
}
function enter(tab,ready){
  const y=positions.get(tab)||0;
  window.scrollTo(0,y);
  if(y&&ready)Promise.resolve(ready).then(()=>{if(tab===STATE.activeMainTab)window.scrollTo(0,y);});
}
function taskMode(){
  if(!Object.keys(views).includes(view))view='queue';
  STATE.browseMode='full';
  STATE.taskViewMode='card';
  applyBrowseModeChrome();
}
function start(){
  const page=(!STATE.can_edit&&!STATE.is_localhost)?'library':(prefs.start==='quick'?'archives':prefs.start);
  STATE.quickOnly=false;
  if(taskViews.includes(page)){
    STATE.taskStatusFilter=page;
    return switchMainTab('workbench');
  }
  return switchMainTab(page);
}
function sync(){
  document.body.classList.toggle('task-list',active());
  document.body.classList.toggle('task-page',isTask());
  $('main').hidden=!active();
  $('taskBar').hidden=!isTask();
  $('taskActions').hidden=!isTask();
  $('dense').hidden=!active();
  root.toggleAttribute('inert',$('omniboxPanel').classList.contains('is-open'));
  for(const el of root.querySelectorAll('[data-tool]')){
    const k=el.dataset.tool;
    el.hidden=!prefs.tools.includes(k)||(!STATE.can_edit&&['quick','sync','root'].includes(k))||(k==='quick'&&prefs.primary==='quick');
  }
  $('btnToggleOmnibox').innerHTML=STATE.can_edit?ico('plus')+creates[prefs.primary]:'只读 · 登录';
  $('moreNew').hidden=!STATE.can_edit;
  $('batchMode').hidden=!STATE.can_edit;
  $('views').querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.v===view)));
  $('omniQuickBtn').textContent=active()?'登记并打开':'登记收文';
  $('omniReviewBtn').textContent='先核对信息';
  drawNav();
}
let taskNavIndex=null;
function invalidateTaskNav(){taskNavIndex=null;}
function taskNavCounts(){
  const tasks=STATE.tasks||[];
  if(taskNavIndex?.source===tasks)return taskNavIndex;
  const byCategory=new Map();
  let archived=0;
  for(const task of tasks){
    const cat=task.category||'', done=task.status==='archived';
    let bucket=byCategory.get(cat);
    if(!bucket){bucket={active:0,archived:0,all:0};byCategory.set(cat,bucket);}
    bucket[done?'archived':'active']++;
    bucket.all++;
    if(done)archived++;
  }
  return taskNavIndex={source:tasks,byCategory,archived,active:tasks.length-archived,all:tasks.length};
}
function categoryLabels(names,format=category){
  const counts=new Map();
  names.forEach(name=>{const label=format(name);counts.set(label,(counts.get(label)||0)+1);});
  return name=>counts.get(format(name))>1&&name?name:format(name);
}
function navCategoriesFor(k){
  if(k==='active'||k==='archived'||k==='all'){
    const counts=taskNavCounts().byCategory, names=Array.from($('wbCatFilter').options).slice(1).map(o=>o.value);
    const display=categoryLabels(names);
    return names.map(value=>({value,label:display(value),title:value,count:counts.get(value)?.[k]||0}));
  }
  if(k==='archives'){
    if(!window.Shelf)return [];
    const {names,byCategory,uncategorized}=Shelf.categoryIndex();
    const display=categoryLabels(names);
    const list=names.map(name=>({value:name,label:display(name),title:name,count:byCategory.get(name)||0}));
    if(uncategorized)list.push({value:'__uncategorized__',label:'未分类',title:'未分类',count:uncategorized});
    return list;
  }
  if(k==='library'){
    const counts=STATE.documents_category_counts||{};
    return (STATE.categories||[]).map(name=>({
      value:name,label:category(name),title:name,count:counts[name]||0
    }));
  }
  return [];
}
function drawNav(){
  const cat=$('wbCatFilter').value, status=STATE.taskStatusFilter;
  const key=isTask()?(['archived','all'].includes(status)?status:'active'):STATE.activeMainTab;
  if(key!==lastActiveGroup){
    lastActiveGroup=key;
    expandedGroup=catSections.includes(key)?key:'';
  }
  const railVisible=!(prefs.collapsed&&innerWidth>1150)&&!(innerWidth>=1000&&innerWidth<=1150);
  const shelfItems=window.Shelf?Shelf.items():[];
  const {active:inProgress,archived,all}=taskNavCounts();
  const counts={active:inProgress,archives:shelfItems.length,archived,all};
  const groupData=Object.fromEntries(catSections.map(k=>[k,navCategoriesFor(k)]));
  const signature=JSON.stringify([prefs.order,prefs.hidden,prefs.names,prefs.cats,prefs.counts,expandedGroup,groupData,STATE.can_edit]);
  if(signature!==navSignature){
    const scroll=$('nav').scrollTop;
    navSignature=signature;
    const parts=[];
    const visible=prefs.order.filter(k=>!prefs.hidden.includes(k));
    const grouped=visible.slice(-2).every(k=>['summary','recurring'].includes(k));
    let management=false;
    for(const k of prefs.order){
      const [,icon,id]=sections[k];
      const hidden=prefs.hidden.includes(k)||(k==='memories'&&!STATE.can_edit);
      if(grouped&&!hidden&&!management&&['summary','recurring'].includes(k)){
        if(parts.length)parts.push('<span class="label">工作管理</span>');
        management=true;
      }
      const name=esc(label(k));
      const countId={active:'navCntActive',schedule:'navCntScheduleToday',memories:'memCountBadge'}[k];
      const counter=countId||k in counts?`<span class="navnum" id="${countId||'count-'+k}"></span>`:'';
      const hasCats=prefs.cats&&catSections.includes(k);
      const isExpanded=hasCats&&expandedGroup===k;
      parts.push(`<button id="tabBtn${id}" data-a="view" data-v="${k}" aria-label="${name}" title="${name}" ${hasCats?`aria-expanded="${isExpanded}"`:''} ${hidden?'hidden':''}>
        ${ico(icon)}<span class="trim">${name}</span>${counter}${hasCats?`<span class="nav-chevron">${ico('down')}</span>`:''}</button>`);
      if(hasCats&&!hidden){
        const items=groupData[k]||[];
        const manageBtn=STATE.can_edit?`<button class="nav-cat-manage" data-a="manageCats" data-v="${k==='archives'?'archive':'task'}" title="新建、改名、合并或删除分类">${ico('edit')}<span class="trim">编辑分类</span></button>`:'';
        const rows=items.map((item,i)=>
          `<button class="nav-cat-item" data-a="navCat" data-group="${k}" data-v="${esc(item.value)}" ${k==='library'?`data-drop-cat="${esc(item.value)}"`:''} title="${esc(item.title)}"><span class="dot" style="--c:${colors[i%colors.length]}"></span><span class="trim">${esc(item.label)}</span>${item.count?`<span class="navnum">${item.count}</span>`:''}</button>`).join('');
        const emptyHint=!items.length&&k==='archives'?'<span class="nav-cat-empty">暂无分类，点下方可新建</span>':'';
        parts.push(`<div class="nav-cat-group" data-group="${k}" ${isExpanded?'':'hidden'}>${rows}${emptyHint}${manageBtn}</div>`);
      }
    }
    $('nav').innerHTML=parts.join('');
    $('nav').scrollTop=scroll;
    if(window.Shelf)Shelf.dirtyBadge();
    updateScheduleNavBadge();
    updateMemoriesNavBadge();
  }
  if($('navCntActive'))$('navCntActive').textContent=counts.active;
  if($('count-archives'))$('count-archives').textContent=counts.archives;
  if($('count-archived'))$('count-archived').textContent=counts.archived;
  if($('count-all'))$('count-all').textContent=counts.all;
  const shelfCat=window.Shelf?Shelf.currentCategory():'';
  const activeSub={
    active:isTask()&&!['archived','all'].includes(status)?cat:'',
    archived:isTask()&&status==='archived'?cat:'',
    all:isTask()&&status==='all'?cat:'',
    archives:STATE.activeMainTab==='archives'?shelfCat:'',
    library:STATE.activeMainTab==='library'?STATE.libCategoryFilter:''
  };
  const subChosen=railVisible&&prefs.cats&&expandedGroup&&activeSub[expandedGroup];
  $('nav').querySelectorAll('button').forEach(b=>{
    if(b.dataset.a==='navCat'){
      const chosen=!!subChosen&&b.dataset.group===expandedGroup&&b.dataset.v===activeSub[expandedGroup];
      if(chosen)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current');
      return;
    }
    if(b.dataset.a==='manageCats')return;
    const isCurrentSection=b.dataset.v===key||(b.dataset.v==='archives'&&key==='quick'&&prefs.hidden.includes('quick'));
    b.classList.toggle('is-parent-active',!!(subChosen&&isCurrentSection));
    const chosen=!subChosen&&isCurrentSection;
    if(chosen)b.setAttribute('aria-current','page');else b.removeAttribute('aria-current');
  });
  root.querySelector('.day').textContent = new Date().toLocaleDateString('zh-CN',{month:'long',day:'numeric',weekday:'short'});
  const segStatus=['archived','all'].includes(status)?status:'active';
  $('taskStatusSeg')?.querySelectorAll('button').forEach(b=>b.setAttribute('aria-pressed',String(b.dataset.v===segStatus)));
  $('sort').value=STATE.taskSort;
  const qCat=$('queueCatSelect');
  if(qCat){
    const cats=STATE.categories||[];
    const sig=cats.join('\x1f');
    if(qCat.dataset.sig!==sig){
      qCat.dataset.sig=sig;
      const display=categoryLabels(cats);
      qCat.innerHTML='<option value="">全部分类</option>'+cats.map(c=>`<option value="${esc(c)}">${esc(display(c))}</option>`).join('');
    }
    if(qCat.value!==cat)qCat.value=cat;
  }
  $('heading').textContent=cat?category(cat):label(isTask()?key:'active');
  if(!isTask()&&sections[STATE.activeMainTab]){
    const header=$('tab'+sections[STATE.activeMainTab][2]).querySelector('.section-title h1');
    if(header)header.textContent=STATE.activeMainTab==='library'&&STATE.libCategoryFilter?category(STATE.libCategoryFilter):label(STATE.activeMainTab);
  }
  $('batchMode').textContent=multi?'结束批量':'批量';
  $('batchMode').setAttribute('aria-pressed',String(multi));
  $('taskFilter').setAttribute('aria-pressed',String(!!(cat||STATE.minQuickKw||STATE.minExtFilter)));
}
async function changeView(next){
  if(!Object.keys(views).includes(next)||next===view)return;
  const anchor=active()?selected:_findTopVisibleTaskId();
  if(active())saved={id:selected,list:$('list').scrollTop,read:$('read').scrollTop,reading};
  view=next;
  save({view});
  taskMode();
  sync();
  if(!isTask()){DIRTY_TABS.workbench=true;return;}
  if(!await renderTasks({anchorId:anchor})||active())return;
  const card=$('task_card_'+anchor);
  if(card&&card.getBoundingClientRect().top>innerHeight-120)card.scrollIntoView({block:'center'});
}
function theme(on){
  $('themeBtn').innerHTML=ico(on?'sun':'moon');
  $('themeBtn').title=on?'切换浅色':'护眼模式';
  $('themeBtn').setAttribute('aria-pressed',String(on));
}
function appearance(){
  const body=document.body;
  body.dataset.tone=prefs.tone;
  body.classList.toggle('rail-mini',prefs.collapsed);
  body.classList.toggle('hide-counts',!prefs.counts);
  body.style.setProperty('--rail-width',prefs.width+'px');
  body.style.setProperty('--split',prefs.split+'%');
  $('collapseNav').title=prefs.collapsed?'展开导航':'收起导航';
  $('collapseNav').setAttribute('aria-label',$('collapseNav').title);
  density(prefs.dense);
  zoom(prefs.large);
}
function applyPreferences(old){
  appearance();
  if(old.range!==prefs.range)STATE.schRange=prefs.range;
  STATE.taskSort=prefs.sort;
  if(old.view!==prefs.view)view=prefs.view;
  taskMode();
  sync();
  DIRTY_TABS.workbench=DIRTY_TABS.schedule=true;
  if(isTask()||STATE.activeMainTab==='schedule')renderActiveTabOnly();
}
function due(t,full=false){
  if(!full && t.status==='archived') return '<span class="due">已办结</span>';
  if(!t.deadline) return '<span class="due">未设期限</span>';
  const d=t.deadline, today=localDateStr(), diff=Math.round((Date.parse(d)-Date.parse(today))/86400000);
  const late=taskFocusStatus(t)==='overdue', time=esc(t.deadline_time || '');
  const date=diff===0?'今天':diff===1?'明天':(d.slice(0,4)===today.slice(0,4)?'':esc(d.slice(0,4))+' 年 ')+Number(d.slice(5,7))+' 月 '+Number(d.slice(8))+' 日';
  const show=late&&diff<0?'超期 '+(-diff)+' 天'+(full?' · '+esc(d)+' '+time:''):(late?'已超时 · ':'')+date+' '+time;
  return `<span class="due ${late?'late':!diff?'today':''}">${show}${full?' 截止':''}</span>`;
}
function hasDraft(id){
  const n=_taskNotes.get(taskNoteKey(id));
  return !!(n?.progress?.trim()||n?.check?.trim()||n?.inline);
}
function draftChanged(id){
  $('list').querySelector('[data-v="'+id+'"] .subject')?.classList.toggle('hasdraft',hasDraft(id));
  if(id!==selected || !$('post')) return;
  for(const el of [$('newCheck'),$('note')])if(el&&!el.value)el.style.height='';
  const busy=_noteRequests.has(taskNoteKey(id)+':progress');
  $('post').disabled=busy||!$('note').value.trim();
  $('post').textContent=busy?'记录中…':taskDraft(id).progressFailed?'重试':'记录';
}
function taskCategoryKey(t){return String(t.category||'');}
function orderTaskList(list){
  if(!active()||!groupByCat)return list;
  const groups=new Map();
  for(const task of list){
    const key=taskCategoryKey(task);
    if(!groups.has(key))groups.set(key,[]);
    groups.get(key).push(task);
  }
  return Array.from(groups.values()).flat();
}
function editingTaskId(){
  if(!active()||!selected||!STATE.can_edit)return 0;
  const el=document.activeElement;
  const editing=el?.matches('textarea,input,select,[contenteditable="true"]')&&$('detail').contains(el);
  return editing||hasDraft(selected)?selected:0;
}
function render(page,list,options,pager){
  const cat=$('wbCatFilter').value, status=STATE.taskStatusFilter;
  $('sort').value=STATE.taskSort;
  const counts={active:0,overdue:0,today:0,soon:0};
  STATE.tasks.forEach(t=>{
    if(t.status==='archived'||(cat&&cat!==t.category)||!matchQuickFilter(t,STATE.minQuickKw,STATE.minExtFilter))return;
    counts.active++;
    const k=taskFocusStatus(t);
    if(k) counts[k]++;
  });
  const filters=[['active','全部'],['overdue','超期'],['today','今天'],['soon','未来3天']];
  const groupBtn=`<button type="button" class="group-toggle" data-a="groupByCat" aria-pressed="${groupByCat}" title="按业务分类分组显示">${groupByCat?'✓ 已按分类分组':'按分类分组'}</button>`;
  if(filters.some(([k])=>k===status)){
    $('tabs').innerHTML=filters.map(([k,label])=>
      `<button data-a="filter" data-v="${k}" aria-pressed="${status===k}">${label}<em class="${k==='overdue'?'warn':''}">${counts[k]}</em></button>`).join('')+groupBtn;
  }else if(status==='all'){
    const scoped=STATE.tasks.filter(t=>(!cat||cat===t.category)&&matchQuickFilter(t,STATE.minQuickKw,STATE.minExtFilter));
    const actCnt=scoped.filter(t=>t.status!=='archived').length;
    const doneCnt=scoped.filter(t=>t.status==='archived').length;
    $('tabs').innerHTML=`<button data-a="filter" data-v="all" aria-pressed="true">全部<em>${scoped.length}</em></button>`
      +`<button data-a="filter" data-v="active" aria-pressed="false">在办<em>${actCnt}</em></button>`
      +`<button data-a="filter" data-v="archived" aria-pressed="false">已办结<em>${doneCnt}</em></button>`
      +groupBtn;
  }else{
    $('tabs').innerHTML=`<span class="small">当前范围共 ${list.length} 项</span>${groupBtn}${button('filter','返回在办','active')}`;
  }
  if(document.activeElement!==$('queueQuery'))$('queueQuery').value=$('minQuickFilterInput').value;
  const extras=[cat&&('分类：'+category(cat)), STATE.minExtFilter&&document.querySelector('#minExtPills .active')?.textContent].filter(Boolean);
  $('dQuick').hidden=!extras.length;
  $('dQuick').innerHTML=button('clear','清除筛选 · '+esc(extras.join(' · ')));
  const queryState=$('queryState'), lookup=lookupPhase();
  queryState.textContent=lookup==='loading'?'正在补查正文和附件…':
    lookup==='degraded'?'正文暂不可查 · 仅显示快速匹配':STATE.minQuickKw?list.length+' 项':'';
  queryState.dataset.phase=lookup;
  const old=selected, change=lastPage!==_taskPage||lastKey!==_taskFilterKey;
  if(saved){ selected=saved.id; reading=saved.reading; }
  if(options.anchorId){ selected=options.anchorId; reading=options.keepReading??true; }
  if(!options.anchorId&&!saved&&change && lastPage!==_taskPage)selected=0;
  const currentTask=current();
  const keepEditor=!!(old&&options.keepEditorId===old&&selected===old&&editingTaskId()===old&&currentTask&&currentTask.status!=='archived');
  const outside=!!selected&&!page.some(t=>t.id===selected);
  if(outside&&!keepEditor){selected=page[0]?.id||0;reading=false;}
  const notice=$('deadlineEditorNotice');
  notice.hidden=!(outside&&keepEditor);
  notice.textContent=outside&&keepEditor?'此事项已超时或移出了当前列表。保留当前编辑，保存或取消后可继续查看列表。':'';
  renderedTaskIds=page.map(t=>t.id);
  const y=saved?saved.list:change?0:$('list').scrollTop;
  lastPage=_taskPage; lastKey=_taskFilterKey;
  const focused=document.activeElement?.dataset.a==='select';
  const renderQueueRow=t=>{
    const files=[...(t.incoming_files||[]),...(t.drafted_files||[])], n=files.length;
    const hit=lookupHit(t.id), matchFile=hit?.file_id?files.find(f=>Number(f.id)===Number(hit.file_id)):null;
    const matchName=matchFile?cleanAttachmentName(matchFile.filename):hit?.file_id?'附件 #'+hit.file_id:'';
    const stBadge=status==='all'?`<span class="status-tag ${t.status==='archived'?'is-done':'is-open'}">${t.status==='archived'?'已办结':'在办'}</span>`:'';
    const row=`<button data-a="select" data-v="${t.id}" aria-current="${t.id===selected}">
      <span class="subject ${hasDraft(t.id)?'hasdraft':''}" title="${esc(t.title)}">${t.is_pinned?'置顶 · ':''}${esc((prefs.short&&t.short_title)||t.title)}</span>
      ${hit&&hit.rank>=1?`<span class="task-hit trim">${hit.file_id?'附件 · ':''}${esc(hit.excerpt)}</span>`:''}
      <span class="meta">${stBadge}${due(t)}<span class="cut"></span><span class="trim cat-pill">${esc(category(t.category))}</span>
      <span class="attach">${ico('clip')}${n}</span></span></button>`;
    const exact=hit?.file_id?button('preview',ico('clip')+' 打开命中附件 · '+esc(matchName),hit.file_id,'task-hit-file'):'';
    return `<div class="queue-line${multi&&STATE.can_edit?' queue-batch':''}">${multi&&STATE.can_edit?taskSelectionInput(t):''}${row}${copyLabel(t.title,'事项名称',true)}${exact}</div>`;
  };
  if(!page.length){
    const statusText=lookup==='loading'?'正在查找正文和附件…':
      lookup==='degraded'?'没有找到快速匹配；正文和附件暂不可查':'没有符合条件的事项';
    const next=lookup==='loading'?'':lookup==='degraded'?button('retryLookup','重试正文查找'):
      button('clear','清除筛选')+button('view','查看全部在办','active');
    $('list').innerHTML='<div class="blank" role="status">'+statusText+'<br>'+next+'</div>';
  }else if(groupByCat){
    const grouped=new Map(), counts=new Map();
    for(const t of list){const key=taskCategoryKey(t);counts.set(key,(counts.get(key)||0)+1);}
    const display=categoryLabels(Array.from(counts.keys()));
    for(const t of page){
      const key=taskCategoryKey(t);
      if(!grouped.has(key))grouped.set(key,[]);
      grouped.get(key).push(t);
    }
    renderedTaskIds=Array.from(grouped.values()).flatMap(group=>group.map(t=>t.id));
    $('list').innerHTML=Array.from(grouped,([key,rows])=>{
      const total=counts.get(key)||rows.length, partial=rows.length<total;
      const countText=partial?'本页 '+rows.length+' / 共 '+total:total+' 项';
      return `<section class="queue-cat-group" data-cat-key="${esc(key)}" aria-label="${esc(display(key))}"><div class="queue-cat-head"><span class="trim">${esc(display(key))}</span><em>${countText}</em></div>${rows.map(renderQueueRow).join('')}</section>`;
    }).join('');
  }else{
    $('list').innerHTML=page.map(renderQueueRow).join('');
  }
  $('list').scrollTop=y;
  const chosen=$('list').querySelector('[aria-current=true]');
  if(options.anchorId||(!change&&!saved&&old===selected&&focused))chosen?.scrollIntoView({block:'nearest'});
  if(focused) chosen?.focus({preventScroll:true});
  root.querySelector('.page-nav').innerHTML=pager;
  if(!keepEditor)detail(old===selected);
  if(saved){$('read').scrollTop=saved.read;saved=null;}
}
const tool=(action,label,icon,value='')=>`<button type="button" class="row-tool ${icon==='trash'?'remove':''}" data-a="${action}" data-v="${esc(String(value))}" aria-label="${esc(label)}" title="${esc(label)}">${ico(icon)}</button>`;

function file(t,d,edit){
  const name=cleanAttachmentName(d.filename), ext=name.includes('.')?name.split('.').pop().toLowerCase().slice(0,5):'';
  const reported=t.tracking?.receipts.find(r=>!r.voided&&r.id===d.id);
  const tag=reported?(reported.content_hash===d.content_hash?'已报送':'报送后有变动'):'';
  const opener=/\.(docx?|wps|xlsx?|et|pptx?|dps)$/i.test(name)?'WPS 打开':'系统打开';
  const staged=window.StagingTray?.has(d.id);
  const nativeHandle=window.GW_DESKTOP_BRIDGE?.nativeFileDrag?`<button type="button" class="native-drag-grip" draggable="false" onmousedown="startNativeFileDrag(event,${d.id})" title="按住直接拖到 WPS / 微信 / 桌面">⠿</button>`:'';
  return `<div class="attachment" data-file="${d.id}" draggable="true">${nativeHandle}
    <button class="file" data-a="preview" data-v="${d.id}" title="预览 ${esc(d.filename)}">
      <span class="ext ${esc(ext)}">${esc(ext.toUpperCase()||'文')}</span>
      <span class="file-name">${esc(name)}${tag?' <small>'+tag+'</small>':''}</span></button>
    <button type="button" class="btn-stage-mini ${staged?'is-staged':''}" data-a="stage" data-v="${d.id}" data-stage-id="${d.id}" title="加入/移出临时暂存处">${staged?'✓ 已暂存':'+暂存'}</button>
    ${STATE.is_localhost?tool('local',opener,'launch',d.id):''}
    ${tool('fileMenu','文件操作 · '+name,'more',d.id)}</div>`;
}
// 展开状态按事项保存。摘要内容发生变化时重新按两行展示。
const expandedSummaries=new Map();
function measureSummary(){
  const summary=$('taskSummary'), toggle=$('summaryToggle');
  if(!summary||!toggle||!summary.clientWidth)return;
  const line=parseFloat(getComputedStyle(summary).lineHeight);
  toggle.hidden=summary.scrollHeight<=2*line+1;
}
const summaryObserver=window.ResizeObserver?new ResizeObserver(measureSummary):null;
window.addEventListener('resize',measureSummary);
function summaryBlock(t,edit){
  const expanded=expandedSummaries.get(taskNoteKey(t.id))===t.summary;
  return `<div class="summary"><span id="taskSummary" class="${expanded?'':'folded'}" ${edit?'title="双击修改核心要求"':''}>${esc(t.summary)}</span>
    <button id="summaryToggle" class="link" data-a="toggleSummary" aria-controls="taskSummary" aria-expanded="${expanded}" hidden>${expanded?'收起':'展开'}</button>
    ${edit?tool('editSummary','修改核心要求','edit'):''}</div>`;
}
function fileColumn(t,role,edit){
  const incoming=role==='incoming', name=incoming?'来文':'材料';
  const files=(incoming?t.incoming_files:t.drafted_files)||[];
  const folders=new Map([['',[]]]);
  if(!incoming)getTaskMaterialFolderNames(t).forEach(f=>folders.set(f,[]));
  for(const d of files){
    const f=d.sub_folder||'';
    if(!folders.has(f))folders.set(f,[]);
    folders.get(f).push(d);
  }
  const groups=Array.from(folders,([folder,docs])=>{
    if(incoming&&folder&&!docs.length)return '';
    const actions=edit&&!incoming&&folder?tool('folderMenu','文件夹操作 · '+folder,'more',folder):'';
    const open=!folder||incoming||isMatFolderOpen(t.id,folder);
    const head=folder&&!incoming?`<div class="folder-label">
      <button class="folder-toggle mat-folder-name" data-a="foldFolder" data-v="${esc(folder)}" aria-expanded="${open}">
        ${ico('down')}${ico('folder')}<span>${esc(folder)}</span><small>${docs.length}</small>
      </button>${actions}</div>`:'';
    return `<div class="attachment-group ${open?'is-open':''}" ${folder&&!incoming?'data-folder="'+esc(folder)+'"':''}>
      ${head}<div class="folder-files">${docs.map(d=>file(t,d,edit)).join('')}
      ${folder&&!docs.length&&edit?'<div class="drop-note">拖到这里存入文件夹</div>':''}</div></div>`;
  });
  return `<div class="file-well" data-role="${role}" data-owner="${t.id}" aria-label="${name}">
    <div class="well-head"><strong>${name}</strong><span class="small">${files.length}</span>
    ${edit?`<div class="right">${!incoming?tool('createFolder','新建材料文件夹','folder'):''}${button(role,ico('plus')+'添加')}</div>`:''}</div>
    ${groups.join('')}${!files.length&&folders.size===1?`<div class="drop-note">${edit?'拖入'+name+'文件':'暂无'+name}</div>`:''}
  </div>`;
}
function fileMenu(b,t,d,edit){
  if(!d)return;
  let html=button('preview','预览',d.id)+button('copyFilename','复制文件名',d.id)+
    `<a class="link" href="/api/docs/${d.id}/download" data-a="download">下载副本</a>`;
  if(STATE.is_localhost)html+=button('reveal','打开所在目录',d.id);
  if(edit){
    html+='<hr>'+button('renameFile','重命名',d.id)+button('swap',d.doc_role==='incoming'?'移至材料':'移至来文',d.id);
    if(d.sub_folder)html+=button('moveTo','移至材料根目录',JSON.stringify([d.id,'']));
    for(const f of getTaskMaterialFolderNames(t)){
      if(f!==d.sub_folder)html+=button('moveTo','移至 '+esc(f),JSON.stringify([d.id,f]));
    }
    html+='<hr>'+button('removeFile','移除文件',d.id,'link remove');
  }
  popup(b,html);
}
function inlineEditor(d){
  const label={check:'细项',log:'进展',summary:'核心要求',title:'事项名称',deadline:'截止时间'}[d.kind];
  const disabled=d.busy?'disabled':'';
  const fields=d.kind==='deadline'?
    `<div class="row wrap"><input class="field" type="date" id="inlineText" aria-label="截止日期" value="${esc(d.text)}" ${disabled}>
      <input id="inlineTime" class="field" aria-label="截止时刻" type="time" value="${esc(d.time)}" ${disabled}>
      ${button('today','今天')}${button('tomorrow','明天')}${button('noDate','无期限')}</div>`:
    `<textarea class="field" rows="${d.kind==='summary'?4:2}" id="inlineText" aria-label="修改${label}" ${disabled}>${esc(d.text)}</textarea>`;
  return `<div class="desk-edit" data-editing="${d.kind}">${fields}<div class="row wrap"><small>Enter 保存 · Esc 取消</small>
    <button class="link right" data-a="cancelEdit" ${disabled}>取消</button><button class="btn primary" data-a="saveEdit" ${disabled}>${d.busy?'保存中…':'保存'}</button></div></div>`;
}
function beginEdit(t,kind,index){
  const n=taskDraft(t.id);
  if(n.inline){
    showToast('请先保存或取消正在修改的内容');
    return $('inlineText')?.focus();
  }
  const item=kind==='log'?t.progress_logs[index]:kind==='check'?t.checklist[index]:null;
  const text=item?item.text:(t[kind]||'');
  n.inline={kind,text,before:text,time:t.deadline_time||'',originalTime:t.deadline_time||'',id:item?.id,revision:item?.revision,
    checks:kind==='check'?t.checklist:null};
  detail(true);
  const field=$('inlineText');
  field.focus({preventScroll:true});
  field.closest('.desk-edit').scrollIntoView({block:'nearest'});
  if(field.type!=='date')field.select();
}
async function saveEdit(t){
  const n=taskDraft(t.id), d=n.inline;
  if(!d||d.busy)return;
  const text=d.text.trim(), k=d.kind;
  if(!text&&!['deadline','summary'].includes(k))return showToast('内容不能为空');
  if(k==='deadline'&&!text&&d.time)return showToast('请先选择截止日期');
  if(text===d.before&&(k!=='deadline'||d.originalTime===d.time)){delete n.inline;return detail(true);}
  let data;
  if(k==='log')data={edit_progress:{id:d.id,revision:d.revision,text}};
  else if(k==='check')data={edit_check_item:{id:d.id,text},expected_checklist:d.checks};
  else if(k==='deadline')data={deadline:text,deadline_time:d.time,expected_fields:{deadline:d.before,deadline_time:d.originalTime}};
  else data={[k]:text,expected_fields:{[k]:d.before}};
  d.busy=true;
  detail(true);
  try{
    const r=await apiFetch('/api/tasks/'+t.id,{method:'PUT',body:JSON.stringify(data)});
    if(!r.task||r.task.id!==t.id)throw new Error('未收到保存确认');
    delete n.inline;
    updateSingleTaskInStateAndDOM(r.task,k==='deadline');
    showToast('已保存');
  }catch(err){
    d.busy=false;
    if(current()?.id===t.id&&active()){detail(true);$('inlineText')?.focus();}
    showToast('未保存，输入已保留。'+err.message);
  }
}
function itemRow(item,index,kind,edit,editing){
  const check=kind==='check', name=check?'细项':'进展', tag=check?'div':'li';
  const prefix=check?`<input type="checkbox" aria-label="完成 ${esc(item.text)}" data-check="${index}" ${item.done?'checked':''} ${!edit||editing?.kind==='check'?'disabled':''}>`:
    `<time>${esc(item.time)}</time>`;
  const active=editing?.kind===kind&&editing.id===item.id;
  const operations=edit?`<div class="row-ops">${tool('editRow','修改'+name,'edit',index)}${tool('removeRow','删除'+name,'trash',index)}</div>`:'';
  return `<${tag} class="item-row ${check?'check':'progress-row'}" data-kind="${kind}" data-index="${index}">${prefix}
    ${active?inlineEditor(editing):`<span class="item-text" ${edit?'title="双击修改"':''}>${esc(item.text)}</span>${operations}`}</${tag}>`;
}
function linkedSchedules(t){
  const items=(STATE.schedules||[]).filter(s=>Number(s.task_id)===t.id&&!s.is_deleted&&!['cancelled','done'].includes(s.status)&&s.category!=='节点');
  return items.length?`<div class="linked-dates">${items.map(s=>button('openDate',ico('calendar')+esc([s.start_date,s.start_time,s.title].filter(Boolean).join(' ')),s.id)).join('')}</div>`:'';
}
function previousFiles(t){
  if(!t.recurring_id)return '';
  const prior=STATE.tasks.filter(x=>x.id<t.id&&x.recurring_id===t.recurring_id).sort((a,b)=>b.id-a.id)[0];
  if(!prior)return '';
  const files=prior.drafted_files||[];
  return `<details class="previous"><summary>上期材料 · ${esc(prior.title)}</summary>
    ${files.map(d=>`<div class="row wrap">${button('preview',esc(d.filename),d.id)}
      ${button('copyPrior','带入副本',d.id)}
      ${t.drafted_files.length?button('comparePrior','对照本期',d.id):''}</div>`).join('')||'上期未上传材料'}
    ${files.length&&t.drafted_files.length?`<label>本期对照稿 <select class="field" id="compareTo">${t.drafted_files.map(d=>`<option value="${d.id}">${esc(d.filename)}</option>`).join('')}</select></label>`:''}
    </details>`;
}
function detail(keep=false){
  const t=current(), read=$('read'), entry=$('entry'), scroll=keep?read.scrollTop:0;
  $('main').classList.toggle('reading',!!t&&reading);
  const archived=t?.status==='archived', edit=STATE.can_edit&&!archived;
  entry.hidden=!t||!edit;
  if(entry.hidden) entry.replaceChildren();
  summaryObserver?.disconnect();
  if(!t){read.innerHTML='<p class="blank">选中事项后在这里办理</p>';return;}
  const checks=t.checklist||[], logs=t.progress_logs||[], count=checks.filter(x=>x.done).length;
  const received=taskReceivedDate(t), draft=taskDraft(t.id);
  const previousFocus=keep&&read.contains(document.activeElement)?document.activeElement:null;
  const previousDetails=keep&&read.querySelector('.previous')?.open;
  const open=keep&&$('track')?.open, expand=keep&&$('checkEntry')&&!$('checkEntry').hidden, more=keep&&$('allLogs')?.open;
  const changing=edit&&draft.inline;
  const log=(p,i)=>itemRow(p,i,'log',edit,changing);
  const showField=(key,html)=>changing?.kind===key?inlineEditor(changing):html;
  const showRefs=edit&&draft.refs;
  const controls=edit?`${tool('pin',t.is_pinned?'取消置顶':'置顶事项','pin')}${tool('edit','编辑事项','edit')}`:'';
  if(trigger&&read.contains(trigger))closePop();
  read.innerHTML=`<div>
    <div class="row apart wrap task-info"><div class="row">
      <button class="link" id="back" data-a="back">${ico('back')}列表</button>
      ${edit?`<button class="stamp" data-a="status" title="切换待办与进行中">${t.status==='in_progress'?'进行中':'待办'}${ico('down')}</button>`:'<span class="stamp">'+(archived?'已办结':t.status==='in_progress'?'进行中':'待办')+'</span>'}
      <span class="small trim">${esc(category(t.category))}</span>
      ${edit?`<button class="priority" data-a="priority" title="切换优先级">${esc(t.priority||'普通')}</button>`:''}</div>
      <div class="row item-commands ${t.is_pinned?'pinned':''}">${STATE.can_edit?button('agent','复制给 Agent'):''}${controls}${tool('taskMenu','更多事项操作','more')}
      ${edit?button('finish',ico('check')+'办结','','btn border'):STATE.can_edit?button('reopen','恢复办理','','btn border'):''}</div></div>
    ${showField('title',`<h2 id="subject">${copyLabel(t.title,'事项名称')}${edit?tool('editTitle','修改事项名称','edit'):''}</h2>`)}
    <div class="meta task-meta">${showField('deadline',edit?`<button class="change-date" title="修改截止日期和时刻" data-a="deadline">${due(t,true)}${ico('edit')}</button>`:due(t,true))}
      ${t.issuing_org?'<span class="cut"></span>'+copyLabel(t.issuing_org,'来文单位'):''}
      ${t.doc_number?'<span class="cut"></span>'+copyLabel(t.doc_number,'文号'):''}
      ${received?'<span class="cut"></span>'+esc(received)+' 收文':''}</div>
    ${showField('summary',t.summary?summaryBlock(t,edit):edit?button('editSummary','＋ 补充核心要求'):'')}
    ${QuickStore.links('linked_task_id',t.id)}<div id="linkedDates">${linkedSchedules(t)}</div>
    <section class="check-section"><div class="row sect wrap"><h3>办理清单</h3><span class="small">${count} / ${checks.length}</span>
      <div class="right section-ops">${checks.length?tool('copyChecks','复制办理清单','copy'):''}
      ${edit?`${count?button('clearDone','清除已完成','','link subtle'):''}${checks.length?button('clearChecks','清空','','link remove'):''}${button('addCheck',ico('plus')+'添加细项')}`:''}</div></div>
    ${checks.map((c,i)=>itemRow(c,i,'check',edit,changing)).join('')}
    ${edit?`<div class="row" id="checkEntry" ${expand||draft.check?'':'hidden'}><textarea rows="1" id="newCheck" class="field" data-task-id="${t.id}" data-note="check" placeholder="回车添加，可粘贴多行，一行一项" aria-label="添加办理细项">${esc(draft.check||'')}</textarea>${button('saveCheck','添加')}${tool('hideCheck','收起输入框','close')}</div>`:''}</section>
    <section class="docs-section"><div class="row sect wrap"><h3>来文与材料</h3><div class="right section-ops">
      ${STATE.is_localhost?button('folder',ico('folder')+'目录'):''}${edit?button('refs',ico('search')+(showRefs?'收起旧稿':'找旧稿'))+button('write',ico('edit')+'双栏写稿'):''}</div></div>
      ${showRefs?`<div class="inline-refs">${referenceSearchHtml(t,true)}</div>`:''}
      <div class="file-pair">${fileColumn(t,'incoming',edit)}${fileColumn(t,'draft',edit)}</div>
      ${edit?previousFiles(t):''}</section>
    <section ${prefs.logs||changing?.kind==='log'?'':'hidden'}><div class="row sect wrap"><h3>办理进展</h3><span class="small">${logs.length} 条</span>
      <div class="right section-ops">${logs.length?tool('copyLogs','复制全部进展','copy'):''}
      ${edit&&logs.length?button('clearLogs','清空','','link remove'):''}
      ${edit?button('focusNote',ico('plus')+'记进展'):''}</div></div>
      <ol id="logs">${logs.slice(0,3).map(log).join('')||'<li class="small">还没有进展记录</li>'}</ol>
      ${logs.length>3?`<details id="allLogs" ${more||changing?.kind==='log'?'open':''}><summary>更早的 ${logs.length-3} 条进展</summary><ol>${logs.slice(3).map((p,i)=>log(p,i+3)).join('')}</ol></details>`:''}
    </section>${tracking(t,open)}
    <div class="tools">${edit?button('schedule',ico('calendar')+'建日程')+button('track','催报与回执'):''}${button('brief','复制办理摘要')}${button('notice','来文原文')}</div></div>`;
  if($('taskSummary')){
    measureSummary();
    summaryObserver?.observe($('taskSummary'));
    requestAnimationFrame(measureSummary);
  }
  if(showRefs)$('queueRefQuery_'+t.id).value=draft.query||'';
  if(changing&&!$('inlineText')){
    // 另一窗口刚删除了这条内容时，仍让用户取回输入。
    read.firstElementChild.insertAdjacentHTML('afterbegin','<p>原记录已变更，请复制保留输入后取消修改。</p>'+inlineEditor(changing));
  }
  read.scrollTop=scroll;
  if(previousDetails&&read.querySelector('.previous'))read.querySelector('.previous').open=true;
  if(previousFocus){
    const pa=previousFocus.dataset?.a, pv=previousFocus.dataset?.v;
    const next=previousFocus.dataset.track ? read.querySelector('[data-track="'+previousFocus.dataset.track+'"]') :
      previousFocus.id?$(previousFocus.id):
      (pa?read.querySelector('[data-a="'+pa+'"][data-v="'+CSS.escape(pv||'')+'"]'):null);
    if(next){
      next.focus({preventScroll:true});
      if(previousFocus.selectionStart!=null&&next.setSelectionRange)next.setSelectionRange(previousFocus.selectionStart,previousFocus.selectionEnd);
    }
  }
  if(!entry.hidden&&($('note')?.dataset.taskId!==String(t.id)||entry.dataset.key!==taskNoteKey(t.id))){
    entry.dataset.key=taskNoteKey(t.id);
    entry.innerHTML=`<div class="row"><textarea id="note" aria-label="记录进展" rows="1" data-note="progress" data-task-id="${t.id}" placeholder="记录进展…  Ctrl + Enter 提交">${esc(draft.progress||'')}</textarea>${button('post','记录','','btn primary').replace('<button','<button id="post"')}</div>`;
  }
  draftChanged(t.id);
}

function tracking(t,open){
  const {units=[],receipts=[]}=t.tracking||{}, edit=STATE.can_edit;
  const n=taskDraft(t.id), missing=units.filter(u=>!u.received);
  if(!edit&&!units.length&&!receipts.length) return '';
  return `<details class="tracking" id="track" ${open?'open':''}>
    <summary>单位催报 · 待收 ${missing.length} / ${units.length}　报送回执 ${receipts.filter(r=>!r.voided).length}</summary>
    ${missing.length?button('missing','复制未收名单'):''}
    ${units.map((u,i)=>`<div class="unit"><strong>${esc(u.name)}</strong>
      <span class="small">${u.received?'已收 '+esc(u.received):'待收'} · ${u.contact?'上次联系 '+esc(u.contact):'尚未联系'}</span>
      ${edit?'<div class="tools">'+button('received',u.received?'撤回签收':'标记已收',i)+button('contact','刚刚联系',i)+button('remove','移除',i)+'</div>':''}</div>`).join('')}
    ${edit?`<div class="row"><textarea class="field" rows="2" data-track="names" aria-label="单位名单" placeholder="每行一个单位">${esc(n.names||'')}</textarea>${button('units','添加单位')}</div>`:''}
    ${receipts.map((r,i)=>`<div class="unit">${esc(r.date)} · ${esc(r.note)} · ${esc(r.filename)}
      <div class="small">${r.voided?'已作废':t.drafted_files.some(d=>d.id===r.id&&d.content_hash===r.content_hash)?'与登记版本一致':'原文件已变更或移出'} ${edit&&!r.voided?button('void','作废回执',i):''}</div></div>`).join('')}
    ${edit&&t.drafted_files.length?`<div class="row wrap" style="margin-top:12px">
      <select class="field" aria-label="报送定稿" data-track="doc"><option value="">选择实际报送的定稿</option>
      ${t.drafted_files.map(d=>`<option value="${d.id}" ${String(d.id)===n.doc?'selected':''}>${esc((d.sub_folder?d.sub_folder+'/':'')+d.filename)}</option>`).join('')}</select>
      <input aria-label="报送日期" type="date" class="field" data-track="date" max="${localDateStr()}" value="${esc(n.date||localDateStr())}">
      <input aria-label="回执依据" class="field" data-track="receipt" placeholder="回执编号或签收依据" value="${esc(n.receipt||'')}">
      ${button('receipt','登记报送回执','','btn border')}</div>`:edit?'<p class="small">先添加已报送的材料，再选择定稿登记回执。</p>':''}
  </details>`;
}
async function revise(t,action,index){
  const n=taskDraft(t.id);
  const tracking={action,index,name:t.tracking.units[index]?.name,names:n.names||'',doc:n.doc,
    date:n.date||localDateStr(),note:n.receipt};
  if(action==='remove'||action==='void'){
    const ok=await showCustomDialog({title:action==='remove'?'移除催报单位':'作废报送回执',
      message:action==='remove'?tracking.name:t.tracking.receipts[index].note,danger:true});
    if(!ok?.confirmed)return;
  }
  const result=await apiFetch('/api/tasks/'+t.id,{method:'PUT',body:JSON.stringify({tracking,tracking_revision:t.tracking_revision})});
  if(action==='units'&&n.names===tracking.names)n.names='';
  if(action==='receipt'&&n.receipt===tracking.note){n.receipt='';n.doc='';n.date='';}
  updateSingleTaskInStateAndDOM(result.task,false);
  showToast('已保存');
}
async function finish(t){
  if(!STATE.can_edit||_taskBatchBusy)return;
  if(hasDraft(t.id)){
    showToast('请先保存或取消本事项的草稿');
    if(selected===t.id) $(taskDraft(t.id).inline?'inlineText':taskDraft(t.id).check?'newCheck':'note')?.focus();
    return;
  }
  const left=(t.checklist||[]).filter(c=>!c.done);
  const links=(STATE.schedules||[]).filter(s=>Number(s.task_id)===t.id&&!s.is_deleted&&!['done','cancelled'].includes(s.status));
  const missing=(t.tracking?.units||[]).filter(u=>!u.received);
  const msg=[t.title, left.length?'未完成 '+left.length+' 项\n'+left.map(c=>'· '+c.text).join('\n'):'清单已核对',
    missing.length?'仍有 '+missing.length+' 个单位未收':'',
    links.length?'以下日程将一起完成\n'+links.map(s=>'· '+s.start_date+' '+s.title).join('\n'):'','移至已办结，保留清单和材料。'].filter(Boolean).join('\n');
  const confirm=showCustomDialog({title:'确认办结',message:msg});
  $('customDialogConfirmBtn').textContent=left.length||missing.length?'仍然办结':'确认办结';
  const ok=await confirm;
  if(!ok?.confirmed||hasDraft(t.id))return;
  setTaskBatchBusy(true);
  try {
    const res=await apiFetch('/api/tasks/batch',{method:'POST',body:JSON.stringify({action:'archive',task_ids:[t.id],
      expected_tasks:[{id:t.id,title:t.title,status:t.status}]})});
    if(!res.undo_token) throw new Error('请刷新核对办理状态');
    rememberArchiveReceipt({token:res.undo_token,expires:res.undo_expires,message:'已办结 1 项',taskId:t.id});
    const idx=_visibleTaskIds.indexOf(t.id);
    if(selected===t.id) selected=_visibleTaskIds[idx+1]||_visibleTaskIds[idx-1]||0;
    await loadBootstrap();
  } finally { setTaskBatchBusy(false); }
}
function hideRail(){
  $('rail').classList.remove('open');
  $('menu').setAttribute('aria-expanded','false');
  $('navCover').hidden=true;
}
function closePop(restore=false){
  if(!trigger)return;
  pop.hidden=true;
  pop.replaceChildren();
  trigger.setAttribute('aria-expanded','false');
  if(restore)trigger.focus({preventScroll:true});
  trigger=null;
}
function popup(b,html){
  if(trigger===b)return closePop(true);
  closePop();
  trigger=b;
  b.setAttribute('aria-expanded','true');
  pop.innerHTML=html;
  pop.style.maxHeight='';
  pop.hidden=false;
  const rect=b.getBoundingClientRect();
  pop.style.right=Math.max(8,Math.min(innerWidth-pop.offsetWidth-8,innerWidth-rect.right))+'px';
  const below=innerHeight-rect.bottom-16, up=below<Math.min(pop.scrollHeight,295)&&rect.top>below;
  pop.style.maxHeight=Math.max(80,up?rect.top-16:below)+'px';
  pop.style.top=(up?Math.max(8,rect.top-pop.offsetHeight-7):rect.bottom+7)+'px';
  (pop.querySelector('input')||pop.querySelector('button'))?.focus({preventScroll:true});
}
function options(b){
  const extra=prefs.hidden.filter(k=>k!=='memories'&&k!=='memories');
  const edits=STATE.can_edit;
  popup(b,`<strong>${STATE.is_localhost?'本机资料库':edits?'局域网 · 可编辑':'局域网 · 只读'} · v${esc(STATE.version)}</strong>
    ${button('custom',ico('sliders')+'自定义工作台','display')}
    ${edits?button('manageCats',ico('folder')+'分类管理',STATE.activeMainTab==='archives'?'archive':'task')+button('settings',ico('gear')+'系统设置')+button('view',ico('book')+'记忆与规则','memories'):''}
    ${STATE.is_localhost?'':button('mode',edits?'退出编辑':'进入编辑')}
    <hr>${button('zoom',prefs.large?'标准字号':'大字阅读')}${button('theme',document.body.classList.contains('dark-mode')?'浅色模式':'护眼模式')}
    ${button('refresh','刷新数据')}${edits?button('sync','同步本地资料')+button('root',STATE.is_localhost?'打开本地资料库':'复制资料库路径'):''}
    ${STATE.lan_url?button('lan','复制局域网链接'):''}
    ${extra.length?'<hr><strong>其他栏目</strong>'+extra.map(k=>button('view',esc(label(k)),k)).join(''):''}
    <hr>${button('shortcut','快捷键')}${button('help','操作说明')}`);
}
function quickFilters(b){
  const select=(source,name,key)=>`<label>${name}<select class="field" id="${key}">${[...source.options].map(o=>
    `<option value="${esc(o.value)}" ${o.selected?'selected':''}>${esc(o.textContent)}</option>`).join('')}</select></label>`;
  popup(b,`<form id="filterForm"><strong>筛选事项与附件</strong>
    <input id="filterName" class="field" placeholder="事项、文号、进展、附件" aria-label="筛选词" value="${esc($('minQuickFilterInput').value)}">
    ${select($('wbCatFilter'),'业务分类','filterCat')}${select($('wbCompactStatus'),'状态','filterStatus')}
    <label>附件类型<select class="field" id="filterExt">${[...$('minExtPills').children].map(el=>
      `<option value="${el.dataset.ext}" ${STATE.minExtFilter===el.dataset.ext?'selected':''}>${esc(el.textContent)}</option>`).join('')}</select></label>
    <div class="row apart"><button type="button" data-a="resetFilter" class="link">清除筛选</button><button class="btn primary">应用筛选</button></div></form>`);
}
pop.onsubmit=e=>{
  e.preventDefault();
  $('wbCatFilter').value=$('filterCat').value;
  $('minQuickFilterInput').value=$('filterName').value;
  STATE.minQuickKw=$('filterName').value.trim().toLowerCase();
  STATE.minExtFilter=$('filterExt').value;
  for(const b of $('minExtPills').children)b.classList.toggle('active',b.dataset.ext===STATE.minExtFilter);
  const status=$('filterStatus').value;
  closePop(true);
  filter(status);
  findTasks();
};
function navigate(v){
  if(v==='quick'||v==='archives'||v==='records'){
    const isArch=v!=='quick';
    if(isArch&&STATE.activeMainTab==='archives'&&!STATE.quickOnly&&!Shelf.currentCategory()){
      expandedGroup=expandedGroup==='archives'?'':'archives';
      drawNav();
      return;
    }
    if(isArch){expandedGroup='archives';lastActiveGroup='archives';}
    return Shelf.navigate(v);
  }
  if(v==='library'){
    if(STATE.activeMainTab==='library'){
      if(STATE.libCategoryFilter){
        expandedGroup='library';
        selectLibCategory('');
        return;
      }
      expandedGroup=expandedGroup==='library'?'':'library';
      drawNav();
      return;
    }
    expandedGroup='library';lastActiveGroup='library';
    return switchMainTab('library');
  }
  if(!taskViews.includes(v)){
    expandedGroup='';lastActiveGroup=v;
    return switchMainTab(v);
  }
  const was=STATE.taskStatusFilter, prev=taskViews.includes(was)?was:'active';
  if(isTask()&&prev===v){
    if($('wbCatFilter').value){
      expandedGroup=catSections.includes(v)?v:'';
      $('wbCatFilter').value='';
      return filter(v==='active'?lastFilter:v);
    }
    if(catSections.includes(v)){
      expandedGroup=expandedGroup===v?'':v;
      drawNav();
      return;
    }
  }
  expandedGroup=catSections.includes(v)?v:'';
  lastActiveGroup=v;
  if(!isTask()&&prev===v)return switchMainTab('workbench');
  const keepCat=$('wbCatFilter').value;
  if(prev==='active'&&v!=='active')lastFilter=was;
  const restore=prev!=='active'&&v==='active';
  if(!isTask())switchMainTab('workbench');
  clearQuick();
  $('wbCatFilter').value=keepCat;
  return filter(restore&&['overdue','today','soon','urgent','due','in_progress','pending'].includes(lastFilter)?lastFilter:v);
}
function create(key){
  if(!STATE.can_edit)return toggleEditMode();
  if(key==='schedule')return newScheduleFromHere();
  if(key==='quick')return QuickStore.open();
  if(key==='archives'||key==='records')return QuickStore.open(null,{quick:false});
  return toggleOmniboxPanel(true);
}
let cursor=new Date();
function calendar(){
  const side=$('agendaSide'), month=STATE.schViewMode==='month';
  side.hidden=month||!prefs.calendar;
  $('agendaLayout').classList.toggle('with-calendar',!side.hidden);
  if(side.hidden)return;
  const y=cursor.getFullYear(),m=cursor.getMonth();
  const today=localDateStr(), start=new Date(y,m,1);
  const first=_shiftIsoDate(y+'-'+String(m+1).padStart(2,'0')+'-01',-((start.getDay()+6)%7));
  const days=Array.from({length:42},(_,i)=>{
    const day=_shiftIsoDate(first,i);
    return `<button data-day="${day}" aria-label="${day}" class="${+day.slice(5,7)!==m+1?'muted':''}" aria-current="${day===today?'date':'false'}" aria-pressed="${STATE.schRange==='date'&&day===_schSelectedDay}">${+day.slice(8)}</button>`;
  });
  side.innerHTML=`<div class="mini-head"><strong>${y} 年 ${m+1} 月</strong><button data-step="-1" aria-label="上个月">‹</button><button data-step="0">今天</button><button data-step="1" aria-label="下个月">›</button></div>
    <div class="mini-grid">${[...'一二三四五六日'].map(d=>'<span>'+d+'</span>').join('')}${days.join('')}</div>
    <div id="dayInfo"></div>`;
  dayInfo();
}
function dayInfo(){
  const el=$('dayInfo');
  if(!el)return;
  const day=STATE.schRange==='date'?_schSelectedDay:localDateStr();
  const rows=(STATE.schRange==='date'?_schWindowRows:STATE.schedules).filter(s=>
    s.status==='pending'&&!s.is_deleted&&(STATE.schShowWeak||!s.is_auto_weak)&&
    (!$('schCatFilter').value||s.category===$('schCatFilter').value)&&_scheduleCoversDate(s,day));
  el.innerHTML=`<strong>${day===localDateStr()?'今天':esc(day)} · 待进行 ${rows.length}</strong>`+
    rows.slice(0,5).map(s=>`<button data-item="${s.id}"><time>${esc(_formatScheduleTimeLabel(s))}</time>${esc(s.title)}</button>`).join('');
}
$('agendaSide').onclick=e=>{
  const b=e.target.closest('button');
  if(!b)return;
  if(b.dataset.item)return locateScheduleItem(+b.dataset.item);
  if(b.dataset.day){
    cursor=new Date(b.dataset.day+'T12:00:00');
    return showScheduleDay(b.dataset.day);
  }
  const step=+b.dataset.step;
  cursor=step?new Date(cursor.getFullYear(),cursor.getMonth()+step,1):new Date();
  if(!step)return setScheduleRange('today');
  calendar();
  $('agendaSide').querySelector('[data-step="'+step+'"]').focus({preventScroll:true});
};
function select(id){
  $('deadlineEditorNotice').hidden=true;
  selected=Number(id); reading=true;
  let row;
  $('list').querySelectorAll('[data-a=select]').forEach(b=>{
    const on=Number(b.dataset.v)===selected;
    if(on)row=b;
    b.setAttribute('aria-current',String(on));
  });
  detail();
  row?.scrollIntoView({block:'nearest'});
  if(!wide.matches)$('back').focus();
  else row?.focus({preventScroll:true});
}
let lookupSeq=0, lookupTimer, lookupController, lookupQuery='', taskHits={}, lookupStage='idle';
function lookupHit(id){
  return STATE.minQuickKw&&STATE.minQuickKw===lookupQuery?taskHits['t'+id]:null;
}
function lookupPhase(){return STATE.minQuickKw&&STATE.minQuickKw===lookupQuery?lookupStage:'idle';}
function cancelTaskLookup(){
  clearTimeout(lookupTimer);
  lookupSeq++;
  lookupController?.abort();
  lookupController=null;
}
function findTasks(){
  cancelTaskLookup();
  const q=STATE.minQuickKw, seq=lookupSeq;
  taskHits={};lookupQuery=q;
  lookupStage=q?'loading':'idle';
  if(!q)return;
  lookupTimer=setTimeout(async()=>{
    const ctrl=typeof AbortController==='function'?new AbortController():null;
    lookupController=ctrl;
    const timeout=ctrl?setTimeout(()=>ctrl.abort(),12000):null;
    try{
      const {hits}=await apiFetch('/api/lookup?scope=tasks&q='+encodeURIComponent(q),ctrl?{signal:ctrl.signal}:{timeoutMs:12000});
      if(seq!==lookupSeq||q!==STATE.minQuickKw)return;
      taskHits=hits||{};lookupStage='ready';
    }catch(_){
      if(seq!==lookupSeq||q!==STATE.minQuickKw)return;
      lookupStage='degraded';
    }finally{
      if(timeout)clearTimeout(timeout);
      if(lookupController===ctrl)lookupController=null;
    }
    if(isTask())renderTasks({keepEditorId:editingTaskId()});else DIRTY_TABS.workbench=true;
  },230);
}
function searchHere(){
  const value=$('queueQuery').value;
  if(value===$('minQuickFilterInput').value)return;
  $('minQuickFilterInput').value=value;
  STATE.minQuickKw=value.trim().toLowerCase();
  findTasks();
  renderTasks();
}
$('queueCatSelect')?.addEventListener('change',e=>{$('wbCatFilter').value=e.target.value;sync();renderTasks();});
$('queueQuery').addEventListener('input',e=>{if(!e.isComposing)searchHere();});
$('queueQuery').addEventListener('compositionend',searchHere);
$('queueQuery').addEventListener('keydown',e=>{
  if(e.isComposing||e.keyCode===229)return;
  if(e.key==='Escape'&&e.target.value){e.preventDefault();e.target.value='';searchHere();}
  if(e.key==='ArrowDown'||e.key==='Enter'){
    e.preventDefault();
    const item=$('list').querySelector('[aria-current=true]');
    if(item){item.focus();if(e.key==='Enter')item.click();}
  }
});
function clearQuick(){
  cancelTaskLookup();taskHits={};lookupQuery='';lookupStage='idle';
  $('queueQuery').value='';
  STATE.minQuickKw=STATE.minExtFilter='';
  $('minQuickFilterInput').value='';
  document.querySelectorAll('#minExtPills .min-ext-pill').forEach(b=>b.classList.toggle('active',b.dataset.ext===''));
}
function filter(status,id){
  if(!id) reading=false;
  return setTaskStatusFilter(status,document.querySelector('#wbStatusPills [data-status="'+status+'"]'),id);
}
function go(id){
  const t=STATE.tasks.find(x=>x.id===id);
  if(!t)return;
  if(!isTask())switchMainTab('workbench');
  clearQuick();
  $('wbCatFilter').value='';
  return filter(t.status==='archived'?'archived':'active',id);
}
function created(t){
  if(!$('omniText').value.trim()&&!intakeSnapshot().files.length)toggleOmniboxPanel(false);
  if(!t.intake_info?.unread_files?.length){
    $('taskCreatedNotice').hidden=true;
    showToast('已登记 · '+t.title);
  } else $('omniCreatedMessage').textContent+=' 以下附件未读取正文，请人工核对期限。'+t.intake_info.unread_files.join('、');
  go(t.id);
}
function density(on){
  $('dense').setAttribute('aria-pressed',String(on));$('list').classList.toggle('dense',on);
  $('dense').textContent=on?'标准':'紧凑';
}
function zoom(on){
  $('zoom').setAttribute('aria-pressed',String(on));root.classList.toggle('large',on);
  $('zoom').title=on?'标准字号':'大字阅读';document.body.classList.toggle('large-text',on);
}
async function act(b){
  const a=b.dataset.a, v=b.dataset.v, t=current();
  if(a==='menu'){
    closePop();
    if($('navCover').hidden){
      $('rail').classList.add('open');$('navCover').hidden=false;
      $('menu').setAttribute('aria-expanded','true');
      ($('nav').querySelector('[aria-current=page]:not([hidden])')||layerControls($('rail'))[0]).focus();
    }else{hideRail();$('menu').focus();}
    return;
  }
  if(a==='options')return options(b);
  if(a==='newMenu')return popup(b,Object.entries(creates).map(([key,title])=>button('create',title,key)).join(''));
  if(a==='quick')return quickFilters(b);
  if(a==='download'){setTimeout(()=>closePop(true),0);return;}
  if(pop.contains(b))closePop(true);
  const keepRail=a==='view'&&catSections.includes(v)&&((v==='library'&&STATE.activeMainTab==='library'&&!STATE.libCategoryFilter)||
    (v==='archives'&&STATE.activeMainTab==='archives'&&!STATE.quickOnly&&!Shelf.currentCategory())||
    (isTask()&&((v==='active'&&!['archived','all'].includes(STATE.taskStatusFilter))||(v==='archived'&&STATE.taskStatusFilter==='archived')||(v==='all'&&STATE.taskStatusFilter==='all'))&&!$('wbCatFilter').value));
  if(!keepRail){
    if(!$('navCover').hidden)$('menu').focus();
    hideRail();
  }
  switch(a){
    case 'custom':return WorkspacePrefs.open(v);
    case 'collapse':save({collapsed:!prefs.collapsed});appearance();return drawNav();
    case 'zoom':save({large:!prefs.large});return zoom(prefs.large);
    case 'density':save({dense:!prefs.dense});return density(prefs.dense);
    case 'lan':return copyLanUrl();
    case 'modeView':return changeView(v);
    case 'resetFilter':clearQuick();$('wbCatFilter').value='';return filter('active');
    case 'help':return showCustomDialog({title:'操作说明',message:'点选事项后在右侧办理。单击右侧标题、单位或文号即可复制，点击期限可调整日期。双击细项、进展或核心要求修改，Enter 保存，Shift + Enter 换行。多行细项粘贴后可一次添加。\n\n文件可分栏拖入或跨栏移动，右键打开文件操作，F2 改名。上下键切换事项，窄屏按 Esc 返回。Ctrl + Enter 提交进展。切换事项时草稿会保留，关闭页面前请先提交。\\n\\nCtrl + K 全库搜索，N 收文登记，C 新建日程，Q 随手存。零散资料可拖到随手存按钮，或在随手存中粘贴文字和截图。\\n\\n左下角自定义导航可调整栏目和显示偏好。隐藏的栏目仍能从右上角设置进入。'});
    case 'select':return select(v);
    case 'back':reading=false;$('main').classList.remove('reading');$('list').querySelector('[aria-current=true]')?.focus();break;
    case 'search':$('globalSearchInput').focus();$('globalSearchInput').select();return;
    case 'new':return create(prefs.primary);
    case 'create':return create(v);
    case 'view':return navigate(v);
    case 'category':
      expandedGroup='active';lastActiveGroup='active';
      if(!isTask())switchMainTab('workbench');
      $('wbCatFilter').value=v;return filter('active');
    case 'statusSeg':{
      if(!taskViews.includes(v))return;
      expandedGroup=v;lastActiveGroup=v;
      if(!isTask())switchMainTab('workbench');
      return filter(v);
    }
    case 'navCat':{
      const grp=b.dataset.group;
      expandedGroup=grp;lastActiveGroup=grp;
      if(grp==='archives')return Shelf.selectCategory(v);
      if(grp==='library'){
        STATE.libCategoryFilter=v;STATE.libPage=1;
        if(STATE.activeMainTab!=='library')return switchMainTab('library');
        drawNav();return renderLibrary();
      }
      if(!isTask())switchMainTab('workbench');
      $('wbCatFilter').value=v;
      return filter(grp==='archived'?'archived':grp==='all'?'all':'active');
    }
    case 'manageCats':
      return Shelf.openCategoryManager(v==='task'?'task':'archive');
    case 'filter':return filter(v);
    case 'stage':return window.StagingTray?.toggle(+v);
    case 'groupByCat':groupByCat=!groupByCat;try{localStorage.setItem('gw_desk_group_cat',groupByCat?'1':'0');}catch{}return renderTasks({anchorId:selected,keepReading:reading,keepEditorId:editingTaskId()});
    case 'retryLookup':findTasks();return renderTasks();
    case 'clear':clearQuick();$('wbCatFilter').value='';drawNav();return renderTasks();
    case 'batch':multi=!multi;if(!multi)clearTaskSelection();return renderTasks();
    case 'sync':return triggerDiskSync();
    case 'settings':return openSettingsModal();
    case 'mode':return toggleEditMode();
    case 'theme':return toggleTheme();
    case 'root':return openOrCopyWorkspaceRoot();
    case 'shortcut':return openShortcutModal();
    case 'refresh':
      b.disabled=true;
      try{await loadBootstrap();}finally{b.disabled=false;}
      break;
    case 'agent':return copyAgentDraftingPrompt(t.id);
    case 'edit':return openEditTaskModal(t.id);
    case 'taskMenu':return popup(b,
      button('brief','复制办理摘要')+button('notice','来文原文')+button('path','复制目录路径')+
      `<a class="link" data-a="download" href="/api/tasks/${t.id}/zip">下载事项包</a>`+
      (STATE.can_edit&&t.status!=='archived'?'<hr>'+button('schedule','新建关联日程')+button('saveRelated','存关联资料')+button('track','催报与回执')+button('deleteTask','删除事项','','link remove'):''));
    case 'pin':
      await toggleTaskPin(t.id,!t.is_pinned);
      if(active()&&selected===t.id)$('list').querySelector('[aria-current=true]')?.scrollIntoView({block:'nearest'});
      return;
    case 'priority':return cycleTaskPriority(t.id,t.priority||'普通');
    case 'status':return popup(b,button('setStatus','待办','pending')+button('setStatus','进行中','in_progress'));
    case 'setStatus':return quickChangeStatus(t.id,v);
    case 'deleteTask':return deleteCurrentTask(t.id);
    case 'brief':return copyHumanTaskSummary(t.id);
    case 'path':return copyTaskFolderPath(t.id);
    case 'notice':return previewTaskRawNotice(t.id);
    case 'openDate':return locateScheduleItem(+v);
    case 'editTitle':return beginEdit(t,'title');
    case 'toggleSummary':{
      const expanded=b.getAttribute('aria-expanded')!=='true';
      if(expanded)expandedSummaries.set(taskNoteKey(t.id),t.summary);
      else expandedSummaries.delete(taskNoteKey(t.id));
      $('taskSummary').classList.toggle('folded',!expanded);
      b.setAttribute('aria-expanded',String(expanded));
      b.textContent=expanded?'收起':'展开';
      return;
    }
    case 'foldFolder':return toggleMatFolder(t.id,v,b.closest('.attachment-group'));
    case 'saveRelated':return QuickStore.open(null,{quick:false,task:t.id});
    case 'editSummary':return beginEdit(t,'summary');
    case 'deadline':return beginEdit(t,'deadline');
    case 'today':case 'tomorrow':case 'noDate':{
      const d=taskDraft(t.id).inline;
      if(!d||d.busy)return;
      d.text=$('inlineText').value=a==='noDate'?'':_shiftIsoDate(localDateStr(),a==='today'?0:1);
      if(!d.text)d.time=$('inlineTime').value='';
      return;
    }
    case 'editRow':return beginEdit(t,b.closest('[data-kind]').dataset.kind,+v);
    case 'saveEdit':return saveEdit(t);
    case 'cancelEdit':if(!taskDraft(t.id).inline?.busy){delete taskDraft(t.id).inline;detail(true);}return;
    case 'copyChecks':return copyText(t.checklist.map(c=>(c.done?'☑ ':'☐ ')+c.text).join('\n'),'已复制办理清单');
    case 'copyLogs':return copyText(t.progress_logs.map(p=>p.time+'  '+p.text).join('\n'),'已复制办理进展');
    case 'clearLogs':case 'clearChecks':case 'clearDone':case 'removeRow':{
      const isLog=a==='clearLogs'||b.closest('[data-kind]')?.dataset.kind==='log';
      if(taskDraft(t.id).inline?.kind===(isLog?'log':'check'))return showToast('请先保存或取消当前修改');
      if(a==='clearLogs')return clearAllProgress(t.id);
      if(a==='clearChecks')return clearAllChecklist(t.id);
      if(a==='clearDone')return clearDoneChecklist(t.id);
      return isLog?deleteProgressItem(t.id,t.progress_logs[+v].id):deleteCheckItem(t.id,t.checklist[+v].id);
    }
    case 'hideCheck':$('checkEntry').hidden=true;return;
    case 'focusNote':return $('note')?.focus();
    case 'fileMenu':return fileMenu(b,t,[...t.incoming_files,...t.drafted_files].find(d=>d.id===+v),STATE.can_edit&&t.status!=='archived');
    case 'renameFile':return renameDocByIdPrompt(+v);
    case 'removeFile':return deleteDocQuick(+v);
    case 'reveal':return openLocalPath('folder',+v);
    case 'copyFilename':return copyText(STATE.documents.find(d=>d.id===+v)?.filename,'已复制文件名');
    case 'swap':return swapFileRole(+v,t.incoming_files.some(d=>d.id===+v)?'draft':'incoming');
    case 'moveTo':{const [id,folder]=JSON.parse(v);return moveDocToFolder(id,t.id,folder);}
    case 'createFolder':return createTaskFolderPrompt(t.id);
    case 'folderMenu':return popup(b,button('uploadFolder','添加文件',v)+button('renameFolder','重命名文件夹',v)+button('deleteFolder','解散文件夹',v,'link remove'));
    case 'renameFolder':return renameTaskFolderPrompt(t.id,v);
    case 'deleteFolder':return deleteTaskFolderPrompt(t.id,v);
    case 'post':return submitTaskNote(t.id,$('note'));
    case 'addCheck':$('checkEntry').hidden=false;$('newCheck').focus();$('checkEntry').scrollIntoView({block:'nearest'});break;
    case 'saveCheck':return submitTaskNote(t.id,$('newCheck'));
    case 'preview':return openDocPreview(+v);
    case 'folder':return openTaskLocalFolder(t.id);
    case 'local':return openLocalPath('file',+v);
    case 'copyPrior':return copyRefDocToTask(t.id,+v);
    case 'comparePrior':return compareDocuments(+v,Number($('compareTo').value));
    case 'refs':{
      const draft=taskDraft(t.id);
      draft.refs=!draft.refs;
      detail(true);
      if(draft.refs){
        $('queueRefQuery_'+t.id)?.focus();
        if(!STATE.taskRefsCache[t.id]&&!_refQueries.has(taskNoteKey(t.id)))await loadTaskReferences(t.id);
      }
      return;
    }
    case 'write':return openOnlineEditorForTask(t.id,true);
    case 'schedule':return openScheduleModalForTask(t.id);
    case 'incoming':case 'draft':case 'uploadFolder':{
      const file=document.createElement('input');file.type='file';file.multiple=true;
      file.onchange=()=>uploadTaskFiles(t.id,a==='incoming'?'incoming':'draft',file.files,a==='uploadFolder'?v:'').catch(err=>showToast('添加失败，'+err.message));
      file.click();break;
    }
    case 'finish':return finish(t);
    case 'reopen':
      await quickChangeStatus(t.id,'in_progress');
      if(current()?.status!=='archived')return go(t.id);
      break;
    case 'track':$('track').open=true;$('track').scrollIntoView({block:'nearest'});break;
    case 'missing':return copyText(t.tracking.units.filter(u=>!u.received).map(u=>u.name).join('\n'),'已复制待收名单');
    case 'units':case 'contact':case 'received':case 'remove':case 'receipt':case 'void':
      b.disabled=true;try{return await revise(t,a,+v);}finally{b.disabled=false;}
  }
}
const dropZone=e=>e.target.closest('.attachment-group[data-folder],.file-well');
const clearDrag=()=>root.querySelectorAll('.drag-over').forEach(el=>el.classList.remove('drag-over'));
root.addEventListener('dragstart',e=>{
  const file=e.target.closest('.attachment[draggable]');
  if(file){
    const well=file.closest('.file-well');
    onTaskFileDragStart(e,+file.dataset.file,+well.dataset.owner,well.dataset.role);
  }
});
root.addEventListener('dragleave',e=>{
  const zone=dropZone(e);
  if(zone&&(!e.relatedTarget||!zone.contains(e.relatedTarget)))zone.classList.remove('drag-over');
});
root.addEventListener('dragend',clearDrag);
root.addEventListener('drop',e=>{
  clearDrag();
  const zone=dropZone(e), t=current();
  if (zone) {
    e.preventDefault();
    _dragDepth=0; $('globalDropOverlay')?.classList.remove('active');
    const well=zone.closest('.file-well');
    if(!STATE.can_edit||!t||t.status==='archived'||+well.dataset.owner!==t.id)return showToast('当前事项不可添加文件');
    if(e.dataTransfer.getData('text/gw-doc-id')&&+e.dataTransfer.getData('text/gw-doc-task')!==t.id)return showToast('请在同一事项内移动文件');
    handleFileColDrop(e,t.id,well.dataset.role,zone.dataset.folder||'').catch(err=>showToast('文件操作失败，'+err.message));
    return;
  }
  if (!STATE.can_edit||!e.dataTransfer?.files?.length) return;
  e.preventDefault();
  if(e.target.closest('#quickSave'))return QuickStore.open(e.dataTransfer.files);
  if(e.target.closest('#read')&&t&&t.status!=='archived'){
    return showToast('请将文件直接拖入右侧「来文原件」或「我写的材料」投放区');
  }
  if(prefs.drop==='quick')return QuickStore.open(e.dataTransfer.files);
  toggleOmniboxPanel(true);
  handleOmniboxDrop(e);
});
root.addEventListener('dragover',e=>{
  const zone=dropZone(e);
  const hasFiles=Array.from(e.dataTransfer?.types||[]).includes('Files');
  const isInternal=Array.from(e.dataTransfer?.types||[]).includes('text/gw-doc-id');
  if(zone&&(hasFiles||isInternal)){
    e.preventDefault();
    if(STATE.can_edit&&current()?.status!=='archived'&&!zone.classList.contains('drag-over')){
      clearDrag();zone.classList.add('drag-over');
    }
  }else if(hasFiles&&STATE.can_edit&&e.target.closest('#quickSave,#list,#qhead')){
    e.preventDefault();
  }
});
root.addEventListener('contextmenu',e=>{
  const b=e.target.closest('.attachment')?.querySelector('[data-a=fileMenu]');
  if(b){e.preventDefault();b.click();}
});
root.addEventListener('dblclick',e=>{
  if(!STATE.can_edit||current()?.status==='archived')return;
  if(e.target.matches('.item-text'))e.target.closest('.item-row').querySelector('[data-a=editRow]')?.click();
  if(e.target.matches('.summary>span'))beginEdit(current(),'summary');
});
root.addEventListener('click',e=>{
  const b=e.target.closest('[data-a]');
  if(b)act(b).catch(err=>showToast(err.message||'操作未确认，请重试'));
});
root.addEventListener('change',e=>{
  if(e.target.id==='sort')setTaskSort(e.target.value);
  if(e.target.dataset.check!==undefined){
    const t=current(), check=t.checklist[+e.target.dataset.check];
    toggleCheckItem(t.id,check.id,e.target).then(()=>$('read').querySelector('[data-check="'+e.target.dataset.check+'"]')?.focus({preventScroll:true}));
  }
});
root.addEventListener('input',e=>{
  const k=e.target.dataset.track;
  if(k)taskDraft(selected)[k]=e.target.value;
  if(e.target.dataset.note==='query')taskDraft(selected).query=e.target.value;
  if(e.target.closest('.desk-edit')){
    const d=taskDraft(selected).inline;
    if(d)d[e.target.id==='inlineTime'?'time':'text']=e.target.value;
  }
  if(['newCheck','note'].includes(e.target.id)){
    e.target.style.height='auto';
    e.target.style.height=Math.min(e.target.scrollHeight+2,145)+'px';
  }
});
root.addEventListener('keydown',e=>{
  if(e.isComposing||e.keyCode===229||e.defaultPrevented)return;
  if(!pop.hidden){
    if(e.key==='Escape'){e.preventDefault();closePop(true);}
    if(e.key==='Tab')trapLayerTab(e,pop);
    return;
  }
  if(e.key==='F2'&&e.target.closest('.attachment')&&STATE.can_edit&&current()?.status!=='archived'){
    e.preventDefault();renameDocByIdPrompt(+e.target.closest('.attachment').dataset.file);return;
  }
  if(e.target.closest('.desk-edit')){
    if(e.key==='Escape'){e.preventDefault();root.querySelector('[data-a=cancelEdit]').click();}
    if(e.key==='Enter'&&!e.shiftKey&&e.target.matches('textarea,input')){e.preventDefault();root.querySelector('[data-a=saveEdit]').click();}
    return;
  }
  if(e.target.id==='newCheck'&&e.key==='Escape'){e.preventDefault();root.querySelector('[data-a=hideCheck]').click();return;}
  if(e.key==='Tab'&&!$('navCover').hidden){trapLayerTab(e,$('rail'));return;}
  if(e.key==='Escape'){
    if(!$('navCover').hidden){hideRail();$('menu').focus();}
    else if(active()&&reading&&!wide.matches)$('back')?.click();
  }
  if(e.key==='Enter'&&((e.target.id==='newCheck'&&!e.shiftKey)||(e.target.id==='note'&&(e.ctrlKey||e.metaKey)))){
    e.preventDefault();submitTaskNote(selected,e.target);
  }
  if(e.target.dataset.a==='select'&&wide.matches&&['ArrowDown','ArrowUp'].includes(e.key)){
    e.preventDefault();
    const next=renderedTaskIds[renderedTaskIds.indexOf(selected)+(e.key==='ArrowDown'?1:-1)];
    if(next)select(next);
  }
});
document.addEventListener('pointerdown',e=>{
  if(trigger&&!pop.contains(e.target)&&!trigger.contains(e.target))closePop();
});
document.addEventListener('focusin',e=>{
  if(trigger&&!pop.contains(e.target)&&!trigger.contains(e.target))closePop();
});
window.addEventListener('resize',()=>{if(innerWidth>1150)hideRail();closePop();});
document.addEventListener('keydown',e=>{
  if(!e.defaultPrevented&&!e.isComposing&&e.key==='Escape'&&!activeLayer()&&$('omniboxPanel').classList.contains('is-open'))toggleOmniboxPanel(false);
});
$('omniboxPanel').insertAdjacentHTML('afterbegin','<div class="desk-omni"><strong>收文登记</strong><button class="btn btn-sm" onclick="toggleOmniboxPanel(false)">收起并保留输入</button></div>');
$('views').innerHTML=Object.entries(views).map(([k,title])=>button('modeView',title,k)).join('');
$('menu').setAttribute('aria-controls','rail');
$('menu').setAttribute('aria-expanded','false');
STATE.taskSort=prefs.sort;
STATE.schRange=prefs.range;
appearance();
taskMode();
sync();
let day=localDateStr(), minute=new Date().toTimeString().slice(0,5);
function tick(){
  if(document.hidden)return;
  const next=localDateStr(), now=new Date().toTimeString().slice(0,5);
  if(next!==day){day=next;minute=now;loadBootstrap({keepEditorId:editingTaskId()});}
  else if(now!==minute){
    const expired=STATE.tasks.some(t=>t.status!=='archived'&&t.deadline===next&&t.deadline_time>minute&&t.deadline_time<=now);
    minute=now;
    if(expired)isTask()?renderTasks({keepEditorId:editingTaskId()}):DIRTY_TABS.workbench=true;
  }
}
setInterval(tick,15000);
document.addEventListener('visibilitychange',tick);
// 支持从「全部文件」表格拖动文件行直接放到主侧栏分类上归类
$('nav').addEventListener('dragover',e=>{
  const btn=e.target.closest('button[data-drop-cat]');
  if(!btn||!STATE.can_edit)return;
  e.preventDefault();
  btn.classList.add('is-drop-target');
});
$('nav').addEventListener('dragleave',e=>{
  const btn=e.target.closest('button[data-drop-cat]');
  if(btn&&!btn.contains(e.relatedTarget))btn.classList.remove('is-drop-target');
});
$('nav').addEventListener('drop',e=>{
  const btn=e.target.closest('button[data-drop-cat]');
  if(!btn||!STATE.can_edit)return;
  btn.classList.remove('is-drop-target');
  if(typeof handleDropDocToCategory==='function')handleDropDocToCategory(e,btn.dataset.dropCat);
});
return {active,sync,start,lookupHit,findTasks,changeView,leave,enter,drawNav,invalidateTaskNav,orderTaskList,theme,applyPreferences,calendar,dayInfo,navigate,
  refreshLinks(){if(active()&&current()&&$('linkedDates'))$('linkedDates').innerHTML=linkedSchedules(current());},
  toggleFiles:()=>changeView(view==='card'?'queue':'card'),render,created,finish,go,draftChanged,
  position:()=>({id:selected,list:$('list').scrollTop,read:$('read').scrollTop,reading}),
  restore:p=>{saved=p;},
  error:err=>{$('list').innerHTML='<div class="blank" role="alert">'+esc(err.message)+button('refresh','刷新重试')+'</div>';}
};
})();
