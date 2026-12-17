'use strict';
// Real Chromium UI against synthetic, loopback-only JSON fixtures. Node 22+; no npm dependencies.
// node tests/v43_frontend_regression.cjs [optional Chromium/Chrome/Edge executable]
const assert=require('node:assert/strict'), fs=require('node:fs'), http=require('node:http');
const path=require('node:path'), os=require('node:os'), {spawn}=require('node:child_process');
const {once}=require('node:events');
const root=path.resolve(__dirname,'..','static');
const date='2026-12-17', stamp=date+' 08:00:00', local='127.0.0.1';
const img={id:301,archive_id:1,filename:'现场照片.png',file_type:'png',doc_role:'archive',category:'项目资料',media_kind:'image',
  file_size:38,tags:[],rel_path:'photos/synthetic.png'};
const attachment={id:201,task_id:1,filename:'专用附件.pdf',doc_role:'incoming',file_size:64,tags:[],rel_path:'a/attachment.pdf'};
const libraryFile={id:400,filename:'未置顶公文.docx',doc_role:'draft',category:'01_综合',file_size:36,tags:[],
  updated_at:stamp,rel_path:'docs/synthetic.docx'};
function task(id,title,category,deadline_time='10:30'){
  return {id,title,category,deadline:date,deadline_time,deadline_info:{days_left:0,level:'danger'},status:'pending',
    updated_at:stamp,created_at:stamp,receipt_units:[],summary:'测试内容',folder_rel_path:'tmp/synthetic'+id,
    incoming_files:id===1?[attachment]:[],drafted_files:[],checklist:[],progress_logs:[],tracking:{units:[],receipts:[]}};
}
const tasks=[task(1,'01 甲','01_综合'),task(2,'02 乙','02_专项','11:30'),task(3,'03 甲','01_综合','11:30'),
  task(4,'04 甲','01_综合','11:30'),{...task(5,'05 乙办结','02_专项'),status:'archived'}];
const archive={id:1,title:'照片资料',category:'项目资料',archive_date:date,updated_at:stamp,created_at:stamp,
  files:[img],notes_md:'示例',tags:[],revision:'a1'};
const record={id:1,title:'历史资料',category:'项目资料',archive_date:date,updated_at:stamp,created_at:stamp,
  files:[],content_md:'历史正文',tags:[],revision:'r1'};
const bootstrap={ok:true,version:'synthetic',is_localhost:true,can_view:true,can_edit:true,workspace_id:'synthetic',
  workspace_root:'sandbox-fixture',categories:['01_综合','02_专项'],archive_categories:[archive.category],record_categories:[record.category],
  tasks,documents:[img,attachment],archives:[archive],important_records:[record],documents_total:3,
  documents_category_counts:{'01_综合':2,'项目资料':1},recurring_rules:[],schedules:[],task_page_size:2,quick_archive_supported:true};
