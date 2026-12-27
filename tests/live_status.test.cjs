const test = require('node:test');
const assert = require('node:assert/strict');
const fs = require('node:fs');
const vm = require('node:vm');

const app = fs.readFileSync(require.resolve('../dafeiyu_lite/web_assets/app.js'), 'utf8');
function section(start, end) {
  const i = app.indexOf(start);
  const j = app.indexOf(end, i);
  assert.ok(i >= 0 && j > i);
  return app.slice(i, j);
}

function setup(tab) {
  const calls = [];
  const nodes = {
    'auto-sync': { checked: true },
    backdrop: { classList: { contains: () => false } },
    'life-mood-badge': {}, 'life-quiet-start': { value: '22' },
    'int-watch-tasks-card': { open: false }, 'watch-events-unread-badge': {},
  };
  const ctx = vm.createContext({
    document: { hidden: false }, state: { activeTab: tab, cognitionSnap: {}, intCatalogFilter: 'installed' },
    $: id => nodes[id], showToast: (msg, tone) => { ctx.toast = { msg, tone }; },
    api: url => new Promise(resolve => calls.push({ url, resolve })),
  });
  vm.runInContext([
    section('function renderReconcileStatus', 'function renderMemoryLifecycle'),
    section('let healthRevision', 'function metricTraceHtml'),
    section('let watchRevision', 'async function loadIntegrationCatalog'),
    section('let lifeRevision', 'async function interactWithLife'),
    section('function canAutoSync', '/* ==================== 启动引导'),
  ].join('\n'), ctx);
  return { ctx, calls, nodes };
}

test('心情同步保留免打扰编辑，隐藏页面和关闭自动同步不发请求', async () => {
  const { ctx, calls, nodes } = setup('cognition');
  const sync = ctx.syncActivePanel();
  assert.equal(calls[0].url, '/api/life');
  calls[0].resolve({ life: { mood_label: '开心', proactive: { quiet_start_hour: 7 } } });
  await sync;
  assert.equal(nodes['life-mood-badge'].textContent, '开心');
  assert.equal(nodes['life-quiet-start'].value, '22');
  ctx.document.hidden = true;
  await ctx.syncActivePanel();
  ctx.document.hidden = false;
  nodes['auto-sync'].checked = false;
  await ctx.syncActivePanel();
  assert.equal(calls.length, 1);
});

test('旧的动态列表不会覆盖已读结果，后台更新尊重折叠状态', async () => {
  const { ctx, calls, nodes } = setup('integrations');
  const sync = ctx.syncActivePanel();
  const mark = ctx.markAllWatchEventsRead();
  calls[1].resolve({ marked: 4, unread_count: 0 });
  await mark;
  calls[0].resolve({ unread_count: 4 });
  await sync;
  assert.equal(nodes['watch-events-unread-badge'].textContent, '0 条未汇报');
  const next = ctx.syncActivePanel();
  calls[2].resolve({ unread_count: 2 });
  await next;
  assert.equal(nodes['watch-events-unread-badge'].textContent, '2 条未汇报');
  assert.equal(nodes['int-watch-tasks-card'].open, false);
  const poll = ctx.pollWatchTaskNow(1);
  calls[3].resolve({ poll: { checked: 0, skipped: 'busy' } });
  await poll;
  assert.match(ctx.toast.msg, /正在进行/);
});

test('QQ 兜底和部分送达单独计数，切页后丢弃过期响应', async () => {
  const { ctx, calls, nodes } = setup('guardrails');
  for (const key of ['loop-badge', 'incoming', 'merged', 'delivered', 'peak', 'health-detail']) nodes['qq-' + key] = {};
  const sync = ctx.syncActivePanel();
  calls[0].resolve({ qq_health: { delivered: 1, partial: 2, fallback: 3 } });
  await sync;
  assert.match(nodes['qq-health-detail'].textContent, /部分送达 2 次.*兜底提示 3 次/);
  const later = ctx.syncActivePanel();
  ctx.state.activeTab = 'cognition';
  calls[1].resolve({ qq_health: { delivered: 9 } });
  await later;
  assert.equal(nodes['qq-delivered'].textContent, '1 轮');
});

test('自动核对只显示当前会话的待处理和重试数', async () => {
  const { ctx, calls, nodes } = setup('memories');
  const badge = nodes['mem-reconcile-badge'] = {};
  ctx.state.selectedScope = 'private:sample';
  const pending = ctx.syncActivePanel();
  assert.equal(calls[0].url, '/api/memory/lifecycle?scope=private%3Asample');
  ctx.state.selectedScope = 'group:room';
  calls[0].resolve({ reconcile: { enabled: true, pending: 8 } });
  await pending;
  assert.equal(badge.textContent, undefined);
  const next = ctx.syncActivePanel();
  calls[1].resolve({ reconcile: { enabled: true, pending: 3, retrying: 1 } });
  await next;
  assert.match(badge.textContent, /待处理 3 条.*1 条稍后重试/);
});
