// 随手存复用资料包、全文索引和文件管理，单独维护未提交的附件。
window.QuickStore = (() => {
'use strict';
const $ = id=>document.getElementById(id);
const box=$('quickBackdrop'), form=$('quickForm'), files=[];
let busy=false, attempt=null, initial=null;
function hint(){
  const cat=$('quickCat')?.value.trim();
  $('quickHeading').textContent=initial?.quick?'随手存':'存资料';
  $('quickHint').textContent='存入资料库'+(cat?`（${cat.replace(/^\d+_/, '')}）`:'（未选分类自动归入「未分类」）')+'，按正式资料管理并计入汇总。';
}
$('quickCat').oninput=hint;
function init(options){
  const cat=options.category&&options.category!=='__uncategorized__'?options.category:'';
  initial={quick:options.quick!==false,day:localDateStr(),task:options.task||null,category:cat};
  $('quickDate').value=initial.day;
  Shelf.taskOptions($('quickTask'),initial.task);
  Shelf.folders();
  $('quickCat').value=cat;
  $('quickExtras').open=!!(initial.task||cat);
  hint();
}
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
function open(items,options={}){
  if(!STATE.can_edit||busy)return;
  if(!STATE.quick_archive_supported)return showToast('请重启更新后的工作台服务，再使用随手存');
  if(box.style.display!=='flex'){
    if(!hasDraft())init(options);
    else showToast('已恢复上次未保存的输入，原关联和汇总设置已保留');
  }
  if(items)files.push(...Array.from(items));
  pending();
  const titleFirst=!!items?.length||!initial?.quick;
  // 统一弹窗焦点管理在打开时记住原按钮，关闭后可接着用键盘。
  const wasOpen=box.style.display==='flex';
  $('quickTitle').toggleAttribute('autofocus',titleFirst);
  $('quickText').toggleAttribute('autofocus',!titleFirst);
  box.style.display='flex';
  if(wasOpen)requestAnimationFrame(()=>(titleFirst?$('quickTitle'):$('quickText'))?.focus());
}
function hasDraft(){
  const cat=$('quickCat').value;
  return !!(files.length||$('quickTitle').value||$('quickText').value||$('quickTags').value||(cat&&cat!==(initial?.category||''))||
    $('quickPin').checked||initial&&(initial.day!==$('quickDate').value||initial.task!==(Number($('quickTask').value)||null)));
}
function reset(){
  if(busy)return;
  form.reset();
  initial=null;
  files.length=0;
  attempt=null;
  pending();
  $('quickError').textContent='';
}
function close(){
  if(busy)return;
  box.style.display='none';
  if(hasDraft())showToast('输入已暂留在本页，再次打开可继续');
}
$('quickCancel').onclick=close;
$('quickClear').onclick=async()=>{
  if(!hasDraft())return;
  const res=await showCustomDialog({title:'清空本次输入',message:'已保存的资料不受影响。',danger:true});
  if(res?.confirmed){const quick=!!initial?.quick;reset();init({quick});}
};
$('quickInput').onchange=e=>{open(e.target.files);e.target.value='';};
box.ondragover=e=>{e.preventDefault();form.classList.add('hovering');};
box.ondragleave=()=>form.classList.remove('hovering');
box.ondrop=e=>{
  e.preventDefault();form.classList.remove('hovering');
  if(e.dataTransfer.files.length)open(e.dataTransfer.files);
  else if(!busy&&!e.dataTransfer.types.includes('application/x-gw-doc-id')&&!e.dataTransfer.types.includes('text/gw-doc-id'))$('quickText').value+=e.dataTransfer.getData('text/plain');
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
  form.querySelectorAll('input,textarea,button,select').forEach(el=>el.disabled=true);
  let result;
  try{
    const fields={is_quick:'0',title,notes_md:notes,tags:$('quickTags').value.trim(),
      category:$('quickCat').value.trim(),is_pinned:$('quickPin').checked?'1':'0',archive_date:$('quickDate').value||initial.day,
      linked_task_id:$('quickTask').value};
    attempt=intakeOperation(attempt,{...fields,files});
    result=await uploadFilesFormData('/api/archives',files,{...fields,operation_id:attempt.id});
    if(!result?.archive?.id)throw new Error('未收到保存回执，请刷新资料库核对后再重试');
  }catch(err){
    $('quickError').textContent=(err.message||'保存未确认')+'。保留原内容重试可避免重复存入。';
    return;
  }finally{
    busy=false;
    form.querySelectorAll('input,textarea,button,select').forEach(el=>el.disabled=false);
    $('quickSubmit').textContent='保存';
  }
  reset();
  close();
  Shelf.created(result.archive);
  await loadBootstrap();
  showToast('已存入资料库 · '+result.archive.title);
};
window.addEventListener('beforeunload',e=>{if(hasDraft()){e.preventDefault();e.returnValue='';}});
function links(field,id){
  const items=Shelf.items().filter(a=>a[field]===id);
  return items.length?`<div class="linked-archives"><strong>关联资料</strong>${items.map(a=>
    `<button class="link btn btn-xs" onclick="Shelf.open('${a.key}')">${escapeHtml(a.title)}</button>`).join('')}</div>`:'';
}
return {open,close,links};
})();
