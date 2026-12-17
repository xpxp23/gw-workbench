// 打印视图只用本地 JS 函数、替身 HTTP 与内存存储；不连接服务，不调用任何打印命令。
'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const code = fs.readFileSync(path.join(__dirname, '..', 'static', 'staging.js'), 'utf8');
const section = (from, to) => {
  const start = code.indexOf(from);
  const stop = code.indexOf(to, start);
  if (start < 0 || stop < 0) throw new Error('找不到打印区段：' + from);
  return code.slice(start, stop);
};

const print = section('  let printReview = null;', '  async function openLocalForManualPrint');
const change = section("    dock.addEventListener('change', e => {", '    return dock;');
const tick = () => new Promise(resolve => setImmediate(resolve));
const file = (id, mode = 'direct') => ({key: 'doc:' + id, kind: 'doc', doc_id: id, filename: '文件' + id,
  printable_mode: mode, expected_sha256: ''});

let testWindow = 0;
function harness(storage = new Map()) {
  const windowNo = ++testWindow;
  const h = {
    items: [file(1), file(2)], missingItems: [], printPrefs: {printer: 'queue-A', copies: 1,
      media: 'A4', duplex: 'one-sided', setMode: 'collated_sets', allowPartial: false},
    printersLoaded: true, printersData: {printers: [{name: 'queue-A'}, {name: 'queue-B'}]},
    printOpen: true, printing: false, preflightBusy: false, convertingKey: '', currentBatchId: '', serial: 0, merged: 0,
    events: {}, shown: [], posted: [], confirmations: [], approve: false, ws: 'test-workspace',
    esc: String, render() {}, currentWorkspaceId: () => h.ws,
    isLocalhost: () => true, canBatchPrint: () => true, waitForStagingSync: async () => true,
    captureStagingState: () => ({workspaceId: h.ws, sessionToken: 'session', revision: h.serial,
      keys: h.items.map(x => x.key).join(',')}),
    isCurrentStagingState: lease => JSON.stringify(lease) === JSON.stringify(h.captureStagingState()),
    toServerSpecs: () => h.items.map(x => ({kind: x.kind, doc_id: x.doc_id})),
    mergePrintMetadata: (lease, all) => {
      if (!h.isCurrentStagingState(lease)) return false;
      ++h.merged;
      h.items.forEach((it, i) => { it.expected_sha256 = all[i].sha256; });
      return true;
    },
    window: {addEventListener: (type, fn) => { h.events[type] = fn; }, open: url => h.shown.push(url), confirm: msg => { h.confirmations.push(msg); return h.approve; }},
    localStorage: {setItem: (k,v) => storage.set(k,v), getItem: k => storage.get(k), removeItem: k => storage.delete(k)},
    setTimeout: fn => { h.poll = fn; return 1; }, clearTimeout: () => { h.poll = null; },
    dock: {addEventListener: (type, fn) => { h[type] = fn; }},
    fetch: async (url, options) => {
      const body = JSON.parse(options.body);
      const count = h.posted.push({url, body});
      const response = {ok: true, can_print: true, workspace_id: body.workspace_id, revision: body.revision,
        review_id: 'r' + count, batch_id: 'b' + windowNo + '-' + count,
        items: (body.items || []).map(it => ({key: 'doc:' + it.doc_id, sha256: 'sha:' + it.doc_id, preview_grant: 'g' + it.doc_id, preview_valid: !!it.preview_token}))};
      const data = h.respond ? await h.respond(url, body, response) : response;
      return {ok: !data.blocked_reason, json: async () => data};
    },
  };
  vm.runInNewContext(print + '\n' + change, h);
  return h;
}

