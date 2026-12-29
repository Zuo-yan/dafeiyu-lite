/* 分区只切换可见性，保留未提交表单、焦点目标和对话阅读位置。 */
const workspaceSections = (() => {
  function select(root, key, refresh = true) {
    if (!root?.querySelector('.section-tabs')) return;
    root.dataset.section = key;
    root.querySelectorAll('[data-section]').forEach(button => {
      button.setAttribute('aria-pressed', String(button.dataset.section === key));
    });
    root.querySelectorAll('[data-panel]').forEach(panel => {
      panel.hidden = !panel.dataset.panel.split(' ').includes(key);
    });
    if (refresh && root.id === 'tab-memories') loadScopeData();
  }

  function reveal(target) {
    const panel = target?.closest('[data-panel]');
    if (panel?.hidden) select(panel.closest('.tab-panel'), panel.dataset.panel.split(' ')[0]);
  }

  function bind() {
    for (const bar of document.querySelectorAll('.section-tabs')) {
      const root = bar.closest('.tab-panel');
      select(root, bar.firstElementChild.dataset.section, false);
      bar.addEventListener('click', e => {
        const button = e.target.closest('button[data-section]');
        if (button && root.dataset.section !== button.dataset.section) select(root, button.dataset.section);
      });
    }
  }
  return {bind, reveal};
})();

const conversationReader = (() => {
  let scope = '', query = '', media = 'all', loaded = false;
  const expanded = () => $('history-modal').classList.contains('open');

  function expand(on) {
    if (expanded() === on) return;
    const modal = $('history-modal');
    const box = $('turn-list');
    const offset = box.scrollHeight - box.scrollTop - box.clientHeight;
    modal.inert = !on;
    modal.setAttribute('aria-hidden', String(!on));
    modal.classList.toggle('open', on);
    $(on ? 'reader-fullscreen' : 'reader-slot').append($('turn-reader'));
    $('btn-open-history').hidden = on;
    $('hist-scope-badge').textContent = scope.startsWith('private:') ? '私聊' : '群聊';
    box.scrollTop = box.scrollHeight - box.clientHeight - offset;
    $(on ? 'hist-search' : 'btn-open-history').focus({preventScroll: true});
  }

  function syncScope() {
    if (scope === state.selectedScope) return;
    expand(false);
    scope = state.selectedScope;
    ++state.historyRequestId;
    state.historyLoading = loaded = false;
    state.historyItems = [];
    state.historyBeforeId = null;
    state.historyHasMore = false;
    query = $('hist-search').value = '';
    media = $('chat-media').value = 'all';
    $('chat-reset').hidden = $('btn-hist-more').hidden = true;
    $('turn-list').replaceChildren();
    $('hist-foot-info').textContent = '';
  }

  async function read({more = false, refresh = false} = {}) {
    syncScope();
    if (!scope || (more && (!state.historyHasMore || state.historyLoading))) return;
    const box = $('turn-list');
    if (!refresh && !more && loaded) {
      box.scrollTop = Number(box.dataset.offset || 0);
      return;
    }
    const id = ++state.historyRequestId;
    const current = () => state.historyRequestId === id && state.selectedScope === scope;
    const info = $('hist-foot-info');
    const earlier = $('btn-hist-more');
    const params = new URLSearchParams({scope, q: query, media, limit:'50'});
    if (more) params.set('before_id', String(state.historyBeforeId));
    else {
      loaded = false;
      state.historyItems = [];
      box.replaceChildren();
      earlier.hidden = true;
    }
    state.historyLoading = earlier.disabled = true;
    info.textContent = '正在读取…';
    $('chat-reset').hidden = !(query || media !== 'all');
    try {
      const data = await api('/api/turns/history?' + params);
      if (!current()) return;
      const height = box.scrollHeight;
      const top = box.scrollTop;
      state.historyItems.push(...(data.items || []));
      state.historyBeforeId = data.next_before_id;
      state.historyHasMore = !!(data.has_more && data.next_before_id);
      earlier.hidden = !state.historyHasMore;
      box.innerHTML = state.historyItems.length
        ? renderTurnListHtml([...state.historyItems].reverse(), {scopeKey:scope})
        : '<div class="empty-state">没有匹配的记录</div>';
      info.textContent = '已显示 ' + state.historyItems.length + ' / ' + data.filtered_count +
        ' 条 · 共 ' + data.total_count + ' 条';
      box.dataset.offset = String(more ? top + box.scrollHeight - height : 1e8);
      box.scrollTop = Number(box.dataset.offset);
      loaded = true;
    } catch {
      if (current()) info.textContent = '读取失败，请重试';
    } finally {
      if (current()) state.historyLoading = earlier.disabled = false;
    }
  }

  function search(reset = false) {
    if (reset) {
      $('hist-search').value = '';
      $('chat-media').value = 'all';
    }
    query = $('hist-search').value.trim();
    media = $('chat-media').value;
    return read({refresh:true});
  }

  function bind() {
    $('turn-list').addEventListener('scroll', e => {
      if (loaded && e.target.clientHeight) e.target.dataset.offset = String(e.target.scrollTop);
    });
    $('chat-find').addEventListener('submit', e => { e.preventDefault(); search(); });
    $('chat-media').addEventListener('change', () => search());
    $('hist-search').addEventListener('search', () => { if (!$('hist-search').value && query) search(); });
    $('chat-reset').addEventListener('click', () => search(true));
    $('chat-latest').addEventListener('click', () => search(true));
    $('btn-hist-more').addEventListener('click', () => read({more:true}));
    $('btn-open-history').addEventListener('click', () => expand(true));
    $('btn-close-history').addEventListener('click', () => expand(false));
    $('history-modal').addEventListener('click', e => { if (e.target === e.currentTarget) expand(false); });
  }
  return {bind, read, syncScope, reset: () => search(true), close: () => expand(false)};
})();
