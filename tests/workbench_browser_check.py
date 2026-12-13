"""工作台端到端回归：仅使用临时目录、合成材料和回环 HTTP。
运行 python tests/workbench_browser_check.py；需要现有 Playwright + Chromium。
可用 CHROMIUM_EXECUTABLE 指定本机浏览器，用 --output 指定测试摘要文件。
仅测试采用浏览器自动化依赖，不影响工作台启动。
"""
from pathlib import Path
import os, argparse, tempfile, shutil, time, sys, json, threading, sqlite3
from statistics import median
from urllib.request import Request,build_opener, ProxyHandler
from urllib.parse import quote
import gzip
p=argparse.ArgumentParser()
p.add_argument('--source',default=str(Path(__file__).resolve().parents[1]))
p.add_argument('--output',default='')
a=p.parse_args()
src=Path(a.source).resolve()
temp = tempfile.TemporaryDirectory()
code=Path(temp.name)
for name in [p.name for p in src.glob('*.py')] + ['VERSION','static/index.html','static/desk.js','static/desk.css']:
    (code/name).parent.mkdir(exist_ok=True)
    shutil.copy(src/name,code/name)
sys.path.insert(0,str(code))
import server as s
assert s.BASE_DIR==code
s.get_lan_ip=lambda:'127.0.0.1'
s.init_db()
ws=s.get_workspace_root()
threads=s.ThreadingHTTPServer(('127.0.0.1',0),s.WorkbenchHTTPRequestHandler)
threading.Thread(target=threads.serve_forever,daemon=True).start()
origin='http://127.0.0.1:'+str(threads.server_port)
stamp='2026-12-01 09:00:00'
cat=s.DEFAULT_TASK_CATEGORY
def query(path):
    opener=build_opener(ProxyHandler({}))
    st=time.perf_counter()
    with opener.open(Request(origin+path,headers={'Accept-Encoding':'gzip'}),timeout=30) as resp:
        raw=resp.read()
        elapsed=(time.perf_counter()-st)*1000
        full=gzip.decompress(raw) if resp.headers.get('Content-Encoding')=='gzip' else raw
    return elapsed,len(raw),len(full),full
def endpoint(path):
    query(path)
    results=[query(path) for _ in range(5)]
    return dict(median_ms=round(median(x[0] for x in results),2),wire_bytes=results[0][1],raw_bytes=results[0][2])
def seed(start,end):
    with s.db_conn() as c:
        indexed=[]
        for i in range(start,end):
            folder=f'{cat}/待办{i}'
            (ws/folder).mkdir(exist_ok=True)
            title=f'关于例行检查反馈的通知第{i}期'
            notice=('内容为测试样例；归档和回复，会议工作记录。'*20)
            c.execute('INSERT INTO tasks(id,title,raw_notice_text,summary,category,folder_rel_path,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?)',(i,title,notice,'本周接收，按时办理。',cat,folder,stamp,stamp))
            for j in range(4):
                name=f'测试附件{i}-{j}.txt'
                rel=folder+'/'+name
                content=f'编号{i}-{j}，'+('材料汇总。测试例行检查通知，完成本周工作，归类形成文件。'*25)
                (ws/rel).write_text(content,encoding='utf-8')
                d=c.execute('INSERT INTO documents(task_id,filename,rel_path,category,doc_role,file_type,file_size,extracted_text,created_at,updated_at) VALUES(?,?,?,?,?,?,?,?,?,?)',(i,name,rel,cat,'incoming' if j==0 else 'draft','txt',len(content.encode()),content,stamp,stamp))
                indexed.append((d.lastrowid,*(s._cjk_segment_for_fts(x) for x in (name,cat,'[]',content))))
        if s._has_fts(c):
            c.executemany(s._FTS_INSERT,[(r[0],*r) for r in indexed])
        c.commit()
from playwright.sync_api import sync_playwright
out={}
def record(k,v):
    out[k]=v
    if a.output:
        Path(a.output).write_text(json.dumps(out,ensure_ascii=False,indent=2)+'\n',encoding='utf-8')
    print(k,v,flush=True)
seed(1,1001)
for name,path in [('compact','/api/bootstrap?compact=1'),('visible_40','/api/tasks?view=workbench&ids='+','.join(str(i) for i in range(1,41))),('common','/api/search?compact=1&q='+quote('例行检查')),('legacy','/api/bootstrap'),('state','/api/state-hash')]:
    record(name,endpoint(path))
