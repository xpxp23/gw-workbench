// 三栏办理视图复用原来的分页、抽屉、选中范围及写入接口。
window.Desk = (() => {
'use strict';
const $ = id => document.getElementById(id);
const esc = escapeHtml;
$('tabWorkbench').insertAdjacentHTML('afterbegin', `<div id="desk">
<header>
<button id="menu" class="icon" aria-label="打开导航" data-a="menu" data-icon="menu"></button>
<div class="brand">
<svg style="stroke:none" viewBox="0 0 36 36" aria-hidden="true" stroke="none"><rect width="36" height="36" rx="9" fill="#00665e"/><path d="M8 8h13l7 7v13H8z" fill="#fff"/><path d="M21 8v7h7" fill="#8dc9b8"/><path d="M12 18h11M12 22h7" style="stroke:#00665e;stroke-width:2"/></svg>公文工作台</div>
<button id="openSearch" class="btn" data-a="search" data-icon="search" aria-label="搜索全部事项和文件"><span class="trim">搜索事项、文号或文件</span><kbd class="right">Ctrl K</kbd></button>
<span class="day small right"></span>
<button class="btn primary" data-a="new" data-icon="plus">收文登记</button>
</header>
<aside id="rail"><nav id="nav" aria-label="工作区"></nav>
<div class="foot">
<button class="railbtn" id="zoom" data-a="zoom" data-icon="font" aria-pressed="false">大字阅读</button>
<button class="railbtn" data-a="help" data-icon="help">操作说明</button>
<button class="railbtn" data-a="classic" data-icon="back">卡片与台账</button><div class="demo"></div>
</div></aside>
<main id="main">
<div id="queue">
<div id="qhead"><div class="row apart"><h1 id="heading"></h1>
<div class="row"><button class="btn" id="dense" aria-pressed="false" data-a="density" title="切换清单密度">紧凑</button><label class="row sort" data-icon="sort"><select aria-label="排序" id="sort"><option value="deadline_asc">按期限</option><option value="received_desc">最新收文</option><option value="received_asc">最早收文</option><option value="updated_desc">最近更新</option><option value="title_asc">按标题</option></select></label></div></div>
<div id="dQuick" hidden></div><div id="tabs"></div></div>
<div id="list"></div><div class="page-nav"></div></div>
<article id="detail" aria-label="事项详情">
<div id="read"></div>
<div id="entry"></div>
</article>
</main>
<div id="navCover" hidden data-a="menu"></div>
</div>`);
const root = $('desk');
const paths={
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

const pref = k => { try { return localStorage.getItem('gw_'+k); } catch (_) { return ''; } };
function remember(k,v){ try { localStorage.setItem('gw_'+k,v); } catch (_) {} }
let modern = (new URLSearchParams(location.search).get('layout') || pref('layout')) !== 'classic';
const wide = matchMedia('(min-width:801px)');
let selected = 0, reading = false, multi = false, saved = null, lastPage = '', lastKey = '';
const current = () => STATE.tasks.find(t => t.id === selected);
const active = () => modern && STATE.activeMainTab === 'workbench';
const category = name => String(name || '未分类').replace(/^\d+_/, '');
const colors = ['#408479','#c2874f','#6485ac','#9077aa','#5b8192'];
const button = (a,label,v='',cls='link') =>
  `<button type="button" class="${cls}" data-a="${a}" data-v="${esc(String(v))}">${label}</button>`;
const nav = [
  ['active','在办事项','inbox'],['schedule','日程','calendar'],['library','材料库','files'],
  ['archived','已办结','done'],['records','重要记录','edit'],['archives','资料存档','clip'],
  ['recurring','定期报送','clock'],['summary','汇总与导出','check'],['memories','记忆与规则','font']
];
function sync(){
  document.body.classList.toggle('modern',active());
  $('btnDesk').hidden = modern;
  root.toggleAttribute('inert',active() && $('omniboxPanel').classList.contains('is-open'));
  if(!active()) hideRail();
  $('omniQuickBtn').textContent=active()?'登记并打开':'一键入库';
  $('omniReviewBtn').textContent=active()?'先核对信息':'微调入库';
}
function layout(on){
  modern = on;
  remember('layout',on?'desk':'classic');
  DIRTY_TABS.workbench = true;
  switchMainTab('workbench');
}
function drawNav(){
  const cat = $('wbCatFilter').value, archived = STATE.taskStatusFilter === 'archived';
  const count = STATE.tasks.filter(t=>t.status!=='archived').length;
  const link = ([key,label,icon]) => `<button data-a="view" data-v="${key}" aria-current="${!cat&&key===(archived?'archived':'active')}">
    ${ico(icon)}${label}${key==='active'?' <span class="navnum">'+count+'</span>':''}</button>`;
  const cats = [...$('wbCatFilter').options].slice(1);
  $('nav').innerHTML = nav.slice(0,4).map(link).join('') +
    '<span class="label">按业务查看</span><div class="cat-scroll">' + cats.map((opt,i)=>
      `<button data-a="category" data-v="${esc(opt.value)}" aria-current="${opt.value===cat}">
      <span class="dot" style="--c:${colors[i%colors.length]}"></span>${esc(category(opt.value))}</button>`).join('')+
    '</div>'+button('tools',ico('menu')+'更多栏目与设置','','railbtn');
  root.querySelector('.day').textContent = new Date().toLocaleDateString('zh-CN',{year:'numeric',month:'long',day:'numeric',weekday:'long'});
  const create = root.querySelector('[data-a=new]');
  create.innerHTML = STATE.can_edit ? ico('plus')+'收文登记' : '只读 · 登录';
  root.querySelector('.demo').textContent = STATE.is_localhost?'本机资料库':'局域网 · '+(STATE.can_edit?'可编辑':'只读');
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
  return !!(n?.progress?.trim()||n?.check?.trim());
}
function draftChanged(id){
  $('list').querySelector('[data-v="'+id+'"] .subject')?.classList.toggle('hasdraft',hasDraft(id));
  if(id!==selected || !$('post')) return;
  const busy=_noteRequests.has(taskNoteKey(id)+':progress');
  $('post').disabled=busy||!$('note').value.trim();
  $('post').textContent=busy?'记录中…':taskDraft(id).progressFailed?'重试':'记录';
}
function render(page,list,options,pager){
  drawNav();
  const cat=$('wbCatFilter').value, status=STATE.taskStatusFilter;
  $('sort').value=STATE.taskSort;
  const counts={active:0,overdue:0,today:0,soon:0};
  STATE.tasks.forEach(t=>{
    if(t.status==='archived'||(cat&&cat!==t.category)||!matchQuickFilter(t,STATE.minQuickKw,STATE.minExtFilter))return;
    counts.active++;
    const k=taskFocusStatus(t);
    if(k) counts[k]++;
  });
  $('heading').textContent=cat?category(cat):status==='archived'?'已办结':status==='all'?'全部事项':'在办事项';
  const filters=[['active','全部'],['overdue','超期'],['today','今天'],['soon','未来3天']];
  $('tabs').innerHTML=filters.some(([k])=>k===status)?filters.map(([k,label])=>
    `<button data-a="filter" data-v="${k}" aria-pressed="${status===k}">${label}<em class="${k==='overdue'?'warn':''}">${counts[k]}</em></button>`).join(''):
    `<span class="small">当前范围共 ${list.length} 项</span>${button('filter','返回在办','active')}`;
  const extras=[$('minQuickFilterInput').value,STATE.minExtFilter&&document.querySelector('#minExtPills .active')?.textContent].filter(Boolean);
  $('dQuick').hidden=!extras.length;
  $('dQuick').innerHTML=button('clear','清除筛选 · '+esc(extras.join(' · ')));
  const old=selected, change=lastPage!==_taskPage||lastKey!==_taskFilterKey;
  if(saved){ selected=saved.id; reading=saved.reading; }
  if(options.anchorId){ selected=options.anchorId; reading=true; }
  if(!options.anchorId&&!saved&&change && lastPage!==_taskPage)selected=0;
  if(!page.some(t=>t.id===selected)){selected=page[0]?.id||0; reading=false;}
  const y=saved?saved.list:change?0:$('list').scrollTop;
  lastPage=_taskPage; lastKey=_taskFilterKey;
  const focused=document.activeElement?.dataset.a==='select';
  $('list').innerHTML=page.map(t=>{
    const n=(t.incoming_files||[]).length+(t.drafted_files||[]).length;
    const row=`<button data-a="select" data-v="${t.id}" aria-current="${t.id===selected}">
      <span class="subject ${hasDraft(t.id)?'hasdraft':''}" title="${esc(t.title)}">${t.is_pinned?'置顶 · ':''}${esc(t.short_title||t.title)}</span>
      <span class="meta">${due(t)}<span class="cut"></span><span class="trim">${esc(category(t.category))}</span>
      <span class="attach">${ico('clip')}${n}</span></span></button>`;
    return multi&&STATE.can_edit?'<div class="queue-batch">'+taskSelectionInput(t)+row+'</div>':row;
  }).join('')||'<div class="blank">没有符合条件的事项<br>'+button('view','查看全部在办','active')+'</div>';
  $('list').scrollTop=y;
  const chosen=$('list').querySelector('[aria-current=true]');
  if(options.anchorId) chosen?.scrollIntoView({block:'nearest'});
  if(focused) chosen?.focus({preventScroll:true});
  root.querySelector('.page-nav').innerHTML=pager;
  detail(old===selected);
  if(saved){$('read').scrollTop=saved.read;saved=null;}
}
function file(t,d,role){
  const ext=d.filename.split('.').pop().slice(0,4);
  const reported=t.tracking?.receipts.find(r=>!r.voided&&r.id===d.id);
  const tag=reported?(reported.content_hash===d.content_hash?'已报送':'报送后有变动'):role;
  const office=/\.(docx?|wps|xlsx?|et|pptx?|dps)$/i.test(d.filename);
  return `<div class="row"><button class="file" data-a="preview" data-v="${d.id}" title="${esc(d.filename)}">
    <span class="ext ${esc(ext.toLowerCase())}">${esc(ext.toUpperCase())}</span>
    <span class="trim">${esc((d.sub_folder?d.sub_folder+'/':'')+d.filename)}</span><span class="small right">${tag}</span>${ico('arrow')}</button>
    ${STATE.is_localhost?button('local',office?'WPS 打开':'系统打开',d.id):`<a class="link" href="/api/docs/${d.id}/download">下载副本</a>`}</div>`;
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
  if(!t){read.innerHTML='<p class="blank">选中事项后在这里办理</p>';return;}
  const checks=t.checklist||[], logs=t.progress_logs||[], count=checks.filter(x=>x.done).length;
  const received=taskReceivedDate(t), draft=taskDraft(t.id);
  const previousFocus=keep&&read.contains(document.activeElement)?document.activeElement:null;
  const previousDetails=keep&&read.querySelector('.previous')?.open;
  const open=keep&&$('track')?.open, expand=keep&&$('checkEntry')&&!$('checkEntry').hidden, more=keep&&$('allLogs')?.open;
  const log=p=>`<li><time>${esc(p.time)}</time><span>${esc(p.text)}</span></li>`;
  const files=(t.incoming_files||[]).map(d=>file(t,d,'来文')).concat((t.drafted_files||[]).map(d=>file(t,d,'材料')));
  read.innerHTML=`<div>
    <div class="row apart"><div class="row"><button class="link" id="back" data-a="back">${ico('back')}列表</button>
      <span class="stamp">${archived?'已办结':t.status==='in_progress'?'进行中':'待办'}</span>
      <span class="small trim">${esc(category(t.category))}</span></div><div class="row">
      ${button('more','详情')}${edit?'<button class="icon" data-a="edit" aria-label="编辑事项" title="编辑事项">'+ico('edit')+'</button>'+button('finish',ico('check')+'办结','','btn border'):STATE.can_edit?button('reopen','恢复办理','','btn border'):''}
    </div></div>
    <h2 id="subject">${esc(t.title)}</h2><div class="meta">${due(t,true)}<span class="cut"></span>${esc([t.issuing_org,t.doc_number,received&&received+' 收文'].filter(Boolean).join(' · '))}</div>
    ${t.summary?'<p class="summary">'+esc(t.summary)+'</p>':''}
    <section><div class="row sect"><h3>办理清单</h3><span class="small">${count} / ${checks.length}</span>
    ${edit?button('addCheck',ico('plus')+'添加细项','','link right'):''}</div>
    ${checks.map((c,i)=>`<label class="check"><input type="checkbox" data-check="${i}" ${c.done?'checked':''} ${!edit?'disabled':''}><span>${esc(c.text)}</span></label>`).join('')}
    ${edit?`<div class="row" id="checkEntry" ${expand||draft.check?'':'hidden'}><input id="newCheck" class="field" data-task-id="${t.id}" data-note="check" placeholder="输入细项，回车添加" aria-label="添加办理细项" value="${esc(draft.check||'')}">${button('saveCheck','添加')}</div>`:''}</section>
    <section><div class="row sect apart"><h3>来文与材料</h3><div class="row">${STATE.is_localhost?button('folder','目录'):''}${edit?button('refs',ico('search')+'找旧稿'):''}</div></div>
      ${files.join('')||'<span class="small">暂无附件</span>'}
      ${edit?'<div class="tools">'+button('incoming','＋ 来文')+button('draft','＋ 材料')+button('write','双栏写稿')+button('schedule','建日程')+button('track','催报与回执')+'</div>':''}
    ${edit?previousFiles(t):""}</section>
    <section><div class="row sect"><h3>办理进展</h3><span class="small">${logs.length} 条</span></div>
      <ol id="logs">${logs.slice(0,3).map(log).join('')||'<li class="small">还没有进展记录</li>'}</ol>
      ${logs.length>3?`<details id="allLogs" ${more?'open':''}><summary>更早的 ${logs.length-3} 条进展</summary><ol>${logs.slice(3).map(log).join('')}</ol></details>`:''}
    </section>${tracking(t,open)}</div>`;
  read.scrollTop=scroll;
  if(previousDetails&&read.querySelector('.previous'))read.querySelector('.previous').open=true;
  if(previousFocus){
    const next=previousFocus.dataset.track ? read.querySelector('[data-track="'+previousFocus.dataset.track+'"]') :
      previousFocus.id==='newCheck'?$('newCheck'):null;
    if(next){
      next.focus({preventScroll:true});
      if(previousFocus.selectionStart!=null)next.setSelectionRange(previousFocus.selectionStart,previousFocus.selectionEnd);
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
    showToast('请先提交或清空本事项的进展和细项草稿');
    if(selected===t.id) $(taskDraft(t.id).check?'newCheck':'note')?.focus();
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
  _taskBatchBusy=true;
  try {
    const res=await apiFetch('/api/tasks/batch',{method:'POST',body:JSON.stringify({action:'archive',task_ids:[t.id],
      expected_tasks:[{id:t.id,title:t.title,status:t.status}]})});
    if(!res.undo_token) throw new Error('请刷新核对办理状态');
    rememberArchiveReceipt({token:res.undo_token,expires:res.undo_expires,message:'已办结 1 项',taskId:t.id});
    const idx=_visibleTaskIds.indexOf(t.id);
    if(selected===t.id) selected=_visibleTaskIds[idx+1]||_visibleTaskIds[idx-1]||0;
    await loadBootstrap();
  } finally { _taskBatchBusy=false; }
}
function hideRail(){ $('rail').classList.remove('open');$('navCover').hidden=true; }
function tools(){
  const el=$('nav');
  el.innerHTML=button('return',ico('back')+'返回导航')+
    nav.slice(4).filter(([key])=>STATE.can_edit||key!=='memories').map(([key,label,icon])=>button('view',ico(icon)+label,key)).join('')+
    (STATE.can_edit?button('batch',multi?'结束批量操作':'批量办理')+button('sync','同步本地资料'):'')+
    button('quick','筛选事项和附件')+(STATE.can_edit?button('settings','系统设置'):'')+button('theme','切换护眼模式')+
    (STATE.is_localhost||STATE.can_edit?button('root','本地资料库'):'')+
    (STATE.is_localhost?'':button('mode',STATE.can_edit?'退出编辑':'进入编辑'))+
    button('shortcut','快捷键')+button('view','全部事项','all');
  el.firstElementChild.focus();
  $('rail').scrollTop=0;
}
function select(id){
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
function clearQuick(){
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
  if(!active())switchMainTab('workbench');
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
  $('zoom').lastChild.textContent=on?'标准字号':'大字阅读';
}
async function act(b){
  const a=b.dataset.a, v=b.dataset.v, t=current();
  if(a==='menu'){
    if($('navCover').hidden){$('rail').classList.add('open');$('navCover').hidden=false;$('nav').firstElementChild.focus();}
    else { hideRail(); $('menu').focus(); }
    return;
  }
  if(a==='tools')return tools();
  if(a==='return')return drawNav();
  hideRail();
  if ($('nav').querySelector('[data-a=return]')) drawNav();
  switch(a){
    case 'classic':return layout(false);
    case 'zoom':zoom(!root.classList.contains('large'));remember('large',root.classList.contains('large')?'1':'0');break;
    case 'density':density(!$('list').classList.contains('dense'));remember('dense',$('list').classList.contains('dense')?'1':'0');break;
    case 'help':return showCustomDialog({title:'办理与快捷键',message:'点选事项后，在右侧办理。列表可用上下键切换，窄屏按 Esc 返回。\n\nCtrl + K 搜索，N 收文登记。进展框回车换行，Ctrl + Enter 记录。切换事项会保留本页草稿，关闭页面前请先提交。\n\n找旧稿可预览并引用副本。更多工具中可批量办理、同步资料或切换编辑模式。'});
    case 'select':return select(v);
    case 'back':reading=false;$('main').classList.remove('reading');$('list').querySelector('[aria-current=true]')?.focus();break;
    case 'search':$('globalSearchInput').focus();$('globalSearchInput').select();return;
    case 'new':return STATE.can_edit?toggleOmniboxPanel(true):toggleEditMode();
    case 'view':
      if(!['active','archived','all'].includes(v)) return switchMainTab(v);
      clearQuick();$('wbCatFilter').value='';return filter(v);
    case 'category':$('wbCatFilter').value=v;return filter('active');
    case 'filter':return filter(v);
    case 'clear':clearQuick();return renderTasks();
    case 'quick':{
      const val=await showCustomDialog({title:'筛选事项与附件',message:'输入事项名、文号、来文单位或文件名',inputDefault:STATE.minQuickKw});
      if(val?.confirmed){$('minQuickFilterInput').value=val.value;handleMinQuickFilter();}
      break;
    }
    case 'batch':multi=!multi;if(!multi)clearTaskSelection();return renderTasks();
    case 'sync':return triggerDiskSync();
    case 'settings':return openSettingsModal();
    case 'mode':return toggleEditMode();
    case 'theme':return toggleTheme();
    case 'root':return openOrCopyWorkspaceRoot();
    case 'shortcut':return openShortcutModal();
    case 'refresh':return loadBootstrap();
    case 'edit':return openEditTaskModal(t.id);
    case 'more':return openTaskDetailDrawer(t.id);
    case 'post':return submitTaskNote(t.id,$('note'));
    case 'addCheck':$('checkEntry').hidden=false;$('newCheck').focus();break;
    case 'saveCheck':return submitTaskNote(t.id,$('newCheck'));
    case 'preview':return openDocPreview(+v);
    case 'folder':return openTaskLocalFolder(t.id);
    case 'local':return openLocalPath('file',+v);
    case 'copyPrior':return copyRefDocToTask(t.id,+v);
    case 'comparePrior':return compareDocuments(+v,Number($('compareTo').value));
    case 'refs':return openTaskReferencesFromReceipt(t.id);
    case 'write':return openOnlineEditorForTask(t.id,true);
    case 'schedule':return openScheduleModalForTask(t.id);
    case 'incoming':case 'draft':{
      const file=document.createElement('input');file.type='file';file.multiple=true;
      file.onchange=()=>uploadTaskFiles(t.id,a,file.files);file.click();break;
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
root.addEventListener('drop',e=>{
  if (!STATE.can_edit||!e.dataTransfer?.files?.length) return;
  e.preventDefault();
  toggleOmniboxPanel(true);
  handleOmniboxDrop(e);
});
root.addEventListener('dragover',e=>{if(STATE.can_edit)e.preventDefault();});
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
});
root.addEventListener('keydown',e=>{
  if(e.isComposing||e.keyCode===229||e.defaultPrevented)return;
  if(e.key==='Escape'){
    if(!$('navCover').hidden){hideRail();$('menu').focus();}
    else if(reading&&!wide.matches)$('back').click();
  }
  if(e.key==='Enter'&&(e.target.id==='newCheck'||(e.target.id==='note'&&(e.ctrlKey||e.metaKey)))){
    e.preventDefault();submitTaskNote(selected,e.target);
  }
  if(e.target.dataset.a==='select'&&wide.matches&&['ArrowDown','ArrowUp'].includes(e.key)){
    e.preventDefault();
    const next=_visibleTaskIds[_visibleTaskIds.indexOf(selected)+(e.key==='ArrowDown'?1:-1)];
    if(next)select(next);
  }
});
window.addEventListener('resize',()=>{if(innerWidth>1150)hideRail();});
document.addEventListener('keydown',e=>{
  if(active()&&!e.defaultPrevented&&!e.isComposing&&e.key==='Escape'&&!activeLayer()&&$('omniboxPanel').classList.contains('is-open'))toggleOmniboxPanel(false);
});
$('omniboxPanel').insertAdjacentHTML('afterbegin','<div class="desk-omni"><strong>收文登记</strong><button class="btn btn-sm" onclick="toggleOmniboxPanel(false)">收起并保留输入</button></div>');
if(modern&&!pref('task_sort'))STATE.taskSort='deadline_asc';
density(pref('dense')==='1');zoom(pref('large')==='1');sync();
let day=localDateStr(), minute=new Date().toTimeString().slice(0,5);
function tick(){
  if(document.hidden)return;
  const next=localDateStr(), now=new Date().toTimeString().slice(0,5);
  if(next!==day){day=next;minute=now;loadBootstrap();}
  else if(now!==minute){
    const expired=STATE.tasks.some(t=>t.deadline===next&&t.deadline_time>=minute&&t.deadline_time<now);
    minute=now;
    if(expired)active()?renderTasks():DIRTY_TABS.workbench=true;
  }
}
setInterval(tick,15000);
document.addEventListener('visibilitychange',tick);
return {active,sync,layout,render,created,finish,go,draftChanged,
  position:()=>({id:selected,list:$('list').scrollTop,read:$('read').scrollTop,reading}),
  restore:p=>{saved=p;},
  error:err=>{$('list').innerHTML='<div class="blank" role="alert">'+esc(err.message)+button('refresh','刷新重试')+'</div>';}
};
})();
