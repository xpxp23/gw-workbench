'use strict';
// 用产品函数验证 LAN HTTP、拒绝权限与返回 false 三种容易误报的分支。
// 仅使用 Node 标准库，不登录浏览器，不改动操作系统剪贴板。
const assert = require('assert').strict;
const fs = require('fs');
const path = require('path');
const vm = require('vm');
const html = fs.readFileSync(path.join(__dirname, '..', 'static', 'index.html'), 'utf8');
const successes = [];
const manual = [];
let copy;
const ctx = {
  document: {
    createElement: () => ({style: {}, select() {}, focus() {}, setAttribute() {}, remove() {}}),
    body: {appendChild() {}},
    getElementById: () => ({appendChild(el) { manual.push(el.value); }}),
    execCommand: () => copy(),
  },
  navigator: {},
  window: {isSecureContext: false},
  showToast: message => successes.push(message),
  _dialogResolver: null,
  showCustomDialog: () => Promise.resolve(),
  STATE: {can_edit: false},
  _schWindowRows: [
    {start_date: '2026-12-12', status: 'pending', title: '合成日程'},
    {start_date: '2026-12-12', status: 'done', title: '合成私人事项', is_private: true},
  ],
  _formatScheduleTimeLabel: () => '全天',
};
vm.createContext(ctx);
for (const name of ['_fallbackExecCopy', 'copyText', 'copyScheduleDigestText']) {
  const start = html.search(new RegExp('^    (async )?function ' + name + '\\(', 'm'));
  assert.ok(start >= 0, name);
  const end = html.indexOf('\n    }', start);
  assert.ok(end > start, name);
  vm.runInContext(html.slice(start, end + 6), ctx);
}
(async () => {
  copy = () => false;
  assert.equal(await ctx.copyText('测试'), false);
  assert.equal(await ctx.copyScheduleDigestText(), false);
  assert.deepEqual(successes, []);
  assert.deepEqual(manual, ['测试', '2026-12-12 全天 [待进行] 合成日程']);
  copy = () => { throw new Error('拒绝'); };
  assert.equal(await ctx.copyText('拒绝'), false);
  assert.deepEqual(successes, []);
  copy = () => true;
  assert.equal(await ctx.copyText('成功'), true);
  assert.equal(successes.length, 1);
  ctx.window.isSecureContext = true;
  ctx.navigator.clipboard = {writeText: async () => {}};
  copy = () => false;
  assert.equal(await ctx.copyScheduleDigestText(), true);
  assert.equal(successes.length, 2);
  ctx.navigator.clipboard.writeText = async () => { throw new Error('无权限'); };
  assert.equal(await ctx.copyText('回退'), false);
  assert.equal(successes.length, 2);
  assert.deepEqual(manual, ['测试', '2026-12-12 全天 [待进行] 合成日程', '拒绝', '回退']);
  console.log('clipboard: OK');
})().catch(error => { console.error(error); process.exitCode = 1; });
