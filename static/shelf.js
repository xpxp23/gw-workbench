// 资料库只合并视图。a/r 前缀区分两个原有存储区中可能相同的数字 ID。
window.Shelf = (() => {
'use strict';
const $=id=>document.getElementById(id), esc=escapeHtml;
const root=$('tabArchives'), list=$('shelfList'), reader=$('shelfReader'), query=$('shelfQuery');
const narrow=matchMedia('(max-width: 820px)');
const pageSize=80, kinds={image:'照片',audio:'录音',video:'视频',doc:'文档',text:'纯文字'};
const UNCATEGORIZED='__uncategorized__', viewStoreKey='gw_shelf_view_41';
let scope='all', limit=pageSize, index=null, folderIndex=null, visible=[], current=null, target='', workspace='';
let readSeq=0, searchSeq=0, searchTimer, searchController, hits={}, words=[], looking=false, searchProblem=false, needingScroll=false;
let busy=false, restorePosition=null, historyKeys=[], catManagerTab='archive';
let viewPrefs=(()=>{try{const v=JSON.parse(localStorage.getItem(viewStoreKey)||'{}');return {dense:!!v.dense,grid:!!v.grid};}catch(_){return {dense:false,grid:false};}})();
function saveViewPrefs(){try{localStorage.setItem(viewStoreKey,JSON.stringify(viewPrefs));}catch(_){}}
const cleanCatName=name=>String(name||'').replace(/^\d+_/,'');
const isActive=()=>STATE.activeMainTab==='archives';
const path=key=>'/api/'+(key[0]==='a'?'archives':'records')+'/'+Number(key.slice(1));
const action=(name,label,value='',cls='')=>`<button class="btn btn-sm ${cls}" data-s="${name}" data-v="${esc(String(value))}">${label}</button>`;
const dateOf=item=>item.archive_date||String(item.created_at||'').slice(0,10);
const kindOf=file=>['image','audio','video'].includes(file.media_kind)?file.media_kind:'doc';
const normalFolder=cat=>cat&&!['随手存','未分类','未命名'].includes(cat)?cat:'';
const readMode=on=>$('shelfLayout').classList.toggle('is-reading',!!on);
function wrap(item,record){
  const key=(record?'r':'a')+item.id, files=item.files||[];
  return {...item,record,key,files,date:dateOf(item),text:(record?item.content_md:item.notes_md)||'',
    folder:normalFolder(item.category),types:new Set(files.map(kindOf))};
}
function items(){
  if(!index)index=[...(STATE.archives||[]).map(a=>wrap(a,false)),...(STATE.important_records||[]).map(r=>wrap(r,true))];
  return index;
}
function historyKey(){return 'gw_shelf_recent_'+taskNoteKey(0);}
function indexChanged(){
  index=null;folderIndex=null;
  if(workspace!==taskNoteKey(0)){
    workspace=taskNoteKey(0);current=null;target='';historyKeys=[];
    try{
      const stored=JSON.parse(localStorage.getItem(historyKey())||'[]');
      if(Array.isArray(stored))historyKeys=stored.slice(0,40);
    }catch(_){}
    readSeq++;cancelSearch();hits={};words=[];looking=searchProblem=false;query.value='';scope='all';readMode(false);
    reader.replaceChildren();list.replaceChildren();
  }
  if($('shelfFoldersBackdrop').style.display==='flex')folderRows();
}
function remember(key){
  historyKeys=[key,...historyKeys.filter(k=>k!==key)].slice(0,40);
  try{localStorage.setItem(historyKey(),JSON.stringify(historyKeys));}catch(_){}
}
function options(el,pairs,first,value=el.value){
  el.replaceChildren(new Option(first,''));
  for(const [name,id] of pairs)el.add(new Option(name,String(id)));
  el.value=value||'';
  if(el.selectedIndex<0)el.selectedIndex=0;
}
function taskOptions(el,id){
  options(el,STATE.tasks.map(t=>[(t.status==='archived'?'已办结 · ':'')+t.title+'  #'+t.id,t.id]),'不关联事项',id);
}
function categoryIndex(){
  if(folderIndex)return folderIndex;
  const byCategory=new Map(), existing=new Set();
  let uncategorized=0;
  for(const item of items()){
    byCategory.set(item.category,(byCategory.get(item.category)||0)+1);
    if(item.folder)existing.add(item.folder);
    else uncategorized++;
  }
  // 不把旧版空的示例目录重新当作分类推荐，目录管理仍可看到磁盘原貌。
  const presets=new Set(STATE.legacy_shelf_categories||[]);
  for(const name of [...(STATE.archive_categories||[]),...(STATE.record_categories||[])]){
    if(normalFolder(name)&&!presets.has(name))existing.add(name);
  }
  const names=[...existing].sort((a,b)=>a.localeCompare(b,'zh-CN'));
  return folderIndex={names,byCategory,uncategorized};
}
function folders(){
  const {names}=categoryIndex();
  const list=$('shelfFolders'), key=JSON.stringify(names);
  if(list.dataset.folderKey!==key){
    list.replaceChildren(...names.map(name=>new Option(name,name)));
    list.dataset.folderKey=key;
  }
  return names;
}
function syncCategorySelect(){
  const names=folders(), labelCounts=new Map([['未分类',categoryIndex().uncategorized?1:0]]);
  for(const name of names){const label=cleanCatName(name);labelCounts.set(label,(labelCounts.get(label)||0)+1);}
  const opts=names.map(name=>[labelCounts.get(cleanCatName(name))>1?name:cleanCatName(name),name]);
  if(categoryIndex().uncategorized)opts.push(['未分类',UNCATEGORIZED]);
  options($('shelfCategory'),opts,'所有分类');
}
function folderRows(){
  const rows=$('shelfFolderRows');
  if(!rows)return;
  rows.replaceChildren();
  const tabs=$('catManagerTabs');
  if(tabs){
    for(const b of tabs.querySelectorAll('[data-cat-tab]'))b.setAttribute('aria-pressed',String(b.dataset.catTab===catManagerTab));
  }
  const desc=$('catManagerDesc'), createBtn=$('catManagerCreateBtn');
  if(catManagerTab==='task'){
    if(desc)desc.textContent='用于「在办事项」「已办结事项」「全部事项」和「全部文件」。重命名或合并会同步移动本地目录，空分类均可删除。';
    if(createBtn){createBtn.textContent='＋ 新建业务分类';createBtn.onclick=()=>createScopeCategoryPrompt('task').catch(err=>showToast(err.message));}
    const cats=STATE.categories||[], docCounts=STATE.documents_category_counts||{};
    for(const name of cats){
      const actCnt=(STATE.tasks||[]).filter(t=>t.status!=='archived'&&t.category===name).length;
      const archCnt=(STATE.tasks||[]).filter(t=>t.status==='archived'&&t.category===name).length;
      const docCnt=docCounts[name]||0;
      const row=document.createElement('div');row.className='shelf-line';
      row.innerHTML=`<span>${esc(name)} <small>在办 ${actCnt} · 已办结 ${archCnt} · 文件 ${docCnt}</small></span><button class="btn btn-xs">改名或合并</button>${categoryDeleteButton('task',name)}`;
      row.querySelector('button').onclick=()=>renameScopeCategoryPrompt('task',name).catch(err=>showToast(err.message));
      rows.append(row);
    }
    if(!rows.childElementCount)rows.textContent='暂无业务分类，点击下方按钮新建。';
    return;
  }
  if(desc)desc.textContent='统一管理「资料库」分类。资料保存时分类可留空，也可随时归类；仅空分类可删除，重命名或合并会自动同步本地目录。';
  if(createBtn){createBtn.textContent='＋ 新建资料分类';createBtn.onclick=()=>createScopeCategoryPrompt('archive').catch(err=>showToast(err.message));}
  const archSet=new Set(STATE.archive_categories||[]), recSet=new Set(STATE.record_categories||[]);
  const allDirs=Array.from(new Set([...archSet,...recSet])).sort((a,b)=>a.localeCompare(b,'zh-CN'));
  for(const name of allDirs){
    const count=categoryIndex().byCategory.get(name)||0;
    const row=document.createElement('div');row.className='shelf-line';
    row.innerHTML=`<span>${esc(name)} <small>${count} 条</small></span><button class="btn btn-xs">改名或合并</button>${categoryDeleteButton('library_unified',name)}`;
    row.querySelector('button').onclick=()=>renameScopeCategoryPrompt('library_unified',name).catch(err=>showToast(err.message));
    rows.append(row);
  }
  if(!rows.childElementCount)rows.textContent='还没有资料分类。点击下方「新建资料分类」，或在存资料时直接输入名称即可创建。';
}
function openCategoryManager(tab='archive'){
  if(!STATE.can_edit)return showToast('当前为只读模式，无法编辑分类');
  catManagerTab=tab==='task'?'task':'archive';
  folderRows();
  $('shelfFoldersBackdrop').style.display='flex';
}
$('catManagerTabs')?.addEventListener('click',e=>{
  const b=e.target.closest('[data-cat-tab]');
  if(!b)return;
  catManagerTab=b.dataset.catTab;
  folderRows();
});
function refresh(){
  $('shelfNew').hidden=$('shelfManage').hidden=!STATE.can_edit;
  syncCategorySelect();
  const months=[...new Set(items().map(a=>a.date.slice(0,7)).filter(Boolean))].sort().reverse();
  options($('shelfMonth'),months.map(m=>[m,m]),'全部月份');
  STATE.quickOnly=false;
  if(restorePosition){
    const saved=restorePosition;
    scope=saved.scope;query.value=saved.q;limit=saved.limit;
    for(const key of ['Kind','Category','Month','Sort'])$('shelf'+key).value=saved[key];
    setOptions(saved.options);target=saved.key;readMode(saved.reading);
  }
  return filter(!!query.value.trim(),true);
}
function snapshot(){
  const pos={key:target,scope,q:query.value,limit,scroll:list.scrollTop,read:reader.scrollTop,
    options:!$('shelfOptions').hidden,reading:$('shelfLayout').classList.contains('is-reading')};
  for(const key of ['Kind','Category','Month','Sort'])pos[key]=$('shelf'+key).value;
  return pos;
}
function restore(pos){
  restorePosition=pos;
  STATE.quickOnly=false;
  DIRTY_TABS.archives=true;
}
function setOptions(on){
  $('shelfOptions').hidden=!on;
  $('shelfFilters').setAttribute('aria-expanded',String(on));
}
function reset(newScope='all'){
  scope=newScope;query.value='';words=[];hits={};cancelSearch();looking=searchProblem=false;
  STATE.quickOnly=false;restorePosition=null;
  for(const id of ['shelfMonth','shelfCategory','shelfKind'])$(id).value='';
  limit=pageSize;list.scrollTop=0;setOptions(false);
}
function navigate(key){
  if(key==='quick'){
    return selectCategory(UNCATEGORIZED);
  }
  if(isActive()&&$('shelfCategory').value){
    $('shelfCategory').value='';list.scrollTop=0;limit=pageSize;DIRTY_TABS.archives=true;
  }
  if(isActive()&&(narrow.matches||viewPrefs.grid))readMode(false);
  return switchMainTab('archives');
}
function selectCategory(cat){
  const val=cat||'';
  if(scope==='quick'){scope='all';STATE.quickOnly=false;}
  syncCategorySelect();
  $('shelfCategory').value=val;
  list.scrollTop=0;limit=pageSize;
  if(viewPrefs.grid||narrow.matches)readMode(false);
  DIRTY_TABS.archives=true;
  return switchMainTab('archives');
}
function currentCategory(){return $('shelfCategory')?.value||'';}
async function open(key){
  if(!items().some(a=>a.key===key))return showToast('未找到这份资料，请刷新后重试');
  if(!await leaveEditor())return;
  if($('previewDrawer').style.display==='flex'&&!await attemptClosePreviewDrawer()&&$('previewDrawer').style.display==='flex')return;
  reset();target=key;needingScroll=true;readMode(true);
  remember(key);DIRTY_TABS.archives=true;
  await switchMainTab('archives');
}
function match(item){
  if(scope==='pin'&&!item.is_pinned||scope==='recent'&&!historyKeys.includes(item.key))return false;
  const kind=$('shelfKind').value,cat=$('shelfCategory').value,month=$('shelfMonth').value;
  if(kind&&(kind==='text'?item.files.length:!item.types.has(kind)))return false;
  if(cat===UNCATEGORIZED){if(item.folder)return false;}
  else if(cat&&item.category!==cat&&item.folder!==cat)return false;
  if(month&&!item.date.startsWith(month))return false;
  if(!words.length||hits[item.key])return true;
  const fields=[item.title,words.some(w=>/^\d{4}/.test(w))?item.date:'',item.folder.replace(/^\d+_/,'' ),...(item.tags||[]),item.excerpt||item.text,...item.files.map(d=>d.filename)].join(' ').toLowerCase();
  return words.every(word=>/^#\d+$/.test(word)?word==='#'+item.id:fields.includes(word));
}
function sortItems(a,b){
  const relevance=(hits[a.key]?.rank??9)-(hits[b.key]?.rank??9);
  if(relevance)return relevance;
  if(scope==='recent')return historyKeys.indexOf(a.key)-historyKeys.indexOf(b.key);
  const by=$('shelfSort').value;
  if(by==='name')return a.title.localeCompare(b.title,'zh-CN')||b.id-a.id;
  return (by==='date'?b.date.localeCompare(a.date):0)||b.updated_at.localeCompare(a.updated_at)||b.id-a.id;
}
function controls(){
  const cat=$('shelfCategory').value, kind=$('shelfKind').value;
  root.querySelector('h1').textContent=cat?(cat===UNCATEGORIZED?'未分类':cleanCatName(cat)):WorkspacePrefs.label('archives');
  $('shelfNew').textContent='＋ 存资料';
  $('shelfCount').textContent=looking?'正在补查正文和附件…':searchProblem?visible.length+' 条快速匹配 · 正文暂不可查':visible.length+' 条';
  for(const b of $('shelfScopes').children)b.setAttribute('aria-pressed',String(b.dataset.v===scope));
  if($('shelfKindBar')){
    for(const b of $('shelfKindBar').children)b.setAttribute('aria-pressed',String(b.dataset.v===kind));
  }
  $('shelfDense')?.setAttribute('aria-pressed',String(viewPrefs.dense&&!viewPrefs.grid));
  $('shelfGrid')?.setAttribute('aria-pressed',String(viewPrefs.grid));
  $('shelfLayout').classList.toggle('is-grid',viewPrefs.grid);
  list.classList.toggle('is-dense',viewPrefs.dense&&!viewPrefs.grid);
  const catLabel=cat===''?'':cat===UNCATEGORIZED?'未分类':cleanCatName(cat);
  const labels=[['Kind',kinds[kind]],['Month',$('shelfMonth').value],['Category',catLabel]];
  $('shelfChips').innerHTML=labels.filter(([,name])=>name).map(([k,name])=>action('clear',esc(name)+' ×',k)).join('');
  $('shelfFilters').classList.toggle('filtered',!!$('shelfChips').childElementCount);
  STATE.quickOnly=false;
  Desk.drawNav();
}
function cancelSearch(){
  clearTimeout(searchTimer);
  searchSeq++;
  searchController?.abort();
  searchController=null;
}
function filter(search=false,reload=false){
  if(search){
    cancelSearch();
    const seq=searchSeq, q=query.value.trim();
    words=q.toLowerCase().split(/\s+/).filter(Boolean);hits={};looking=!!q;searchProblem=false;
    if(q){
      searchTimer=setTimeout(async()=>{
        const ctrl=typeof AbortController==='function'?new AbortController():null;
        searchController=ctrl;
        const timeout=ctrl?setTimeout(()=>ctrl.abort(),12000):null;
        try{
          const result=await apiFetch('/api/lookup?scope=shelf&q='+encodeURIComponent(q),ctrl?{signal:ctrl.signal}:{timeoutMs:12000});
          if(seq!==searchSeq)return;
          hits=result.hits||{};
        }catch(_){
          if(seq!==searchSeq)return;
          searchProblem=true;
        }finally{
          if(timeout)clearTimeout(timeout);
          if(searchController===ctrl)searchController=null;
        }
        if(seq===searchSeq){
          looking=false;
          if(isActive())filter(false,reload);else DIRTY_TABS.archives=true;
        }
      },210);
    }
  }
  visible=items().filter(match).sort(sortItems);
  controls();
  const saved=restorePosition;
  if(!looking)restorePosition=null;
  const previous=visible.findIndex(a=>a.key===target);
  if(!editor&&!looking&&previous<0){
    target=visible[0]?.key||'';
    if(!saved)readMode(false);
  }
  if(previous>=limit)limit=previous+pageSize;
  drawList();
  if(saved)list.scrollTop=saved.scroll;
  if(needingScroll&&previous>=0){scrollToActive();needingScroll=false;}
  if(editor||looking)return;
  if(!target){
    readSeq++;current=null;
    reader.innerHTML=blank();return;
  }
  if(reload||target!==current?.key)return read(target,{scroll:saved?.read});
  if(reader.dataset.query!==query.value||reader.dataset.match!==String(hits[target]?.file_id||''))paint(current,saved?.read??reader.scrollTop);
  else if(saved)reader.scrollTop=saved.read;
}
function blank(){
  if(!items().length)return `<div class="shelf-empty">${ico('folder')}<h2>把同一件事的资料放在一起</h2>
    <p>可以只写一段话，也可以把照片、录音和文档一起拖到这里。</p>${STATE.can_edit?action('new','存第一份资料','','btn-primary'):''}</div>`;
  return '<div class="shelf-empty">换个关键词，或清除筛选后再试。</div>';
}
function highlight(str){return words.length?highlightKeywordsHtml(str,words):esc(str);}
function hitFilename(item,hit){return item.files.find(d=>Number(d.id)===Number(hit?.file_id))?.filename||'附件 #'+hit.file_id;}
function drawList(){
  const scroll=list.scrollTop;
  const currentFocus=list.contains(document.activeElement)&&document.activeElement?.dataset.s==='select';
  const grid=viewPrefs.grid, dense=viewPrefs.dense&&!grid;
  let html='';
  for(const a of visible.slice(0,limit)){
    const hit=hits[a.key], n=a.files.length;
    const snippet=hit&&hit.rank>0?hit.excerpt:'';
    const matchLabel=hit?.file_id?hitFilename(a,hit)+' · ':'';
    const types=[...a.types].map(k=>kinds[k]).join(' · ');
    const thumb=a.files.find(d=>kindOf(d)==='image');
    const folderBadge=a.folder?`<span class="shelf-badge">${esc(cleanCatName(a.folder))}</span>`:'';
    const tagChips=(a.tags||[]).slice(0,2).map(t=>`<span class="shelf-tag-mini">#${esc(t)}</span>`).join('');
    if(grid){
      const excerpt=!thumb&&a.text?a.text.replace(/[#*`>\r\n]+/g,' ').trim().slice(0,88):'';
      html+=`<button class="shelf-item shelf-card" data-s="select" data-v="${a.key}" aria-current="${a.key===target}" title="${esc(a.title)}">
        ${thumb?`<span class="shelf-card-thumb"><img loading="lazy" decoding="async" src="/api/media/${thumb.id}" alt=""></span>`:''}
        <span class="shelf-card-body">
          <span class="shelf-item-title">${a.is_pinned?ico('pin'):''}${highlight(a.title)}</span>
          ${snippet?`<span class="shelf-hit">${highlight(matchLabel+snippet)}</span>`:excerpt?`<span class="shelf-card-excerpt">${highlight(excerpt)}</span>`:''}
          ${folderBadge||tagChips?`<span class="shelf-item-pills">${folderBadge}${tagChips}</span>`:''}
          <span class="shelf-item-meta"><time>${esc(a.date)}</time><span>${n?types:'文字'}</span>${n?`<small>${ico('file')} ${n}</small>`:''}</span>
        </span></button>`;
    }else if(dense){
      html+=`<button class="shelf-item" data-s="select" data-v="${a.key}" aria-current="${a.key===target}" title="${esc(a.title)}">
        <span class="shelf-dense-row">
          <span class="shelf-item-title">${a.is_pinned?ico('pin'):''}${highlight(a.title)}</span>
          ${folderBadge}
          <time>${esc(a.date.slice(5)||a.date)}</time>
          ${n?`<small>${ico('file')}${n}</small>`:''}
        </span></button>`;
    }else{
      html+=`<button class="shelf-item${thumb?' has-thumb':''}" data-s="select" data-v="${a.key}" aria-current="${a.key===target}" title="${esc(a.title)}">
        <span class="shelf-row-main">
          <span class="shelf-item-title">${a.is_pinned?ico('pin'):''}${highlight(a.title)}</span>
          ${snippet?`<span class="shelf-hit">${highlight(matchLabel+snippet)}</span>`:''}
          ${folderBadge||tagChips?`<span class="shelf-item-pills">${folderBadge}${tagChips}</span>`:''}
          <span class="shelf-item-meta"><time>${esc(a.date)}</time><span>${n?types:'文字'}</span>
            ${n?`<small>${ico('file')} ${n}</small>`:''}</span>
        </span>
        ${thumb?`<span class="shelf-row-thumb"><img loading="lazy" decoding="async" src="/api/media/${thumb.id}" alt=""></span>`:''}
      </button>`;
    }
  }
  if(visible.length>limit)html+=action('more','再显示 '+Math.min(visible.length-limit,pageSize)+' 条','','shelf-more');
  if(!html)html=`<div class="shelf-none" role="status">${looking?'正在查找正文和附件…':searchProblem?'没有找到快速匹配；正文和附件暂不可查':scope==='recent'?'暂无浏览记录':scope==='pin'?'点资料右上方的「常用」即可固定在这里':'没有找到资料'}
    ${searchProblem?action('retrySearch','重试正文查找'):items().length&&!looking?action('reset','查看全部'):''}</div>`;
  list.innerHTML=html;
  list.scrollTop=scroll;
  if(currentFocus)scrollToActive(true);
}
function scrollToActive(focus=false){
  const button=list.querySelector('[aria-current=true]');
  if(!button)return;
  if(focus)button.focus({preventScroll:true});
  const bounds=list.getBoundingClientRect(), row=button.getBoundingClientRect();
  if(row.top<bounds.top)list.scrollTop+=row.top-bounds.top;
  else if(row.bottom>bounds.bottom)list.scrollTop+=row.bottom-bounds.bottom;
}
function more(){
  if(visible.length<=limit)return;
  limit+=pageSize;drawList();
}
async function select(key,focus=false){
  if(editor&&editor.item.key!==key&&!await leaveEditor())return;
  if(!visible.some(i=>i.key===key))return;
  readMode(true);remember(key);
  target=key;
  const pos=visible.findIndex(i=>i.key===key);
  if(pos>=limit){limit=pos+pageSize;drawList();}
  for(const el of list.querySelectorAll('[data-s="select"]'))el.setAttribute('aria-current',String(el.dataset.v===key));
  scrollToActive(focus);
  if(!editor&&current?.key!==key)await read(key);
}
async function fetchItem(key){
  const record=key[0]==='r', res=await apiFetch(path(key)+(record?'?light=1':''));
  const item=record?res.record:res.archive;
  if(!item||item.id!==Number(key.slice(1)))throw new Error('未读到所选资料，请重试');
  return wrap(item,record);
}
async function read(key,{scroll}={}){
  const seq=++readSeq, same=current?.key===key;
  if(!same){current=null;reader.innerHTML='<div class="shelf-empty">正在打开…</div>';}
  try{
    const item=await fetchItem(key);
    if(seq!==readSeq||target!==key||editor)return;
    const unchanged=same&&current?.revision===item.revision&&
      JSON.stringify(current.files)===JSON.stringify(item.files)&&reader.dataset.mode===String(STATE.can_edit)&&reader.dataset.query===query.value&&
      reader.dataset.links===linkBar(item)&&reader.dataset.match===String(hits[key]?.file_id||'');
    current=item;
    if(!unchanged)paint(item,scroll??(same?reader.scrollTop:0));
    else if(scroll!=null)reader.scrollTop=scroll;
  }catch(err){
    if(seq!==readSeq||target!==key||editor)return;
    current=null;
    reader.innerHTML=`<div class="shelf-empty">${esc(err.message)}${action('retry','重试')}${action('back','返回列表')}</div>`;
  }
}

function linkBar(a){
  const task=STATE.tasks.find(t=>t.id===a.linked_task_id);
  const other=items().find(x=>x.key==='r'+a.linked_record_id);
  const links=items().filter(x=>a.record&&x.linked_record_id===a.id);
  if(other)links.unshift(other);
  const buttons=(task?action('task','事项 · '+esc(task.title),task.id):'')+links.map(x=>action('related',esc(x.title),x.key)).join('');
  return buttons?'<div class="shelf-links"><small>关联</small>'+buttons+'</div>':'';
}
function copyToTask(source,id){
  const file=source.files.find(f=>f.id===id);
  if(!STATE.can_edit||!file)return;
  const modal=$('shelfCopyBackdrop'),input=$('shelfCopyQuery'),choices=$('shelfCopyTasks'),submit=$('shelfCopyConfirm');
  const tasks=STATE.tasks.filter(t=>t.status!=='archived');
  const origin=taskNoteKey(0);
  $('shelfCopyFile').textContent=file.filename;
  input.value='';
  function update(){
    const terms=input.value.toLowerCase().trim().split(/\s+/);
    const rows=tasks.filter(t=>terms.every(w=>/^#\d+$/.test(w)?w==='#'+t.id:
      [t.title,t.short_title,t.doc_number,t.issuing_org].join(' ').toLowerCase().includes(w)));
    const favorite=rows.find(t=>t.id===source.linked_task_id);
    if(favorite)rows.unshift(...rows.splice(rows.indexOf(favorite),1));
    choices.replaceChildren(...rows.map(t=>new Option((t===favorite?'已关联 · ':'')+t.title+'  #'+t.id,t.id)));
    choices.selectedIndex=rows.length?0:-1;
    submit.disabled=!rows.length;
    $('shelfCopyHint').textContent=rows.length?'保留原件，重名文件不会被覆盖。':'没有匹配的在办事项';
  }
  submit.onclick=async()=>{
    if(submit.disabled||!choices.value||origin!==taskNoteKey(0))return;
    submit.disabled=input.disabled=choices.disabled=true;
    try{
      if(await copyRefDocToTask(+choices.value,id))hideBackdrop('shelfCopyBackdrop');
    }finally{submit.disabled=input.disabled=choices.disabled=false;}
  };
  input.oninput=update;
  choices.ondblclick=()=>submit.click();
  input.onkeydown=choices.onkeydown=e=>{
    if(e.isComposing||e.keyCode===229)return;
    if(e.key==='Enter'){e.preventDefault();submit.click();}
    if(e.target===input&&e.key==='ArrowDown'){e.preventDefault();choices.focus();}
  };
  update();modal.style.display='flex';input.focus();
}
function fileTools(d){
  return `<details class="shelf-menu"><summary title="文件操作" aria-label="文件操作 · ${esc(d.filename)}">•••</summary><div>
    ${action('preview','预览',d.id)}${STATE.can_edit?action('reuse','复制到事项',d.id):''}${action('copyFile','复制文件名',d.id)}
    <a class="btn" href="/api/docs/${d.id}/download">下载副本</a>
    ${STATE.is_localhost?action('launch','系统打开',d.id):''}
    ${STATE.can_edit?action('rename','重命名',d.id)+action('removeFile','移除文件',d.id,'shelf-danger'):''}
  </div></details>`;
}
function fileRow(d){
  const kind=kindOf(d), media=kind==='audio'||kind==='video', name=esc(d.filename);
  const ext=esc((d.filename.split('.').pop()||'').slice(0,5).toUpperCase());
  const open=/\.(docx?|wps|xlsx?|et|pptx?|dps)$/i.test(d.filename)?'WPS 打开':'系统打开';
  const nativeHandle=window.GW_DESKTOP_BRIDGE?.nativeFileDrag?`<button type="button" class="native-drag-grip" draggable="false" onmousedown="startNativeFileDrag(event,${d.id})" title="按住直接拖到 WPS / 微信 / 桌面">⠿</button>`:'';
  return `<div class="shelf-file" data-file="${d.id}" draggable="true">
    <div class="shelf-line">${nativeHandle}<button data-s="preview" data-v="${d.id}" class="shelf-file-name" title="预览 ${name}">
      <span class="shelf-ext" data-type="${kind}">${ext}</span><span>${name}</span></button>
      <small>${formatFileSizeShort(d.file_size)}</small>
      ${stageButton(d)}
      ${STATE.is_localhost&&!media?action('launch',open,d.id,'shelf-launch'):''}${fileTools(d)}</div>
    ${media?`<${kind} controls preload="none" src="/api/media/${d.id}" aria-label="${name}"></${kind}>`:''}
  </div>`;
}
function stageButton(d){
  const staged=!!window.StagingTray?.has(d.id);
  return `<button type="button" class="btn-stage-mini ${staged?'is-staged':''}" data-s="stage" data-v="${d.id}" data-stage-id="${d.id}" aria-label="${esc(d.filename)}：暂存" aria-pressed="${staged}" title="切换此文件的暂存状态">${staged?'✓ 已暂存':'+暂存'}</button>`;
}
function photo(d){
  const nativeHandle=window.GW_DESKTOP_BRIDGE?.nativeFileDrag?`<button type="button" class="native-drag-grip" draggable="false" onmousedown="startNativeFileDrag(event,${d.id})" title="按住直接拖到 WPS / 微信 / 桌面" aria-label="拖出 ${esc(d.filename)}">⠿</button>`:'';
  return `<div class="shelf-photo" data-file="${d.id}" draggable="true">
    <button type="button" class="shelf-photo-preview" data-s="photo" data-v="${d.id}" title="${esc(d.filename)}">
      <img loading="lazy" decoding="async" draggable="false" src="/api/media/${d.id}" alt="${esc(d.filename)}"></button>
    <div class="shelf-photo-controls">${stageButton(d)}${nativeHandle}</div>
    ${fileTools(d)}</div>`;
}
function paint(a,y=0){
  if(editor||target!==a.key)return;
  const edit=STATE.can_edit;
  const photos=a.files.filter(d=>kindOf(d)==='image'), files=a.files.filter(d=>kindOf(d)!=='image');
  const hit=hits[a.key], linked=linkBar(a);
  const note=a.text?renderSimpleMarkdown(a.text,words):'';
  const count=a.files.length;
  reader.dataset.mode=String(edit);reader.dataset.query=query.value;
  reader.dataset.links=linked;reader.dataset.match=String(hit?.file_id||'');
  reader.innerHTML=`<div class="shelf-paper">
    <div class="shelf-line shelf-top">
      ${action('back',viewPrefs.grid?'‹ 返回总览':'‹ 列表','','shelf-back')}
      <time>${ico('calendar')} ${esc(a.date)}</time>
      <div class="shelf-line shelf-ops">
        ${edit?action('agent','复制给 Agent'):''}
        ${edit?`<button data-s="pin" aria-pressed="${a.is_pinned}" class="btn" title="${a.is_pinned?'移出常用':'加入常用'}">${ico('pin')}${a.is_pinned?'已加入常用':'常用'}</button>`:''}
        ${edit?action('edit',ico('edit')+' 编辑','','btn-primary'):''}
        <details class="shelf-menu"><summary aria-label="更多资料操作" title="更多资料操作">•••</summary>
        <div>${action('copyTitle','复制标题')}${a.text?action('copy','复制正文'):''}
        ${STATE.is_localhost?action('folder','打开所在目录'):''}
        ${action('path','复制目录路径')}<a class="btn" href="${path(a.key)}/zip">整条打包下载</a>
        ${edit?action('remove','移除资料','','shelf-danger'):''}</div></details>
      </div>
    </div>
    <h2>${copyLabel(a.title,'资料标题')}</h2>
    ${a.folder||a.tags.length||edit?`<div class="shelf-tags">${a.folder?action('category',ico('folder')+' '+esc(cleanCatName(a.folder)),a.folder):''}
      ${edit?action('quickCat',a.folder?'改分类':'＋ 归类','','shelf-cat-edit'):''}
      ${a.tags.map(tag=>action('tag','# '+esc(tag),tag)).join('')}</div>`:''}
    ${linked}
    ${hit?.file_id?action('preview','打开命中附件 · '+esc(hitFilename(a,hit)),hit.file_id,'shelf-match'):''}
    ${a.text?`<div class="shelf-line shelf-section"><h3>正文</h3>${action('copy',ico('copy')+' 复制正文')}</div>
      <div class="shelf-text" ${edit?'title="双击编辑正文"':''}>${note}</div>`:edit?action('write','＋ 写正文或补充说明','','shelf-add-note'):''}
    <div class="shelf-files" data-key="${a.key}">
      <div class="shelf-line shelf-section"><h3>附件 <small>${count||''}</small></h3>
        ${STATE.is_localhost?action('folder',ico('folder')+' 目录'):''}
        ${count?`<a class="btn btn-sm" href="${path(a.key)}/zip">${ico('download')} 打包</a>`:''}
        ${edit?`<label class="btn btn-sm shelf-upload">${ico('plus')} 添加文件<input type="file" multiple aria-label="添加附件"></label>`:''}
      </div>
      ${files.map(fileRow).join('')}
      ${photos.length?`<div class="shelf-photos">${photos.slice(0,32).map(photo).join('')}</div>
        ${photos.length>32?action('photos','显示更多照片 · 剩余 '+(photos.length-32)) :''}`:''}
      ${edit?'<div class="shelf-drop">拖入文件或粘贴截图，追加到这条资料</div>':!count?'<p>暂无附件</p>':''}
    </div>
    <div class="shelf-bottom">更新于 ${esc(a.updated_at||'')}</div>
  </div>`;
  reader.scrollTop=y;
}
function gallery(id){
  STATE.lightboxList=current.files.filter(d=>kindOf(d)==='image').map(d=>({
    url:'/api/media/'+d.id,title:d.filename,dl:'/api/docs/'+d.id+'/download',id:d.id
  }));
  STATE.lightboxIndex=STATE.lightboxList.findIndex(d=>d.id===id);
  if(STATE.lightboxIndex<0)return;
  renderLightboxSlide();
  $('imageLightboxBackdrop').style.display='flex';
}
async function modify(a,payload){
  const result=await apiFetch(path(a.key)+(a.record?'?light=1':''),{method:'PUT',body:JSON.stringify({...payload,expected_revision:a.revision})});
  const value=a.record?result.record:result.archive;
  if(!value||value.id!==a.id||!value.revision)throw new Error('未收到保存结果，请核对资料');
  return wrap(value,a.record);
}
async function remove(item){
  const dlg=await showCustomDialog({title:'移除资料',message:'从工作台移除《'+item.title+'》及其 '+item.files.length+' 份附件？默认保留本地正文和原件。',
    checkLabel:'同时把此资料目录及内容移入可恢复区',danger:true});
  if(!dlg?.confirmed)return;
  const res=await apiFetch(path(item.key)+'?delete_disk='+(dlg.checked?'1':'0'),{method:'DELETE'});
  await loadBootstrap();
  if(dlg.checked)showToast(removalOutcome(res,'已从工作台移除此资料'));
  else reportBundleRemoval(item.record?'records':'archives',item.id,false);
}
async function append(key,files){
  if(!STATE.can_edit||!files?.length)return;
  if(!key||key!==current?.key||editor)return showToast('请先选中资料并完成编辑');
  if(busy)return showToast('正在保存，完成后可继续添加');
  const title=current.title;
  busy=true;reader.setAttribute('aria-busy','true');
  try{
    await uploadFilesFormData(path(key)+'/files?light=1',files);
    await loadBootstrap();
    showToast('已向《'+title+'》添加 '+files.length+' 个文件');
  }catch(err){showToast('未确认添加结果，请核对后重试。'+err.message);}
  finally{busy=false;reader.removeAttribute('aria-busy');}
}
function filesRemoved(ids){
  if(!current?.files.some(f=>ids.includes(f.id)))return;
  current.files=current.files.filter(f=>!ids.includes(f.id));
  if(!editor)paint(current,reader.scrollTop);
}

// 编辑时不允许刷新、检索或迟到的响应重建输入框。连续保存只提交仍有变化的字段。
let editor=null;
function formData(ed){
  const item=ed.item;
  const values={title:$('shelfTitle').value.trim(),archive_date:$('shelfDate').value,
    category:$('shelfCat').value.trim()||'未分类',tags:$('shelfTags').value.trim(),
    linked_task_id:Number($('shelfTask').value)||null,[item.record?'content_md':'notes_md']:$('shelfText').value};
  if(!item.record){
    values.is_quick=false;
    values.linked_record_id=Number($('shelfLink').value)||null;
  }
  return values;
}
function changes(ed){
  return Object.fromEntries(Object.entries(formData(ed)).filter(([k,v])=>v!==ed.base[k]));
}
function dirtyBadge(){
  const pending=editor&&editor.pending;
  const dirty=editor&&Object.keys(changes(editor)).length>0;
  $('tabBtnArchives')?.classList.toggle('has-unsaved',!!pending||!!dirty);
  if(!editor)return;
  $('shelfSaveState').textContent=editor.message||(pending?'保存中…':dirty?'未保存':'已保存');
  $('shelfSaveState').classList.toggle('shelf-danger',!!editor.message);
}
function edit(){
  if(!current||!STATE.can_edit||editor||busy)return;
  readSeq++;
  const a=current;
  const ed=editor={item:a,scroll:reader.scrollTop,base:{},pending:null,queued:false,message:''};
  folders();
  reader.innerHTML=`<div class="shelf-paper shelf-editor">
    <div class="shelf-line"><strong>编辑资料</strong><span id="shelfSaveState" role="status"></span>
      ${action('cancel','退出编辑')}${action('save','保存','','btn-primary')}</div>
    <div id="shelfConflict" hidden>${action('compare','查看差异')}${action('duplicate','另存为新资料')}<pre></pre></div>
    <label>标题<input class="form-control" id="shelfTitle" value="${esc(a.title)}"></label>
    <label>正文<textarea id="shelfText" class="form-control" placeholder="直接输入或粘贴文字，也支持 Markdown"></textarea></label>
    <div class="shelf-line shelf-edit-hints">${action('copy','复制正文')}${action('togglePreview','预览排版')}<small>Ctrl + S 保存</small></div>
    <div id="shelfPreview" class="shelf-text" hidden></div>
    <div class="shelf-pair">
      <label>资料日期<input type="date" class="form-control" id="shelfDate" value="${esc(a.date)}"></label>
      <label>关联事项<select class="form-control" id="shelfTask"></select></label>
      <label>分类（可留空）<input class="form-control" list="shelfFolders" id="shelfCat" value="${esc(a.folder)}"></label>
      <label>标签<input class="form-control" id="shelfTags" placeholder="空格分隔" value="${esc(a.tags.join(' '))}"></label>
      ${!a.record?`<label ${a.linked_record_id?"":"hidden"}>历史关联资料<select class="form-control" id="shelfLink"></select></label>`:''}
    </div></div>`;
  $('shelfText').value=a.text;
  taskOptions($('shelfTask'),a.linked_task_id);
  if(!a.record)options($('shelfLink'),STATE.important_records.map(r=>[r.title,r.id]),'不关联',a.linked_record_id);
  ed.base=formData(ed);
  reader.scrollTop=0;
  $('shelfText').focus({preventScroll:true});
  dirtyBadge();
}
function preview(){
  if(editor&&!$('shelfPreview').hidden)$('shelfPreview').innerHTML=renderSimpleMarkdown($('shelfText').value);
}
const delayedPreview=debounceFn(preview,180);
reader.addEventListener('input',()=>{if(editor){dirtyBadge();delayedPreview();}});
async function save(){
  const ed=editor;
  if(!ed||!STATE.can_edit)return false;
  if(ed.pending){ed.queued=true;return ed.pending;}
  ed.message='';
  ed.pending=(async()=>{
    do{
      ed.queued=false;
      const fields=changes(ed);
      if(!Object.keys(fields).length)return true;
      if(!$('shelfTitle').value.trim())throw new Error('请填写标题');
      if(!$('shelfDate').value&&'archive_date' in fields)throw new Error('请选择资料日期');
      const next=await modify(ed.item,fields);
      if(ed!==editor)return false;
      current=ed.item=next;
      for(const [k,v] of Object.entries(fields))ed.base[k]=v;
      if('title' in fields&&$('shelfTitle').value.trim()===fields.title){
        ed.base.title=$('shelfTitle').value=next.title;
      }
      $('shelfConflict').hidden=true;
      await loadBootstrap();
    }while(ed===editor&&ed.queued);
    return true;
  })();
  dirtyBadge();
  try{return await ed.pending;}
  catch(err){
    if(ed===editor){
      ed.message=err.message;
      $('shelfConflict').hidden=![404,409].includes(err.status);
    }
    return false;
  }finally{
    ed.pending=null;
    if(editor===ed)dirtyBadge();
  }
}
async function leaveEditor(){
  const ed=editor;
  if(!ed)return true;
  if(ed.closing)return false;
  ed.closing=true;
  try{
    if(ed.pending){
      try{if(!await ed.pending)return false;}catch(_){return false;}
    }
    if(Object.keys(changes(ed)).length){
      const choice=await showCustomDialog({title:'资料还有修改未保存',message:'保存《'+ed.item.title+'》的本次修改后继续？',allowDiscard:true});
      if(choice?.confirmed){
        if(!await save()||Object.keys(changes(ed)).length)return false;
      }else if(!choice?.discard)return false;
    }
    if(editor!==ed)return false;
    editor=null;dirtyBadge();paint(ed.item,ed.scroll);
    return true;
  }finally{ed.closing=false;}
}
async function compare(){
  const ed=editor, saved=await fetchItem(ed.item.key);
  if(ed!==editor)return;
  const data=formData(ed);
  const left=[saved.title,saved.date,saved.category,saved.tags.join(' '),saved.text].join('\n');
  const right=[data.title,data.archive_date,data.category,data.tags,$('shelfText').value].join('\n');
  $('shelfConflict').querySelector('pre').textContent='− 当前库内　+ 本次输入\n'+lineChanges(left,right);
}
async function duplicate(){
  const ed=editor, fields=formData(ed);
  if(ed.pending||busy)return;
  const confirmation=await showCustomDialog({title:'另存一份',message:'另存当前标题、正文和标签，附件仍留在原资料。',inputDefault:fields.title+'（副本）'});
  if(!confirmation?.confirmed||!confirmation.value?.trim()||ed!==editor)return;
  if(JSON.stringify(fields)!==JSON.stringify(formData(ed)))return showToast('输入已变化，请重新另存');
  const body={...fields,title:confirmation.value.trim(),notes_md:$('shelfText').value};
  busy=true;
  try{
    const {archive}=await apiFetch('/api/archives',{method:'POST',body:JSON.stringify(body)});
    if(editor===ed&&JSON.stringify(fields)===JSON.stringify(formData(ed))){
      editor=null;dirtyBadge();target='a'+archive.id;reset();needingScroll=true;readMode(true);
    }
    await loadBootstrap();
    showToast('已另存为新资料，附件保留在原处');
  }finally{busy=false;}
}
window.addEventListener('beforeunload',e=>{
  if(busy||editor&&(editor.pending||Object.keys(changes(editor)).length)){e.preventDefault();e.returnValue='';}
});

function updateSearch(){
  limit=pageSize;list.scrollTop=0;
  return filter(true);
}
async function handle(b){
  const op=b.dataset.s,v=b.dataset.v,a=current;
  switch(op){
    case 'new':return QuickStore.open(null,{quick:false,category:$('shelfCategory').value});
    case 'filter':return setOptions($('shelfOptions').hidden);
    case 'organize':return openCategoryManager('archive');
    case 'toggleDense':
      if(viewPrefs.grid){viewPrefs.grid=false;viewPrefs.dense=true;readMode(false);}
      else viewPrefs.dense=!viewPrefs.dense;
      saveViewPrefs();controls();drawList();return;
    case 'toggleGrid':
      viewPrefs.grid=!viewPrefs.grid;
      if(viewPrefs.grid)readMode(false);
      saveViewPrefs();controls();drawList();
      if(!viewPrefs.grid&&current)paint(current,reader.scrollTop);
      return;
    case 'kind':
      $('shelfKind').value=$('shelfKind').value===v?'':v;
      list.scrollTop=0;limit=pageSize;return filter();
    case 'quickCat':{
      if(!STATE.can_edit||!a||busy)return;
      const existing=folders();
      const hint=existing.length?'已有分类：'+existing.map(cleanCatName).join('、')+'（留空表示未分类）':'输入分类名（留空表示未分类）';
      const dlg=await showCustomDialog({title:'设置资料分类',message:hint,inputDefault:a.folder||'',inputPlaceholder:'输入或填写已有分类名'});
      if(!dlg?.confirmed)return;
      const nextCat=dlg.value.trim()||'未分类';
      if(nextCat===(a.category||'未分类'))return;
      busy=true;
      try{await modify(a,{category:nextCat});await loadBootstrap();showToast('已归类至「'+(nextCat==='未分类'?'未分类':cleanCatName(nextCat))+'」');}
      finally{busy=false;}
      return;
    }
    case 'reset':reset();return filter();
    case 'retrySearch':return updateSearch();
    case 'clear':$('shelf'+v).value='';return filter();
    case 'scope':scope=v;list.scrollTop=0;limit=pageSize;return filter();
    case 'category':reset();syncCategorySelect();$('shelfCategory').value=v;if(viewPrefs.grid)readMode(false);return filter();
    case 'tag':reset();query.value=v;return updateSearch();
    case 'retry':return read(target);
    case 'select':return select(v);
    case 'back':readMode(false);scrollToActive(true);return;
    case 'more':return more();
    case 'task':return locateTaskCard(+v);
    case 'related':return open(v);
    case 'agent':return openAgentHandoff(a.key.toUpperCase(),a.title);
    case 'write':
    case 'edit':return edit();
    case 'save':return save();
    case 'cancel':if(await leaveEditor())return filter(false,true);return;
    case 'compare':return compare();
    case 'duplicate':return duplicate();
    case 'togglePreview':
      $('shelfPreview').hidden=!$('shelfPreview').hidden;
      b.textContent=$('shelfPreview').hidden?'预览排版':'收起预览';preview();return;
    case 'copy':return copyText(editor?$('shelfText').value:a.text,'已复制正文');
    case 'copyTitle':return copyText(a.title,'已复制资料标题');
    case 'folder':return openLocalPath('folder',null,a.folder_rel_path);
    case 'path':return copyText(a.folder_abs_path||STATE.workspace_root+'/'+a.folder_rel_path,'已复制资料路径');
    case 'pin':
      if(busy)return;
      busy=true;b.disabled=true;
      try{await modify(a,{is_pinned:!a.is_pinned});await loadBootstrap();}
      finally{b.disabled=false;busy=false;}
      return;
    case 'remove':if(!busy)return remove(a);return;
    case 'photo':return gallery(+v);
    case 'photos':{
      const photos=a.files.filter(d=>kindOf(d)==='image'), n=reader.querySelectorAll('.shelf-photo').length;
      reader.querySelector('.shelf-photos').insertAdjacentHTML('beforeend',photos.slice(n,n+48).map(photo).join(''));
      if(n+48>=photos.length)b.remove();else b.textContent='显示更多照片 · 剩余 '+(photos.length-n-48);
      return;
    }
    case 'reuse':return copyToTask(a,+v);
    case 'copyFile':return copyText(a.files.find(f=>f.id===+v).filename,'已复制文件名');
    case 'launch':return openLocalPath('file',+v);
    case 'rename':return renameDocByIdPrompt(+v);
    case 'removeFile':return deleteDocQuick(+v);
    case 'preview':return openDocPreview(+v);
    case 'stage':return window.StagingTray?.toggle(+v);
  }
}
root.addEventListener('click',e=>{
  const btn=e.target.closest('[data-s]');
  if(btn)handle(btn).catch(err=>showToast(err.message));
});
document.addEventListener('click',e=>{
  for(const menu of root.querySelectorAll('.shelf-menu[open]')){
    if(!menu.querySelector('summary').contains(e.target))menu.open=false;
  }
});
root.addEventListener('toggle',e=>{
  if(!e.target.open||!e.target.matches('.shelf-menu'))return;
  const menu=e.target;
  menu.classList.remove('above');
  const bounds=menu.querySelector('div').getBoundingClientRect();
  if(bounds.bottom>reader.getBoundingClientRect().bottom&&menu.getBoundingClientRect().top>bounds.height+70)menu.classList.add('above');
},true);
reader.addEventListener('dblclick',e=>{if(e.target.closest('.shelf-text'))edit();});
query.addEventListener('input',e=>{if(!e.isComposing)updateSearch();});
query.addEventListener('compositionend',updateSearch);
list.addEventListener('scroll',()=>{
  if(list.scrollHeight-list.clientHeight-list.scrollTop<140)more();
},{passive:true});
root.addEventListener('change',e=>{
  if(e.target.type==='file'){
    append(e.target.closest('[data-key]')?.dataset.key,Array.from(e.target.files));e.target.value='';
  }else if(e.target.closest('#shelfOptions')){
    list.scrollTop=0;limit=pageSize;filter();
  }
});
root.addEventListener('keydown',e=>{
  if(e.defaultPrevented||e.isComposing||e.keyCode===229)return;
  const item=e.target.closest('.shelf-item');
  if((item||e.target===query)&&['ArrowDown','ArrowUp'].includes(e.key)){
    e.preventDefault();
    const index=item?visible.findIndex(x=>x.key===item.dataset.v)+(e.key==='ArrowDown'?1:-1):0;
    if(index<0)query.focus();else if(visible[index])select(visible[index].key,true);
  }else if(e.key==='Enter'&&e.target===query&&visible.length){
    e.preventDefault();select(visible[0].key,true);
  }else if(e.key==='Escape'){
    e.preventDefault();
    const menu=root.querySelector('.shelf-menu[open]');
    if(menu){menu.open=false;menu.querySelector('summary').focus();}
    else if(e.target===query&&query.value){query.value='';updateSearch();}
    else if(editor){leaveEditor().then(ok=>{if(ok)filter(false,true);});}
    else if(narrow.matches||viewPrefs.grid){readMode(false);scrollToActive(true);}
  }else if(e.key==='F2'&&e.target.closest('[data-file]')&&STATE.can_edit){
    e.preventDefault();renameDocByIdPrompt(+e.target.closest('[data-file]').dataset.file);
  }
});
root.addEventListener('dragstart',e=>{
  const f=e.target.closest('.shelf-file[data-file],.shelf-photo[data-file]');
  if(!f)return;
  const id=+f.dataset.file;
  e.dataTransfer.setData('application/x-gw-doc-id',String(id));
  if(typeof _attachDownloadUrlFallback==='function')_attachDownloadUrlFallback(e,id);
  e.dataTransfer.effectAllowed='copy';
});
function clearDrop(){
  root.classList.remove('drop-new','drop-append');
}
root.addEventListener('dragover',e=>{
  if(!e.dataTransfer?.types.includes('Files'))return;
  e.preventDefault();
  if(!STATE.can_edit)return;
  const add=reader.contains(e.target)&&!!current&&!editor;
  root.classList.toggle('drop-append',add);root.classList.toggle('drop-new',!add);
});
root.addEventListener('dragleave',e=>{if(!root.contains(e.relatedTarget))clearDrop();});
root.addEventListener('drop',e=>{
  e.preventDefault();clearDrop();
  if(!STATE.can_edit||!e.dataTransfer.files.length)return;
  if(reader.contains(e.target)&&current&&!editor)append(current.key,Array.from(e.dataTransfer.files));
  else QuickStore.open(e.dataTransfer.files,{quick:false,category:currentCategory()});
});
document.addEventListener('paste',e=>{
  if(!isActive()||!STATE.can_edit||activeLayer()||(!root.contains(e.target)&&e.target!==document.body)||!e.clipboardData?.files?.length||e.defaultPrevented||editor)return;
  if(!current||narrow.matches&&!$('shelfLayout').classList.contains('is-reading')||e.target===query){
    if(!root.contains(e.target)&&e.target!==document.body)return;
    e.preventDefault();QuickStore.open(e.clipboardData.files,{quick:false,category:currentCategory()});return;
  }
  e.preventDefault();append(current.key,Array.from(e.clipboardData.files));
});
return {items,indexChanged,navigate,selectCategory,currentCategory,openCategoryManager,refresh,open,restore,snapshot,taskOptions,folders,categoryIndex,dirtyBadge,leaveEditor,save,filesRemoved,
  editing:()=>!!editor,selected:()=>current,
  created(a){
    if(!isActive()||editor)return;
    reset('all');
    target='a'+a.id;remember(target);needingScroll=true;readMode(true);
  }};
})();