async function main() {
  const h = harness();
  let resume;
  h.respond = (url, body, pf) => new Promise(resolve => { resume = () => resolve(pf); });
  const old = h.runPreflight();
  await tick();
  ++h.serial;
  h.items.reverse();
  resume();
  await old;
  assert.equal(h.merged, 0);
  assert.equal(h.reviewCurrent(), false);
  h.respond = null;
  await h.runPreflight();
  assert.equal(h.canSubmitPrint(), true);

  h.items[0].printable_mode = 'office_verify';
  h.respond = (url, body, pf) => url.endsWith('/convert-preview') ?
    new Promise(resolve => { resume = () => resolve({ok: true, preview_sha256: 'p', preview_token: 't',
      preview_url: 'test', source_sha256: body.item.expected_sha256}); }) : pf;
  const converting = h.convertPreviewOffice(h.items[0].key);
  await tick();
  h.change({target: {id: 'stMedia', value: 'A3', dataset: {}}});
  resume();
  await converting;
  await tick();
  assert.equal(h.shown.length, 0);
  assert.equal(h.posted.find(op => op.url.endsWith('/convert-preview')).body.item.preview_grant, 'g2');
  assert.equal(h.printPrefs.media, 'A3');
  assert.equal(h.canSubmitPrint(), false);
  h.respond = null;
  for (const field of [{id: 'stPrinter', value: 'queue-B'}, {id: 'stDuplex', checked: true},
           {id: 'stSetMode', value: 'per_file'}, {id: 'stCopies', value: '4'}]) {
    h.items[0].preview_token = 'old';
    h.items[0].preview_sha256 = 'sha-pdf';
    h.items[0].preview_confirmed = true;
    h.change({target: {...field, dataset: {}}});
    // 打印设置重新签整批，但原稿 PDF 核对不受影响。
    assert.equal(h.items[0].preview_confirmed, true);
    assert.equal(h.canSubmitPrint(), false);
    await tick();
    assert.equal(h.reviewCurrent(), true);
    assert.equal(h.items[0].preview_confirmed, true);
  }
  h.change({target: {id: 'stMedia', value: 'A4', dataset: {}}});
  await tick();
  assert.equal(h.items[0].preview_confirmed, true);
  assert.equal(h.canSubmitPrint(), true);
  h.change({target: {dataset: {stConfirm: h.items[0].key}, checked: false}});
  assert.equal(h.items[0].preview_confirmed, false);

  h.change({target: {id: 'stAllowPartial', checked: true, dataset: {}}});
  await tick();
  assert.equal(h.canSubmitPrint(), true);
  const before = h.posted.length;
  await h.runPrint();
  assert.equal(h.posted.length, before);
  assert.ok(h.confirmations[0].includes('文件2'));
  h.approve = true;
  h.respond = (url, body) => ({status: 'unknown', counts: {failed: 1, unknown: 1}, batch_id: body.batch_id,
    results: [], attempt: 1, can_retry: true});
  await h.runPrint();
  const sent = h.posted[h.posted.length - 1].body;
  assert.deepEqual(sent.excluded_keys, ['doc:2']);
  assert.ok(sent.items.every(x => x.expected_sha256));
  assert.match(h.renderPrintBox(), /仅补打明确失败/);
  await h.runPrint(true);
  const repeated = h.posted[h.posted.length - 1].body;
  assert.deepEqual(repeated, {...sent, retry_attempt: 1});

  const storage = new Map();
  const lost = harness(storage);
  await lost.runPreflight();
  lost.respond = (url, body) => {
    if (!url.endsWith('/status')) throw new Error('断线');
    return {status: 'unknown', batch_id: body.batch_id, results: [], counts: {unknown: 2}, can_retry: false};
  };
  await lost.runPrint();
  assert.equal(lost.posted.length, 3);
  assert.match(lost.renderPrintBox(), /待核作业请勿重打/);
  assert.equal(lost.canRetryPrint(), false);
  await lost.runPrint();
  await lost.runPreflight(true);
  assert.equal(lost.posted.length, 3);
  const reopened = harness(storage);
  reopened.respond = lost.respond;
  await reopened.runPreflight();
  await tick();
  assert.deepEqual(reopened.posted.map(x => x.url), ['/api/local/print/status']);
  assert.match(reopened.renderPrintBox(), /核对后另开一批/);
  reopened.beginNewPrint();
  await tick();
  assert.equal(reopened.posted.length, 1);
  reopened.approve = true;
  reopened.respond = null;
  reopened.beginNewPrint();
  await tick();
  assert.equal(reopened.posted[1].url, '/api/local/print/preflight');
  assert.equal(reopened.posted[1].body.acknowledged_batch_id, lost.currentBatchId);
  // 成功与未知可以同时存在。已入队历史跨刷新可查，但不自动提交也不挡下一批。
  const cleanStore = new Map();
  const clean = harness(cleanStore);
  await clean.runPreflight();
  const independentlyOpen = harness(cleanStore);
  await independentlyOpen.runPreflight();
  const sentRecord = {
    status: 'sent', counts: {sent: 2}, batch_id: clean.currentBatchId,
    results: [], attempt: 1, can_retry: false,
  };
  clean.respond = () => sentRecord;
  await clean.runPrint();
  assert.equal(cleanStore.get('gw.print.recent.test-workspace'), sentRecord.batch_id);
  assert.equal(cleanStore.get('gw.print.receipt.test-workspace'), undefined);
  assert.match(clean.renderPrintBox(), /返回打印设置/);
  clean.respond = null;
  clean.returnToPrintSettings();
  await tick();
  assert.equal(clean.confirmations.length, 0);
  assert.equal(clean.reviewCurrent(), true);
  assert.match(clean.renderPrintBox(), /原稿 PDF 不模拟纸型缩放/);
  const nextDay = harness(cleanStore);
  const queried = [];
  nextDay.respond = (url, body, original) => {
    if (!url.endsWith('/status')) return original;
    queried.push(body.batch_id);
    return sentRecord;
  };
  await nextDay.runPreflight();
  assert.equal(nextDay.canSubmitPrint(), true);
  assert.match(nextDay.renderPrintBox(), /最近入队回执/);
  await nextDay.openRecentPrintReceipt();
  assert.deepEqual(queried, [sentRecord.batch_id]);
  assert.match(nextDay.renderPrintBox(), /已入队/);

  // 第一个窗口失联，已在第二窗口签完的计划不能直接打印。
  const pending = harness(cleanStore);
  await pending.runPreflight();
  const pendingId = pending.currentBatchId;
  pending.respond = (url, body) => {
    if (!url.endsWith('/status')) throw new Error('lost');
    return {status: 'unknown', batch_id: body.batch_id, results: [], counts: {unknown: 2}, can_retry: false};
  };
  await pending.runPrint();
  assert.equal(cleanStore.get('gw.print.recent.test-workspace'), sentRecord.batch_id);
  assert.equal(cleanStore.get('gw.print.receipt.test-workspace'), pendingId);
  assert.equal(independentlyOpen.canSubmitPrint(), false);
  const oldPosts = independentlyOpen.posted.length;
  await independentlyOpen.runPrint();
  assert.equal(independentlyOpen.posted.length, oldPosts);
  independentlyOpen.respond = (url, body) => body.batch_id === sentRecord.batch_id ? sentRecord : ({
    status: 'unknown', batch_id: body.batch_id, results: [], counts: {unknown: 2}, can_retry: false,
  });
  independentlyOpen.events.storage({key: 'gw.print.receipt.test-workspace'});
  await tick();
  assert.match(independentlyOpen.renderPrintBox(), /查看最近入队回执/);
  await independentlyOpen.openRecentPrintReceipt();
  assert.match(independentlyOpen.renderPrintBox(), /另有待核批次/);
  assert.equal(independentlyOpen.canSubmitPrint(), false);
  independentlyOpen.returnToPrintSettings();
  await tick();
  assert.match(independentlyOpen.renderPrintBox(), /待核作业请勿重打/);

  // 浏览器阻塞确认对话框期间，也不能替换确认过的批号。
  const modalStart = independentlyOpen.posted.length;
  independentlyOpen.window.confirm = () => {
    cleanStore.set('gw.print.receipt.test-workspace', 'cross-window-new');
    return true;
  };
  independentlyOpen.beginNewPrint();
  await tick();
  assert.deepEqual(independentlyOpen.posted.slice(modalStart).map(op => op.url), ['/api/local/print/status']);
  assert.equal(independentlyOpen.receiptPending(), true);

  // 服务端复核可以发现其他浏览器（没有共用 localStorage）刚产生的待核批次。
  const noSharedStorage = harness();
  await noSharedStorage.runPreflight();
  noSharedStorage.respond = (url, body) => url.endsWith('/status')
    ? {status: 'unknown', batch_id: body.batch_id, results: [], counts: {unknown: 1}, can_retry: false}
    : {blocked_reason: 'receipt_pending', pending_batch_id: pendingId};
  await noSharedStorage.runPrint();
  assert.equal(noSharedStorage.canSubmitPrint(), false);
  assert.match(noSharedStorage.renderPrintBox(), /待核作业请勿重打/);

  // Expiry responses return exactly the affected item to review, not an automatic reprint.
  const expired = harness();
  expired.items[0].printable_mode = 'office_verify';
  await expired.runPreflight();
  expired.items[0].preview_token = 'expired';
  expired.items[0].preview_sha256 = 'hash';
  expired.items[0].preview_confirmed = true;
  expired.items[1].preview_token = 'other';
  expired.items[1].preview_confirmed = true;
  expired.respond = () => ({blocked_reason: 'preview_expired', preview_key: 'doc:1',
    error: '原稿 PDF 已过期，请重新生成并核对'});
  await expired.runPrint();
  assert.equal(expired.items[0].preview_confirmed, false);
  assert.equal(expired.items[0].preview_token, '');
  assert.equal(expired.items[1].preview_token, 'other');
  assert.equal(expired.receiptPending(), false);
  assert.equal(expired.canSubmitPrint(), false);
  assert.match(expired.renderPrintBox(), /原稿 PDF 已过期/);

  console.log('PASS stale review, conversion race, settings, exclusions, scoped retry, lost response, cross-window pending and recent receipt, reload, expiry');
}

main().catch(e => { console.error(e); process.exitCode = 1; });