with sync_playwright() as pw:
    b=pw.chromium.launch(executable_path=os.environ.get('CHROMIUM_EXECUTABLE') or None)
    page=b.new_page(viewport={'width':1366,'height':768})
    page.route('**/*',lambda rt:rt.continue_() if rt.request.url.startswith(origin+'/') else rt.abort())
    bust=[]
    page_errors=[]
    page.on('pageerror',lambda e:page_errors.append(str(e)))
    page.on('console',lambda m:print('console',m.type,m.text[:200],flush=True) if m.type in ('error','warning') else None)
    page.on('response',lambda r:bust.append((r.status,r.url[len(origin):])) if '/api/' in r.url else None)
    page.goto(origin + "/?layout=classic")
    try:page.wait_for_function('()=>document.querySelectorAll("#tasksContainer [id^=task_card_]").length===40',timeout=8000)
    except Exception:
        print('api errors',bust,flush=True)
        print(page.locator('#tasksContainer').inner_text()[:140]);raise
    record('engine',b.version)
    record('initial_calls',bust.copy())
    def snap():
        return page.evaluate('''()=>({
          page:_taskPage, total:STATE.tasks.length,shown:document.querySelectorAll("#tasksContainer [id^=task_card_]").length,
          first:document.querySelector("#tasksContainer [id^=task_card_]")?.id,
          allDocs:STATE.documents.length, hydrated:STATE.tasks.filter(t=>!t._indexOnly).length,
          pager:document.querySelector("#tasksContainer .task-pager")?.textContent.replace(/\\s+/g,' ').trim()
        })''')
    record('initial_ui',snap())
    assert snap()['hydrated']==40 and snap()['allDocs']==4000
    assert out['compact']['raw_bytes'] < out['legacy']['raw_bytes'] / 4
    assert page.evaluate('()=>STATE.documents.find(d=>d.id===1).rel_path')==f'{cat}/待办1/测试附件1-0.txt'
    record('warm_timings',page.evaluate('''async()=>{
       const m=[];
       for(const mode of ["minimal","full"]){
          STATE.browseMode=mode;
          const ms=[];
          for(let i=0;i<4;i++){
            const st=performance.now(); await renderTasks();
            document.querySelector('#tasksContainer').getBoundingClientRect();
            ms.push(+(performance.now()-st).toFixed(1));
          }
          m.push({mode,ms,dom:document.querySelectorAll('#tasksContainer *').length});
       }
       STATE.browseMode="minimal";await renderTasks();
       return m;
    }'''))
    page.locator('#tasksContainer .task-pager').first.get_by_text('下一页').click()
    page.wait_for_function('()=>_taskPage===2 && _visibleTaskIds.length===40')
    assert snap()['first']=='task_card_960'
    record('next_page',snap())
    page.evaluate('()=>goToTaskPage(25)')
    assert snap()['first']=='task_card_40'
    record('last_page',snap())
    page.evaluate('()=>locateTaskCard(518)')
    assert page.locator('#task_card_518').count()==1
    record('locate_518',snap())
    page.locator('#minQuickFilterInput').fill('测试附件777-2')
    page.wait_for_function('()=>_visibleTaskIds.length===1 && _visibleTaskIds[0]===777')
    record('find_offscreen_file',snap())
    page.locator('#minQuickFilterInput').fill('')
    page.wait_for_function('()=>_visibleTaskIds.length===40')
    page.evaluate('()=>openEditTaskModal(235)')
    assert '内容为测试样例' in page.locator('#editTaskRawText').input_value()
    record('raw_notice_length',len(page.locator('#editTaskRawText').input_value()))
    page.evaluate('()=>closeTaskModal()')
    page.evaluate('()=>openTaskDetailDrawer(236)')
    assert page.locator('#previewDrawer').is_visible()
    record('off_page_detail',page.evaluate('()=>STATE.taskDetailId'))
    page.evaluate('()=>closePreviewDrawerForce()')
    page.evaluate('()=>setBrowseMode("full")')
    page.evaluate('()=>goToTaskPage(8)')
    selected=page.evaluate('()=>_visibleTaskIds')
    page.evaluate('()=>toggleCollapseAllTasks()')
    with s.db_conn() as c:
        changed=sorted(r[0] for r in c.execute('SELECT id FROM tasks WHERE is_collapsed=1'))
    assert changed==sorted(selected), (changed[:5],selected[:5])
    record('persisted_folded',len(changed))
    page.evaluate('()=>setTaskViewMode("table")')
    page.wait_for_function('()=>document.querySelectorAll("#tasksContainer tbody tr").length===40')
    record('ledger_view',snap())
    page.evaluate('()=>locateTaskCard(999)')
    assert page.locator('#task_card_999').count()==1
    page.evaluate('()=>Promise.all([goToTaskPage(3),goToTaskPage(4),goToTaskPage(5)])')
    assert snap()['first']=='task_card_840'
    record('jump_race',snap())
    # Hold the old HTTP response, then open a newer task before letting it finish.
    v=page.evaluate("""async()=>{
       const old=window.fetch;
       let release, ready;
       const pending=new Promise(r=>release=r);
       const loaded=new Promise(r=>ready=r);
       window.fetch=async (...args)=>{
          const result=await old(...args);
          if (String(args[0]).endsWith('/api/tasks/441')) {ready();await pending;}
          return result;
       };
       const first=openTaskDetailDrawer(441);
       await loaded;
       await openTaskDetailDrawer(442);
       const before=STATE.taskDetailId;
       release();
       await first;
       window.fetch=old;
       return [before,STATE.taskDetailId];
    }""")
    record('stale_drawer',v)
    assert v == [442, 442], '较早请求覆盖了用户最后选择的事项'
    record('http_errors',[t for t in bust if t[0]>=400])
    assert not out['http_errors'] and not page_errors, (out['http_errors'],page_errors)
    b.close()
threads.shutdown();threads.server_close()
