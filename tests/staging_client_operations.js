// Real staging client with a minimal DOM and a controlled network; no browser, devices, or files touched.
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');
const path = require('node:path');
const source = fs.readFileSync(path.join(__dirname, '..', 'static', 'staging.js'), 'utf8');
const tick = async () => { for (let i = 0; i < 4; i++) await new Promise(resolve => setImmediate(resolve)); };
const item = n => ({ key: 'doc:' + n, kind: 'doc', doc_id: n, filename: 'doc' + n + '.txt', file_size: 20 });
const eventTarget = (op, val) => ({ closest: () => ({ dataset: { st: op, v: val } }) });

function harness({nativeTray = false} = {}) {
  const nodes = new Map(), listeners = new Map(), inflight = [], drag = [], requested = [], downloads = [], notices = [];
  const fixture = {
    workspace_id: 'A', is_localhost: true,
    documents: [1, 2, 3, 4, 5].map(n => ({ filename: 'doc' + n + '.txt', id: n, file_size: 20, rel_path: 'doc' + n + '.txt' })),
  };
  const makeNode = () => ({
    handlers: new Map(), innerHTML: '', dataset: {},
    addEventListener(type, callback) { this.handlers.set(type, callback); },
    querySelector() { return null; }, querySelectorAll() { return []; },
    contains() { return false; }, remove() {}, click() { downloads.push(this.href); },
  });
  const document = {
    readyState: 'complete', activeElement: null,
    getElementById: id => nodes.get(id) || null,
    createElement: () => makeNode(), querySelectorAll: () => [],
    body: { appendChild: el => { if (el.id) nodes.set(el.id, el); } },
  };
  const deferred = (resource, body) => new Promise(resolve => inflight.push({
    resource, body, answer(status, data) { resolve({ status, json: async () => data }); },
  }));
  const response = (status, data) => Promise.resolve({ status, json: async () => data });
  const window = {
    addEventListener(type, cb) { listeners.set(type, cb); },
    GW_DESKTOP_BRIDGE: nativeTray ? undefined : {
      nativeFileDrag: true, bindStagingSession() {},
      startDragSession(...args) { drag.push(args); }, pickExternalFiles() {},
    },
  };
  const ctx = {
    document, window, STATE: fixture, setTimeout, clearTimeout, setInterval: () => 1, clearInterval() {},
    AbortController, URL, navigator: {}, showToast: m => notices.push(m),
    showCustomDialog: async dialog => { requested.push(dialog.message); return { confirmed: true }; },
    fetch(resource, opts) {
      if (resource === '/api/staging/capabilities') {
        return response(200, { ok: true, local: fixture.is_localhost, native_tray: nativeTray, clipboard_files: false, print_available: false });
      }
      const body = opts?.body && JSON.parse(opts.body);
      if (body?.closed) return response(200, { ok: true, closed: true });
      if (resource === '/api/staging/zip/prepare') {
        requested.push(body);
        return response(200, { ok: true, download_url: '/api/staging/zip/download/' + '0'.repeat(32) });
      }
      return deferred(resource, body);
    },
  };
  vm.runInNewContext(source, ctx);
  const tray = window.StagingTray, dock = nodes.get('gwStagingDock');
  const click = (act, val) => dock.handlers.get('click')({ target: eventTarget(act, val) });
  const mouse = () => dock.handlers.get('mousedown')({
    button: 0, preventDefault() {}, stopPropagation() {}, target: eventTarget('nativeDragAll'),
  });
  const snap = (rev, ids, workspace = fixture.workspace_id, token = tray.sessionToken, extra = {}) => {
    const docs = ids.map(item), all = [...docs, ...(extra.external || [])];
    return { ok: true, session_token: token, workspace_id: workspace, revision: rev,
      clear_revision: extra.clearRevision || 0, keys: all.map(x => x.key), items: all, missing: [], ...(extra.response || {}) };
  };
  return { fixture, tray, dock, click, mouse, inflight, drag, requested, downloads, notices, snap };
}

