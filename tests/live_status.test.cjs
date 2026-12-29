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
    'life-mood-badge': {}, 'cog-mood-badge': {}, 'nav-cognition-badge': {}, 'life-quiet-start': { value: '22' },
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
    section('const cognitionEdits', 'async function saveCognitionMapKey'),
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
  assert.equal(nodes['cog-mood-badge'].textContent, '开心');
  assert.equal(nodes['nav-cognition-badge'].textContent, '开心');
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

test('印象单独保存不提交地址或天气，刷新和延迟响应都保留未保存输入', async () => {
  const { ctx, nodes } = setup('cognition');
  Object.assign(nodes, {
    'cog-imp-manual-note': { value: '早起读书' }, 'cog-imp-locked': { checked: true },
    'cog-imp-inject': { checked: false }, 'cog-detail-address': { value: '新地址' },
    'cog-impression-meta': {}, 'btn-cog-save-imp': {}, 'btn-cog-save-all': {},
  });
  let finish;
  let body;
  ctx.api = (url, options) => new Promise(resolve => {
    body = JSON.parse(options.body);
    finish = resolve;
  });
  ctx.formatEpoch = () => '刚才';
  ctx.updateCognitionSliderLabels = ctx.petReact = ctx.refreshAll = () => {};
  ctx.markCognitionEdit('profile');
  ctx.markCognitionEdit('impression');
  const snapshot = {
    profile: { owner: { detail_address: '旧地址' }, impression: {
      manual_note: '旧备注', updated_at: 1, source_memory_count: 2, source_turn_count: 3,
    } }, memory_stats: { total_sampled: 20 },
  };
  ctx.renderCognition(snapshot);
  assert.match(nodes['cog-impression-meta'].textContent, /2 条记忆 · 3 条主人发言/);
  const pending = ctx.saveCognitionProfile(true);
  assert.deepEqual(body, { sync_weather: false, impression: {
    manual_note: '早起读书', inject_to_prompt: false, locked: true, auto_refresh_hours: 72,
  } });
  nodes['cog-imp-manual-note'].value = '继续输入';
  ctx.markCognitionEdit('impression');
  finish({ snapshot });
  await pending;
  assert.equal(ctx.toast.tone, 'ok');
  assert.equal(nodes['cog-imp-manual-note'].value, '继续输入');
  assert.equal(nodes['cog-detail-address'].value, '新地址');
  assert.equal(nodes['btn-cog-save-imp'].disabled, false);
});

test('盯梢主动推送开关按授权与开关状态准确渲染', () => {
  const { ctx, nodes } = setup('integrations');
  nodes['watch-proactive-enabled'] = { checked: true, disabled: false };
  nodes['watch-proactive-hint'] = { textContent: '' };

  ctx.renderWatchTasks({ tasks: [], events: [], unread_count: 0, qq_push_authorized: false, proactive_watch_enabled: true });
  assert.equal(nodes['watch-proactive-enabled'].disabled, true);
  assert.equal(nodes['watch-proactive-enabled'].checked, false);
  assert.match(nodes['watch-proactive-hint'].textContent, /未开启 QQ 主动消息权限/);

  ctx.renderWatchTasks({ tasks: [], events: [], unread_count: 0, qq_push_authorized: true, proactive_watch_enabled: false });
  assert.equal(nodes['watch-proactive-enabled'].disabled, false);
  assert.equal(nodes['watch-proactive-enabled'].checked, false);
  assert.match(nodes['watch-proactive-hint'].textContent, /默认关闭/);

  ctx.renderWatchTasks({ tasks: [], events: [], unread_count: 0, qq_push_authorized: true, proactive_watch_enabled: true });
  assert.equal(nodes['watch-proactive-enabled'].disabled, false);
  assert.equal(nodes['watch-proactive-enabled'].checked, true);
  assert.match(nodes['watch-proactive-hint'].textContent, /已开启/);
});
