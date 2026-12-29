/* 递归自我改进控制台（有限自我改进 · 24h 人话提案 · 逐条同意测试上线与一键回滚）。 */
window.FishRsiLab = (() => {
  let snapshot = null;
  let pollTimer = null;
  let reqSeq = 0;
  let polling = false;
  let generationIds = null;
  let saving = false;
  let formDirty = false;
  let lastProposalSig = '';
  let focusedReading = false;
  let modeNoticeOpen = false;
  let busyProposalId = '';
  let proposalFilter = 'pending';
  let bound = false;
  const openCandidateDiffs = new Map();
  const openProposalDiffs = new Map();

  const STATUS_META = {
    pending_review: ['待你确认', 'badge gemini'],
    testing: ['沙箱测试中', 'badge warn'],
    test_failed: ['测试未通过', 'badge err'],
    deployed: ['已应用', 'badge ok'],
    dismissed: ['已忽略', 'badge'],
    rolled_back: ['已回滚', 'badge warn'],
    recovery_failed: ['恢复待核实', 'badge err'],
  };

  const TYPE_BADGE_CLS = {
    bugfix: 'badge err',
    feature: 'badge gemini',
    improvement: 'badge ok',
  };

  function el(tag, cls, text) {
    const node = document.createElement(tag);
    if (cls) node.className = cls;
    if (text !== undefined && text !== null) node.textContent = String(text);
    return node;
  }

  function fmtTs(ts) {
    if (!ts || !Number.isFinite(Number(ts))) return '尚未运行';
    const d = new Date(Number(ts) * 1000);
    if (Number.isNaN(d.getTime())) return '尚未运行';
    const p = n => String(n).padStart(2, '0');
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}`;
  }

  function stopPoll() {
    if (pollTimer) {
      clearInterval(pollTimer);
      pollTimer = null;
    }
  }

  function ensurePoll() {
    if (pollTimer) return;
    pollTimer = setInterval(() => {
      if (document.hidden) return;
      if (state.activeTab !== 'rsi') {
        stopPoll();
        return;
      }
      if (polling) return;
      polling = true;
      load(true).finally(() => { polling = false; });
    }, 3000);
  }

  function updateNavBadge(data) {
    const badge = $('nav-rsi-badge');
    if (!badge || !data) return;
    if (data.running) {
      badge.textContent = '运行中';
      return;
    }
    const pending = data.limited_cycle?.pending_count ?? 0;
    if (pending > 0) {
      badge.textContent = `待审 ${pending}`;
      return;
    }
    badge.textContent = data.settings?.enabled ? '有限' : '已停';
  }

  function renderModeCards(data) {
    const box = $('rsi-mode-cards');
    if (!box) return;
    box.replaceChildren();
    const activeMode = data.settings?.mode || 'limited';
    for (const m of data.modes || []) {
      const card = el('div', 'rsi-mode-card' + (m.id === activeMode ? ' is-active' : '') + (m.available ? '' : ' is-locked'));
      const head = el('div', 'row-between rsi-mode-head');
      head.append(
        el('strong', 'rsi-mode-title', m.name),
        el('span', m.available ? 'badge ok' : 'badge', m.badge)
      );
      card.append(head, el('p', 'rsi-mode-desc', m.desc));
      box.append(card);
    }
  }

  function syncForm(data, force = false) {
    const s = data.settings || {};
    const enabledEl = $('rsi-enabled');
    if (enabledEl) {
      enabledEl.disabled = !!data.running || !!busyProposalId;
      enabledEl.checked = !!s.enabled;
    }
    const fields = $('rsi-fields');
    if (fields) fields.disabled = !!data.running || !!busyProposalId;

    const formEl = $('rsi-form');
    const editingForm = !force && (formDirty || (formEl && document.activeElement && formEl.contains(document.activeElement)));
    if (!editingForm) {
      if ($('rsi-interval-hours')) $('rsi-interval-hours').value = String(s.interval_hours ?? 24);

      const policySel = $('rsi-policy');
      if (policySel) {
        policySel.replaceChildren();
        for (const p of data.policies || []) {
          const opt = document.createElement('option');
          opt.value = p.policy_id;
          opt.textContent = `${p.name} (${p.policy_id})`;
          policySel.append(opt);
        }
        policySel.value = s.meta_policy_id || 'm1_structured_surgical';
      }

      const modelList = $('rsi-model-datalist');
      if (modelList) {
        modelList.replaceChildren();
        for (const m of data.available_models || []) {
          const opt = document.createElement('option');
          opt.value = m;
          modelList.append(opt);
        }
      }

      if ($('rsi-model')) {
        $('rsi-model').value = s.model_id || '';
        $('rsi-model').placeholder = `留空自动使用最强模型（当前：${data.resolved_model || 'gemini-4-neon-high'}）`;
      }
      if ($('rsi-suite')) $('rsi-suite').value = s.default_suite || 'hard';
      if ($('rsi-max-rounds')) $('rsi-max-rounds').value = String(s.max_rounds ?? 2);
      if ($('rsi-llm-timeout')) $('rsi-llm-timeout').value = String(s.llm_timeout_sec ?? 180);
      if ($('rsi-test-timeout')) $('rsi-test-timeout').value = String(s.test_timeout_sec ?? 90);
      if ($('rsi-collect-chat')) $('rsi-collect-chat').checked = s.collect_from_chat !== false;
      if ($('rsi-save-branch')) $('rsi-save-branch').checked = !!s.save_local_branch;
    }

    const ticketSel = $('rsi-ticket-select');
    if (ticketSel && document.activeElement !== ticketSel) {
      const prev = ticketSel.value;
      ticketSel.replaceChildren();
      const tickets = data.tickets || [];
      if (!tickets.length) {
        const opt = document.createElement('option');
        opt.value = '';
        opt.textContent = '暂无可用任务单';
        ticketSel.append(opt);
      } else {
        for (const t of tickets) {
          const opt = document.createElement('option');
          opt.value = t.ticket_id;
          const tag = t.has_benchmark ? `性能 ≥${Number(t.min_speedup_ratio || 1).toFixed(2)}x` : t.category;
          opt.textContent = `[${t.simulation ? "模拟故障" : tag}] ${t.ticket_id} · ${t.title}`;
          ticketSel.append(opt);
        }
        if (prev && tickets.some(t => t.ticket_id === prev)) {
          ticketSel.value = prev;
        }
      }
    }
  }

  function renderStatusPanel(data) {
    const cycle = data.limited_cycle || {};
    const summaryEl = $('rsi-summary');
    if (summaryEl) {
      const ledger = data.ledger || {};
      const active = ledger.error ? '激活账本异常' :
        '近 24 小时上线 ' + (ledger.activations_24h ?? '—') + ' / ' + (ledger.activation_limit ?? '—');
      summaryEl.textContent = (data.settings?.enabled ? '每 ' + (cycle.interval_hours || 24) + ' 小时生成提案' : '已暂停') + ' · ' + active;
      summaryEl.title = [data.resolved_model, data.git_branch, data.git_head].filter(Boolean).join(' · ');
    }

    const panel = $('rsi-status-panel');
    if (!panel) return;
    panel.replaceChildren();

    const restart = data.restart || {};
    const checking = ['restarting', 'recovering'].includes(restart.state);
    const problem = data.ledger?.error || data.last_error || cycle.last_cycle_error;
    const stageBar = el('div', 'updater-stage-bar');
    stageBar.classList.toggle('is-running', !!data.running);
    stageBar.classList.toggle('is-error', !!problem && !data.running);
    if (checking) {
      stageBar.textContent = restart.message;
    } else if (data.running) {
      stageBar.textContent = data.active_task?.label || '任务正在运行…';
    } else if (problem) {
      stageBar.textContent = problem;
    } else if (!data.settings?.enabled) {
      stageBar.textContent = '已暂停提案生成、聊天收集和上线。仍可检查备份并撤回已应用的提案。';
    } else if (cycle.last_cycle_at) {
      stageBar.textContent = `最近巡检 ${fmtTs(cycle.last_cycle_at)}，生成 ${cycle.last_cycle_generated || 0} 条方案。`;
    } else {
      stageBar.textContent = '可手动生成方案，也可以等待首次自动巡检。';
    }
    if (!data.running && cycle.next_cycle_at && restart.state !== 'recovery_failed') {
      stageBar.textContent += ` 计划巡检时间 ${fmtTs(cycle.next_cycle_at)}`;
    }
    panel.append(stageBar);
    if (!checking && restart.message) {
      panel.append(el('p', restart.state === 'recovery_failed' ? 'updater-error-box' : 'muted', restart.message));
    }

    const grid = el('div', 'updater-status-grid');
    const pendingCnt = cycle.pending_count ?? 0;
    const staleCnt = cycle.stale_count ?? 0;
    const deployedCnt = cycle.deployed_count ?? 0;
    const fbPendingCnt = cycle.pending_feedback_count ?? 0;

    const kpis = [
      ['待处理建议/问题', `${fbPendingCnt} 条`],
      ['待你确认方案', staleCnt > 0 ? `${pendingCnt} 条（${staleCnt} 条过时）` : `${pendingCnt} 条`],
      ['已应用', `${deployedCnt} 条`],
      ['近 24 小时激活', data.ledger?.error ? '读取失败' : `${data.ledger?.activations_24h ?? 0} / ${data.ledger?.activation_limit ?? '—'}`],
      ['当前推理模型', data.resolved_model || 'gemini-4-neon-high'],
    ];
    for (const [label, value] of kpis) {
      const cell = el('div', 'updater-kv');
      cell.append(el('span', '', label), el('strong', 'tabular', value));
      grid.append(cell);
    }
    panel.append(grid);

    const btnPropose = $('btn-rsi-propose');
    const btnScan = $('btn-rsi-scan');
    const btnRun = $('btn-rsi-run');
    const disabledAll = !!data.running || !!busyProposalId;
    if (btnPropose) btnPropose.disabled = disabledAll || !data.settings?.enabled || restart.state === 'recovery_failed';
    if (btnScan) btnScan.disabled = disabledAll;
    if (btnRun) btnRun.disabled = disabledAll || !data.settings?.enabled || !(data.tickets || []).length || restart.state === 'recovery_failed';

    const guardList = $('rsi-protected-chips');
    if (guardList) {
      guardList.replaceChildren();
      for (const p of data.protected_paths || []) {
        guardList.append(el('span', 'badge', p));
      }
    }
  }

  let selection = '', pane = 0, section = 'review', listOnly = false;
  const pages = ['提案', '建议箱', '活动记录', '实验室', '设置'];
  const keys = ['review', 'feedback', 'history', 'lab', 'settings'];
  function button(text, fn, cls = 'btn btn-ghost btn-sm') {
    const node = el('button', cls, text);
    node.type = 'button';
    node.addEventListener('click', fn);
    return node;
  }

  function switchPage(key) {
    section = key;
    if (key !== 'review') focusedReading = false;
    document.querySelectorAll('#tab-rsi [data-pane]').forEach(node => {
      node.hidden = !node.dataset.pane.split(' ').includes(key);
    });
    $('review-nav').querySelectorAll('button').forEach((node, i) =>
      node.setAttribute('aria-pressed', String(keys[i] === key)));
    lastProposalSig = '';
    if (snapshot) renderProposals(snapshot, true);
  }

  function makeSvgIcon(pathD, size = 16) {
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', '0 0 24 24');
    svg.setAttribute('width', String(size));
    svg.setAttribute('height', String(size));
    svg.setAttribute('fill', 'none');
    svg.setAttribute('stroke', 'currentColor');
    svg.setAttribute('stroke-width', '2');
    svg.setAttribute('stroke-linecap', 'round');
    svg.setAttribute('stroke-linejoin', 'round');
    svg.setAttribute('aria-hidden', 'true');
    const path = document.createElementNS(ns, 'path');
    path.setAttribute('d', pathD);
    svg.append(path);
    return svg;
  }

  function makeFocusIcon() {
    return makeSvgIcon(focusedReading
      ? 'M9 4v5H4M15 4v5h5M9 20v-5H4M15 20v-5h5'
      : 'M4 9V4h5M20 9V4h-5M4 15v5h5M20 15v5h-5', 18);
  }

  function renderModeSwitch(data) {
    const box = $('rsi-mode-switch');
    const notice = $('rsi-mode-notice');
    if (!box) return;
    const activeMode = data?.settings?.mode || 'limited';
    const modes = data?.modes?.length ? data.modes : [
      { id: 'limited', name: '有限自我改进', available: true, badge: '每 24 小时', desc: '定期生成改进方案，逐条同意后先隔离验证回归测试，再备份并应用。' },
      { id: 'full', name: '完全递归自我改进', available: false, badge: '即将开放', desc: '跨模块自主规划、元策略自演化与全自动验证晋级，待有限自我改进长期稳定后再开放。' },
    ];
    box.replaceChildren();
    for (const m of modes) {
      const isSelected = m.id === activeMode;
      const isFull = m.id === 'full';
      const btn = el('button', 'mode-seg-btn' + (isSelected ? ' is-selected' : '') + (m.available ? '' : ' is-locked'));
      btn.type = 'button';
      btn.dataset.rsiMode = m.id;
      btn.setAttribute('aria-pressed', String(isSelected));
      if (isSelected) {
        btn.append(makeSvgIcon('M20 6L9 17l-5-5', 15));
      } else if (!m.available) {
        btn.append(makeSvgIcon('M7 11V8a5 5 0 0 1 10 0v3M6 11h12a2 2 0 0 1 2 2v6a2 2 0 0 1-2 2H6a2 2 0 0 1-2-2v-6a2 2 0 0 1 2-2Z', 14));
      }
      btn.append(el('span', 'mode-seg-label', isFull ? '完全递归' : '有限自我改进'));
      if (!m.available) {
        btn.append(el('span', 'mode-seg-tag', m.badge || '即将开放'));
      }
      btn.addEventListener('click', () => {
        if (!m.available) {
          modeNoticeOpen = !modeNoticeOpen;
          renderModeSwitch(snapshot || data);
          return;
        }
        modeNoticeOpen = false;
        if (activeMode !== m.id) {
          saveSettings({ mode: m.id }, `已切换至「${m.name}」`);
        } else {
          renderModeSwitch(snapshot || data);
        }
      });
      box.append(btn);
    }

    if (notice) {
      notice.replaceChildren();
      notice.hidden = !modeNoticeOpen;
      if (modeNoticeOpen) {
        const fullMeta = modes.find(m => m.id === 'full');
        const copy = el('div', 'rsi-mode-notice-copy');
        copy.append(
          el('strong', '', '「完全递归自我改进」暂未开放'),
          el('p', '', fullMeta?.desc || '跨模块自主规划、元策略自演化与全自动验证晋级，待有限自我改进长期稳定后再开放。当前所有改进均在「有限自我改进」下由你逐条确认。')
        );
        const acts = el('div', 'rsi-mode-notice-actions');
        acts.append(
          button('查看策略与设置', () => { modeNoticeOpen = false; switchPage('settings'); renderModeSwitch(snapshot || data); }, 'btn btn-secondary btn-sm'),
          button('知道了', () => { modeNoticeOpen = false; renderModeSwitch(snapshot || data); }, 'btn btn-ghost btn-sm')
        );
        notice.append(copy, acts);
      }
    }
  }

  function renderLiveBanner(data) {
    const banner = $('rsi-live-banner');
    if (!banner || !data) return;
    const restart = data.restart || {};
    const cycle = data.limited_cycle || {};
    const checking = ['restarting', 'recovering'].includes(restart.state);
    const problem = data.ledger?.error || data.last_error || cycle.last_cycle_error;
    const visible = !!(data.running || checking || problem || restart.state === 'recovery_failed');
    banner.hidden = !visible;
    banner.replaceChildren();
    if (!visible) return;
    banner.className = 'rsi-live-banner' + (data.running || checking ? ' is-running' : ' is-error');
    const left = el('div', 'rsi-live-banner-main');
    if (data.running || checking) {
      left.append(el('span', 'rsi-live-dot'));
      left.append(el('span', '', checking ? restart.message : (data.active_task?.label || '正在执行自我改进任务…')));
    } else {
      left.append(el('strong', '', restart.state === 'recovery_failed' ? '重启恢复待核实：' : '最近任务提示：'));
      left.append(el('span', '', restart.state === 'recovery_failed' ? restart.message : problem));
    }
    banner.append(left);
    if (section !== 'history') {
      banner.append(button('查看活动记录', () => switchPage('history'), 'btn btn-ghost btn-sm'));
    }
  }

  function updateNavDots(data) {
    const nav = $('review-nav');
    if (!nav || !data) return;
    const btns = nav.querySelectorAll('button');
    const pendingProposals = data.limited_cycle?.pending_count ?? 0;
    const pendingFeedback = data.limited_cycle?.pending_feedback_count ?? 0;
    if (btns[0]) btns[0].classList.toggle('has-dot', pendingProposals > 0);
    if (btns[1]) btns[1].classList.toggle('has-dot', pendingFeedback > 0);
  }

  function renderDiffPre(text) {
    const pre = el('pre', 'rsi-diff-pre review-diff');
    const raw = text || '(无 Diff 文本)';
    for (const line of raw.split('\n')) {
      let cls = 'diff-line';
      if (line.startsWith('+++') || line.startsWith('---') || line.startsWith('@@')) cls += ' is-hunk';
      else if (line.startsWith('+')) cls += ' is-ins';
      else if (line.startsWith('-')) cls += ' is-del';
      pre.append(el('span', cls, line || ' '));
    }
    return pre;
  }

  function setupWorkbench() {
    const root = $('tab-rsi');
    const topbar = el('div', 'review-topbar');
    const nav = el('div', 'review-tabs');
    nav.id = 'review-nav';
    nav.setAttribute('role', 'group');
    nav.setAttribute('aria-label', '自我改进导航');
    pages.forEach((title,i) => nav.append(button(title, () => {
      listOnly = i === 0;
      switchPage(keys[i]);
    })));
    const modeSwitch = el('div', 'rsi-mode-switch');
    modeSwitch.id = 'rsi-mode-switch';
    modeSwitch.setAttribute('role', 'group');
    modeSwitch.setAttribute('aria-label', '切换自我改进模式');
    topbar.append(nav, modeSwitch);

    const modeNotice = el('div', 'rsi-mode-notice');
    modeNotice.id = 'rsi-mode-notice';
    modeNotice.hidden = true;
    modeNotice.setAttribute('role', 'status');

    const liveBanner = el('div', 'rsi-live-banner');
    liveBanner.id = 'rsi-live-banner';
    liveBanner.hidden = true;
    liveBanner.setAttribute('aria-live', 'polite');

    root.prepend(topbar, modeNotice, liveBanner);
    const settings = $('rsi-form').closest('details');
    settings.open = true;
    settings.dataset.pane = 'settings';
    $('rsi-mode-cards').dataset.pane = 'settings';
    $('rsi-status-panel').dataset.pane = 'history';
    $('rsi-advanced-title').closest('section').dataset.pane = 'lab';
    root.querySelector('.rsi-proposals-col').dataset.pane = 'review history';
    root.querySelector('.rsi-feedback-col').dataset.pane = 'feedback';
    root.querySelector('.rsi-workbench').dataset.pane = 'review history feedback';
    renderModeSwitch(null);
    switchPage('review');
  }

  function reportPanel(p) {
    const panel = el('div', 'review-report');
    for (const check of p.test_checks || []) {
      const row = el('div', 'review-check');
      row.append(el('strong', '', check.name), el('span', check.ok ? 'review-ok' : 'review-fail', check.ok ? '✓ 通过' : '× 未通过'));
      panel.append(row);
      if (check.detail) panel.append(el('small', '', check.detail));
      if (check.comparison?.headline) {
        const cmpBox = el('div', 'review-compare-note' + (check.comparison.kind === 'passed' ? ' is-ok' : ' is-fail'));
        cmpBox.append(el('strong', '', check.comparison.headline), el('p', '', check.comparison.guidance || ''));
        panel.append(cmpBox);
      }
      for (const [key, label] of [['baseline','原版'],['candidate','提案版']]) {
        for (const run of check[key] || []) {
          if (run.status === 'not_run') {
            panel.append(el('p', 'muted', label + ' · ' + run.module + ' · 未运行 · ' + (run.reason || '前序终止或总时限已到')));
            continue;
          }
          const total = run.total == null ? '无完整统计' : '执行 ' + run.total + ' 项';
          const rcText = run.returncode == null ? '未执行' : '退出码 ' + run.returncode;
          panel.append(el('p', '', label + ' · ' + run.module + ' · ' + run.reason + ' · ' + total + ' · ' + run.duration_ms + ' ms · ' + rcText));
          const detail = [...(run.cases || []), ...(run.exceptions || [])].join(' · ');
          if (detail) panel.append(el('code', 'review-fail', detail));
        }
      }
    }
    if (!panel.childElementCount) panel.append(el('p', '', p.test_summary || '尚无检查结果'));
    return panel;
  }

  function renderProposals(data, force = false) {
    const box = $('rsi-proposals-list');
    if (!box) return;
    const all = data.proposals || [];
    const filtered = all.filter(p => {
      if (section === 'history') return true;
      if (proposalFilter === 'pending') return APPROVAL.has(p.status) || ['testing','recovery_failed'].includes(p.status);
      if (proposalFilter === 'deployed') return ['deployed','rolled_back','dismissed'].includes(p.status);
      return true;
    });
    const sig = JSON.stringify({
      section, proposalFilter, selection, pane, listOnly, focusedReading,
      running: !!data.running, busyProposalId, enabled: !!data.settings?.enabled,
      ledgerError: !!data.ledger?.error, recovering: all.some(x => x.status === 'recovery_failed'),
      restart: data.restart?.state || '',
      diffLoaded: openProposalDiffs.has(selection) ? openProposalDiffs.get(selection)?.length : -1,
      items: filtered.map(x => [x.proposal_id, x.status, x.updated_at, x.stale, x.verification?.id || '', !!x.verification_expired, (x.test_checks || []).length]),
    });
    if (!force && sig === lastProposalSig) return;
    lastProposalSig = sig;

    $('rsi-proposal-filters').hidden = section === 'history';
    for (const b of $('rsi-proposal-filters').querySelectorAll('button')) {
      b.classList.toggle('active', b.dataset.rsiFilter === proposalFilter);
    }
    box.replaceChildren();
    box.classList.toggle('is-focused', focusedReading && section === 'review');
    if (!filtered.length) {
      box.classList.remove('is-focused');
      const empty = el('div', 'empty-state rsi-empty-card');
      const fbPending = data.limited_cycle?.pending_feedback_count ?? 0;
      const enabled = !!data.settings?.enabled;
      const msg = !enabled
        ? '自我改进当前已暂停，开启顶部开关后即可生成改进提案。'
        : fbPending > 0 && proposalFilter === 'pending'
        ? `当前没有待审提案，但建议箱已有 ${fbPending} 条待处理建议。`
        : '当前筛选下没有匹配的提案。';
      empty.append(el('p', '', msg));
      const acts = el('div', 'rsi-empty-actions');
      if (enabled && !data.running && proposalFilter === 'pending') {
        acts.append(button(fbPending > 0 ? `按 ${fbPending} 条建议生成提案` : '立即生成提案', () => generateProposalsNow(), 'btn btn-primary btn-sm'));
      }
      if (proposalFilter !== 'all' && all.length > 0) {
        acts.append(button(`查看全部提案（${all.length}）`, () => { proposalFilter = 'all'; renderProposals(data, true); }, 'btn btn-secondary btn-sm'));
      }
      acts.append(button('前往建议箱', () => switchPage('feedback'), 'btn btn-ghost btn-sm'));
      empty.append(acts);
      box.append(empty);
      return;
    }
    if (section === 'history') {
      box.classList.remove('is-focused');
      for (const p of [...filtered].sort((a,b)=>b.updated_at-a.updated_at)) {
        box.append(button(fmtTs(p.updated_at)+' · '+stateLabel(p)+' · '+p.plain_title,()=>{
          proposalFilter='all';selection=p.proposal_id;pane=3;listOnly=false;switchPage('review');
        },'review-event'));
      }
      return;
    }
    const p = filtered.find(x=>x.proposal_id===selection) || filtered[0];
    if (selection !== p.proposal_id) pane = 0;
    selection = p.proposal_id;
    box.classList.toggle('list-only',listOnly);
    const queue = el('div','review-queue');
    for (const item of filtered) {
      const row = button('',()=>{
        selection=item.proposal_id;pane=0;listOnly=false;renderProposals(data, true);
      },'review-row');
      row.setAttribute('aria-pressed',String(p===item));
      const stateCls = (item.status === 'test_failed' || item.stale || item.status === 'recovery_failed')
        ? 'q-state is-fail' : (item.status === 'deployed' || (item.verification?.id && !item.verification_expired))
        ? 'q-state is-ok' : 'q-state';
      const topRow = el('span', 'review-row-top');
      topRow.append(el('small', stateCls, stateLabel(item)), el('small', 'tabular', fmtTs(item.created_at)));
      row.append(topRow, el('strong','',item.plain_title),
                 el('small','',(item.target_files || []).map(f=>f.split('/').pop()).join(', ')));
      queue.append(row);
    }
    const card=el('article','rsi-proposal-card review-detail');
    const idBar = el('div', 'row-between review-identity');
    idBar.append(el('div','review-meta',[p.change_type_label,p.risk_label,p.model_id,fmtTs(p.created_at)].filter(Boolean).join(' · ')));
    const focusBtn = el('button', 'btn btn-ghost review-focus-btn');
    focusBtn.type = 'button';
    focusBtn.setAttribute('aria-label', focusedReading ? '退出专注阅读' : '切换专注阅读');
    focusBtn.title = focusedReading ? '退出专注阅读' : '切换专注阅读';
    focusBtn.setAttribute('aria-pressed', String(focusedReading));
    focusBtn.append(makeFocusIcon());
    focusBtn.addEventListener('click', () => {
      focusedReading = !focusedReading;
      renderProposals(data, true);
    });
    idBar.append(focusBtn);
    card.append(button('← 返回提案列表',()=>{listOnly=true;renderProposals(data, true);},'btn btn-ghost review-back'),
      idBar,
      el('h3','',p.plain_title),el('div','review-meta',(p.target_files||[]).join(', ')+' · '+p.diff_lines+' 行变更'));
    const busy=!!busyProposalId||data.running;
    const active=busyProposalId===selection||data.active_task?.proposal_id===selection;
    const blocked=!data.settings?.enabled||data.restart?.state==='recovery_failed'||data.ledger?.error||all.some(x=>x.status==='recovery_failed');
    const failed=p.status==='test_failed';
    const expired=!!p.verification_expired;
    const valid=!!p.verification?.id && !expired && !p.stale && p.status==='pending_review';
    const alertCls = 'review-notice'
      + (failed||p.stale||p.status==='recovery_failed'||expired ? ' warning' : (valid||p.status==='deployed' ? ' positive' : ''));
    const stepper = el('div', 'review-stepper');
    const step2Cls = p.status === 'deployed' || valid ? 'is-done' : (failed || p.stale || expired ? 'is-fail' : 'is-active');
    const step3Cls = p.status === 'deployed' ? 'is-done' : (valid ? 'is-active' : '');
    for (const [num, label, stCls] of [
      ['1', '审阅改动', 'is-done'],
      ['2', '隔离测试', step2Cls],
      ['3', '应用上线', step3Cls],
    ]) {
      const item = el('span', 'review-step ' + stCls);
      item.append(el('i', 'review-step-dot', stCls === 'is-done' ? '✓' : num), el('span', '', label));
      stepper.append(item);
    }
    const alert=el('div', alertCls);
    const copy=el('div','');
    const last=p.test_checks?.find(c=>!c.ok);
    const legacy=failed&&last?.name==='回归测试'&&!last?.candidate;
    const explain=expired
      ? '上次对照测试已超过有效期，请重新运行仅测试后再确认上线。'
      : (legacy ? '旧记录没有保存具体用例和退出原因，请仅重试测试。' : p.test_summary);
    copy.append(el('strong','',active?'正在处理…':stateLabel(p)),el('p','',p.stale?p.stale_reason:explain||'在隔离副本中对照测试。通过后仍需单独确认上线。'));
    if (failed && !p.stale) {
      const run = last?.candidate?.find(x => !x.ok && x.status !== 'not_run');
      if (run) copy.append(el('p', '', [run.reason, ...(run.cases || []).slice(0, 1)].filter(Boolean).join(' · ')));
    }
    if (last?.detail) copy.append(el('code','',last.detail));
    if (p.base_hash_status==='missing') copy.append(el('p','','缺少历史基线哈希，需重新核实。'));
    if (blocked && APPROVAL.has(p.status)) copy.append(el('p','','请检查启用开关、账本与恢复状态。'));
    alert.append(copy);
    const actions=el('div','review-actions');
    function action(label,fn,primary=false,disabled=false) {
      const b=button(label,fn,primary?'btn btn-primary':'btn btn-ghost btn-sm');
      b.disabled=!!(busy||disabled);
      (primary?alert:actions).append(b);
    }
    if (APPROVAL.has(p.status)) {
      if (!p.stale) {
        action(valid?'重新测试':failed?'仅重试测试':'仅运行测试',()=>changeProposal(p,false,true),!valid,blocked);
        if (valid) action('确认上线',()=>changeProposal(p,false),true,blocked);
      }
      if (p.can_regenerate) action('重新生成',()=>regenerateProposal(p),!!p.stale,blocked);
      action('忽略提案',()=>dismissProposal(p.proposal_id));
    } else if (p.status==='deployed'&&p.can_rollback) {
      action('撤回并回滚',()=>changeProposal(p,true),true);
    }
    const tabs=el('div','review-tabs');
    const body=el('div','review-body');
    const checkList = p.test_checks || [];
    const passedChecks = checkList.filter(c => c.ok).length;
    const checkBadge = checkList.length ? ` ${passedChecks}/${checkList.length}` : '';
    ['改动说明','验证详情' + checkBadge,'查看代码改动','操作记录'].forEach((name,i)=>{
      const b=button(name,()=>{
        pane=i;
        renderProposals(data, true);
        if (i===2&&!openProposalDiffs.has(p.proposal_id)) toggleProposalDiff(p);
      });
      b.setAttribute('aria-pressed',String(i===pane));tabs.append(b);
    });
    if (pane===0) {
      for (const [k,v] of [['改了什么',p.plain_what],['为什么',p.plain_why],['上线影响',p.plain_impact]]) {
        const line=el('div','rsi-plain-line');
        line.append(el('span','rsi-plain-key',k),el('span','rsi-plain-val',v||'暂无说明'));body.append(line);
      }
      for (const quote of p.feedback_quotes||[]) body.append(el('p','review-meta','关联建议 · '+quote));
    } else if (pane===1) body.append(reportPanel(p));
    else if (pane===2) {
      if (openProposalDiffs.has(selection)) {
        body.append(renderDiffPre(openProposalDiffs.get(selection)));
      } else {
        body.append(el('div', 'empty-state', '正在读取代码改动…'));
      }
    } else {
      body.append(el('p','',fmtTs(p.created_at)+' · 生成提案'));
      for (const event of p.review_history || []) {
        const label = event.status === 'pending_review' ? '对照测试通过' :
          event.status === 'recovery_failed' ? '恢复待核实' : '验证或应用未通过';
        body.append(el('p','',[fmtTs(event.at),label,event.stage].filter(Boolean).join(' · ')));
      }
      for (const [label,at] of [['写入源码',p.deployed_at],['撤回',p.rolled_back_at],['最后状态更新',p.updated_at]]) {
        if (at) body.append(el('p','',fmtTs(at)+' · '+label));
      }
      if (p.test_summary) body.append(el('p','muted','当前验证摘要：'+p.test_summary));
    }
    card.append(stepper,alert,tabs,body,actions);
    box.append(queue,card);
  }

  const APPROVAL = new Set(['pending_review','test_failed']);
  function stateLabel(p) {
    if (p.status==='pending_review' || p.status==='test_failed') {
      if (p.stale) return '补丁已过时';
      if (p.verification_expired) return '验证已过期';
      if (p.verification?.id) return '测试通过，等待确认';
      if (p.status==='pending_review') return '待测试';
    }
    return STATUS_META[p.status]?.[0] || p.status;
  }

  function renderCandidates(data) {
    const box = $('rsi-candidates-list');
    if (!box) return;
    box.replaceChildren();
    const items = data.candidates || [];
    if (!items.length) {
      box.append(el('div', 'empty-state', '暂无已落盘的高级基准候选补丁。'));
      return;
    }

    for (const c of items) {
      const card = el('article', 'rsi-item-card');
      const head = el('div', 'row-between rsi-item-head');
      const titleWrap = el('div', 'rsi-item-title-wrap');
      titleWrap.append(
        el('span', c.simulation ? 'badge warn' : 'badge ok', c.simulation ? '模拟故障 · 仅供复查' : '已通过任务验证'),
        el('strong', '', `${c.ticket_id} · ${c.ticket_title || c.candidate_id}`)
      );

      const actions = el('div', 'rsi-item-actions');
      const diffBtn = el('button', 'btn btn-secondary btn-sm', openCandidateDiffs.has(c.candidate_id) ? '收起 Diff' : '查看 Diff');
      diffBtn.type = 'button';
      diffBtn.addEventListener('click', () => toggleCandidateDiff(c.candidate_id));

      const delBtn = el('button', 'btn btn-ghost btn-sm', '清理');
      delBtn.type = 'button';
      delBtn.disabled = !!data.running || !!busyProposalId;
      delBtn.addEventListener('click', () => removeCandidate(c.candidate_id));
      actions.append(diffBtn, delBtn);
      head.append(titleWrap, actions);
      card.append(head);

      const meta = el('div', 'rsi-item-meta tabular');
      const parts = [
        `模型 ${c.model_id || '-'}`,
        `策略 ${c.meta_policy_id || '-'}`,
        `第 ${c.round_index} 轮`,
        `Diff ${c.diff_lines} 行`,
        `文件 ${(c.changed_files || []).join(', ') || '-'}`,
        `时间 ${fmtTs(c.created_at)}`,
      ];
      if (c.benchmark && c.benchmark.speedup_ratio) {
        parts.push(`实测 ${Number(c.benchmark.speedup_ratio).toFixed(2)}x`);
      }
      if (c.branch_note) parts.push(c.branch_note);
      if (c.local_branch && !c.simulation) {
        parts.push(`本地分支 ${c.local_branch}`);
      }
      meta.textContent = parts.join(' · ');
      card.append(meta);

      if (c.hypothesis) {
        card.append(el('p', 'rsi-item-note', `假设：${c.hypothesis}`));
      }
      if (openCandidateDiffs.has(c.candidate_id)) {
        card.append(el('pre', 'rsi-diff-pre', openCandidateDiffs.get(c.candidate_id)));
      }
      box.append(card);
    }
  }

  function renderLedgerAndFindings(data) {
    const compareBox = $('rsi-meta-compare');
    if (compareBox) {
      compareBox.replaceChildren();
      const m0 = data.ledger?.m0_stats || {};
      const m1 = data.ledger?.m1_stats || {};
      for (const [label, st] of [
        ['基线元策略 m0_naive', m0],
        ['外科手术元策略 m1_structured_surgical', m1],
      ]) {
        const cell = el('div', 'updater-kv');
        const total = Number(st.experiments_total || 0);
        const acc = Number(st.experiments_accepted || 0);
        const rate = total > 0 ? `${Math.round((acc / total) * 100)}%` : '-';
        const avgDiffVal = st.avg_accepted_diff_lines ?? st.avg_diff_lines;
        const avgDiff = avgDiffVal ? `${Number(avgDiffVal).toFixed(1)} 行` : '-';
        cell.append(
          el('span', '', label),
          el('strong', 'tabular', `通过 ${acc}/${total} (${rate}) · 平均 Diff ${avgDiff}`)
        );
        compareBox.append(cell);
      }
    }

    const expBox = $('rsi-experiments-list');
    if (expBox) {
      expBox.replaceChildren();
      const exps = data.ledger?.recent_experiments || [];
      if (!exps.length) {
        expBox.append(el('div', 'empty-state', 'SQLite 事务账本暂无实验记录。'));
      } else {
        for (const e of exps.slice(0, 12)) {
          const row = el('div', 'rsi-log-row');
          const status = String(e.status || '');
          const badgeCls = status === 'accepted' ? 'badge ok' : (status.startsWith('inconclusive') ? 'badge warn' : 'badge err');
          const left = el('div', 'rsi-log-main');
          left.append(
            el('span', badgeCls, e.simulation ? `模拟实验 · ${status}` : (status || '-')),
            el('strong', '', e.ticket_id || e.experiment_id || '-'),
            el('span', 'muted', `${e.meta_policy_id || '-'} · ${e.model_id || '-'}`)
          );
          row.append(left, el('span', 'muted tabular', fmtTs(e.created_at)));
          expBox.append(row);
        }
      }
    }

    const findBox = $('rsi-findings-list');
    if (findBox) {
      findBox.replaceChildren();
      const items = data.findings?.items || [];
      if (!items.length) {
        findBox.append(el('div', 'empty-state', '暂无静态体检缓存，点击「仅运行静态体检」即可零模型开销扫描源码。'));
      } else {
        for (const f of items.slice(0, 20)) {
          const row = el('div', 'rsi-log-row');
          const sev = String(f.severity || 'low').toLowerCase();
          const sevCls = sev === 'high' ? 'badge err' : (sev === 'medium' ? 'badge warn' : 'badge');
          const left = el('div', 'rsi-log-main');
          left.append(
            el('span', sevCls, sev.toUpperCase()),
            el('code', 'rsi-code-loc', `${f.rel_path}:${f.lineno}`),
            el('span', '', f.summary || f.rule || '')
          );
          row.append(left);
          findBox.append(row);
        }
      }
    }
  }

  function renderFeedback(data) {
    const box = $('rsi-feedback-list');
    if (!box) return;
    box.replaceChildren();
    const items = (data.feedback || []).filter(x => x.status !== 'ignored');
    const pendingItems = items.filter(x => x.status === 'pending');
    if (pendingItems.length > 0) {
      const cta = el('div', 'rsi-fb-cta');
      cta.append(el('span', '', `已有 ${pendingItems.length} 条待处理建议，生成提案时会优先针对它们设计改进方案。`));
      const goBtn = button('立即按建议生成提案 →', () => generateProposalsNow(), 'btn btn-primary btn-sm');
      goBtn.disabled = !!data.running || !!busyProposalId || !data.settings?.enabled;
      cta.append(goBtn);
      box.append(cta);
    }
    if (!items.length) {
      box.append(el('div', 'empty-state', '暂无待处理的建议或问题。日常聊天中向大肥鱼提需求会自动收集到这里，也可以直接在上方填写。'));
      return;
    }
    for (const f of items.slice(0, 15)) {
      const card = el('article', 'rsi-fb-card' + (f.status === 'addressed' ? ' is-addressed' : ''));
      const head = el('div', 'row-between rsi-fb-head');
      const badges = el('div', 'rsi-item-title-wrap');
      const catCls = TYPE_BADGE_CLS[f.category] || 'badge';
      badges.append(
        el('span', catCls, f.category_label || f.category),
        el('span', 'badge', f.channel_label || f.channel),
        el('span', f.status === 'addressed' ? 'badge ok' : 'badge warn', f.status === 'addressed' ? '已生成方案' : '待改进')
      );
      head.append(badges);
      if (f.status === 'pending') {
        const ign = el('button', 'btn btn-ghost btn-sm', '忽略');
        ign.type = 'button';
        ign.addEventListener('click', () => ignoreFeedbackItem(f.feedback_id));
        head.append(ign);
      }
      card.append(head);
      card.append(el('p', 'rsi-fb-text', f.user_text));
      const metaParts = [fmtTs(f.created_at)];
      if ((f.hint_files || []).length) metaParts.push(`关联：${f.hint_files.join(', ')}`);
      card.append(el('div', 'rsi-item-meta tabular', metaParts.join(' · ')));
      box.append(card);
    }
  }

  function render(data, forceForm = false) {
    if (generationIds && !data.running) {
      const added = (data.proposals || []).find(p => !generationIds.has(p.proposal_id));
      if (added && section === 'review') {
        selection = added.proposal_id;
        pane = 0;
        proposalFilter = 'pending';
        listOnly = false;
      }
      generationIds = null;
    }
    snapshot = data;
    updateNavBadge(data);
    updateNavDots(data);
    renderModeSwitch(data);
    renderLiveBanner(data);
    renderModeCards(data);
    renderStatusPanel(data);
    syncForm(data, forceForm);
    renderProposals(data, forceForm);
    renderFeedback(data);
    renderCandidates(data);
    renderLedgerAndFindings(data);
    if (data.running) ensurePoll();
    else stopPoll();
  }

  async function load(silent = false) {
    const id = ++reqSeq;
    try {
      const data = await api('/api/rsi/status');
      if (id !== reqSeq) return;
      render(data);
    } catch (err) {
      if (id !== reqSeq) return;
      if ($('rsi-summary')) $('rsi-summary').textContent = '状态读取失败，请刷新后再操作';
      if (!silent) showToast('读取自我改进状态失败：' + err.message, 'err');
    }
  }

  async function saveSettings(patch, message = '设置已保存') {
    if (saving) return;
    saving = true;
    try {
      const res = await api('/api/rsi/settings', {
        method: 'POST',
        body: JSON.stringify(patch),
      });
      formDirty = false;
      if (res.status) render(res.status, true);
      showToast(message, 'ok');
    } catch (err) {
      showToast('保存设置失败：' + err.message, 'err');
      if (snapshot) syncForm(snapshot, true);
    } finally {
      saving = false;
    }
  }

  async function generateProposalsNow() {
    const btn = $('btn-rsi-propose');
    if (btn) btn.disabled = true;
    try {
      const res = await api('/api/rsi/proposals/generate', {
        method: 'POST',
        body: JSON.stringify({ max_proposals: 3 }),
      });
      generationIds = new Set((snapshot?.proposals || []).map(p => p.proposal_id));
      proposalFilter='pending';listOnly=false;switchPage('review');
      if (res.status) render(res.status);
      showToast(`已启动本轮改进（模型 ${res.active_task?.model_id || 'Neon-High'}），完成后会自动展示待确认方案`, 'ok');
    } catch (err) {
      showToast('启动改进失败：' + err.message, 'err');
      if (btn && !snapshot?.running) btn.disabled = false;
    }
  }

  async function submitManualFeedback(e) {
    e.preventDefault();
    const input = $('rsi-feedback-input');
    const cat = $('rsi-feedback-category')?.value || 'improvement';
    const text = (input?.value || '').trim();
    if (!text) {
      showToast('请先写下想改进的内容或遇到的问题', 'err');
      input?.focus();
      return;
    }
    const btn = $('btn-rsi-feedback-add');
    if (btn) btn.disabled = true;
    try {
      const res = await api('/api/rsi/feedback', {
        method: 'POST',
        body: JSON.stringify({ text, category: cat }),
      });
      if (input) input.value = '';
      if (res.status) render(res.status);
      showToast('已记入建议与问题箱，点「生成提案」会优先为你处理', 'ok');
    } catch (err) {
      showToast('提交建议失败：' + err.message, 'err');
    } finally {
      if (btn) btn.disabled = false;
    }
  }

  async function ignoreFeedbackItem(fid) {
    try {
      const res = await api(`/api/rsi/feedback/${encodeURIComponent(fid)}/ignore`, {
        method: 'POST',
        body: '{}',
      });
      if (res.status) render(res.status);
      showToast('已忽略该条建议', 'ok');
    } catch (err) {
      showToast('操作失败：' + err.message, 'err');
    }
  }

  async function changeProposal(p, rollback, preview = false) {
    if (busyProposalId || snapshot?.running) return;
    const title = rollback ? '撤回并回滚' : preview ? '仅运行测试' : '确认上线';
    const ok = preview || await askConfirm({
      title, okText: title,
      desc: rollback
        ? `撤回「${p.plain_title}」？将先核对备份和当前文件，发现后续修改时停止撤回。`
        : `同意「${p.plain_title}」？回归测试通过后会备份并写入源码，受管服务可能重启。`,
    });
    if (!ok || busyProposalId) return;
    busyProposalId = p.proposal_id;
    ++reqSeq;
    if (snapshot) render(snapshot);
    try {
      const action = rollback ? 'rollback' : preview ? 'test' : 'approve';
      const res = await api(`/api/rsi/proposals/${encodeURIComponent(p.proposal_id)}/${action}`, {
        method: 'POST', body: '{}',
        headers: preview || rollback ? {} : {'X-RSI-Verification':p.verification.id},
      });
      proposalFilter = preview ? 'pending' : 'deployed';
      pane = preview ? 1 : 3;
      if (preview) {
        if (res.status) snapshot=res.status;
        showToast('测试通过，尚未上线','ok');
        return;
      }
      if (res.status) snapshot = res.status;
      const result = rollback ? '已还原并复核备份' : '测试通过，已备份并写入文件';
      showToast(result + (res.restarting ? '，正在等待重启验证' : '，请确认服务已加载变更'), 'ok');
    } catch (err) {
      if (preview) pane=1;
      showToast((rollback ? '撤回失败：' : preview ? '测试未通过：' : '测试上线失败：') + err.message, 'err');
      await load(true);
    } finally {
      busyProposalId = '';
      if (snapshot) render(snapshot);
    }
  }

  async function toggleProposalDiff(p) {
    const pid = p.proposal_id;
    if (openProposalDiffs.has(pid)) {
      openProposalDiffs.delete(pid);
      if (snapshot) renderProposals(snapshot);
      return;
    }
    if (typeof p.diff_text === 'string' && p.diff_text.length > 0) {
      openProposalDiffs.set(pid, p.diff_text);
      if (snapshot) renderProposals(snapshot, true);
      return;
    }
    try {
      const res = await api(`/api/rsi/proposals/${encodeURIComponent(pid)}/diff`);
      openProposalDiffs.set(pid, res.diff_text || '(无 Diff 文本)');
      if (snapshot) renderProposals(snapshot, true);
    } catch (err) {
      if (pane === 2 && selection === pid) {
        const body = document.querySelector('#rsi-proposals-list .review-body');
        if (body) body.replaceChildren(button('读取失败，点击重试', () => toggleProposalDiff(p)));
      }
      showToast('读取提案代码改动失败：' + err.message, 'err');
    }
  }

  async function regenerateProposal(p) {
    if (busyProposalId || snapshot?.running) return;
    const ok = await askConfirm({
      title: '基于当前源码重新生成提案',
      okText: '确认重新生成',
      desc: `为「${p.plain_title}」重新生成一条新方案？原有历史记录会完整保留，新方案仍需你手动确认后才会测试上线。`,
    });
    if (!ok || busyProposalId) return;
    try {
      const res = await api(`/api/rsi/proposals/${encodeURIComponent(p.proposal_id)}/regenerate`, {
        method: 'POST',
        body: '{}',
      });
      generationIds = new Set((snapshot?.proposals || []).map(item => item.proposal_id));
      if (res.status) render(res.status);
      showToast('已启动重新生成（旧记录已保留），完成后会自动展示新提案', 'ok');
    } catch (err) {
      showToast('重新生成失败：' + err.message, 'err');
    }
  }

  async function dismissProposal(pid) {
    try {
      const res = await api(`/api/rsi/proposals/${encodeURIComponent(pid)}/dismiss`, {
        method: 'POST',
        body: '{}',
      });
      if (res.status) render(res.status);
      showToast('已忽略该条提案', 'ok');
    } catch (err) {
      showToast('操作失败：' + err.message, 'err');
    }
  }

  async function runScan() {
    const btn = $('btn-rsi-scan');
    if (btn) btn.disabled = true;
    try {
      const res = await api('/api/rsi/scan', { method: 'POST', body: '{}' });
      if (res.status) render(res.status);
      const total = res.summary?.findings_total ?? 0;
      showToast(`静态体检完成，发现 ${total} 条候选工程信号`, 'ok');
    } catch (err) {
      showToast('静态体检失败：' + err.message, 'err');
    } finally {
      if (btn && !snapshot?.running) btn.disabled = false;
    }
  }

  async function runLiveExperiment() {
    const ticketId = $('rsi-ticket-select')?.value || '';
    if (!ticketId) {
      showToast('请先选择一个实验任务单', 'err');
      return;
    }
    const btn = $('btn-rsi-run');
    if (btn) btn.disabled = true;
    try {
      const res = await api('/api/rsi/run', {
        method: 'POST',
        body: JSON.stringify({ ticket_id: ticketId }),
      });
      if (res.status) render(res.status);
      showToast(`已启动隔离沙箱实验：${ticketId}`, 'ok');
    } catch (err) {
      showToast('启动沙箱实验失败：' + err.message, 'err');
      if (btn && !snapshot?.running) btn.disabled = false;
    }
  }

  async function toggleCandidateDiff(cid) {
    if (openCandidateDiffs.has(cid)) {
      openCandidateDiffs.delete(cid);
      if (snapshot) renderCandidates(snapshot);
      return;
    }
    try {
      const res = await api(`/api/rsi/candidates/${encodeURIComponent(cid)}/diff`);
      openCandidateDiffs.set(cid, res.diff || '(空 Diff)');
      if (snapshot) renderCandidates(snapshot);
    } catch (err) {
      showToast('读取 Diff 失败：' + err.message, 'err');
    }
  }

  async function removeCandidate(cid) {
    const ok = await askConfirm({
      title: '清理候选补丁', okText: '确认清理',
      desc: `删除候选补丁 ${cid}？本地 Git 分支和账本历史都会保留。`,
    });
    if (!ok) return;
    try {
      const res = await api(`/api/rsi/candidates/${encodeURIComponent(cid)}`, { method: 'DELETE' });
      openCandidateDiffs.delete(cid);
      if (res.status) render(res.status);
      showToast('已清理候选补丁记录', 'ok');
    } catch (err) {
      showToast('清理失败：' + err.message, 'err');
    }
  }

  function bindEvents() {
    if (bound) return;
    setupWorkbench();
    bound = true;

    $('rsi-enabled')?.addEventListener('change', e => {
      saveSettings({ enabled: !!e.target.checked }, e.target.checked ? '已开启有限自我改进' : '已暂停有限自我改进');
    });

    $('btn-rsi-propose')?.addEventListener('click', generateProposalsNow);
    $('btn-rsi-scan')?.addEventListener('click', runScan);
    $('btn-rsi-run')?.addEventListener('click', runLiveExperiment);
    $('btn-rsi-refresh')?.addEventListener('click', () => load(false));
    $('rsi-feedback-form')?.addEventListener('submit', submitManualFeedback);

    $('rsi-proposal-filters')?.addEventListener('click', e => {
      const btn = e.target.closest('[data-rsi-filter]');
      if (!btn) return;
      proposalFilter = btn.dataset.rsiFilter || 'pending';
      listOnly = true;
      focusedReading = false;
      if (snapshot) renderProposals(snapshot, true);
    });

    const markDirty = () => { formDirty = true; };
    $('rsi-form')?.addEventListener('input', markDirty);
    $('rsi-form')?.addEventListener('change', markDirty);

    $('rsi-form')?.addEventListener('submit', e => {
      e.preventDefault();
      saveSettings({
        interval_hours: Number($('rsi-interval-hours')?.value || 24),
        meta_policy_id: $('rsi-policy')?.value || 'm1_structured_surgical',
        model_id: ($('rsi-model')?.value || '').trim(),
        default_suite: $('rsi-suite')?.value || 'hard',
        max_rounds: Number($('rsi-max-rounds')?.value || 2),
        llm_timeout_sec: Number($('rsi-llm-timeout')?.value || 180),
        test_timeout_sec: Number($('rsi-test-timeout')?.value || 90),
        collect_from_chat: !!$('rsi-collect-chat')?.checked,
        save_local_branch: !!$('rsi-save-branch')?.checked,
      });
    });

    $('rsi-cancel')?.addEventListener('click', () => {
      formDirty = false;
      if (snapshot) syncForm(snapshot, true);
    });

    document.addEventListener('keydown', e => {
      if (state.activeTab !== 'rsi' || section !== 'review' || !snapshot) return;
      const tag = document.activeElement?.tagName;
      if (tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT' || document.querySelector('#confirm-modal.open')) return;
      if (e.key === 'Escape' && focusedReading) {
        focusedReading = false;
        renderProposals(snapshot, true);
        return;
      }
      if (e.key === 'ArrowDown' || e.key === 'ArrowUp') {
        const list = (snapshot.proposals || []).filter(p => {
          if (proposalFilter === 'pending') return APPROVAL.has(p.status) || ['testing', 'recovery_failed'].includes(p.status);
          if (proposalFilter === 'deployed') return ['deployed', 'rolled_back', 'dismissed'].includes(p.status);
          return true;
        });
        if (list.length < 2) return;
        const idx = list.findIndex(x => x.proposal_id === selection);
        const next = e.key === 'ArrowDown' ? (idx + 1) % list.length : (idx - 1 + list.length) % list.length;
        e.preventDefault();
        selection = list[next].proposal_id;
        pane = 0;
        renderProposals(snapshot, true);
      }
    });
  }

  return {
    load(silent = false) {
      bindEvents();
      return load(silent);
    },
    stopPoll,
  };
})();
