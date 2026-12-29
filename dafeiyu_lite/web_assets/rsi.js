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
      enabledEl.disabled = !!data.running || !!busyProposalId;
      enabledEl.checked = !!s.enabled;
    }
    const fields = $('rsi-fields');
    if (fields) fields.disabled = !!data.running || !!busyProposalId;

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
      const branch = data.git_branch || 'unknown';
      const head = data.git_head || '-';
      summaryEl.textContent = data.running
        ? (data.active_task?.label || `任务运行中（模型 ${data.active_task?.model_id || '-'}）`)
        : `分支 ${branch} @ ${head} · ${data.settings?.enabled ? "每 " + cycle.interval_hours + " 小时巡检" : "已暂停巡检"}`;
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

  function renderProposals(data) {
    const box = $('rsi-proposals-list');
    if (!box) return;
    box.replaceChildren();

    const all = data.proposals || [];
    const filtered = all.filter(p => {
      if (proposalFilter === 'pending') return ['pending_review', 'testing', 'test_failed', 'recovery_failed'].includes(p.status);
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
      if (p.stale) {
        titleWrap.append(el('span', 'badge err', '补丁已过时'));
      } else if (p.base_hash_status === 'missing') {
        titleWrap.append(el('span', 'badge warn', '缺基线哈希 · 未验证'));
      } else if (p.hash_verified) {
        titleWrap.append(el('span', 'badge ok', '基线已校验'));
      }
      if (p.regenerated_from) {
        titleWrap.append(el('span', 'badge', '重新生成'));
      }
      if ((p.feedback_quotes || []).length) {
        titleWrap.append(el('span', 'badge warn', '回应你的建议'));
      }
      titleWrap.append(el('strong', 'rsi-proposal-title', p.plain_title));

      const meta = el('span', 'muted tabular rsi-proposal-time', `${p.model_id || '-'} · ${fmtTs(p.created_at)}`);
      head.append(titleWrap, meta);
      card.append(head);

      if (p.stale && p.stale_reason) {
        card.append(el('div', 'updater-error-box rsi-stale-box', `补丁已不适用：${p.stale_reason}`));
      } else if (p.applicability_state === 'unverified_legacy' && p.stale_reason) {
        card.append(el('div', 'rsi-legacy-note', p.stale_reason));
      }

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
        const isErr = ['test_failed', 'recovery_failed'].includes(p.status);
        const isOk = p.status === 'deployed';
        const noteCls = isErr ? 'updater-error-box' : (isOk ? 'rsi-test-ok-box' : 'updater-summary-line');
        card.append(el('div', noteCls, p.test_summary));
      }

      if (p.test_checks?.length) {
        const checks = el('details', 'updater-options');
        checks.append(el('summary', '', '验证详情'));
        for (const test of p.test_checks) {
          checks.append(el('p', test.ok ? 'muted' : 'updater-error-box',
            `${test.ok ? '通过' : '未通过'} · ${test.name} ${test.detail || ''}`));
        }
        card.append(checks);
      }

      const foot = el('div', 'row-between rsi-proposal-foot');
      foot.append(
        el('span', 'rsi-item-meta tabular', `涉及文件：${(p.target_files || []).join(', ') || '-'} · 共 ${p.diff_lines || 0} 行改动`)
      );

      const actions = el('div', 'rsi-item-actions');
      const isBusy = busyProposalId === p.proposal_id;

      if (p.status === 'pending_review' || p.status === 'test_failed') {
        const blocked = !data.settings?.enabled || data.restart?.state === 'recovery_failed'
          || !!data.ledger?.error || (data.proposals || []).some(item => item.status === 'recovery_failed');
        const approveBtn = el('button', p.stale ? 'btn btn-secondary btn-sm' : 'btn btn-primary btn-sm', isBusy ? '沙箱测试中…' : (p.status === 'test_failed' ? '重试测试并上线' : '同意并测试上线'));
        approveBtn.type = 'button';
        approveBtn.disabled = !!busyProposalId || !!data.running || blocked || !!p.stale;
        if (p.stale) approveBtn.title = p.stale_reason || '原补丁已过时，请基于当前源码重新生成';
        else if (blocked) approveBtn.title = '请先启用有限自我改进，并确认账本和恢复状态正常';
        approveBtn.addEventListener('click', () => changeProposal(p, false));

        if (p.stale || p.can_regenerate) {
          const regenBtn = el('button', p.stale ? 'btn btn-primary btn-sm' : 'btn btn-secondary btn-sm', '重新生成');
          regenBtn.type = 'button';
          regenBtn.disabled = !!busyProposalId || !!data.running || !data.settings?.enabled || data.restart?.state === 'recovery_failed' || !p.can_regenerate;
          if (!p.can_regenerate) regenBtn.title = p.stale_reason || '当前目标文件不可重新生成';
          regenBtn.addEventListener('click', () => regenerateProposal(p));
          actions.append(regenBtn);
        }

        const dismissBtn = el('button', 'btn btn-ghost btn-sm', '忽略');
        dismissBtn.type = 'button';
        dismissBtn.disabled = !!busyProposalId || !!data.running;
        dismissBtn.addEventListener('click', () => dismissProposal(p.proposal_id));

        actions.append(approveBtn, dismissBtn);
      } else if (p.status === 'deployed' && p.can_rollback) {
        const rbBtn = el('button', 'btn btn-secondary btn-sm', isBusy ? '回滚中…' : '撤回并回滚');
        rbBtn.type = 'button';
        rbBtn.disabled = !!busyProposalId || !!data.running;
        rbBtn.addEventListener('click', () => changeProposal(p, true));
        actions.append(rbBtn);
      }

      const diffOpen = openProposalDiffs.has(p.proposal_id);
      const diffBtn = el('button', 'btn btn-ghost btn-sm', diffOpen ? '收起代码改动' : '查看代码改动');
      diffBtn.type = 'button';
      diffBtn.addEventListener('click', () => toggleProposalDiff(p));
      actions.append(diffBtn);

      foot.append(actions);
      card.append(foot);

      if (diffOpen) {
        card.append(el('pre', 'rsi-diff-pre', openProposalDiffs.get(p.proposal_id) || p.diff_text || '(无 Diff 文本)'));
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
      if (res.status) render(res.status);
      showToast(message, 'ok');
    } catch (err) {
      showToast('保存设置失败：' + err.message, 'err');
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
      showToast('已记入建议与问题箱，点「立即进行改进」会优先为你处理', 'ok');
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

  async function changeProposal(p, rollback) {
    if (busyProposalId || snapshot?.running) return;
    const title = rollback ? '撤回并回滚' : '同意并测试上线';
    const ok = await askConfirm({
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
      const action = rollback ? 'rollback' : 'approve';
      const res = await api(`/api/rsi/proposals/${encodeURIComponent(p.proposal_id)}/${action}`, {
        method: 'POST', body: '{}',
      });
      proposalFilter = 'deployed';
      if (res.status) snapshot = res.status;
      const result = rollback ? '已还原并复核备份' : '测试通过，已备份并写入文件';
      showToast(result + (res.restarting ? '，正在等待重启验证' : '，请确认服务已加载变更'), 'ok');
    } catch (err) {
      showToast((rollback ? '撤回失败：' : '测试上线失败：') + err.message, 'err');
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
      if (snapshot) renderProposals(snapshot);
      return;
    }
    try {
      const res = await api(`/api/rsi/proposals/${encodeURIComponent(pid)}/diff`);
      openProposalDiffs.set(pid, res.diff_text || '(无 Diff 文本)');
      if (snapshot) renderProposals(snapshot);
    } catch (err) {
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
