/* 递归自我改进控制台（有限自我改进 · 24h 人话提案 · 逐条同意测试上线与一键回滚）。 */
window.FishRsiLab = (() => {
  let snapshot = null;
  let pollTimer = null;
  let reqSeq = 0;
  let saving = false;
  let busyProposalId = '';
  let proposalFilter = 'pending';
  let bound = false;
  const openCandidateDiffs = new Map();
  const openProposalDiffs = new Set();

  const STATUS_META = {
    pending_review: ['待你确认', 'badge gemini'],
    testing: ['沙箱测试中', 'badge warn'],
    test_failed: ['测试未通过', 'badge err'],
    deployed: ['已测试上线', 'badge ok'],
    dismissed: ['已忽略', 'badge'],
    rolled_back: ['已回滚', 'badge warn'],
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
      if (state.activeTab !== 'rsi') {
        stopPoll();
        return;
      }
      load(true);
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

  function syncForm(data) {
    const s = data.settings || {};
    const enabledEl = $('rsi-enabled');
    if (enabledEl) {
      enabledEl.disabled = false;
      enabledEl.checked = !!s.enabled;
    }
    const fields = $('rsi-fields');
    if (fields) fields.disabled = false;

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

    const ticketSel = $('rsi-ticket-select');
    if (ticketSel) {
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
          opt.textContent = `[${tag}] ${t.ticket_id} · ${t.title}`;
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
      const branch = data.git_branch || 'unknown';
      const head = data.git_head || '-';
      summaryEl.textContent = data.running
        ? (data.active_task?.label || `任务运行中（模型 ${data.active_task?.model_id || '-'}）`)
        : `分支 ${branch} @ ${head} · 默认最强模型 ${data.resolved_model || 'gemini-4-neon-high'} · 每 ${cycle.interval_hours || 24} 小时有限巡检`;
    }

    const panel = $('rsi-status-panel');
    if (!panel) return;
    panel.replaceChildren();

    const stageBar = el('div', 'updater-stage-bar' + (data.running ? ' is-running' : (data.last_error ? ' is-error' : '')));
    if (data.running && data.active_task) {
      stageBar.textContent = data.active_task.label || `正在运行任务（模型 ${data.active_task.model_id || '-'}）…`;
    } else if (data.last_error) {
      stageBar.textContent = `最近一次运行提示：${data.last_error}`;
    } else if (cycle.last_cycle_at) {
      const nextText = cycle.next_cycle_at ? ` · 下次自动改进：${fmtTs(cycle.next_cycle_at)}` : '';
      stageBar.textContent = `最近一轮有限自我改进：${fmtTs(cycle.last_cycle_at)}（生成 ${cycle.last_cycle_generated || 0} 条待确认方案）${nextText}`;
    } else {
      stageBar.textContent = '有限自我改进已就绪：日常聊天会自动收集你的改进要求，你也可以在右侧直接提建议，点击「立即进行改进」即可生成方案。';
    }
    panel.append(stageBar);

    const grid = el('div', 'updater-status-grid');
    const pendingCnt = cycle.pending_count ?? 0;
    const deployedCnt = cycle.deployed_count ?? 0;
    const fbPendingCnt = cycle.pending_feedback_count ?? 0;

    const kpis = [
      ['待处理建议/问题', `${fbPendingCnt} 条`],
      ['待你确认方案', `${pendingCnt} 条`],
      ['已测试上线', `${deployedCnt} 条`],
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
    if (btnPropose) btnPropose.disabled = disabledAll || !data.settings?.enabled;
    if (btnScan) btnScan.disabled = disabledAll;
    if (btnRun) btnRun.disabled = disabledAll || !data.settings?.enabled || !(data.tickets || []).length;

    const guardList = $('rsi-protected-chips');
    if (guardList) {
      guardList.replaceChildren();
      for (const p of data.protected_paths || []) {
        guardList.append(el('span', 'badge', p));
      }
    }
  }

  function renderProposals(data) {
    const box = $('rsi-proposals-list');
    if (!box) return;
    box.replaceChildren();

    const all = data.proposals || [];
    const filtered = all.filter(p => {
      if (proposalFilter === 'pending') return p.status === 'pending_review' || p.status === 'testing' || p.status === 'test_failed';
      if (proposalFilter === 'deployed') return p.status === 'deployed' || p.status === 'rolled_back';
      return true;
    });

    for (const btn of document.querySelectorAll('#rsi-proposal-filters [data-rsi-filter]')) {
      btn.classList.toggle('active', btn.dataset.rsiFilter === proposalFilter);
    }

    if (!filtered.length) {
      const msg = proposalFilter === 'pending'
        ? '目前没有待确认的改进方案。可以先在右侧写下建议或问题，然后点上方「立即进行改进」。'
        : (proposalFilter === 'deployed' ? '还没有已上线的有限自我改进记录。' : '暂无历史改进记录。');
      box.append(el('div', 'empty-state', msg));
      return;
    }

    for (const p of filtered) {
      const card = el('article', 'rsi-item-card rsi-proposal-card');
      const head = el('div', 'row-between rsi-item-head');
      const titleWrap = el('div', 'rsi-item-title-wrap');

      const typeCls = TYPE_BADGE_CLS[p.change_type] || 'badge';
      const [stLabel, stCls] = STATUS_META[p.status] || [p.status, 'badge'];
      titleWrap.append(
        el('span', typeCls, p.change_type_label || p.change_type),
        el('span', stCls, stLabel),
        el('span', 'badge', p.risk_label || '低风险')
      );
      if ((p.feedback_quotes || []).length) {
        titleWrap.append(el('span', 'badge warn', '回应你的建议'));
      }
      titleWrap.append(el('strong', 'rsi-proposal-title', p.plain_title));

      const meta = el('span', 'muted tabular rsi-proposal-time', `${p.model_id || '-'} · ${fmtTs(p.created_at)}`);
      head.append(titleWrap, meta);
      card.append(head);

      if ((p.feedback_quotes || []).length) {
        card.append(el('div', 'rsi-quote-banner', `对应你的建议：「${p.feedback_quotes[0]}」`));
      }

      const explain = el('div', 'rsi-plain-explain');
      for (const [k, v] of [
        ['改了什么', p.plain_what],
        ['为什么改', p.plain_why],
        ['上线变化', p.plain_impact],
      ]) {
        if (!v) continue;
        const line = el('div', 'rsi-plain-line');
        line.append(el('span', 'rsi-plain-key', k), el('span', 'rsi-plain-val', v));
        explain.append(line);
      }
      card.append(explain);

      if (p.test_summary) {
        const isErr = p.status === 'test_failed';
        const isOk = p.status === 'deployed';
        const noteCls = isErr ? 'updater-error-box' : (isOk ? 'rsi-test-ok-box' : 'updater-summary-line');
        card.append(el('div', noteCls, p.test_summary));
      }

      const foot = el('div', 'row-between rsi-proposal-foot');
      foot.append(
        el('span', 'rsi-item-meta tabular', `涉及文件：${(p.target_files || []).join(', ') || '-'} · 共 ${p.diff_lines || 0} 行改动`)
      );

      const actions = el('div', 'rsi-item-actions');
      const isBusy = busyProposalId === p.proposal_id;

      if (p.status === 'pending_review' || p.status === 'test_failed') {
        const approveBtn = el('button', 'btn btn-primary btn-sm', isBusy ? '沙箱测试中…' : (p.status === 'test_failed' ? '重试测试并上线' : '同意并测试上线'));
        approveBtn.type = 'button';
        approveBtn.disabled = !!busyProposalId || !!data.running;
        approveBtn.addEventListener('click', () => approveProposal(p));

        const dismissBtn = el('button', 'btn btn-ghost btn-sm', '忽略');
        dismissBtn.type = 'button';
        dismissBtn.disabled = !!busyProposalId;
        dismissBtn.addEventListener('click', () => dismissProposal(p.proposal_id));

        actions.append(approveBtn, dismissBtn);
      } else if (p.status === 'deployed' && p.can_rollback) {
        const rbBtn = el('button', 'btn btn-secondary btn-sm', isBusy ? '回滚中…' : '撤回并回滚');
        rbBtn.type = 'button';
        rbBtn.disabled = !!busyProposalId || !!data.running;
        rbBtn.addEventListener('click', () => rollbackProposalAction(p));
        actions.append(rbBtn);
      }

      const diffOpen = openProposalDiffs.has(p.proposal_id);
      const diffBtn = el('button', 'btn btn-ghost btn-sm', diffOpen ? '收起代码改动' : '查看代码改动');
      diffBtn.type = 'button';
      diffBtn.addEventListener('click', () => {
        if (openProposalDiffs.has(p.proposal_id)) openProposalDiffs.delete(p.proposal_id);
        else openProposalDiffs.add(p.proposal_id);
        if (snapshot) renderProposals(snapshot);
      });
      actions.append(diffBtn);

      foot.append(actions);
      card.append(foot);

      if (diffOpen) {
        card.append(el('pre', 'rsi-diff-pre', p.diff_text || '(无 Diff 文本)'));
      }

      box.append(card);
    }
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
        el('span', 'badge ok', '7 门禁通过'),
        el('strong', '', `${c.ticket_id} · ${c.ticket_title || c.candidate_id}`)
      );

      const actions = el('div', 'rsi-item-actions');
      const diffBtn = el('button', 'btn btn-secondary btn-sm', openCandidateDiffs.has(c.candidate_id) ? '收起 Diff' : '查看 Diff');
      diffBtn.type = 'button';
      diffBtn.addEventListener('click', () => toggleCandidateDiff(c.candidate_id));

      const delBtn = el('button', 'btn btn-ghost btn-sm', '清理');
      delBtn.type = 'button';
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
      if (c.local_branch) {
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
            el('span', badgeCls, status || '-'),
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

  function render(data) {
    snapshot = data;
    updateNavBadge(data);
    renderModeCards(data);
    renderStatusPanel(data);
    syncForm(data);
    renderProposals(data);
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
      if (!silent) showToast('读取自我改进状态失败：' + err.message, 'error');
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
      if (res.status) render(res.status);
      showToast(message, 'success');
    } catch (err) {
      showToast('保存设置失败：' + err.message, 'error');
      if (snapshot) syncForm(snapshot);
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
      if (res.status) render(res.status);
      showToast(`已启动本轮改进（模型 ${res.active_task?.model_id || 'Neon-High'}），完成后会自动展示待确认方案`, 'success');
    } catch (err) {
      showToast('启动改进失败：' + err.message, 'error');
      if (btn && !snapshot?.running) btn.disabled = false;
    }
  }

  async function submitManualFeedback(e) {
    e.preventDefault();
    const input = $('rsi-feedback-input');
    const cat = $('rsi-feedback-category')?.value || 'improvement';
    const text = (input?.value || '').trim();
    if (!text) {
      showToast('请先写下想改进的内容或遇到的问题', 'warn');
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
      showToast('已记入建议与问题箱，点「立即进行改进」会优先为你处理', 'success');
    } catch (err) {
      showToast('提交建议失败：' + err.message, 'error');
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
      showToast('已忽略该条建议', 'success');
    } catch (err) {
      showToast('操作失败：' + err.message, 'error');
    }
  }

  async function approveProposal(p) {
    const ok = await confirmAction(
      '同意并测试上线',
      `确认同意「${p.plain_title}」？系统会先在隔离沙箱跑完安全护栏与回归测试，全部通过后才备份并上线（随时可一键回滚）。`
    );
    if (!ok) return;
    busyProposalId = p.proposal_id;
    if (snapshot) render(snapshot);
    try {
      const res = await api(`/api/rsi/proposals/${encodeURIComponent(p.proposal_id)}/approve`, {
        method: 'POST',
        body: '{}',
      });
      if (res.status) render(res.status);
      if (res.ok) {
        showToast(
          res.restarting ? '沙箱测试全部通过并已上线，服务将在 2 秒后平滑重启生效' : '沙箱测试全部通过并已备份上线',
          'success'
        );
      } else {
        showToast('沙箱测试未通过，未改动线上代码：' + (res.proposal?.test_summary || ''), 'error');
      }
    } catch (err) {
      showToast('测试上线失败：' + err.message, 'error');
    } finally {
      busyProposalId = '';
      if (snapshot) render(snapshot);
    }
  }

  async function dismissProposal(pid) {
    try {
      const res = await api(`/api/rsi/proposals/${encodeURIComponent(pid)}/dismiss`, {
        method: 'POST',
        body: '{}',
      });
      if (res.status) render(res.status);
      showToast('已忽略该条提案', 'success');
    } catch (err) {
      showToast('操作失败：' + err.message, 'error');
    }
  }

  async function rollbackProposalAction(p) {
    const ok = await confirmAction('撤回并回滚', `确认撤回「${p.plain_title}」并还原上线前的文件备份？`);
    if (!ok) return;
    busyProposalId = p.proposal_id;
    if (snapshot) render(snapshot);
    try {
      const res = await api(`/api/rsi/proposals/${encodeURIComponent(p.proposal_id)}/rollback`, {
        method: 'POST',
        body: '{}',
      });
      if (res.status) render(res.status);
      showToast(res.restarting ? '已还原备份，服务即将平滑重启生效' : '已撤回该条改动并还原备份', 'success');
    } catch (err) {
      showToast('回滚失败：' + err.message, 'error');
    } finally {
      busyProposalId = '';
      if (snapshot) render(snapshot);
    }
  }

  async function runScan() {
    const btn = $('btn-rsi-scan');
    if (btn) btn.disabled = true;
    try {
      const res = await api('/api/rsi/scan', { method: 'POST', body: '{}' });
      if (res.status) render(res.status);
      const total = res.summary?.findings_total ?? 0;
      showToast(`静态体检完成，发现 ${total} 条候选工程信号`, 'success');
    } catch (err) {
      showToast('静态体检失败：' + err.message, 'error');
    } finally {
      if (btn && !snapshot?.running) btn.disabled = false;
    }
  }

  async function runLiveExperiment() {
    const ticketId = $('rsi-ticket-select')?.value || '';
    if (!ticketId) {
      showToast('请先选择一个实验任务单', 'warn');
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
      showToast(`已启动隔离沙箱实验：${ticketId}`, 'success');
    } catch (err) {
      showToast('启动沙箱实验失败：' + err.message, 'error');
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
      showToast('读取 Diff 失败：' + err.message, 'error');
    }
  }

  async function removeCandidate(cid) {
    const ok = await confirmAction('清理候选补丁', `确认删除已落盘的候选补丁 ${cid}？（不会影响本地 Git 分支或账本历史）`);
    if (!ok) return;
    try {
      const res = await api(`/api/rsi/candidates/${encodeURIComponent(cid)}`, { method: 'DELETE' });
      openCandidateDiffs.delete(cid);
      if (res.status) render(res.status);
      showToast('已清理候选补丁记录', 'success');
    } catch (err) {
      showToast('清理失败：' + err.message, 'error');
    }
  }

  function bindEvents() {
    if (bound) return;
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
      if (snapshot) renderProposals(snapshot);
    });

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
      if (snapshot) syncForm(snapshot);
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