const requests=[];
function json(res,obj,status=200){res.writeHead(status,{'Content-Type':'application/json; charset=utf-8'});res.end(JSON.stringify(obj));}
const server=http.createServer(async(req,res)=>{
  const u=new URL(req.url,'http://'+local);
  if(!u.pathname.startsWith('/api/')){
    const filepath=path.join(root,u.pathname==='/'?'index.html':u.pathname.slice(1));
    if(path.dirname(filepath)!==root||!fs.existsSync(filepath))return res.writeHead(404).end();
    const ext=path.extname(filepath);
    const mime={'.html':'text/html; charset=utf-8','.js':'text/javascript; charset=utf-8','.css':'text/css; charset=utf-8'};
    res.writeHead(200,{'Content-Type':mime[ext]||'application/octet-stream'});return fs.createReadStream(filepath).pipe(res);
  }
  let raw='';for await(const chunk of req)raw+=chunk;
  requests.push([req.method,u.pathname,raw?JSON.parse(raw):null]);
  switch(u.pathname){
    case '/api/bootstrap':return json(res,bootstrap);
    case '/api/docs/scan-local-dir':return json(res,{ok:true,imported_count:2,matched_count:3});
    case '/api/docs':return json(res,{documents:[libraryFile,img],total:2,total_all:2,total_pages:1,
      category_counts:bootstrap.documents_category_counts});
    case '/api/lookup':
      if(u.searchParams.get('q')==='unavailable')return json(res,{error:'fixture unavailable'},503);
      if(u.searchParams.get('q')==='hitfiles'){
        await new Promise(resolve=>setTimeout(resolve,550));
        return json(res,{hits:u.searchParams.get('scope')==='tasks'?{t1:{file_id:201,rank:5,excerpt:'synthetic attachment text'}}:
          {a1:{file_id:301,rank:5,excerpt:'synthetic photo text'}}});
      }
      return json(res,{hits:{}});
    case '/api/media/301':res.writeHead(200,{'Content-Type':'image/png'});
      return res.end(Buffer.from('iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAQAAAC1HAwCAAAAC0lEQVR42mP8/x8AAwMCAO+aRX0AAAAASUVORK5CYII=','base64'));
    case '/api/archives/1':return json(res,{archive});
    case '/api/records/1':return json(res,{record});
    case '/api/local/open':return json(res,{ok:true,launched:true});
    case '/api/docs/301':
      if(req.method==='DELETE'){
        if(u.searchParams.get('delete_disk')!=='1')return json(res,{error:'fixture expected explicit isolation'},422);
        return json(res,{ok:true,recovery_id:'safety-fixture-001',recovery_rel:'.gw-delete-recovery/safety-fixture-001'});
      }
      return json(res,{ok:true});

    case '/api/tasks/1':return json(res,{task:tasks[0]});
    case '/api/local/staging':return json(res,{ok:true,items:[],revision:0});
    case '/api/local/staging/sync':return json(res,{ok:true,revision:1,items:[],missing:[]});
    default:return json(res,{ok:true,items:[],schedules:[],docs:[],documents:[],tasks:[],state_hash:''});
  }
});
const sleep=ms=>new Promise(r=>setTimeout(r,ms));
async function until(fn,label){
  const expires=Date.now()+6000;let last;
  while(Date.now()<expires){
    try{last=await fn();if(last)return last;}catch(e){last=e;}
    await sleep(40);
  }
  throw Error(label+': '+String(last));
}
async function main(){
  const exe=[process.argv[2],process.env.GW_TEST_CHROMIUM,
    'C:/Program Files/Google/Chrome/Application/chrome.exe',
    'C:/Program Files (x86)/Microsoft/Edge/Application/msedge.exe',
    '/usr/bin/chromium','/usr/bin/google-chrome'].find(p=>p&&fs.existsSync(p));
  if(!exe||!global.WebSocket)throw Error('provide local Chromium and Node >=22');
  const tempRoot=fs.realpathSync(os.tmpdir());
  const temp=fs.mkdtempSync(path.join(tempRoot,'gw-v43-ui-'));
  server.listen(0,local);await once(server,'listening');
  const brow=spawn(exe,['--headless=new','--window-size=1420,920','--no-first-run','--no-default-browser-check',
    '--remote-debugging-port=0','--user-data-dir='+temp,'--disable-background-networking','--disable-sync',
    '--disable-component-update','--disable-breakpad','--disable-extensions','about:blank'],
    {stdio:'ignore',windowsHide:true});
  let ws,call;
  try{
    const port=await until(()=>Number(fs.readFileSync(path.join(temp,'DevToolsActivePort'),'utf8').split('\n')[0]),'devtools port');
    const pages=await (await fetch('http://'+local+':'+port+'/json/list')).json();
    ws=new WebSocket(pages.find(target=>target.type==='page').webSocketDebuggerUrl);
    await once(ws,'open');const pending=new Map(), exceptions=[];let seq=0;
    ws.addEventListener('message',evt=>{
      const msg=JSON.parse(evt.data);
      if(msg.id&&pending.has(msg.id)){const done=pending.get(msg.id);pending.delete(msg.id);msg.error?done.reject(Error(msg.error.message)):done.resolve(msg.result);}
      if(msg.method==='Runtime.exceptionThrown')exceptions.push(msg.params.exceptionDetails.exception?.description||msg.params.exceptionDetails.text);
    });
    call=(method,params={})=>new Promise((resolve,reject)=>{const id=++seq;pending.set(id,{resolve,reject});ws.send(JSON.stringify({id,method,params}));});
    const ev=async expression=>{const ans=await call('Runtime.evaluate',{expression,awaitPromise:true,returnByValue:true});
      if(ans.exceptionDetails)throw Error(ans.exceptionDetails.exception?.description||ans.exceptionDetails.text);
      return ans.result.value;};
    await call('Page.enable');await call('Runtime.enable');
    await call('Page.addScriptToEvaluateOnNewDocument',{source:
      "const RealDate=Date; window.testNow=new RealDate(2026,11,17,10,29).getTime(); "+
      "Date=class extends RealDate {constructor(...a){super(...(a.length?a:[window.testNow]));}static now(){return window.testNow;}}; "+
      "const int=setInterval; window.setInterval=(fn,ms,...a)=>{if(fn.name==='tick')window.deadlineTick=fn;return int(fn,ms,...a);}; "+
      "Object.defineProperty(navigator,'clipboard',{value:{writeText:async text=>{window.lastCopied=text;}}});"});
    await call('Page.navigate',{url:'http://'+local+':'+server.address().port+'/'});
    const q=selector=>'document.querySelector('+JSON.stringify(selector)+')';
    const click=selector=>ev(q(selector)+'.click()');
    const visible=selector=>ev('!!'+q(selector)+'?.getClientRects().length');
    const exists=selector=>ev('!!'+q(selector));
    const fill=(selector,value)=>ev('(()=>{const e='+q(selector)+';e.focus();e.value='+JSON.stringify(value)+
      ";e.dispatchEvent(new Event('input',{bubbles:true}));})()");
    const rows=()=>ev("Array.from(document.querySelectorAll('#list [data-a=select]'),x=>+x.dataset.v)");
    await until(()=>exists('#list [data-a=select]'),'initial task rows');
    await ev("STATE.taskSort='title_asc';renderTasks()");
    await click('[data-a="statusSeg"][data-v="all"]');
    await click('[data-a="groupByCat"]');
    await until(async()=>JSON.stringify(await rows())==='[1,3]','group before pagination');
    assert.match(await ev(q('.queue-cat-head em')+'.textContent'),/本页 2 \/ 共 3/);
    await click('#desk .task-pager button:last-child');
    await until(async()=>JSON.stringify(await rows())==='[4,2]','category continuation on next page');
    assert.match(await ev(q('.queue-cat-head em')+'.textContent'),/本页 1 \/ 共 3/);
    await click('#desk .task-pager button:first-of-type');
    await until(async()=>JSON.stringify(await rows())==='[1,3]','return to first group page');
    await click('#list [data-v="1"]');
    await ev(q('#list [data-v="1"]')+".dispatchEvent(new KeyboardEvent('keydown',{key:'ArrowDown',bubbles:true}))");
    assert.equal(await ev(q('#list [aria-current="true"]')+'.dataset.v'),'3');
    await ev("STATE.taskStatusFilter='today';renderTasks({anchorId:1})");
    await fill('#note','不要中断编辑');
    await ev("window.savedEditor=document.getElementById('note');window.testNow+=60000;window.deadlineTick()");
    await until(()=>visible('#deadlineEditorNotice'),'deadline editor guard');
    assert.equal(await ev("document.activeElement===savedEditor && savedEditor.dataset.taskId==='1' && savedEditor.value==='不要中断编辑'"),true);
    await ev("copyHumanTaskSummary(1)");
    assert.match(await ev("window.lastCopied"),/2026-12-17 10:30/);
    assert.match(await ev("window.lastCopied"),/暂无进展记录/);
    await ev("STATE.taskStatusFilter='all';renderTasks()");
    await fill('#queueQuery','hitfiles');
    await until(async()=>await ev(q('#queryState')+'.dataset.phase')==='loading','visible pending lookup');
    assert.match(await ev(q('#list')+'.innerText'),/正在查找/);
    await until(()=>exists('#list button.task-hit-file[data-v="201"]'),'exact attachment action');
    assert.match(await ev(q('#list button.task-hit-file')+'.textContent'),/专用附件.pdf/);
    await fill('#queueQuery','unavailable');
    await until(async()=>await ev(q('#queryState')+'.dataset.phase')==='degraded','explicit partial lookup');
    await click('#tabBtnArchives');
    await until(()=>exists('[data-s="select"][data-v="a1"]'),'A card');
    assert.equal(await exists('[data-s="select"][data-v="r1"]'),true);
    await click('[data-s="select"][data-v="a1"]');
    await until(()=>exists('.shelf-photo [data-stage-id="301"]'),'photo staging button');
    await click('.shelf-photo [data-stage-id="301"]');
    assert.equal(await ev("StagingTray.has(301)"),true);
    await fill('#shelfQuery','hitfiles');
    await until(()=>exists('#shelfReader [data-s="preview"][data-v="301"].shelf-match'),'shelf exact hit action');
    assert.match(await ev(q('#shelfReader .shelf-match')+'.textContent'),/现场照片.png/);
    await ev("openLocalPath('file',400)");
    assert.deepEqual(requests.find(r=>r[1]==='/api/local/open')[2],{type:'file',doc_id:400});
    await ev("openDocEditModal(301)");
    assert.equal(await ev(q('#editDocCategoryGroup')+'.hidden'),true);
    assert.equal(await visible('#editDocTags'),true);
    await fill('#editDocTags','已核对');
    await ev("saveDocEditModal()");
    assert.deepEqual(requests.find(r=>r[0]==='PUT'&&r[1]==='/api/docs/301')[2],{tags:['已核对']});
    await ev("window.lastRemovalToast='';window.showToast=x=>{window.lastRemovalToast=x};window.removalResult=deleteDocQuick(301);true");
    await until(()=>visible('#customDialogBackdrop'),'removal dialog did not open');
    assert.equal(await ev(q('#customDialogCheckbox')+'.checked'),false);
    assert.match(await ev(q('#customDialogCheckLabel')+'.textContent'),/可恢复区/);
    await click('#customDialogCheckbox');
    await click('#customDialogConfirmBtn');
    await ev("window.removalResult");
    assert.match(await ev('window.lastRemovalToast'),/已移入可恢复区.*safety-fixture-001/);
    await ev("openScanLocalDirModal()");
    await fill('#scanSourceDirInput','synthetic/history');
    await ev("submitScanLocalDir()");
    assert.match(await ev('window.lastRemovalToast'),/新增 2 份；已有 3 份，保留原标签/);
    assert.equal(requests.find(r=>r[0]==='POST'&&r[1]==='/api/docs/scan-local-dir')[2].source_dir,'synthetic/history');
    assert.deepEqual(exceptions,[]);
    console.log('PASS: category pages + keyboard, deadline and copied time, lookup states/exact attachments, merged A/R, photo staging, WPS by ID, tags-only save, opt-in isolation receipt, historical scan counts');
  }finally{
    if(call&&ws?.readyState===WebSocket.OPEN){
      await Promise.race([call('Browser.close').catch(()=>{}),sleep(800)]);
      ws.close();
    }
    if(brow.exitCode===null)brow.kill();
    server.closeAllConnections();
    await new Promise(resolve=>server.close(resolve));
    for(let i=0;i<10;i++){
      try{
        if(path.dirname(temp)===tempRoot&&path.basename(temp).startsWith('gw-v43-ui-'))fs.rmSync(temp,{recursive:true,force:true});
        break;
      }catch(e){if(i===9)console.error(e.message);await sleep(200);}
    }
  }
}
main().catch(err=>{console.error(err.stack||err);process.exitCode=1;});
