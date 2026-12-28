/* Code-RSI 递归自我改进控制台：纯 DOM 渲染、零内联脚本、仅在打开页面或运行中按需轮询。 */
window.FishRsiLab = (() => {
  let snapshot = null;
  let pollTimer = null;
  let reqSeq = 0;
  let saving = false;
  let bound = false;
  const openDiffs = new Map();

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
    return `${d.getFullYear()}-${p(d.getMonth() + 1)}-${p(d.getDate())} ${p(d.getHours())}:${p(d.getMinutes())}:${p(d.getSeconds())}`;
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
    const cands = (data.candidates || []).length;
    if (cands > 0) {
      badge.textContent = `${cands} 候选`;
      return;
    }
    badge.textContent = data.settings?.enabled ? '实验' : '已停';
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
      $('rsi-model').placeholder = `留空自动跟随（当前：${data.resolved_model || '默认'}）`;
    }
    if ($('rsi-suite')) $('rsi-suite').value = s.default_suite || 'hard';
    if ($('rsi-max-rounds')) $('rsi-max-rounds').value = String(s.max_rounds ?? 2);
    if ($('rsi-llm-timeout')) $('rsi-llm-timeout').value = String(s.llm_timeout_sec ?? 120);
    if ($('rsi-test-timeout')) $('rsi-test-timeout').value = String(s.test_timeout_sec ?? 90);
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
    const summaryEl = $('rsi-summary');
    if (summaryEl) {
      const branch = data.git_branch || 'unknown';
      const head = data.git_head || '-';
      summaryEl.textContent = data.running
        ? `沙箱实验运行中：${data.active_task?.ticket_id || ''}（模型 ${data.active_task?.model_id || '-'}）`
        : `分支 ${branch} @ ${head} · 当前推理模型 ${data.resolved_model || '-'} · 零直接覆写运行源码`;
    }

    const panel = $('rsi-status-panel');
    if (!panel) return;
    panel.replaceChildren();

    const stageBar = el('div', 'updater-stage-bar' + (data.running ? ' is-running' : (data.last_error ? ' is-error' : '')));
    if (data.running && data.active_task) {
      stageBar.textContent = `正在隔离沙箱执行 ${data.active_task.ticket_id}（${data.active_task.ticket_title || ''}）· 策略 ${data.active_task.policy_id} · 最多 ${data.active_task.max_rounds} 轮`;
    } else if (data.last_error) {
      stageBar.textContent = `最近一次任务提示：${data.last_error}`;
    } else if (data.last_patrol) {
      const lp = data.last_patrol;
      stageBar.textContent = `最近巡检：${fmtTs(lp.finished_at)}（${lp.mode === 'live' ? '实装模型闭环' : '静态体检'}，耗时 ${lp.duration_sec}s，体检信号 ${lp.findings_total} 条，通过候选 ${lp.accepted_count} 项）`;
    } else {
      stageBar.textContent = '尚无巡检记录。可点击「运行静态体检」扫描源码信号，或任选任务单发起隔离沙箱实测。';
    }
    panel.append(stageBar);

    const grid = el('div', 'updater-status-grid');
    const findingsCount = data.findings?.count ?? 0;
    const highCount = data.findings?.by_severity?.high ?? 0;
    const candCount = (data.candidates || []).length;
    const expCount = data.ledger?.experiments_count ?? 0;
    const act24h = data.ledger?.activations_24h ?? 0;

    const kpis = [
      ['静态体检信号', `${findingsCount} 条（高危 ${highCount}）`],
      ['已验证候选补丁', `${candCount} 项（7 门禁全绿）`],
      ['账本实验记录', `${expCount} 条`],
      ['24h 晋级配额', `${act24h} / 3 次`],
    ];
    for (const [label, value] of kpis) {
      const cell = el('div', 'updater-kv');
      cell.append(el('span', '', label), el('strong', 'tabular', value));
      grid.append(cell);
    }
    panel.append(grid);

    const btnScan = $('btn-rsi-scan');
    const btnRun = $('btn-rsi-run');
    if (btnScan) btnScan.disabled = !!data.running;
    if (btnRun) btnRun.disabled = !!data.running || !data.settings?.enabled || !(data.tickets || []).length;

    const guardList = $('rsi-protected-chips');
    if (guardList) {
      guardList.replaceChildren();
      for (const p of data.protected_paths || []) {
        guardList.append(el('span', 'badge', p));
      }
    }
  }

  function renderCandidates(data) {
    const box = $('rsi-candidates-list');
    if (!box) return;
    box.replaceChildren();
    const items = data.candidates || [];
    if (!items.length) {
      box.append(el('div', 'empty-state', '暂无已落盘的 7 门禁通过补丁。发起一次隔离沙箱实测后，通过全部验证的补丁会自动归档于此。'));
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
      const diffBtn = el('button', 'btn btn-secondary btn-sm', openDiffs.has(c.candidate_id) ? '收起 Diff' : '查看 Diff');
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

      if (openDiffs.has(c.candidate_id)) {
        const pre = el('pre', 'rsi-diff-pre', openDiffs.get(c.candidate_id));
        card.append(pre);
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
          const right = el('span', 'muted tabular', fmtTs(e.created_at));
          row.append(left, right);
          expBox.append(row);
        }
      }
    }

    const findBox = $('rsi-findings-list');
    if (findBox) {
      findBox.replaceChildren();
      const items = data.findings?.items || [];
      if (!items.length) {
        findBox.append(el('div', 'empty-state', '暂无静态体检缓存，点击上方「运行静态体检」即可零模型开销扫描源码。'));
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

  function render(data) {
    snapshot = data;
    updateNavBadge(data);
    renderStatusPanel(data);
    syncForm(data);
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
      if (!silent) showToast('读取 RSI 状态失败：' + err.message, 'error');
    }
  }

  async function saveSettings(patch, message = 'RSI 设置已保存') {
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
      showToast('保存 RSI 设置失败：' + err.message, 'error');
      if (snapshot) syncForm(snapshot);
    } finally {
      saving = false;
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
    if (openDiffs.has(cid)) {
      openDiffs.delete(cid);
      if (snapshot) renderCandidates(snapshot);
      return;
    }
    try {
      const res = await api(`/api/rsi/candidates/${encodeURIComponent(cid)}/diff`);
      openDiffs.set(cid, res.diff || '(空 Diff)');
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
      openDiffs.delete(cid);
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
      saveSettings({ enabled: !!e.target.checked }, e.target.checked ? '已开启 Code-RSI 开关' : '已暂停 Code-RSI 开关');
    });

    $('btn-rsi-scan')?.addEventListener('click', runScan);
    $('btn-rsi-run')?.addEventListener('click', runLiveExperiment);
    $('btn-rsi-refresh')?.addEventListener('click', () => load(false));

    $('rsi-form')?.addEventListener('submit', e => {
      e.preventDefault();
      saveSettings({
        meta_policy_id: $('rsi-policy')?.value || 'm1_structured_surgical',
        model_id: ($('rsi-model')?.value || '').trim(),
        default_suite: $('rsi-suite')?.value || 'hard',
        max_rounds: Number($('rsi-max-rounds')?.value || 2),
        llm_timeout_sec: Number($('rsi-llm-timeout')?.value || 120),
        test_timeout_sec: Number($('rsi-test-timeout')?.value || 90),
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