(async () => {
  {
    const h = harness();
    h.tray.onWorkspaceChange('A');
    h.click('open');
    h.tray.add(1);
    h.tray.add(2);
    await tick();
    assert.equal(h.inflight.length, 1);
    const first = h.inflight.shift();
    assert.equal(first.body.expected_revision, 0);
    h.mouse(); // a busy drag must not silently drag an older basket of the same length
    assert.equal(h.drag.length, 0);
    first.answer(200, h.snap(1, [1]));
    await tick();
    assert.equal(h.inflight.length, 1);
    const second = h.inflight.shift();
    assert.equal(second.body.expected_revision, 1);
    assert.deepEqual(second.body.operations, [{ op: 'add', item: { kind: 'doc', doc_id: 2 } }]);
    second.answer(200, h.snap(2, [1, 2]));
    await tick();
    h.click('up', 'doc:2');
    await tick();
    const move = h.inflight.shift();
    assert.deepEqual(move.body.operations, [{ op: 'move', key: 'doc:2', delta: -1 }]);
    move.answer(200, h.snap(3, [2, 1]));
    await tick();
    h.mouse(); // first gesture after the ready button appears works without another sync
    assert.equal(h.drag.length, 1);
    assert.equal(h.drag[0][2], 3);
    assert.equal(JSON.stringify(h.drag[0][3]), '["doc:2","doc:1"]');
    assert.equal(h.inflight.length, 0);
    h.tray.onWorkspaceChange('A'); // routine bootstrap in the same workspace is not a reset
    assert.equal(h.tray.count(), 2);

    h.tray.add(3);
    await tick();
    const old = h.inflight.shift(), oldToken = h.tray.sessionToken;
    h.fixture.workspace_id = 'B';
    h.tray.onWorkspaceChange('B');
    assert.notEqual(h.tray.sessionToken, oldToken);
    h.tray.add(4);
    await tick();
    const next = h.inflight.shift();
    old.answer(200, h.snap(4, [2, 1, 3], 'A', oldToken));
    next.answer(200, h.snap(1, [4]));
    await tick();
    assert.equal(h.tray.count(), 1);
    assert.equal(h.tray.has(4), true);
    assert.equal(h.tray.has(3), false);
  }
  {
    const h = harness();
    h.tray.onWorkspaceChange('A');
    h.tray.add(1);
    h.tray.add(2);
    await tick();
    const first = h.inflight.shift();
    first.answer(409, h.snap(5, [], 'A', h.tray.sessionToken, {
      clearRevision: 5, response: { ok: false, conflict: true },
    }));
    await tick();
    assert.equal(h.tray.count(), 0);
    assert.equal(h.inflight.length, 0);
    assert.ok(h.notices.some(x => x.includes('另一窗口')));
  }
  {
    const h = harness();
    h.tray.onWorkspaceChange('A');
    h.click('open');
    const external = { key: 'ext:/synthetic.txt', kind: 'external', filename: 'synthetic.txt', abs_path: '/synthetic.txt', file_size: 12 };
    h.tray.onNativeExternalSynced(h.snap(1, [1], 'A', h.tray.sessionToken, { external: [external] }));
    h.click('zip');
    await tick();
    assert.equal(h.tray.count(), 2); // excluded external file remains staged
    assert.equal(h.requested.length, 2);
    assert.ok(h.requested[0].includes('1 份本机外部文件'));
    assert.deepEqual(h.requested[1].doc_ids, [1]);
    assert.equal(h.requested[1].exclude_external, true);
    assert.equal(h.downloads.length, 1);
  }
  {
    const h = harness();
    h.fixture.is_localhost = false;
    h.tray.onWorkspaceChange('A');
    h.click('open');
    h.tray.add(1);
    await tick();
    assert.equal(h.inflight.length, 0);
    assert.ok(!h.dock.innerHTML.includes('data-st="nativeDragAll"'));
    assert.ok(!h.dock.innerHTML.includes('data-st="tray"'));
    assert.ok(!h.dock.innerHTML.includes('data-st="togglePrint"'));
    h.click('zip');
    await tick();
    assert.equal(h.downloads.length, 1);
    assert.ok(!('session_token' in h.requested[0]));
  }
  {
    const h = harness({nativeTray: true});
    h.tray.onWorkspaceChange('A');
    h.click('open');
    await tick();
    for (const pending of h.inflight.splice(0)) pending.answer(200, h.snap(0, []));
    h.tray.add(1);
    await tick();
    for (const pending of h.inflight.splice(0)) pending.answer(200, h.snap(1, [1]));
    await tick();
    h.click('tray');
    h.click('tray');
    await tick();
    const launches = h.inflight.filter(n => n.resource === '/api/local/tray/launch');
    assert.equal(launches.length, 1);
    assert.match(h.dock.innerHTML, /data-st="tray" disabled aria-busy="true"/);
    for (const pending of h.inflight.splice(0)) {
      if (pending === launches[0]) pending.answer(200, {ok:true,ready:true,already_running:true});
      else pending.answer(200, h.snap(1, [1]));
    }
    await tick();
    for (const pending of h.inflight.splice(0)) pending.answer(200, h.snap(1, [1]));
    await tick();
    assert.match(h.dock.innerHTML, /打开原生暂存窗/);
    assert.ok(h.notices.some(x => x.includes('已有原生窗口')));
  }
  console.log('Staging client: operation queue, first drag, workspace switch, clear barrier, mixed ZIP, LAN and single launch: OK');

})().catch(err => { console.error(err); process.exitCode = 1; });
