// 随手存复用资料包、全文索引和文件管理，单独维护未提交的附件。
window.QuickStore = (() => {
'use strict';
const $ = id=>document.getElementById(id);
const box=$('quickBackdrop'), form=$('quickForm'), files=[];
let busy=false, attempt=null;
function pending(){
  $('quickFiles').replaceChildren();
  files.forEach((f,i)=>{
    const row=document.createElement('div'), btn=document.createElement('button');
    btn.type='button';
    btn.className='btn btn-xs';
    btn.textContent='移除';
    btn.setAttribute('aria-label','移除 '+f.name);
    btn.onclick=()=>{if(!busy){files.splice(i,1);pending();}};
    row.append(f.name,btn);
    $('quickFiles').append(row);
  });
}
function open(items){
  if(!STATE.can_edit||busy)return;
  if(!STATE.quick_archive_supported)return showToast('请重启更新后的工作台服务，再使用随手存');
  if(items)files.push(...Array.from(items));
  pending();
  box.style.display='flex';
  $('quickText').focus();
}
function hasDraft(){
  return !!(files.length||$('quickTitle').value||$('quickText').value||$('quickTags').value);
}
function reset(){
  if(busy)return;
  form.reset();
  files.length=0;
  attempt=null;
  pending();
  $('quickError').textContent='';
}
function close(){
  if(busy)return;
  box.style.display='none';
  if(hasDraft())showToast('随手存输入已暂留在本页，再次打开可继续');
}
$('quickCancel').onclick=close;
$('quickClear').onclick=async()=>{
  if(!hasDraft())return;
  const res=await showCustomDialog({title:'清空本次输入',message:'已保存的资料不受影响。',danger:true});
  if(res?.confirmed)reset();
};
$('quickInput').onchange=e=>{open(e.target.files);e.target.value='';};
box.ondragover=e=>{e.preventDefault();form.classList.add('hovering');};
box.ondragleave=()=>form.classList.remove('hovering');
box.ondrop=e=>{
  e.preventDefault();form.classList.remove('hovering');
  if(e.dataTransfer.files.length)open(e.dataTransfer.files);
  else if(!busy)$('quickText').value+=e.dataTransfer.getData('text/plain');
};
box.onpaste=e=>{
  if(!e.clipboardData?.files.length)return;
  e.preventDefault();
  open(Array.from(e.clipboardData.files,f=>f.name==='image.png'?
    new File([f],'截图_'+localDateStr()+'_'+Date.now()+'.png',{type:f.type}):f));
};
form.onkeydown=e=>{
  if(e.key==='Enter'&&!e.isComposing&&(e.ctrlKey||e.metaKey)){
    e.preventDefault();$('quickSubmit').click();
  }
};
form.onsubmit=async e=>{
  e.preventDefault();
  if(!STATE.can_edit||busy)return;
  const title=$('quickTitle').value.trim(),notes=$('quickText').value.trim();
  if(!files.length&&!notes&&!title){$('quickError').textContent='请先添加文件或输入内容';return;}
  busy=true;
  $('quickError').textContent='';
  $('quickSubmit').textContent='正在保存…';
  form.querySelectorAll('input,textarea,button').forEach(el=>el.disabled=true);
  let result;
  try{
    const fields={is_quick:'1',title,notes_md:notes,tags:$('quickTags').value.trim()};
    const next=intakeOperation(attempt,{...fields,files});
    if(next!==attempt)next.date=localDateStr();
    attempt=next;
    result=await uploadFilesFormData('/api/archives',files,{
      ...fields,archive_date:attempt.date,operation_id:attempt.id
    });
    if(!result?.archive?.id)throw new Error('未收到保存回执，请刷新资料存档核对后再重试');
  }catch(err){
    $('quickError').textContent=(err.message||'保存未确认')+'。保留原内容重试可避免重复存入。';
    return;
  }finally{
    busy=false;
    form.querySelectorAll('input,textarea,button').forEach(el=>el.disabled=false);
    $('quickSubmit').textContent='保存';
  }
  reset();
  close();
  if(STATE.activeMainTab==='archives'){
    STATE.quickOnly=true;
    STATE.archCategoryFilter='';
    $('archSearchInput').value='';
    STATE.archCollapsedGroups[result.archive.archive_date]=false;
  }
  await loadBootstrap();
  showToast('已存入「资料存档 · 随手存」　'+result.archive.title);
};
window.addEventListener('beforeunload',e=>{if(hasDraft()){e.preventDefault();e.returnValue='';}});
function links(field,id){
  const items=STATE.archives.filter(a=>a[field]===id);
  return items.length?`<div class="linked-archives"><strong>关联资料</strong>${items.map(a=>
    `<button class="link btn btn-xs" onclick="openArchiveDetail(${a.id})">${escapeHtml(a.title)}</button>`).join('')}</div>`:'';
}
function targets(a){
  const task=STATE.tasks.find(t=>t.id===a.linked_task_id);
  const record=STATE.important_records.find(r=>r.id===a.linked_record_id);
  return (task?`<button class="btn btn-sm" onclick="openTaskDetailDrawer(${task.id})">关联事项 · ${escapeHtml(task.title)}</button>`:'')+
    (record?`<button class="btn btn-sm" onclick="closePreviewDrawerForce();openRecordInTab(${record.id})">重要记录 · ${escapeHtml(record.title)}</button>`:'');
}
function edit(a){
  const sel=$('editArchiveCat');
  sel.innerHTML='';
  if(a.is_quick)sel.add(new Option('保留在随手存',a.category));
  for(const name of STATE.archive_categories){
    if(name!=='随手存'||(!a.is_quick&&a.category===name))sel.add(new Option(name,name));
  }
  sel.value=a.category;
  $('archiveModalTitle').textContent=a.is_quick?'整理随手存 · 选择分类可转正式存档':'编辑资料存档';
  for(const [id,items,value] of [['linkTask',STATE.tasks,a.linked_task_id],['linkRecord',STATE.important_records,a.linked_record_id]]){
    const field=$(id);
    field.replaceChildren(new Option('不关联',''));
    for(const item of items)field.add(new Option(item.title+' · #'+item.id,item.id));
    field.value=value||'';
  }
}
return {open,close,links,targets,edit};
})();
