// 临时悬浮暂存处：严格按「当前窗口会话 + 工作区」隔离（刷新或切换工作区即清空，不改动原磁盘路径）
// 麒麟 V10 主线：桌面窗口壳 (gw_desktop.py) 支持按住文件行/暂存处直接原生拖出；浏览器模式联动本机原生悬浮窗 (gw_tray.py) 双向同步；局域网自动降级为网页抽屉 + 打包 ZIP
window.StagingTray = (() => {
  'use strict';

  const DIRECT_EXTS = new Set(['.pdf', '.jpg', '.jpeg', '.png', '.bmp', '.tif', '.tiff', '.txt']);
  const OFFICE_EXTS = new Set(['.docx', '.doc', '.xlsx', '.xls', '.pptx', '.ppt']);

  // 每条结构:
  // { key, kind:'doc'|'external', doc_id, abs_path, filename, rel_path, file_size,
  //   printable_mode, expected_sha256, preview_token, preview_sha256, preview_url, preview_confirmed,
  //   printState, printMsg }
  let items = [];
  let missingItems = [];
  let open = false;
  let printOpen = false;
  let printersLoaded = false;
  let printersData = { available: false, default_printer: '', printers: [] };
  let printPrefs = {
    printer: '',
    copies: 1,
    duplex: 'two-sided-long-edge',
    media: 'A4',
    setMode: 'collated_sets',
    allowPartial: false,
  };
  let currentBatchId = '';
  let sessionClosed = false;
  let printing = false;

  function makeBatchId() {
    return 'pb_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2, 8);
  }
  function invalidateBatch() {
    currentBatchId = '';
  }
  let preflightBusy = false;
  let convertingKey = '';
  let pollTimer = null;
  let pollRequest = null;
  let lastPassivePoll = 0;
  let trayActive = false;
  let trayOpening = false;
  let lastRevision = 0;
  let lastClearRevision = 0;
  let boundWorkspaceId = '';
  let sessionToken = '';
  let generation = 0;
  let mutationVersion = 0;
  let operationNo = 0;
  let queued = [];
  let syncTask = null;
  let syncError = '';
  let snapItems = [];
  let snapMissing = [];
  let snapKeys = [];
  let deferredSnapshot = null;
  let caps = {};
  let lastBridgeBinding = '';
  let zipBusy = false;
  let printRefreshTimer = null;


  const esc = s => (typeof escapeHtml === 'function'
    ? escapeHtml(String(s ?? ''))
    : String(s ?? '').replace(/[&<>"']/g, c => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;' }[c])));

  function currentWorkspaceId() {
    return boundWorkspaceId;
  }

  function hasDesktopBridge() {
    const bridge = window.GW_DESKTOP_BRIDGE;
    return !!(isLocalhost() && bridge && bridge.nativeFileDrag && typeof bridge.startDragSession === 'function');
  }

  function isLocalhost() {
    return !!(typeof STATE !== 'undefined' && STATE.is_localhost);
  }

  function canBatchPrint() {
    return isLocalhost() && caps.print_available === true;
  }

  function notify(message) {
    if (typeof showToast === 'function') showToast(message);
  }

  function newSessionToken() {
    if (window.crypto && window.crypto.getRandomValues) {
      const bytes = window.crypto.getRandomValues(new Uint8Array(16));
      return 'st_' + Array.from(bytes, b => ('0' + b.toString(16)).slice(-2)).join('');
    }
    return 'st_' + Date.now().toString(36) + '_' + Math.random().toString(36).slice(2) + Math.random().toString(36).slice(2);
  }

  function captureStagingState() {
    return { generation, workspaceId: boundWorkspaceId, sessionToken, revision: lastRevision,
             mutationVersion, keys: items.map(it => it.key) };
  }

  function sameKeys(a, b) {
    return Array.isArray(a) && Array.isArray(b) && a.length === b.length && a.every((v, i) => v === b[i]);
  }

  function sameScope(lease) {
    return !!lease.workspaceId && lease.generation === generation && lease.workspaceId === boundWorkspaceId &&
      lease.sessionToken === sessionToken && !sessionClosed;
  }

  function isCurrentStagingState(lease) {
    return sameScope(lease) && lease.revision === lastRevision && lease.mutationVersion === mutationVersion &&
      sameKeys(lease.keys, items.map(it => it.key));
  }

  function invalidatePrintMembership() {
    invalidateBatch();
    if (typeof invalidatePrintReview === 'function') invalidatePrintReview();
  }

  function schedulePrintRefresh() {
    if (!printOpen || !canBatchPrint() || queued.length) return;
    clearTimeout(printRefreshTimer);
    const lease = captureStagingState();
    printRefreshTimer = setTimeout(() => {
      printRefreshTimer = null;
      if (isCurrentStagingState(lease) && printOpen) runPreflight();
    }, 25);
  }

  async function stagingRequest(path, body, timeout = 6500) {
    const controller = typeof AbortController === 'function' ? new AbortController() : null;
    const timer = controller ? setTimeout(() => controller.abort(), timeout) : null;
    const options = { cache: 'no-store' };
    if (controller) options.signal = controller.signal;
    if (body !== undefined) {
      options.method = 'POST';
      options.headers = { 'Content-Type': 'application/json' };
      options.body = JSON.stringify(body);
    }
    try {
      const res = await fetch(path, options);
      return { status: res.status, data: await res.json().catch(() => ({})) };
    } finally {
      if (timer) clearTimeout(timer);
    }
  }

  function syncToDesktop(force = false) {
    if (!hasDesktopBridge() || !boundWorkspaceId || sessionClosed) return;
    const bridge = window.GW_DESKTOP_BRIDGE;
    const stamp = sessionToken + ':' + boundWorkspaceId + ':' + lastRevision;
    if (typeof bridge.bindStagingSession !== 'function' || (!force && lastBridgeBinding === stamp)) return;
    try {
      bridge.bindStagingSession(sessionToken, boundWorkspaceId, lastRevision);
      lastBridgeBinding = stamp;
    } catch (_) {}
  }

  async function loadStagingCapabilities() {
    const lease = captureStagingState();
    try {
      const result = await stagingRequest('/api/staging/capabilities');
      if (!sameScope(lease) || result.status !== 200 || !result.data.ok) return;
      caps = result.data;
      if (!canBatchPrint() && !(typeof hasPrintReceipt === 'function' && hasPrintReceipt())) printOpen = false;
      syncToDesktop();
      render();
    } catch (_) {}
  }

  function classifyExt(filename) {
    const m = String(filename || '').toLowerCase().match(/\.[a-z0-9]+$/);
    const ext = m ? m[0] : '';
    if (DIRECT_EXTS.has(ext)) return 'direct';
    if (OFFICE_EXTS.has(ext)) return 'office_verify';
    return 'manual_open';
  }

  function modeLabel(mode) {
    if (mode === 'direct') return ['direct', '可直接批打'];
    if (mode === 'office_verify') return ['office_verify', '需转PDF核对'];
    return ['manual_open', '本机应用打开'];
  }

  function lookupDoc(docId) {
    const id = Number(docId);
    if (!id) return null;
    if (typeof STATE !== 'undefined') {
      const fromDocs = (STATE.documents || []).find(x => Number(x.id) === id);
      if (fromDocs) return fromDocs;
      const fromLib = (STATE.libPageDocs || []).find(x => Number(x.id) === id);
      if (fromLib) return fromLib;
      for (const t of (STATE.tasks || [])) {
        const hit = [...(t.incoming_files || []), ...(t.drafted_files || [])].find(x => Number(x.id) === id);
        if (hit) return hit;
      }
      for (const a of [...(STATE.archives || []), ...(STATE.important_records || [])]) {
        const hit = (a.files || []).find(x => Number(x.id) === id);
        if (hit) return hit;
      }
    }
    return null;
  }

  function has(docId) {
    const id = Number(docId);
    return items.some(x => x.kind === 'doc' && Number(x.doc_id) === id);
  }

  function toServerSpecs(list = items) {
    return list.map(it => (
      it.kind === 'external'
        ? { kind: 'external', abs_path: it.abs_path }
        : { kind: 'doc', doc_id: it.doc_id }
    ));
  }

  function normalizedItem(data, prev) {
    const sameFile = prev && !data.missing && data.filename === prev.filename &&
      String(data.rel_path || '') === String(prev.rel_path || '') && Number(data.file_size || 0) === Number(prev.file_size || 0) &&
      (!data.sha256 || data.sha256 === prev.expected_sha256);
    return {
      ...data, key: data.key, kind: data.kind || (data.doc_id ? 'doc' : 'external'),
      printable_mode: data.printable_mode || classifyExt(data.filename),
      expected_sha256: data.sha256 || (sameFile ? prev.expected_sha256 : ''),
      preview_token: sameFile && prev.preview_token || '', preview_sha256: sameFile && prev.preview_sha256 || '',
      preview_url: sameFile && prev.preview_url || '', preview_confirmed: !!(sameFile && prev.preview_confirmed),
      printState: sameFile && prev.printState || '', printMsg: sameFile && prev.printMsg || '',
    };
  }

  function applyOperation(list, op, optimistic) {
    if (op.op === 'clear') return [];
    const key = op.op === 'add' ? optimistic.key : op.key;
    const idx = list.findIndex(it => it.key === key);
    if (op.op === 'add' && idx < 0) return [...list, optimistic];
    if (idx < 0) return list;
    if (op.op === 'remove') return list.filter(it => it.key !== key);
    if (op.op === 'move') {
      const dest = idx + op.delta;
      if (dest >= 0 && dest < list.length) {
        const next = list.slice();
        next.splice(dest, 0, next.splice(idx, 1)[0]);
        return next;
      }
    }
    return list;
  }

  function renderBasket(keepPrintWarnings = false) {
    const oldByKey = new Map(items.map(it => [it.key, it]));
    let next = snapItems.map(si => normalizedItem(si, oldByKey.get(si.key)));
    for (const job of queued) next = applyOperation(next, job.op, job.optimistic);
    items = next;
    const keys = new Set(items.map(it => it.key));
    const missing = (keepPrintWarnings ? missingItems : []).filter(x => keys.has(x.key));
    for (const x of snapMissing) if (keys.has(x.key) && !missing.some(m => m.key === x.key)) missing.push(x);
    missingItems = missing;
    render();
    refreshInlineButtons();
  }

  function mergePrintMetadata(lease, serverItems, serverMissing = []) {
    if (!isCurrentStagingState(lease)) return false;
    const byKey = new Map((serverItems || []).map(x => [x.key, x]));
    items = items.map(it => {
      const s = byKey.get(it.key);
      if (!s) return it;
      if (s.sha256 && it.expected_sha256 && s.sha256 !== it.expected_sha256) {
        it.preview_token = '';
        it.preview_sha256 = '';
        it.preview_url = '';
        it.preview_confirmed = false;
        it.printState = '';
        it.printMsg = '';
      }
      if (s.sha256) it.expected_sha256 = s.sha256;
      if (s.printable_mode) it.printable_mode = s.printable_mode;
      return it;
    });
    missingItems = snapMissing.slice();
    for (const miss of serverMissing || []) {
      const key = miss.key || (miss.doc_id ? 'doc:' + miss.doc_id : miss.abs_path ? 'ext:' + miss.abs_path : '');
      if (!missingItems.some(x => key && x.key === key)) missingItems.push({ ...miss, key });
    }
    render();
    return true;
  }

  function parsedSnapshot(data) {
    if (!data || data.session_token !== sessionToken || data.workspace_id !== boundWorkspaceId ||
        !Number.isSafeInteger(data.revision) || data.revision < 0 || !Array.isArray(data.keys) ||
        !Array.isArray(data.items) || !Array.isArray(data.missing)) return null;
    const missing = new Map(data.missing.map(x => [x.key, x]));
    const valid = new Map(data.items.map(x => [x.key, x]));
    if (new Set(data.keys).size !== data.keys.length || data.keys.some(k => typeof k !== 'string' ||
        !(k.startsWith('doc:') || k.startsWith('ext:')) || (valid.has(k) === missing.has(k))) ||
        valid.size + missing.size !== data.keys.length) return null;
    return {
      revision: data.revision,
      clearRevision: Number(data.clear_revision || 0),
      keys: data.keys.slice(),
      missing: data.missing.slice(),
      items: data.keys.map(key => {
        if (valid.has(key)) return valid.get(key);
        const d = missing.get(key);
        return { ...d, filename: d.filename || '失效文件', key, missing: true };
      }),
    };
  }

  function applySnapshot(parsed, notifyPrint = false) {
    if (!parsed || parsed.revision < lastRevision) return false;
    const changed = parsed.revision !== lastRevision || !sameKeys(parsed.keys, snapKeys) ||
      JSON.stringify(parsed.items) !== JSON.stringify(snapItems);
    lastRevision = parsed.revision;
    lastClearRevision = Math.max(lastClearRevision, parsed.clearRevision);
    snapKeys = parsed.keys;
    snapItems = parsed.items;
    snapMissing = parsed.missing;
    syncToDesktop();
    if (changed) {
      invalidatePrintMembership();
      renderBasket();
      if (notifyPrint) schedulePrintRefresh();
    }
    return true;
  }

  function nativeSnapshot(data, lease) {
    if (!sameScope(lease)) return;
    if (data && data.session_token === sessionToken && data.workspace_id === boundWorkspaceId && data.closed) {
      sessionClosed = true;
      syncError = data.error || '暂存会话已结束，请刷新后重新使用。';
      queued = [];
      snapItems = [];
      snapMissing = [];
      snapKeys = [];
      invalidatePrintMembership();
      renderBasket();
      return;
    }
    if (!data || !data.ok) return;
    const parsed = parsedSnapshot(data);
    if (!parsed) return;
    if (queued.length || syncTask) {
      if (!deferredSnapshot || parsed.revision >= deferredSnapshot.revision) deferredSnapshot = parsed;
    } else {
      applySnapshot(parsed, true);
    }
  }

  async function pollNativeSession() {
    if (!isLocalhost() || !boundWorkspaceId || sessionClosed || pollRequest) return;
    if (!trayActive && !open && !hasDesktopBridge()) {
      const now = Date.now();
      if (!items.length || now - lastPassivePoll < 30_000) return;
      lastPassivePoll = now;
    }
    const lease = captureStagingState();
    const task = stagingRequest('/api/local/staging?session=' + encodeURIComponent(lease.sessionToken) +
      '&workspace_id=' + encodeURIComponent(lease.workspaceId));
    pollRequest = task;
    try {
      const result = await task;
      nativeSnapshot(result.data, lease);
    } catch (_) {
      // A poll must never invalidate a displayed local operation or imply success.
    } finally {
      if (pollRequest === task) pollRequest = null;
    }
  }

  function ensurePolling() {
    if (pollTimer || !isLocalhost()) return;
    pollTimer = setInterval(pollNativeSession, 1200);
  }

  async function drainQueue(lease) {
    let consecutiveConflicts = 0;
    while (sameScope(lease) && queued.length) {
      const job = queued[0];
      const expected = lastRevision;
      let result;
      try {
        result = await stagingRequest('/api/local/staging/sync', {
          session_token: lease.sessionToken, workspace_id: lease.workspaceId,
          expected_revision: expected, mutation_id: job.id, operations: [job.op],
        });
      } catch (_) {
        if (sameScope(lease)) syncError = '暂未与本机同步，改动仍保留；请点「重试同步」。';
        return false;
      }
      if (!sameScope(lease)) return false;
      const { status, data } = result;
      const current = parsedSnapshot(data);
      if (data.closed) {
        nativeSnapshot(data, lease);
        return false;
      }
      if (status === 409 && data.conflict && current) {
        if (job.op.op !== 'clear' && current.clearRevision > job.clearRevision) {
          const pendingClear = queued.findIndex(x => x.op.op === 'clear');
          queued = pendingClear >= 0 ? queued.slice(pendingClear) : queued.filter(x => x.clearRevision >= current.clearRevision);
          mutationVersion++;
          notify('另一窗口已清空暂存处，未重新加入清空前的操作。');
        }
        applySnapshot(current);
        if (++consecutiveConflicts >= 6) {
          syncError = '原生窗清单正在变更，尚未应用网页操作。请稍后重试同步。';
          return false;
        }
        continue;
      }
      if ((status === 200 && data.ok && current) || status === 422) {
        queued.shift();
        consecutiveConflicts = 0;
        if (current) {
          applySnapshot(current);
          if (status === 200 && job.op.op === 'clear') {
            for (const next of queued) next.clearRevision = Math.max(next.clearRevision, lastClearRevision);
          }
        } else if (status === 200) return false;
        if (status === 422) {
          notify(data.error || '本次暂存操作未生效。');
          mutationVersion++;
        }
        renderBasket();
        continue;
      }
      syncError = (data.error || '暂存操作尚未同步') + '；请重试。';
      return false;
    }
    return sameScope(lease) && !queued.length;
  }

  function flushQueue() {
    if (!isLocalhost()) return Promise.resolve(true);
    if (!boundWorkspaceId || sessionClosed || syncError) return Promise.resolve(false);
    if (syncTask) return syncTask;
    if (!queued.length) return Promise.resolve(true);
    const lease = captureStagingState();
    const task = Promise.resolve().then(() => drainQueue(lease)).finally(() => {
      if (syncTask !== task) return;
      syncTask = null;
      if (!sameScope(lease)) {
        render();
        return;
      }
      if (!queued.length && deferredSnapshot) {
        const parsed = deferredSnapshot;
        deferredSnapshot = null;
        applySnapshot(parsed);
      }
      renderBasket();
      if (!queued.length) schedulePrintRefresh();
    });
    syncTask = task;
    return task;
  }

  async function waitForStagingSync() {
    const lease = captureStagingState();
    if (!sameScope(lease)) return false;
    do {
      if (!await flushQueue() || !sameScope(lease)) return false;
    } while (queued.length);
    return true;
  }

  function retrySync() {
    if (sessionClosed) return notify('这个暂存会话已结束，请刷新工作台。');
    syncError = '';
    flushQueue();
    render();
  }

  function sendSessionClose(token, workspaceId, beacon = false) {
    if (!token || !workspaceId) return;
    const body = { session_token: token, workspace_id: workspaceId, closed: true };
    if (beacon && navigator.sendBeacon) {
      try {
        if (navigator.sendBeacon('/api/local/staging/sync', JSON.stringify(body))) return;
      } catch (_) {}
    }
    stagingRequest('/api/local/staging/sync', body).catch(() => {});
  }

  function onWorkspaceChange(nextWsId, fresh = false) {
    const next = String(nextWsId || '');
    if (!fresh && next === boundWorkspaceId && sessionToken) {
      syncToDesktop();
      return;
    }
    if (isLocalhost() && sessionToken && boundWorkspaceId) sendSessionClose(sessionToken, boundWorkspaceId);
    boundWorkspaceId = next;
    sessionToken = next ? newSessionToken() : '';
    generation++;
    mutationVersion++;
    operationNo = 0;
    lastRevision = 0;
    lastClearRevision = 0;
    items = [];
    missingItems = [];
    snapItems = [];
    snapMissing = [];
    snapKeys = [];
    queued = [];
    syncError = '';
    syncTask = null;
    pollRequest = null;
    deferredSnapshot = null;
    lastBridgeBinding = '';
    lastPassivePoll = 0;
    sessionClosed = false;
    trayActive = false;
    trayOpening = false;
    zipBusy = false;
    printOpen = false;
    invalidatePrintMembership();
    render();
    refreshInlineButtons();
    if (next) {
      syncToDesktop();
      ensurePolling();
      loadStagingCapabilities();
    }
  }

  function queueMutation(op, optimistic = null) {
    if (!boundWorkspaceId || sessionClosed) {
      notify('当前工作区尚未就绪，请刷新后再操作暂存处。');
      return false;
    }
    mutationVersion++;
    invalidatePrintMembership();
    if (isLocalhost()) {
      queued.push({ id: 'web_' + (++operationNo), op, optimistic, clearRevision: lastClearRevision });
      renderBasket();
      flushQueue();
    } else {
      snapItems = applyOperation(snapItems, op, optimistic);
      snapKeys = snapItems.map(it => it.key);
      renderBasket();
    }
    return true;
  }

  function add(docOrId) {
    const doc = typeof docOrId === 'object' && docOrId ? docOrId : lookupDoc(docOrId);
    const id = Number(doc && doc.id);
    if (!Number.isSafeInteger(id) || id <= 0) {
      notify('未找到可暂存的库内文件。');
      return false;
    }
    if (has(id)) {
      notify('已在暂存处：' + (doc.filename || ''));
      return false;
    }
    if (items.length >= (caps.max_items || 200)) {
      notify('暂存处最多可放 ' + (caps.max_items || 200) + ' 份文件，请先移出部分文件。');
      return false;
    }
    const optimistic = normalizedItem({
      key: 'doc:' + id, kind: 'doc', doc_id: id, abs_path: '',
      filename: doc.filename || ('文件_' + id), rel_path: doc.rel_path || '', file_size: doc.file_size || 0,
    });
    return queueMutation({ op: 'add', item: { kind: 'doc', doc_id: id } }, optimistic);
  }

  function toggle(docOrId) {
    const id = Number(typeof docOrId === 'object' && docOrId ? docOrId.id : docOrId);
    if (has(id)) {
      removeByKey('doc:' + id);
      return false;
    }
    return add(docOrId);
  }

  function removeByKey(key) {
    if (!items.some(it => it.key === key)) return;
    queueMutation({ op: 'remove', key });
  }

  function move(key, delta) {
    const idx = items.findIndex(it => it.key === key);
    if (idx < 0 || idx + delta < 0 || idx + delta >= items.length) return;
    queueMutation({ op: 'move', key, delta });
  }

  function clearAll() {
    if (items.length || queued.length || syncError) queueMutation({ op: 'clear' });
  }

  function basketReadyForDrag() {
    return !!(items.length && !queued.length && !syncTask && !syncError && !sessionClosed &&
      !snapMissing.length && lastRevision > 0 && sameKeys(snapKeys, items.map(it => it.key)));
  }

  function startDesktopDragAll(ev) {
    if (ev.button !== 0 || !hasDesktopBridge()) return;
    ev.preventDefault();
    ev.stopPropagation();
    if (!basketReadyForDrag()) {
      notify(snapMissing.length ? '暂存处有失效文件，请先移出后再拖。' : '清单尚未同步完成，未拖出文件。');
      return;
    }
    syncToDesktop();
    const lease = captureStagingState();
    window.GW_DESKTOP_BRIDGE.startDragSession(lease.sessionToken, lease.workspaceId, lease.revision, lease.keys);
  }

  function pickDesktopExternalFiles() {
    if (!hasDesktopBridge() || !window.GW_DESKTOP_BRIDGE.pickExternalFiles || !boundWorkspaceId || sessionClosed) return;
    syncToDesktop();
    window.GW_DESKTOP_BRIDGE.pickExternalFiles(sessionToken, boundWorkspaceId);
  }

  function onNativeDragError(msg) {
    notify(msg || '原生拖出已取消。');
    pollNativeSession();
  }

  function onNativeExternalSynced(snapshot) {
    if (typeof snapshot === 'object') nativeSnapshot(snapshot, captureStagingState());
    else pollNativeSession();
  }

  async function launchNativeTray() {
    if (trayOpening) return;
    if (!isLocalhost() || !caps.native_tray) {
      notify('当前设备未提供原生暂存窗。可继续使用网页暂存及 ZIP 下载。');
      return;
    }
    const scope = captureStagingState();
    trayOpening = true;
    render();
    try {
      if (!await waitForStagingSync()) {
        if (sameScope(scope)) notify('暂存清单尚未同步，暂未打开原生窗。');
        return;
      }
      if (!sameScope(scope)) return;
      const lease = captureStagingState();
      const { status, data } = await stagingRequest('/api/local/tray/launch', {
        session_token: lease.sessionToken, workspace_id: lease.workspaceId,
      }, 14000);
      if (!sameScope(lease)) return;
      if (status === 200 && data.ok && data.ready) {
        trayActive = true;
        ensurePolling();
        pollNativeSession();
        notify(data.already_running ? '此暂存处已有原生窗口。' : '原生暂存窗已就绪，可以把本机文件拖入。');
      } else {
        notify(data.error || '没有确认原生窗已启动，请使用网页暂存或 ZIP。');
      }
    } catch (e) {
      if (sameScope(scope)) notify('原生窗未确认就绪：' + (e.message || '连接超时'));
    } finally {
      if (sameScope(scope)) {
        trayOpening = false;
        render();
      }
    }
  }

  async function downloadZip() {
    if (zipBusy || !boundWorkspaceId) return;
    if (isLocalhost() && !await waitForStagingSync()) {
      notify('暂存清单尚未同步，未开始打包。');
      return;
    }
    const lease = captureStagingState();
    const docIds = items.filter(x => x.kind === 'doc' && x.doc_id).map(x => x.doc_id);
    const externalCount = items.filter(x => x.kind === 'external').length;
    if (!docIds.length) {
      notify('没有可打包的库内文件。本机外部文件不会上传或进入 ZIP。');
      return;
    }
    if (items.some(x => x.kind === 'doc' && x.missing)) {
      notify('有库内文件已失效，移出这些文件后才能打包。');
      return;
    }
    zipBusy = true;
    render();
    try {
      if (externalCount) {
        const message = '这次 ZIP 仅含 ' + docIds.length + ' 份库内文件；' + externalCount +
          ' 份本机外部文件不在 ZIP 中，仍保留在暂存处和原位置。继续？';
        const accepted = typeof showCustomDialog === 'function'
          ? (await showCustomDialog({ title: '只打包库内文件', message }))?.confirmed
          : window.confirm(message);
        if (!accepted) return;
      }
      if (!isCurrentStagingState(lease)) {
        notify('暂存清单有变化，未开始打包。请重新核对。');
        return;
      }
      const body = { doc_ids: docIds, workspace_id: lease.workspaceId, exclude_external: externalCount > 0 };
      if (isLocalhost()) Object.assign(body, { session_token: lease.sessionToken, revision: lease.revision, keys: lease.keys });
      const { status, data } = await stagingRequest('/api/staging/zip/prepare', body);
      if (!isCurrentStagingState(lease)) return;
      if (status !== 200 || !data.ok || !/^\/api\/staging\/zip\/download\/[0-9a-f]{32}$/.test(data.download_url || '')) {
        throw new Error(data.error || '打包预检查失败');
      }
      // 交给浏览器下载：不在网页读取整个 ZIP，也不创建完整内存 Blob。
      const a = document.createElement('a');
      a.href = data.download_url;
      a.download = '';
      document.body.appendChild(a);
      a.click();
      a.remove();
      notify('已请求浏览器下载 ' + docIds.length + ' 份库内文件。');
    } catch (e) {
      if (sameScope(lease)) notify('未能开始打包下载：' + e.message);
    } finally {
      if (sameScope(lease)) {
        zipBusy = false;
        render();
      }
    }
  }

  async function copyFilesFallback() {
    if (!caps.clipboard_files || !items.length || !isLocalhost()) return;
    if (!await waitForStagingSync()) {
      notify('暂存清单尚未同步，因此没有复制。');
      return;
    }
    const lease = captureStagingState();
    try {
      const { data } = await stagingRequest('/api/local/clipboard-files', {
        session_token: lease.sessionToken, workspace_id: lease.workspaceId, revision: lease.revision, keys: lease.keys,
      });
      if (sameScope(lease)) notify(data.message || data.error || '没有收到复制结果。');
    } catch (e) {
      if (sameScope(lease)) notify('未确认已复制：' + e.message);
    }
  }

  // 预检只更新元数据；清单所有权始终在暂存会话。回执独立保存，改设置不能抹掉已经递交的作业。
  let printReview = null;
  let printSerial = 0;
  let printNotice = '';
  let printerRequest = null;
  let receipt = null;
  let receiptWorkspace = '';
  let receiptFetch = 0;
  let acknowledgedBatch = {workspace: '', id: ''};
  let receiptNotice = '';
  let showRecentReceipt = false;
  const printPointerFallback = new Map();

  function printOptions() {
    return {printer: printPrefs.printer, copies: printPrefs.copies, media: printPrefs.media,
      duplex: printPrefs.duplex, set_mode: printPrefs.setMode, allow_partial: printPrefs.allowPartial};
  }

  function invalidatePrintReview(keepExclusions = false, keepPreviews = true) {
    if (!keepExclusions) printPrefs.allowPartial = false;
    ++printSerial;
    printReview = null;
    currentBatchId = '';
    preflightBusy = false;
    convertingKey = '';
    printNotice = '';
    for (const it of items) {
      if (!keepPreviews) clearOfficePreview(it);
      it.printState = it.printMsg = '';
    }
  }

  function reviewCurrent(review = printReview) {
    return !!review && review === printReview && review.serial === printSerial &&
      review.options === JSON.stringify(printOptions()) && isCurrentStagingState(review.lease) &&
      items.every((it, i) => it.expected_sha256 && it.expected_sha256 === review.hashes[i]);
  }

  function printPointer(kind, ws = currentWorkspaceId()) {
    const key = printPointerKey(kind, ws);
    try { return localStorage.getItem(key) || ''; }
    catch { return printPointerFallback.get(key) || ''; }
  }

  function printPointerKey(kind, ws) {
    return (kind === 'pending' ? 'gw.print.receipt.' : 'gw.print.recent.') + ws;
  }

  function setPrintPointer(kind, ws, id, replacing) {
    // 不允许旧窗口的晚到回执清掉另一窗口正在递交的新批号。
    if (replacing !== undefined && printPointer(kind, ws) !== replacing) return false;
    const key = printPointerKey(kind, ws);
    if (id) printPointerFallback.set(key, id);
    else printPointerFallback.delete(key);
    try {
      if (id) localStorage.setItem(key, id);
      else localStorage.removeItem(key);
    } catch {}
    return true;
  }

  function hasPrintReceipt() {
    return !!(printPointer('pending') || printPointer('recent'));
  }

  function printAcknowledgement(ws = currentWorkspaceId()) {
    const pending = printPointer('pending', ws);
    return pending && acknowledgedBatch.workspace === ws && acknowledgedBatch.id === pending ? pending : '';
  }

  function receiptPending() {
    return !!printPointer('pending') && !printAcknowledgement();
  }

  function visibleReceiptId(ws = currentWorkspaceId()) {
    return (showRecentReceipt ? printPointer('recent', ws) : '') || printPointer('pending', ws);
  }

  let latestPoll = 0;
  function monitorPrintReceipt() {
    clearTimeout(latestPoll);
    if (receiptWorkspace !== currentWorkspaceId() || !receipt || receipt.batch_id !== printPointer('pending')) return;
    if (receipt.status === 'running' || (printing && receipt.status === 'unconfirmed')) {
      latestPoll = setTimeout(() => {
        if (isLocalhost() && receiptWorkspace === currentWorkspaceId() && printPointer('pending')) refreshPrintReceipt();
      }, 2500);
    }
  }

  function forgetBlockedBatch(ws, id, previous = '') {
    // 仅在服务端明确拒绝前，撤销临时拦截，不能删上批已入队回执。
    setPrintPointer('pending', ws, previous, id);
    if (receiptWorkspace === ws && receipt?.batch_id === id) {
      ++receiptFetch;
      receipt = null;
      receiptWorkspace = '';
      clearTimeout(latestPoll);
    }
  }

  function isReceiptCleanDone(value) {
    if (!value || !['sent', 'sent_selected'].includes(value.status)) return false;
    const c = value.counts || {};
    return !(c.failed || c.unknown || c.queued || c.dispatching || c.not_submitted);
  }

  function rememberReceipt(ws, value, submittedHere = false) {
    const id = value.batch_id;
    if (isReceiptCleanDone(value)) {
      // 成功只解除同一批的拦截，并保留最近一份可查历史。其他窗口的新拦截不动。
      if (setPrintPointer('pending', ws, '', id) || !printPointer('recent', ws)) {
        setPrintPointer('recent', ws, id);
      }
    } else if (value.replaced) {
      setPrintPointer('pending', ws, '', id);
    }
    if (ws !== currentWorkspaceId()) return;
    if (submittedHere && isReceiptCleanDone(value)) showRecentReceipt = true;
    if (id !== visibleReceiptId(ws) && id !== printPointer('pending', ws)) return;
    ++receiptFetch;
    receiptWorkspace = ws;
    receipt = value;
    monitorPrintReceipt();
  }

  async function postPrint(suffix, payload) {
    const response = await fetch('/api/local/print' + suffix, {
      method: 'POST', headers: {'Content-Type': 'application/json'}, body: JSON.stringify(payload),
    });
    const data = await response.json();
    if (!response.ok) throw Object.assign(new Error(data.error || '打印服务暂时不可用'), {data});
    return data;
  }

  async function refreshPrintReceipt() {
    const ws = currentWorkspaceId(), id = visibleReceiptId(ws), serial = ++receiptFetch;
    if (!id || !isLocalhost()) return;
    try {
      const value = await postPrint('/status', {batch_id: id});
      if (serial === receiptFetch && ws === currentWorkspaceId() && value.batch_id === id &&
          id === visibleReceiptId(ws)) {
        if (isReceiptCleanDone(value) && printPointer('pending', ws) === id) {
          showRecentReceipt = true;
        }
        rememberReceipt(ws, value);
      }
    } catch {
      if (serial === receiptFetch && ws === currentWorkspaceId() && id === visibleReceiptId(ws)) {
        // 查询一张历史回执失败，不把已知入队的历史重新变成待核拦截。
        if (id === printPointer('pending', ws)) rememberReceipt(ws, {batch_id: id, status: 'unconfirmed'});
        else receiptNotice = '未能读取历史回执，请重新查询。';
      }
    }
    render();
  }

  async function refreshPrintOverview() {
    const ws = currentWorkspaceId(), prior = printPointer('pending', ws), previousRecent = printPointer('recent', ws);
    if (!ws || !isLocalhost()) return;
    try {
      const value = await postPrint('/status', {});
      if (ws !== currentWorkspaceId() || !value.ok) return;
      if (value.pending_batch_id) setPrintPointer('pending', ws, value.pending_batch_id, prior);
      else if (prior && value.recent_batch_id === prior) setPrintPointer('pending', ws, '', prior);
      if (value.recent_batch_id) setPrintPointer('recent', ws, value.recent_batch_id, previousRecent);
    } catch {
      // 接口暂不可用时保留待核批号；最终递交仍须服务端事务复核。
    }
  }

  async function openRecentPrintReceipt() {
    if (!printPointer('recent')) return;
    showRecentReceipt = true;
    receiptNotice = '';
    render();
    await refreshPrintReceipt();
  }

  function returnToPrintSettings() {
    showRecentReceipt = false;
    receiptNotice = '';
    if (receiptPending()) refreshPrintReceipt();
    else if (items.length) runPreflight();
    else render();
  }

  async function ensurePrinters() {
    if (!isLocalhost() || printersLoaded) return;
    if (!printerRequest) {
      printerRequest = fetch('/api/local/printers').then(r => r.json()).then(data => {
        printersData = data;
        const choices = data.printers || [];
        if (!choices.some(p => p.name === printPrefs.printer)) {
          printPrefs.printer = choices.some(p => p.name === data.default_printer) ? data.default_printer : '';
        }
        printersLoaded = choices.length > 0;
      }).catch(() => {
        printersData = {available: false, default_printer: '', printers: []};
      }).finally(() => { printerRequest = null; render(); });
    }
    return printerRequest;
  }

  async function runPreflight(force = false, keepPreviews = true) {
    if (!isLocalhost() || printing) return;
    if (typeof canBatchPrint === 'function' && !canBatchPrint() && !hasPrintReceipt()) return;
    const pending = printPointer('pending');
    if (pending && (receiptWorkspace !== currentWorkspaceId() || receipt?.batch_id !== pending ||
        ['running', 'unconfirmed'].includes(receipt?.status))) refreshPrintReceipt();
    if (!items.length || receiptPending() || (!force && reviewCurrent())) { render(); return; }
    invalidatePrintReview(true, keepPreviews);
    const serial = printSerial;
    preflightBusy = true;
    render();
    try {
      await ensurePrinters();
      if (serial !== printSerial) return;
      if (!(await waitForStagingSync())) throw new Error('请先同步暂存清单，再刷新预检。');
      if (serial !== printSerial) return;
      const lease = captureStagingState();
      const base = {workspace_id: lease.workspaceId, session_token: lease.sessionToken,
        revision: lease.revision, ...printOptions()};
      const ack = printAcknowledgement(lease.workspaceId);
      if (ack) base.acknowledged_batch_id = ack;
      const specs = toServerSpecs().map((spec, i) => {
        const it = items[i];
        return it.preview_token ? {...spec, preview_token: it.preview_token, preview_sha256: it.preview_sha256} : spec;
      });
      const res = await postPrint('/preflight', {...base, items: specs});
      if (serial !== printSerial || !isCurrentStagingState(lease)) return;
      if (!res.ok || res.workspace_id !== lease.workspaceId || res.revision !== lease.revision ||
          !mergePrintMetadata(lease, res.items || [], res.missing || [])) {
        throw new Error('清单已变化，请重新预检。');
      }
      if (!res.can_print || !res.review_id || !res.batch_id || !res.items.length ||
          res.items.length !== items.length || res.items.some((it, i) => it.key !== items[i].key || !it.sha256)) {
        throw new Error('清单或版本不完整，已阻止整批打印。');
      }
      res.items.forEach((it, i) => {
        if (items[i].preview_token && it.preview_valid !== true) {
          clearOfficePreview(items[i]);
          printNotice = '有原稿预览已过期或原件已变化，请重新生成并核对。';
        }
      });
      currentBatchId = res.batch_id;
      printReview = {lease, serial, options: JSON.stringify(printOptions()), hashes: res.items.map(it => it.sha256),
        previewGrants: res.items.map(it => it.preview_grant),
        base: {...base, batch_id: res.batch_id, review_id: res.review_id}};
    } catch (e) {
      if (serial === printSerial) printNotice = e.message || '预检失败，请刷新预检。';
    } finally {
      if (serial === printSerial) { preflightBusy = false; render(); }
    }
  }

  function clearOfficePreview(it) {
    it.preview_token = it.preview_sha256 = it.preview_url = '';
    it.preview_confirmed = false;
  }

  async function convertPreviewOffice(key) {
    const review = printReview, ix = items.findIndex(x => x.key === key);
    if (ix < 0 || !isLocalhost() || convertingKey || printing || !reviewCurrent(review) || receiptPending()) return;
    convertingKey = key;
    printNotice = '';
    render();
    try {
      const spec = {...toServerSpecs()[ix], expected_sha256: review.hashes[ix], preview_grant: review.previewGrants[ix]};
      const res = await postPrint('/convert-preview', {...review.base, item: spec});
      if (!reviewCurrent(review)) return;
      if (!res.ok || !res.preview_token || !res.preview_sha256 || res.source_sha256 !== review.hashes[ix]) {
        throw new Error('版本不一致，请刷新预检。');
      }
      const it = items[ix];
      it.preview_token = res.preview_token;
      it.preview_sha256 = res.preview_sha256;
      it.preview_url = res.preview_url;
      it.preview_confirmed = false;
      window.open(res.preview_url, '_blank', 'noopener');
      printNotice = '请核对原稿 PDF 的分页、印章和版式。此预览不显示实际纸型缩放。';
    } catch (e) {
      if (reviewCurrent(review)) printNotice = e.message || '转换失败，请用 WPS 导出 PDF。';
    } finally {
      if (review === printReview) { convertingKey = ''; render(); }
    }
  }

  function printExclusions() {
    return items.filter(it => it.printable_mode === 'manual_open' ||
      (it.printable_mode === 'office_verify' && !(it.preview_confirmed && it.preview_token && it.preview_sha256)));
  }

  function canSubmitPrint() {
    const skipped = printExclusions().length;
    return isLocalhost() && (typeof canBatchPrint !== 'function' || canBatchPrint()) &&
      reviewCurrent() && printPrefs.printer && !printing && !convertingKey &&
      !preflightBusy && !missingItems.length && !receiptPending() && items.length > skipped &&
      (!skipped || printPrefs.allowPartial);
  }

  function canRetryPrint() {
    return !printing && reviewCurrent() && !!printReview.submitted && receiptWorkspace === currentWorkspaceId() &&
      receipt && receipt.batch_id === printPointer('pending') && receipt.batch_id === printReview.base.batch_id && receipt.can_retry && receipt.counts.failed;
  }

  async function runPrint(retry = false) {
    const review = printReview;
    if (!isLocalhost() || !(retry ? canRetryPrint() : canSubmitPrint())) return;
    const ws = review.lease.workspaceId, id = review.base.batch_id;
    let payload;
    if (retry) {
      if (!window.confirm('仅重试回执里明确被拒的 ' + receipt.counts.failed + ' 个作业。已入队或结果待核的作业不会重复递交。')) return;
      payload = {...review.submitted, retry_attempt: receipt.attempt};
    } else {
      const excluded = printExclusions();
      if (excluded.length && !window.confirm('本次只提交 ' + (items.length - excluded.length) +
          ' 个文件。以下 ' + excluded.length + ' 项不打印：\n' + excluded.map(it => '• ' + it.filename).join('\n') +
          '\n\n确认排除这些文件并提交？')) return;
      payload = {...review.base, excluded_keys: excluded.map(it => it.key),
        items: toServerSpecs().map((spec, i) => {
          const it = items[i];
          const item = {...spec, expected_sha256: review.hashes[i]};
          if (it.preview_confirmed) Object.assign(item, {preview_confirmed: true,
            preview_token: it.preview_token, preview_sha256: it.preview_sha256});
          return item;
        })};
      review.submitted = payload;
    }
    if (!reviewCurrent(review) || (!retry && receiptPending())) return;
    const previous = printPointer('pending', ws);
    if (!setPrintPointer('pending', ws, id, previous)) return;
    printing = true;
    printNotice = '';
    rememberReceipt(ws, {batch_id: id, status: 'running'});
    render();
    try {
      const res = await postPrint('', payload);
      if (res.batch_id !== id || !Array.isArray(res.results)) throw new Error('回执缺失。');
      const sameReview = reviewCurrent(review);
      rememberReceipt(ws, res, true);
      if (sameReview) {
        res.results.forEach((row, i) => { if (items[i]) items[i].printState = row.status; });
        if (isReceiptCleanDone(res)) {
          printReview = null;
          currentBatchId = '';
        }
      }
    } catch (e) {
      if (currentWorkspaceId() !== ws) return;
      if (e.data?.receipt) {
        rememberReceipt(ws, e.data.receipt, true);
        if (isReceiptCleanDone(e.data.receipt) && reviewCurrent(review)) {
          printReview = null;
          currentBatchId = '';
        }
      } else if (e.data?.blocked_reason === 'receipt_pending' && e.data.pending_batch_id) {
        setPrintPointer('pending', ws, e.data.pending_batch_id, id);
        invalidatePrintReview(true, true);
        await refreshPrintReceipt();
      } else if (e.data?.blocked_reason && !retry &&
          !['duplicate_running', 'duplicate_submitted', 'batch_conflict'].includes(e.data.blocked_reason)) {
        forgetBlockedBatch(ws, id, previous);
        if (reviewCurrent(review)) {
          if (e.data.preview_key) {
            const it = items.find(row => row.key === e.data.preview_key);
            if (it) {
              if (e.data.blocked_reason === 'preview_unread') it.preview_confirmed = false;
              else clearOfficePreview(it);
            }
            review.submitted = null;
          } else if (e.data.blocked_reason !== 'queue_busy') invalidatePrintReview(true, true);
          printNotice = e.message;
        }
        if (e.data.blocked_reason === 'batch_ack_stale') {
          acknowledgedBatch = {workspace: '', id: ''};
          await refreshPrintOverview();
          if (receiptPending()) await refreshPrintReceipt();
        }
      } else {
        rememberReceipt(ws, {batch_id: id, status: 'unconfirmed'});
        await refreshPrintReceipt();
        if (reviewCurrent(review)) {
          if (retry && e.data?.blocked_reason && e.data.blocked_reason !== 'queue_busy') {
            if (e.data.preview_key) {
              const it = items.find(row => row.key === e.data.preview_key);
              if (it) clearOfficePreview(it);
            }
            invalidatePrintReview(true, true);
          }
          printNotice = e.message;
        }
      }
    } finally {
      printing = false;
      render();
    }
  }

  function beginNewPrint() {
    const ws = currentWorkspaceId(), id = printPointer('pending', ws);
    const active = receiptWorkspace === ws && receipt?.batch_id === id ? receipt : null;
    if (printing || !receiptPending() || !active || active.status === 'running') return;
    if (typeof canBatchPrint === 'function' && !canBatchPrint()) { printNotice = '本机打印暂不可用，请检查 CUPS。'; render(); return; }
    if (!window.confirm('这是新的整批打印，不是补打。请先核对上批回执和系统队列，确认不会重复出纸后再继续。')) return;
    if (printPointer('pending', ws) !== id || ws !== currentWorkspaceId()) {
      refreshPrintReceipt();
      return;
    }
    acknowledgedBatch = {workspace: ws, id};
    showRecentReceipt = false;
    printPrefs.allowPartial = false;
    runPreflight(true);
  }

  function printReceiptHtml() {
    const id = visibleReceiptId();
    const r = receiptWorkspace === currentWorkspaceId() && receipt?.batch_id === id ? receipt : null;
    if (!r) return `<div role="status">${esc(receiptNotice || '正在查询批次回执…')}</div>
      <div class="st-print-row"><button type="button" class="st-mini-link" data-st="checkReceipt">重新查询</button>
      ${(showRecentReceipt ? receiptPending() || items.length : !receiptPending() && items.length) ?
        '<button type="button" class="st-mini-link" data-st="backToPrint">返回</button>' : ''}</div>`;
    const labels = {running: '递交中', sent: '已入队', failed: '明确失败', partial: '部分递交',
      sent_selected: '已按排除清单递交', excluded: '已排除', unknown: '结果待核',
      unconfirmed: '未获取到回执', queued: '等待递交', dispatching: '递交中', not_submitted: '未递交'};
    const count = Object.entries(r.counts || {}).map(([key, n]) => `${labels[key] || '待核'} ${n}`).join(' · ');
    const mode = r.settings?.set_mode === 'per_file';
    const detail = (r.results || []).map((it, i) => {
      const jobs = it.jobs.map(j => {
        const label = mode ? `共 ${r.settings.copies} 份` : `第 ${j.set_no} 套`;
        return `<div>${label} · ${labels[j.status] || '待核'} ${esc(j.job_id)} ${esc(j.detail)}</div>`;
      }).join('');
      return `<div><strong>${i + 1}. ${esc(it.filename)}</strong>${jobs || ' · 已排除'}</div>`;
    }).join('');
    const uncertain = r.status === 'unknown' || r.status === 'unconfirmed';
    const pendingView = r.batch_id === printPointer('pending') && receiptPending() && !showRecentReceipt;
    return `<div role="status"><strong>${labels[r.status] || '待核'}</strong> · ${esc(r.settings?.printer || '')}
      ${count ? `<div>${count}${r.excluded ? ' · 排除 ' + r.excluded + ' 项' : ''}</div>` : ''}
      ${showRecentReceipt && receiptPending() ? '<div>另有待核批次，尚不能另开打印。</div>' : ''}
      ${uncertain ? '<div>先核查系统队列，待核作业请勿重打。</div>' : ''}
      ${printNotice ? `<div>${esc(printNotice)}</div>` : ''}
      ${!printing && r.counts?.failed && !canRetryPrint() ? '<div>原预检已失效。请先按逐项回执核查队列，再重新核对需要补打的文件。</div>' : ''}
      <div>回执只表示队列受理，不代表已出纸。</div></div>
      <details ${uncertain || r.counts?.failed ? 'open' : ''}><summary>逐项回执 · 批次 ${esc(r.batch_id.slice(0, 8))}</summary>
        <div style="overflow-wrap:anywhere;line-height:1.6">${esc(r.batch_id)}${detail}</div>
      </details>
      <div class="st-print-row">
        <button type="button" class="st-mini-link" data-st="checkReceipt">查询回执</button>
        ${canRetryPrint() ? `<button type="button" class="st-btn primary" data-st="retryFailed">仅补打明确失败的 ${r.counts.failed} 项</button>` : ''}
        ${pendingView && printPointer('recent') ? '<button type="button" class="st-mini-link" data-st="recentPrint">查看最近入队回执</button>' : ''}
        ${pendingView && !printing && r.status !== 'running' && items.length ?
          '<button type="button" class="st-mini-link" data-st="newPrint">核对后另开一批</button>' : ''}
        ${!pendingView && (receiptPending() || items.length) ?
          '<button type="button" class="st-mini-link" data-st="backToPrint">' +
          (receiptPending() ? '返回待核批次' : '返回打印设置') + '</button>' : ''}
      </div>`;
  }

  function renderPrintBox() {
    if (!isLocalhost() || !printOpen) return '';
    const wrapper = '<div class="st-print-box" style="overflow:auto;max-height:38vh;flex-shrink:0">';
    if (receiptPending() || (showRecentReceipt && printPointer('recent'))) return wrapper + printReceiptHtml() + '</div>';
    const history = printPointer('recent') ? '<button type="button" class="st-mini-link" data-st="recentPrint">最近入队回执</button>' : '';
    if (!items.length && history) return wrapper + history + '</div>';
    const skipped = printExclusions();
    const ready = items.length - skipped.length;
    const opts = (printersData.printers || []).map(p =>
      `<option value="${esc(p.name)}" ${p.name === printPrefs.printer ? 'selected' : ''}>${esc(p.name)}</option>`).join('');
    const amount = printPrefs.setMode === 'collated_sets'
      ? `${printPrefs.copies} 套 · 每套 ${ready} 个文件`
      : `${ready} 个文件 · 各 ${printPrefs.copies} 份`;
    return wrapper + `
      <div class="st-print-row">
        <select id="stPrinter" aria-label="选择打印机">
          <option value="">${opts ? '请选择打印队列' : '未找到队列，请检查 CUPS'}</option>${opts}
        </select>
        <label>份数 <input type="number" id="stCopies" min="1" max="99" value="${printPrefs.copies}"></label>
        <select id="stMedia" aria-label="纸张大小" style="flex:0 0 68px">
          <option value="A4" ${printPrefs.media === 'A4' ? 'selected' : ''}>A4</option>
          <option value="A3" ${printPrefs.media === 'A3' ? 'selected' : ''}>A3</option>
          <option value="Letter" ${printPrefs.media === 'Letter' ? 'selected' : ''}>Letter</option>
        </select>
      </div>
      <div class="st-print-row">
        <select id="stSetMode" aria-label="打印编排方式">
          <option value="collated_sets" ${printPrefs.setMode === 'collated_sets' ? 'selected' : ''}>按套递交（正文 → 附件，再下一套）</option>
          <option value="per_file" ${printPrefs.setMode === 'per_file' ? 'selected' : ''}>逐文件递交（每个文件各打 N 份）</option>
        </select>
      </div>
      <div class="st-print-row">
        <label><input type="checkbox" id="stDuplex" ${printPrefs.duplex === 'two-sided-long-edge' ? 'checked' : ''}> 请求长边双面</label>
        <button type="button" class="st-mini-link" data-st="preflight" ${preflightBusy || convertingKey ? 'disabled' : ''}>${preflightBusy ? '预检中…' : '刷新预检'}</button>
      </div>
      <div>纸张选项只发给打印队列。原稿 PDF 不模拟纸型缩放；实际裁切、顺序和双面以打印设备与驱动为准。</div>
      ${skipped.length || printPrefs.allowPartial ? `<label>
        <input type="checkbox" id="stAllowPartial" ${printPrefs.allowPartial ? 'checked' : ''}>
        排除未核对和特殊格式项（本次 ${skipped.length} 个）
      </label>` : ''}
      ${skipped.length && printPrefs.allowPartial ? `<div style="overflow-wrap:anywhere">不打印：${skipped.map(it => esc(it.filename)).join('、')}</div>` : ''}
      <div role="status">${esc(printNotice || (!reviewCurrent() && !preflightBusy ? '请先刷新预检。' : ''))}</div>
      <div class="st-print-row">
        <button type="button" class="st-btn primary" data-st="printAll" ${canSubmitPrint() ? '' : 'disabled'}>
          ${printing ? '正在递交…' : `确认递交 ${amount}`}
        </button>
        ${history}
      </div>
    </div>`;
  }

  window.addEventListener('storage', event => {
    if (!isLocalhost() || !printOpen) return;
    const ws = currentWorkspaceId();
    if (event.key !== null && event.key !== printPointerKey('pending', ws) &&
        event.key !== printPointerKey('recent', ws)) return;
    if (receiptPending() || showRecentReceipt) refreshPrintReceipt();
    render();
  });

  function canOpenNativeExternal() {
    return isLocalhost() && (hasDesktopBridge() || trayActive) && !sessionClosed;
  }

  async function openLocalForManualPrint(key, type = 'file') {
    if (!isLocalhost()) return;
    const item = items.find(it => it.key === key);
    if (!item || !['file', 'folder'].includes(type)) return;
    const lease = captureStagingState();
    let payload;
    if (item.kind === 'external') {
      if (!canOpenNativeExternal() || !sameScope(lease) || !lease.revision || queued.length || syncTask || syncError ||
          !snapKeys.includes(key) || snapMissing.some(m => m.key === key)) {
        notify('暂存清单未同步或原件已失效，请先核对再试。');
        return;
      }
      if (type === 'file' && item.external_preview !== true) {
        notify('此文件不直接打开；请使用「定位所在目录」。');
        return;
      }
      payload = { type, staging_key: key, session_token: lease.sessionToken,
                  workspace_id: lease.workspaceId, expected_revision: lease.revision };
    } else {
      const id = Number(item.doc_id);
      if (type !== 'file' || !Number.isSafeInteger(id) || id < 1) return;
      payload = { type, doc_id: id };
    }
    try {
      const res = await fetch('/api/local/open', {
        method: 'POST',
        headers: { 'Content-Type': 'application/json' },
        body: JSON.stringify(payload),
      });
      const data = await res.json().catch(() => ({}));
      if (item.kind === 'external' && !sameScope(lease)) return;
      if (!res.ok || !data.ok || !data.launched) {
        notify(data.error || data.command || '未能在本机打开，请检查阅读器或文件管理器。');
      } else if (data.preview_copy) {
        notify('已请求打开临时副本，用于预览或打印。编辑不会写回原件。');
      } else if (type === 'folder') {
        notify('已请求定位所在目录，未打开文件。');
      }
    } catch (e) {
      if (item.kind !== 'external' || sameScope(lease)) notify('未能完成本机操作：' + (e.message || '连接失败'));
    }
  }

  function externalOpenActions(it) {
    if (!canOpenNativeExternal()) return '';
    const target = esc(it.key);
    const preview = it.external_preview === true
      ? `<button type="button" class="st-icon-btn" data-st="openLocal" data-v="${target}" title="仅用作预览或打印；编辑不会写回原件">打开副本（预览/打印）</button>` : '';
    return preview + `<button type="button" class="st-icon-btn" data-st="openLocal" data-open-type="folder" data-v="${target}" title="只打开文件管理器，不打开文件">定位目录</button>`;
  }

  function refreshInlineButtons() {
    document.querySelectorAll('.btn-stage-mini[data-stage-id]').forEach(btn => {
      const staged = has(btn.dataset.stageId);
      btn.classList.toggle('is-staged', staged);
      btn.setAttribute('aria-pressed', String(staged));
      btn.textContent = staged ? '✓ 已暂存' : '+暂存';
    });
  }

  function ensureDock() {
    let dock = document.getElementById('gwStagingDock');
    if (dock) return dock;
    dock = document.createElement('div');
    dock.id = 'gwStagingDock';
    document.body.appendChild(dock);

    dock.addEventListener('dragover', e => {
      const types = Array.from(e.dataTransfer?.types || []);
      if (types.includes('application/x-gw-doc-id') || types.includes('text/gw-doc-id') || types.includes('Files')) {
        e.preventDefault();
        dock.firstElementChild?.classList.add('is-drop-target');
      }
    });
    dock.addEventListener('dragleave', e => {
      if (!dock.contains(e.relatedTarget)) {
        dock.firstElementChild?.classList.remove('is-drop-target');
      }
    });
    dock.addEventListener('drop', e => {
      dock.firstElementChild?.classList.remove('is-drop-target');
      const rawId = e.dataTransfer?.getData('application/x-gw-doc-id') || e.dataTransfer?.getData('text/gw-doc-id');
      if (rawId || e.dataTransfer?.files?.length) {
        e.preventDefault();
        e.stopPropagation();
        if (rawId) {
          if (/^[1-9][0-9]*$/.test(rawId)) add(Number(rawId));
        } else if (hasDesktopBridge()) {
          notify('请展开暂存处，点击「+本机文件」选择要加入的外部文件。');
        } else if (caps.native_tray) {
          notify('外部文件请拖入原生暂存窗，网页没有上传文件。');
        } else {
          notify('当前网页只能暂存工作台已有文件，未上传这份本机文件。');
        }
      }
    });

    dock.addEventListener('mousedown', e => {
      const grip = e.target.closest('[data-st="nativeDragAll"]');
      if (grip) startDesktopDragAll(e);
    });

    dock.addEventListener('click', e => {
      const btn = e.target.closest('[data-st]');
      if (!btn) return;
      const act = btn.dataset.st;
      const val = btn.dataset.v;
      if (act === 'open') {
        open = true;
        if (isLocalhost()) ensurePolling();
        render();
      }
      else if (act === 'close') { open = false; render(); }
      else if (act === 'remove') removeByKey(val);
      else if (act === 'up') move(val, -1);
      else if (act === 'down') move(val, 1);
      else if (act === 'clear') clearAll();
      else if (act === 'tray') launchNativeTray();
      else if (act === 'zip') downloadZip();
      else if (act === 'clip') copyFilesFallback();
      else if (act === 'retrySync') retrySync();
      else if (act === 'togglePrint') {
        if (!canBatchPrint() && !(typeof hasPrintReceipt === 'function' && hasPrintReceipt())) return;
        printOpen = !printOpen;
        if (printOpen) {
          ensurePrinters();
          refreshPrintOverview().then(() => {
            if (!printOpen) return;
            if (!items.length && !receiptPending() && printPointer('recent')) return openRecentPrintReceipt();
            runPreflight();
          });
        }
        render();
      } else if (act === 'preflight') runPreflight(true);
      else if (act === 'convertPreview') convertPreviewOffice(val);
      else if (act === 'openPreviewUrl') { if (val) window.open(val, '_blank', 'noopener'); }
      else if (act === 'printAll') runPrint();
      else if (act === 'retryFailed') runPrint(true);
      else if (act === 'checkReceipt') refreshPrintReceipt();
      else if (act === 'recentPrint') openRecentPrintReceipt();
      else if (act === 'backToPrint') returnToPrintSettings();
      else if (act === 'newPrint') beginNewPrint();
      else if (act === 'openLocal') openLocalForManualPrint(val, btn.dataset.openType || 'file');
      else if (act === 'pickExternal') pickDesktopExternalFiles();
    });

    dock.addEventListener('change', e => {
      const field = e.target;
      if (printing || receiptPending()) return;
      if (field.dataset.stConfirm) {
        const it = items.find(x => x.key === field.dataset.stConfirm);
        if (it && it.preview_token && reviewCurrent()) {
          it.preview_confirmed = field.checked;
          printNotice = '';
          render();
        }
        return;
      }
      if (field.id === 'stPrinter') printPrefs.printer = field.value;
      else if (field.id === 'stCopies') printPrefs.copies = Math.max(1, Math.min(99, Math.trunc(Number(field.value)) || 1));
      else if (field.id === 'stDuplex') printPrefs.duplex = field.checked ? 'two-sided-long-edge' : 'one-sided';
      else if (field.id === 'stMedia') printPrefs.media = field.value;
      else if (field.id === 'stSetMode') printPrefs.setMode = field.value;
      else if (field.id === 'stAllowPartial') printPrefs.allowPartial = field.checked;
      else return;
      runPreflight(true);
    });

    return dock;
  }

  function render() {
    const dock = ensureDock();
    if (!open) {
      dock.innerHTML = `<button type="button" id="gwStagingCapsule" data-st="open" title="临时文件暂存处：绑定当前窗口与工作区，刷新即清空">
        <span>暂存处</span><span class="st-badge">${items.length}</span>
      </button>`;
      return;
    }

    const local = isLocalhost();
    const desktop = hasDesktopBridge();
    const hasReceipt = typeof hasPrintReceipt === 'function' && hasPrintReceipt();
    const printAvailable = canBatchPrint() || hasReceipt;
    const libraryCount = items.filter(it => it.kind === 'doc' && it.doc_id).length;
    const externalCount = items.filter(it => it.kind === 'external').length;
    const dragReady = basketReadyForDrag();
    const useNativeTray = local && caps.native_tray && !desktop;

    const missingHtml = missingItems.length
      ? `<div class="st-missing-alert">${missingItems.length} 份文件已失效；移出或恢复原件后再拖出或打印：${missingItems.map(m => esc(m.reason || m.key)).join('；')}</div>`
      : '';

    const rowsHtml = items.length ? items.map((it, idx) => {
      const [cls, label] = modeLabel(it.printable_mode);
      const extBadge = it.kind === 'external' ? `<span class="st-tag ext">本机外部</span>` : '';
      let stateHtml = `<span class="st-tag ${cls}">${label}</span>`;
      let extraAction = '';
      let officeBar = '';

      if (it.printState) {
        const stateLabel = {sent: '已入队', partial: '部分递交', unknown: '结果待核', failed: '明确失败',
          excluded: '已排除', not_submitted: '未递交'};
        stateHtml = `<span class="st-tag ${it.printState === 'sent' ? 'sent' : 'office_verify'}">${stateLabel[it.printState] || '查看回执'}</span>`;
      }
      const openTarget = it.kind === 'doc' && it.doc_id ? it.key : '';
      const externalActions = local && printOpen && it.kind === 'external' ? externalOpenActions(it) : '';
      if (local && printOpen && it.kind === 'external') {
        if (!it.printState && it.external_preview !== true) stateHtml = '<span class="st-tag">不直接打开</span>';
      } else if (local && printOpen && it.printable_mode === 'manual_open' && openTarget) {
        extraAction = `<button type="button" class="st-icon-btn" data-st="openLocal" data-v="${esc(openTarget)}">本机打开</button>`;
      }

      if (local && printOpen && !receiptPending() && it.printable_mode === 'office_verify') {
        if (it.preview_token && reviewCurrent()) {
          officeBar = `<div class="st-office-verify">
            <button type="button" class="st-mini-link" data-st="openPreviewUrl" data-v="${esc(it.preview_url)}">查看原稿 PDF</button>
            <button type="button" class="st-mini-link" data-st="convertPreview" data-v="${esc(it.key)}" ${convertingKey ? 'disabled' : ''}>重新生成</button>
            <label><input type="checkbox" data-st-confirm="${esc(it.key)}" ${it.preview_confirmed ? 'checked' : ''}> 已核对原稿版式</label>
          </div>`;
        } else {
          officeBar = `<div class="st-office-verify">
            <button type="button" class="st-mini-link" data-st="convertPreview" data-v="${esc(it.key)}" ${convertingKey || !reviewCurrent() ? 'disabled' : ''}>${convertingKey === it.key ? '转换中…' : '生成原稿 PDF 核对'}</button>
            ${openTarget ? `<button type="button" class="st-mini-link" data-st="openLocal" data-v="${esc(openTarget)}">WPS 直开</button>` : ''}
          </div>`;
        }
      }

      return `<div class="st-item">
        <div class="st-item-main">
          <div class="st-item-name" title="${esc(it.abs_path || it.filename)}">${idx + 1}. ${esc(it.filename)}</div>
          <div class="st-item-meta">${extBadge}${stateHtml}${it.expected_sha256 ? '<span class="st-lock" title="已锁定当前磁盘版本指纹">🔒</span>' : ''}</div>
          ${officeBar}
          ${externalActions?'<div class="st-office-verify">'+externalActions+'</div>':''}
        </div>
        <div class="st-item-ops">
          ${extraAction}
          <button type="button" class="st-icon-btn" data-st="up" data-v="${esc(it.key)}" ${idx === 0 ? 'disabled' : ''} title="上移（调整正文/附件顺序）">↑</button>
          <button type="button" class="st-icon-btn" data-st="down" data-v="${esc(it.key)}" ${idx === items.length - 1 ? 'disabled' : ''} title="下移">↓</button>
          <button type="button" class="st-icon-btn" data-st="remove" data-v="${esc(it.key)}" title="移出暂存处">×</button>
        </div>
      </div>`;
    }).join('') : `<div class="st-empty">把工作台里的文件行拖到这里，或点击文件旁 <strong>+暂存</strong>。<br>按当前窗口与工作区隔离，刷新即清空，不改动原磁盘位置。</div>`;

    const printBoxHtml = renderPrintBox();

    const primaryDragBtn = desktop
      ? `<button type="button" class="st-btn primary" data-st="nativeDragAll" ${!dragReady ? 'disabled' : ''} title="按住直接将已核对的整篮文件拖到目标应用">${queued.length || syncTask ? '同步后可拖' : '按住拖出全部'}</button>`
      : useNativeTray ? `<button type="button" class="st-btn primary" data-st="tray" ${sessionClosed || trayOpening ? 'disabled' : ''} ${trayOpening ? 'aria-busy="true"' : ''}>${trayOpening ? '正在打开原生窗…' : '打开原生暂存窗'}</button>` : '';
    const zipBtn = `<button type="button" class="st-btn ${primaryDragBtn ? '' : 'primary'}" data-st="zip" ${!libraryCount || zipBusy || sessionClosed ? 'disabled' : ''} title="仅下载工作台库内文件">${zipBusy ? '准备下载…' : externalCount ? '只打包库内 ' + libraryCount + ' 份' : '打包下载 ZIP'}</button>`;
    const syncStatus = syncError ? `<div class="st-sync-status is-error" role="status">${esc(syncError)}<button type="button" class="st-mini-link" data-st="retrySync">重试同步</button></div>` :
      queued.length ? '<div class="st-sync-status" role="status">正在核对暂存清单…</div>' : '';
    const externalNote = externalCount ? `<div class="st-sync-status">${externalCount} 份本机外部文件不会上传或进入 ZIP。</div>` : '';

    const scroll = dock.querySelector('.st-list')?.scrollTop || 0;
    const focused = dock.contains(document.activeElement) ? document.activeElement : null;
    const focusAction = focused?.dataset?.st;
    const focusValue = focused?.dataset?.v;
    dock.innerHTML = `<div id="gwStagingPanel" role="region" aria-label="临时文件暂存处">
      <div class="st-head">
        <strong>暂存处 <span class="st-badge" style="background:var(--primary,#1f6f5c);color:#fff;padding:1px 7px;border-radius:999px;font-size:12px;">${items.length}</span></strong>
        <div class="st-head-ops">
          ${desktop && typeof window.GW_DESKTOP_BRIDGE.pickExternalFiles === 'function' ? `<button type="button" class="st-icon-btn" data-st="pickExternal" title="选择本机外部文件加入当前暂存处（不改动磁盘位置）">+本机文件</button>` : ''}
          ${items.length ? `<button type="button" class="st-icon-btn" data-st="clear" title="清空暂存处">清空</button>` : ''}
          <button type="button" class="st-icon-btn" data-st="close" title="收起为悬浮胶囊">—</button>
        </div>
      </div>
      <div class="st-subnote">${desktop ? '桌面窗口 · 可拖出整篮；外部文件点「+本机文件」加入' : useNativeTray ? '浏览器 · 外部文件拖入原生暂存窗；原件位置不变' : (local ? '网页暂存 · 当前桌面不提供原生拖出，可用 ZIP 下载' : '局域网网页暂存 · 可打包下载，不能操作服务端桌面')}<br>当前窗口与工作区专用，刷新或切库即清空。</div>
      ${syncStatus}${externalNote}${missingHtml}
      <div class="st-list">${rowsHtml}</div>
      ${printBoxHtml}
      <div class="st-foot">
        ${primaryDragBtn}${zipBtn}
        ${printAvailable ? `<button type="button" class="st-btn" data-st="togglePrint" ${!items.length && !hasReceipt ? 'disabled' : ''}>${printOpen ? '收起打印' : canBatchPrint() ? '批量打印' : '打印回执'}</button>` : ''}
        ${local && caps.clipboard_files ? `<button type="button" class="st-btn" data-st="clip" ${!dragReady ? 'disabled' : ''} title="复制文件到系统剪贴板">复制文件</button>` : ''}
      </div>
    </div>`;
    const list = dock.querySelector('.st-list');
    if (list && scroll) list.scrollTop = scroll;
    if (focusAction) {
      const next = Array.from(dock.querySelectorAll('[data-st]')).find(el => !el.disabled && el.dataset.st === focusAction && el.dataset.v === focusValue);
      if (next) next.focus({ preventScroll: true });
    }
  }

  window.addEventListener('gw-desktop-ready', () => {
    syncToDesktop(true);
    ensurePolling();
    pollNativeSession();
    render();
  });

  window.addEventListener('pagehide', () => {
    if (isLocalhost()) sendSessionClose(sessionToken, boundWorkspaceId, true);
    sessionClosed = true;
    generation++;
    clearInterval(pollTimer);
    pollTimer = null;
  });

  window.addEventListener('pageshow', event => {
    if (event.persisted && boundWorkspaceId) onWorkspaceChange(boundWorkspaceId, true);
  });

  if (document.readyState === 'loading') {
    document.addEventListener('DOMContentLoaded', () => render());
  } else {
    render();
  }

  return { add, toggle, remove: id => removeByKey('doc:' + Number(id)), removeByKey, clearAll, has,
    count: () => items.length, refreshInlineButtons, onWorkspaceChange, onNativeDragError, onNativeExternalSynced,
    get sessionToken() { return sessionToken; } };
})();
