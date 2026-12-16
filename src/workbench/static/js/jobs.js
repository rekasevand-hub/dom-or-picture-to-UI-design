/* 双栏任务队列 + 任务详情（SSE 进度 / 指标账本 / 日志 / 操作） */

import {
  cancelJob,
  eventsUrl,
  getArtifacts,
  getJob,
  getLogs,
  getReport,
  listJobs,
  retryJob,
} from './api.js';
import {
  $,
  escapeHtml,
  formatClock,
  formatDuration,
  formatMoney,
  formatPercent,
  formatTime,
  icon,
  STAGE_INDEX,
  STAGE_META,
  STAGE_ORDER,
  statusLabel,
  routeLabel,
  TERMINAL_STATUSES,
  toast,
  copyText,
} from './ui.js';

function escapeAttr(value) {
  return escapeHtml(value).replace(/\n/g, ' ');
}

export function createJobsController({ onContext } = {}) {
  const jobList = document.getElementById('job-list');
  const jobCount = document.getElementById('job-count');
  const jobFilter = document.getElementById('job-filter');
  const jobsRefresh = document.getElementById('jobs-refresh');
  const detailEmpty = document.getElementById('detail-empty');
  const detailContent = document.getElementById('detail-content');
  const detailId = document.getElementById('detail-id');
  const detailStatus = document.getElementById('detail-status');
  const detailRoute = document.getElementById('detail-route');
  const detailTool = document.getElementById('detail-tool');
  const detailSubmitter = document.getElementById('detail-submitter');
  const detailTime = document.getElementById('detail-time');
  const detailCancel = document.getElementById('detail-cancel');
  const detailRetry = document.getElementById('detail-retry');
  const sseStatus = document.getElementById('sse-status');
  const progressTrack = document.getElementById('progress-track');
  const stageMessage = document.getElementById('stage-message');
  const detailError = document.getElementById('detail-error');
  const ledgerCard = document.getElementById('ledger-card');
  const logPanel = document.getElementById('log-panel');
  const logMeta = document.getElementById('log-meta');
  const logOutput = document.getElementById('log-output');
  const logStreamSegment = document.getElementById('log-stream-segment');
  const logAutoscroll = document.getElementById('log-autoscroll');
  const logRefresh = document.getElementById('log-refresh');
  const logCopy = document.getElementById('log-copy');

  const state = {
    jobs: [],
    filter: '',
    selectedJobId: null,
    selectedJob: null,
    selectedArtifacts: [],
    selectedReport: null,
    loadToken: 0,
    eventSource: null,
    sseFinished: new Set(),
    lastEventIds: new Map(),
    runtimeStages: new Map(),
    stageMessages: new Map(),
    logStream: 'stdout',
    logLines: [],
    logTimer: null,
    artifactTimer: null,
    listTimer: null,
    firstListDone: false,
    actionBusy: false,
  };

  function jobSummaryFromCache(jobId) {
    return state.jobs.find((item) => item.id === jobId) || null;
  }

  function upsertCachedJob(job) {
    if (!job || !job.id) return;
    const index = state.jobs.findIndex((item) => item.id === job.id);
    if (index >= 0) state.jobs[index] = { ...state.jobs[index], ...job };
    else state.jobs.unshift(job);
  }

  function durationOf(job) {
    const summary = job && job.result_summary;
    if (summary && (summary.total_seconds !== null && summary.total_seconds !== undefined)) {
      return formatDuration(summary.total_seconds);
    }
    if (job && job.started_at && job.finished_at) {
      return formatDuration(Math.max(0, job.finished_at - job.started_at));
    }
    if (job && job.status === 'running' && job.started_at) {
      return formatDuration(Math.max(0, Date.now() / 1000 - job.started_at));
    }
    return '—';
  }

  // ── 任务列表 ─────────────────────────────────────────────
  function renderList() {
    if (!jobList) return;
    if (jobCount) jobCount.textContent = String(state.jobs.length);
    if (!state.jobs.length) {
      jobList.innerHTML = `<div class="empty-list">暂无${state.filter ? '该状态下的' : ''}任务<br>提交一张截图或一个网页 URL 开始复刻</div>`;
      return;
    }
    jobList.innerHTML = state.jobs
      .map((job) => {
        const selected = job.id === state.selectedJobId;
        const pos = job.status === 'queued' && job.queue_position ? `<span class="queue-pos">#${escapeHtml(job.queue_position)} 排队</span>` : '';
        const summary = job.result_summary || {};
        const toolText = String(job.tool || '').toUpperCase();
        const routeCls = job.route === 'dom' ? 'route-dom' : '';
        return `
          <button type="button" class="job-item ${selected ? 'is-selected' : ''}" data-job-id="${escapeAttr(job.id)}" role="listitem" aria-pressed="${selected ? 'true' : 'false'}">
            <div class="job-item-top">
              <span class="status-badge status-${escapeAttr(job.status)}">${escapeHtml(statusLabel(job.status))}</span>
              <span class="job-id">#${escapeHtml(String(job.id).slice(0, 6))}</span>
              <span class="job-time">${escapeHtml(formatTime(job.created_at))}</span>
            </div>
            <div class="job-item-mid">
              <span class="job-route ${routeCls}">${escapeHtml(routeLabel(job.route))}</span>
              <span class="job-tool">${escapeHtml(toolText)}</span>
              ${job.preset ? `<span class="job-tool">${escapeHtml(job.preset)}</span>` : ''}
              ${job.tier ? `<span class="job-tool">${escapeHtml(job.tier)}</span>` : ''}
            </div>
            <div class="job-item-bottom">
              <span class="job-submitter">${icon('i-user')}${escapeHtml(job.submitted_by || 'anonymous')}</span>
              ${pos}
              <span class="job-duration">${summary.total_seconds !== null && summary.total_seconds !== undefined ? escapeHtml(formatDuration(summary.total_seconds)) : escapeHtml(durationOf(job))}</span>
            </div>
          </button>
        `;
      })
      .join('');
    const selectedEl = jobList.querySelector(`[data-job-id="${CSS.escape(state.selectedJobId || '')}"]`);
    if (selectedEl) selectedEl.scrollIntoView({ block: 'nearest' });
  }

  async function refreshList({ silent = true, autoSelect = false } = {}) {
    try {
      const data = await listJobs({ status: state.filter, limit: 50, offset: 0 });
      state.jobs = data.jobs || [];
      renderList();
      if (state.selectedJobId) {
        const cached = jobSummaryFromCache(state.selectedJobId);
        if (cached && state.selectedJob) {
          state.selectedJob = { ...state.selectedJob, ...cached, result_summary: state.selectedJob.result_summary || cached.result_summary };
        }
      }
      if (autoSelect && !state.selectedJobId && state.jobs.length > 0) {
        selectJob(state.jobs[0].id);
      }
    } catch (err) {
      if (!silent) toast((err && (err.detail || err.message)) || '任务列表刷新失败', 'error');
    }
  }

  // ── 详情渲染 ─────────────────────────────────────────────
  function renderHeader() {
    const job = state.selectedJob;
    if (!job) return;
    if (detailEmpty) detailEmpty.classList.add('hidden');
    if (detailContent) detailContent.classList.remove('hidden');
    if (detailId) detailId.textContent = `#${job.id}`;
    if (detailStatus) {
      detailStatus.textContent = statusLabel(job.status);
      detailStatus.className = `status-badge status-${job.status}`;
    }
    if (detailRoute) detailRoute.textContent = routeLabel(job.route);
    if (detailTool) detailTool.textContent = String(job.tool || '').toUpperCase();
    if (detailSubmitter) detailSubmitter.textContent = `by ${job.submitted_by || 'anonymous'}`;
    if (detailTime) {
      const finished = job.finished_at ? ` · 结束 ${formatClock(job.finished_at)}` : '';
      detailTime.textContent = `提交 ${formatClock(job.created_at)}${finished} · 耗时 ${durationOf(job)}`;
    }
    const isTerminal = TERMINAL_STATUSES.has(job.status);
    if (detailCancel) detailCancel.classList.toggle('hidden', !(job.status === 'queued' || job.status === 'running'));
    if (detailRetry) detailRetry.classList.toggle('hidden', !isTerminal);
    if (detailError) {
      if (job.error) {
        const warn = job.status === 'cancelled' || job.status === 'interrupted';
        detailError.classList.remove('hidden');
        detailError.classList.toggle('is-warn', warn);
        detailError.innerHTML = `${icon('i-alert')}<div><strong>${escapeHtml(statusLabel(job.status))}：</strong>${escapeHtml(job.error)}</div>`;
      } else {
        detailError.classList.add('hidden');
        detailError.innerHTML = '';
      }
    }
  }

  function effectiveStage(job) {
    if (!job) return 'queued';
    if (job.status === 'succeeded') return 'done';
    if (job.status === 'queued') return 'queued';
    if (job.status === 'running') return job.stage === 'done' ? 'preparing' : job.stage || 'preparing';
    return state.runtimeStages.get(job.id) || (job.stage && job.stage !== 'done' ? job.stage : 'preparing');
  }

  function renderProgress() {
    const job = state.selectedJob;
    if (!progressTrack || !job) return;
    const current = effectiveStage(job);
    const currentIdx = STAGE_INDEX[current] !== undefined ? STAGE_INDEX[current] : 0;
    const terminal = TERMINAL_STATUSES.has(job.status);
    const failed = job.status === 'failed' || job.status === 'interrupted';
    const cancelled = job.status === 'cancelled';
    const skipped = job.route !== 'hybrid' ? new Set(['r1', 'loop']) : new Set();
    const nodes = STAGE_ORDER.map((stage) => {
      const idx = STAGE_INDEX[stage];
      const meta = STAGE_META[stage];
      let cls = '';
      if (skipped.has(stage)) {
        cls = 'is-skipped';
      } else if (terminal && job.status === 'succeeded') {
        cls = 'is-done';
      } else if (stage === current) {
        cls = failed ? 'is-error' : cancelled ? 'is-warn' : 'is-active';
      } else if (idx < currentIdx) {
        cls = 'is-done';
      }
      const dot = cls === 'is-done' ? icon('i-check') : '';
      return `<div class="stage-node ${cls}" data-stage="${stage}" title="${escapeAttr(meta.full)}">
        <div class="stage-dot">${dot}</div>
        <div class="stage-label">${escapeHtml(meta.label)}</div>
        <div class="stage-sub">${escapeHtml(meta.full)}</div>
      </div>`;
    }).join('');
    progressTrack.innerHTML = nodes;
    if (stageMessage) {
      const message = state.stageMessages.get(job.id) || (job.stage ? `当前阶段：${(STAGE_META[job.stage] && STAGE_META[job.stage].full) || job.stage}` : '');
      stageMessage.textContent = message;
    }
  }

  function findRefBrowserMetrics(raw) {
    const comp = raw && raw.composition;
    if (!comp) return null;
    const rounds = Array.isArray(comp.rounds) ? comp.rounds : [];
    const candidates = [...rounds].reverse();
    const accepted = candidates.find((item) => item && item.accepted && item.metrics);
    if (accepted) return accepted.metrics;
    const withMetrics = candidates.find((item) => item && item.metrics);
    if (withMetrics) return withMetrics.metrics;
    const loopFinal = comp.loop_trace && comp.loop_trace.final && comp.loop_trace.final.metrics;
    return loopFinal || null;
  }

  function emitSeconds(raw) {
    const emit = raw && raw.emit;
    if (!emit) return null;
    let total = 0;
    let found = false;
    if (emit.dom_figma && Number.isFinite(Number(emit.dom_figma.seconds))) {
      total += Number(emit.dom_figma.seconds);
      found = true;
    }
    if (emit.figma_export && !emit.figma_export.reused_dom_export && Number.isFinite(Number(emit.figma_export.seconds))) {
      total += Number(emit.figma_export.seconds);
      found = true;
    }
    if (emit.axure && Array.isArray(emit.axure.runs)) {
      for (const run of emit.axure.runs) {
        if (run && Number.isFinite(Number(run.seconds))) {
          total += Number(run.seconds);
          found = true;
        }
      }
    }
    return found ? total : null;
  }

  function renderLedger() {
    if (!ledgerCard) return;
    const job = state.selectedJob;
    if (!job) {
      ledgerCard.innerHTML = '';
      return;
    }
    const reportEnvelope = state.selectedReport;
    const summary = (reportEnvelope && reportEnvelope.result_summary) || job.result_summary || null;
    const raw = (reportEnvelope && reportEnvelope.report) || null;
    const source = reportEnvelope && reportEnvelope.source;
    if (!summary || (!summary.report_type && !raw)) {
      const waiting = job.status === 'queued' || job.status === 'running';
      ledgerCard.innerHTML = `
        <div class="card-head">
          <div class="card-title">${icon('i-activity')}指标账本</div>
          <span class="card-tag">${waiting ? 'waiting' : 'no report'}</span>
        </div>
        <div class="ledger-empty">${waiting ? '任务运行中，完成后自动汇总指标：Ref→Figma / b→f / Ref→browser、可编辑率、耗时拆解、折后成本与 Axure 控件数。' : '当前任务暂无指标报告（失败或未进入发射阶段）。'}</div>
      `;
      return;
    }
    const figRef = summary.figma_vs_ref || null;
    const figBrowser = summary.figma_vs_browser || null;
    const refBrowser = findRefBrowserMetrics(raw);
    const quality = summary.quality || {};
    const editability = summary.editability ?? quality.editability;
    const completeness = summary.text_completeness ?? quality.text_completeness;
    const elements = summary.elements ?? quality.elements;
    const totalSeconds = summary.total_seconds ?? summary.duration_seconds;
    const perception = summary.perception_seconds ?? (raw && raw.pack && raw.pack.perception_seconds);
    const llm = raw && raw.cost && Number.isFinite(Number(raw.cost.vlm_seconds_total)) ? Number(raw.cost.vlm_seconds_total) : null;
    const emit = emitSeconds(raw);
    const breakdown = [
      perception !== null && perception !== undefined ? `感知 ${Number(perception).toFixed(1)}s` : null,
      llm !== null ? `模型 ${llm.toFixed(1)}s` : null,
      emit !== null ? `发射 ${emit.toFixed(1)}s` : null,
    ].filter(Boolean).join(' · ') || '暂无分项';
    const axure = summary.axure || {};
    const axureWidgets = summary.axure_widgets ?? axure.widgets;
    let axureSub = '—';
    if (axure.identical === true) axureSub = '双跑一致';
    else if (axure.identical === false) axureSub = '双跑不一致';
    else if (axure.comparison_ok || axure.integrity_ok) axureSub = '校验通过';
    if (axure.content_mismatches !== null && axure.content_mismatches !== undefined) {
      axureSub += ` · 错配 ${axure.content_mismatches}`;
    }
    const cost = summary.cost_usd;
    const rawCost = summary.raw_cost_usd;
    let costSub = '零 Token';
    if (cost !== null && cost !== undefined && Number(cost) > 0) {
      costSub = rawCost !== null && rawCost !== undefined && Number(rawCost) > Number(cost)
        ? `原价 ${formatMoney(rawCost)}`
        : '折后价';
    } else if (cost === null || cost === undefined) {
      costSub = '—';
    }
    const scoreTile = (label, metric, fallbackSub) => {
      if (!metric) {
        return `<div class="metric"><div class="metric-label">${escapeHtml(label)}</div><div class="metric-value">—</div><div class="metric-sub">${escapeHtml(fallbackSub || '暂无数据')}</div></div>`;
      }
      const within30 = Number(metric.within30);
      const within15 = metric.within15 !== null && metric.within15 !== undefined ? Number(metric.within15) : null;
      const mean = metric.mean !== null && metric.mean !== undefined ? Number(metric.mean) : null;
      const value = Number.isFinite(within30) ? `${within30.toFixed(1)}%` : '—';
      const subParts = [];
      if (within15 !== null && Number.isFinite(within15)) subParts.push(`w15 ${within15.toFixed(1)}%`);
      if (mean !== null && Number.isFinite(mean)) subParts.push(`mean ${mean.toFixed(1)}`);
      return `<div class="metric is-accent"><div class="metric-label">${escapeHtml(label)}</div><div class="metric-value">${escapeHtml(value)}</div><div class="metric-sub">${escapeHtml(subParts.join(' · ') || '—')}</div></div>`;
    };
    const editValue = formatPercent(editability);
    const compValue = formatPercent(completeness);
    const costValue = formatMoney(cost);
    const totalValue = formatDuration(totalSeconds);
    const tiles = [
      `<div class="metric"><div class="metric-label">总耗时</div><div class="metric-value">${escapeHtml(totalValue)}</div><div class="metric-sub" title="${escapeAttr(breakdown)}">${escapeHtml(breakdown)}</div></div>`,
      scoreTile('Ref→Figma', figRef, '暂无 Figma 导出'),
      scoreTile('b→f', figBrowser, '浏览器稿→Figma'),
      scoreTile('Ref→browser', refBrowser, '暂无浏览器稿分数'),
      `<div class="metric"><div class="metric-label">可编辑率</div><div class="metric-value">${escapeHtml(editValue)}</div><div class="metric-sub">文案完整 ${escapeHtml(compValue)}</div></div>`,
      `<div class="metric"><div class="metric-label">折后成本</div><div class="metric-value">${escapeHtml(costValue)}</div><div class="metric-sub">${escapeHtml(costSub)}</div></div>`,
      `<div class="metric"><div class="metric-label">Axure 控件</div><div class="metric-value">${axureWidgets === null || axureWidgets === undefined ? '—' : escapeHtml(axureWidgets)}</div><div class="metric-sub">${escapeHtml(axureSub)}</div></div>`,
      `<div class="metric"><div class="metric-label">元素数</div><div class="metric-value">${elements === null || elements === undefined ? '—' : escapeHtml(elements)}</div><div class="metric-sub">${escapeHtml(routeLabel(job.route))} · ${escapeHtml(String(job.tool || '').toUpperCase())}</div></div>`,
    ];
    ledgerCard.innerHTML = `
      <div class="card-head">
        <div class="card-title">${icon('i-activity')}指标账本</div>
        <span class="card-tag">${escapeHtml(source || summary.report_type || 'report')}</span>
      </div>
      <div class="metric-grid">${tiles.join('')}</div>
      <div class="ledger-note" title="指标口径来自 hybrid_report.json / manifest.json / 12_design.json">${escapeHtml(summary.winner_label ? `胜出稿 ${summary.winner_label}` : `路线 ${routeLabel(job.route)}${job.preset ? ` · ${job.preset}` : ''}${job.tier ? ` · ${job.tier}` : ''}`)}${summary.tier_degraded ? ' · 档位已降级' : ''}</div>
    `;
  }

  function notifyContext() {
    if (typeof onContext === 'function') {
      onContext({
        job: state.selectedJob,
        artifacts: state.selectedArtifacts,
        report: state.selectedReport,
      });
    }
  }

  function renderLogs() {
    if (logOutput) {
      logOutput.textContent = state.logLines.length ? state.logLines.join('\n') : '（暂无日志输出）';
      if (logAutoscroll && logAutoscroll.checked) {
        logOutput.scrollTop = logOutput.scrollHeight;
      }
    }
  }

  function scheduleLogsRefresh() {
    if (logPanel && logPanel.open) loadLogs();
  }

  async function loadLogs() {
    const job = state.selectedJob;
    if (!job || !logPanel || !logPanel.open) return;
    const jobId = job.id;
    try {
      const data = await getLogs(jobId, state.logStream, 500);
      if (!state.selectedJob || state.selectedJob.id !== jobId) return;
      state.logLines = data.lines || [];
      if (logMeta) {
        logMeta.textContent = `${state.logStream} · ${state.logLines.length} 行${data.truncated ? ' · 已截断' : ''}`;
      }
      renderLogs();
    } catch (err) {
      if (state.selectedJob && state.selectedJob.id === jobId) {
        if (logMeta) logMeta.textContent = `${state.logStream} · 加载失败`;
        if (logOutput) logOutput.textContent = (err && (err.detail || err.message)) || '日志加载失败';
      }
    }
  }

  function clearLogTimer() {
    if (state.logTimer) {
      window.clearInterval(state.logTimer);
      state.logTimer = null;
    }
  }

  function ensureLogPolling() {
    clearLogTimer();
    const job = state.selectedJob;
    if (!job || !logPanel || !logPanel.open) return;
    if (job.status === 'queued' || job.status === 'running') {
      state.logTimer = window.setInterval(() => {
        if (!state.selectedJob || state.selectedJob.status !== 'running' && state.selectedJob.status !== 'queued') {
          clearLogTimer();
          return;
        }
        loadLogs();
      }, 1500);
    }
  }

  // ── SSE 订阅 ─────────────────────────────────────────────
  function setSseStatus(text, cls = '') {
    if (!sseStatus) return;
    sseStatus.textContent = text;
    sseStatus.className = `sse-status${cls ? ` ${cls}` : ''}`;
  }

  function closeEventSource() {
    if (state.eventSource) {
      try {
        state.eventSource.close();
      } catch {
        /* ignore */
      }
      state.eventSource = null;
    }
  }

  function connectSSE(job) {
    closeEventSource();
    if (!job) return;
    if (state.sseFinished.has(job.id)) {
      setSseStatus('● 已结束', 'is-off');
      return;
    }
    const afterId = state.lastEventIds.get(job.id) || 0;
    let source;
    try {
      source = new EventSource(eventsUrl(job.id, afterId));
    } catch {
      setSseStatus('● SSE 不可用', 'is-wait');
      return;
    }
    state.eventSource = source;
    setSseStatus('● 连接中…', 'is-wait');

    source.addEventListener('open', () => {
      if (state.eventSource !== source) return;
      setSseStatus('● SSE 实时', 'is-live');
    });

    const remember = (event) => {
      const id = Number(event.lastEventId || 0);
      if (id > 0) state.lastEventIds.set(job.id, id);
    };

    source.addEventListener('status', (event) => {
      if (state.eventSource !== source) return;
      remember(event);
      let data = {};
      try {
        data = JSON.parse(event.data || '{}');
      } catch {
        data = {};
      }
      if (data.message) state.stageMessages.set(job.id, String(data.message));
      if (state.selectedJob && state.selectedJob.id === job.id) {
        if (data.status) {
          state.selectedJob.status = data.status;
          if (data.stage && data.status === 'running') state.selectedJob.stage = data.stage;
          upsertCachedJob({ ...state.selectedJob });
          renderHeader();
          renderProgress();
          renderList();
        }
      }
    });

    source.addEventListener('stage', (event) => {
      if (state.eventSource !== source) return;
      remember(event);
      let data = {};
      try {
        data = JSON.parse(event.data || '{}');
      } catch {
        data = {};
      }
      if (data.stage) {
        if (data.stage !== 'done') state.runtimeStages.set(job.id, data.stage);
        if (!state.selectedJob || state.selectedJob.id !== job.id) return;
        if (data.message) state.stageMessages.set(job.id, String(data.message));
        if (state.selectedJob.status === 'running') state.selectedJob.stage = data.stage;
        renderProgress();
      }
    });

    source.addEventListener('artifact', (event) => {
      if (state.eventSource !== source) return;
      remember(event);
      if (state.selectedJob && state.selectedJob.id === job.id) {
        if (state.artifactTimer) window.clearTimeout(state.artifactTimer);
        state.artifactTimer = window.setTimeout(() => refreshArtifactsOnly(job.id), 220);
      }
    });

    source.addEventListener('done', (event) => {
      if (state.eventSource !== source) return;
      remember(event);
      let data = {};
      try {
        data = JSON.parse(event.data || '{}');
      } catch {
        data = {};
      }
      closeEventSource();
      state.sseFinished.add(job.id);
      if (state.selectedJob && state.selectedJob.id === job.id) {
        setSseStatus('● 已结束', 'is-off');
      }
      handleJobDone(job.id, data);
    });

    source.onerror = () => {
      if (state.eventSource !== source) return;
      if (state.sseFinished.has(job.id)) {
        closeEventSource();
        setSseStatus('● 已结束', 'is-off');
        return;
      }
      setSseStatus('● 重连中…', 'is-wait');
    };
  }

  async function handleJobDone(jobId, data) {
    const isSelected = state.selectedJobId === jobId;
    const status = data.status || 'succeeded';
    const summary = data.summary || null;
    if (isSelected && state.selectedJob) {
      state.selectedJob.status = status;
      state.selectedJob.stage = 'done';
      if (data.error) state.selectedJob.error = data.error;
      if (summary) state.selectedJob.result_summary = summary;
      const token = state.loadToken;
      try {
        const fresh = await getJob(jobId);
        if (state.selectedJobId !== jobId || token !== state.loadToken) {
          // 用户已切换任务，仅同步缓存
          upsertCachedJob(fresh);
          refreshList({ silent: true });
          return;
        }
        state.selectedJob = fresh;
        upsertCachedJob(fresh);
        renderHeader();
        renderProgress();
        await loadExtras(fresh, token);
        clearLogTimer();
        if (logPanel && logPanel.open) {
          await loadLogs();
        }
      } catch (err) {
        toast((err && (err.detail || err.message)) || '任务结果刷新失败', 'error');
      }
      if (status === 'succeeded') {
        const cost = summary && summary.cost_usd;
        const suffix = Number.isFinite(Number(cost)) && Number(cost) > 0 ? ` · 成本 $${Number(cost).toFixed(4)}` : '';
        toast(`任务完成 · ${String(jobId).slice(0, 6)}${suffix}`, 'success');
      } else if (status === 'failed') {
        toast(data.error || `任务失败 · ${String(jobId).slice(0, 6)}`, 'error', 4500);
      } else if (status === 'cancelled') {
        toast(`任务已取消 · ${String(jobId).slice(0, 6)}`, 'info');
      } else if (status === 'interrupted') {
        toast(`任务已中断 · ${String(jobId).slice(0, 6)}`, 'warn', 4500);
      }
    }
    refreshList({ silent: true });
  }

  // ── 数据加载 ─────────────────────────────────────────────
  async function refreshArtifactsOnly(jobId) {
    try {
      const data = await getArtifacts(jobId);
      if (!state.selectedJob || state.selectedJob.id !== jobId) return;
      state.selectedArtifacts = data.artifacts || [];
      notifyContext();
    } catch {
      /* ignore */
    }
  }

  async function loadExtras(job, token) {
    const jobId = job.id;
    let artifacts = [];
    try {
      const data = await getArtifacts(jobId);
      artifacts = data.artifacts || [];
    } catch {
      artifacts = [];
    }
    let reportEnvelope = null;
    const hasSummary = Boolean(job.result_summary);
    if (job.status === 'succeeded' || (hasSummary && (job.result_summary.report_type || job.result_summary.total_seconds !== undefined))) {
      try {
        reportEnvelope = await getReport(jobId);
      } catch {
        reportEnvelope = null;
      }
    }
    if (token !== state.loadToken || state.selectedJobId !== jobId) return;
    state.selectedArtifacts = artifacts;
    state.selectedReport = reportEnvelope;
    renderLedger();
    notifyContext();
  }

  function resetDetailForJob(job) {
    state.selectedReport = null;
    state.selectedArtifacts = [];
    state.logLines = [];
    clearLogTimer();
    if (logPanel && logPanel.open) {
      if (logMeta) logMeta.textContent = '加载中…';
      if (logOutput) logOutput.textContent = '（加载日志中…）';
    } else {
      if (logMeta) logMeta.textContent = '点击展开';
      if (logOutput) logOutput.textContent = '（展开后加载日志）';
    }
    renderHeader();
    renderProgress();
    renderLedger();
    notifyContext();
    if (job) setSseStatus('● 连接中…', 'is-wait');
  }

  async function selectJob(jobId, { force = false } = {}) {
    if (!jobId) return;
    const jobKey = String(jobId);
    if (!force && state.selectedJobId === jobKey && state.selectedJob) {
      // 同任务重复点击：刷新一次数据即可
      try {
        const fresh = await getJob(jobKey);
        state.selectedJob = fresh;
        upsertCachedJob(fresh);
        renderHeader();
        renderProgress();
        await loadExtras(fresh, state.loadToken);
      } catch {
        /* ignore */
      }
      return;
    }
    const token = ++state.loadToken;
    closeEventSource();
    state.selectedJobId = jobKey;
    const cached = jobSummaryFromCache(jobKey);
    state.selectedJob = cached ? { ...cached } : null;
    renderList();
    if (cached) {
      state.selectedJob = { ...cached };
      // 保留已完成任务里已有的 result_summary
      renderHeader();
      renderProgress();
      renderLedger();
      notifyContext();
    } else {
      if (detailEmpty) {
        detailEmpty.classList.remove('hidden');
        detailEmpty.querySelector('.empty-title').textContent = '正在加载任务…';
      }
      if (detailContent) detailContent.classList.add('hidden');
    }
    try {
      const job = await getJob(jobKey);
      if (token !== state.loadToken || state.selectedJobId !== jobKey) return;
      state.selectedJob = job;
      upsertCachedJob(job);
      if (detailEmpty) {
        detailEmpty.querySelector('.empty-title').textContent = '还没有选中的任务';
      }
      resetDetailForJob(job);
      connectSSE(job);
      await loadExtras(job, token);
      if (logPanel && logPanel.open) {
        loadLogs();
        ensureLogPolling();
      }
    } catch (err) {
      if (token !== state.loadToken) return;
      toast((err && (err.detail || err.message)) || '加载任务详情失败', 'error');
    }
  }

  // ── 操作 ─────────────────────────────────────────────────
  async function handleCancel() {
    const job = state.selectedJob;
    if (!job || state.actionBusy) return;
    if (!(job.status === 'queued' || job.status === 'running')) return;
    state.actionBusy = true;
    if (detailCancel) detailCancel.disabled = true;
    try {
      const updated = await cancelJob(job.id);
      toast(updated.status === 'cancelled' ? '任务已取消' : '已请求取消，正在终止进程树…', 'info');
      await refreshList({ silent: true });
      await selectJob(job.id, { force: true });
    } catch (err) {
      toast((err && (err.detail || err.message)) || '取消任务失败', 'error');
    } finally {
      state.actionBusy = false;
      if (detailCancel) detailCancel.disabled = false;
    }
  }

  async function handleRetry() {
    const job = state.selectedJob;
    if (!job || state.actionBusy) return;
    state.actionBusy = true;
    if (detailRetry) detailRetry.disabled = true;
    try {
      const newJob = await retryJob(job.id);
      toast(`已创建重试任务 · #${String(newJob.id).slice(0, 6)}`, 'success');
      await refreshList({ silent: true });
      await selectJob(newJob.id);
    } catch (err) {
      toast((err && (err.detail || err.message)) || '重试失败', 'error');
    } finally {
      state.actionBusy = false;
      if (detailRetry) detailRetry.disabled = false;
    }
  }

  function bindEvents() {
    if (jobList) {
      jobList.addEventListener('click', (event) => {
        const item = event.target.closest('[data-job-id]');
        if (item) selectJob(item.dataset.jobId);
      });
    }
    if (jobFilter) {
      jobFilter.addEventListener('change', () => {
        state.filter = jobFilter.value;
        refreshList({ silent: false });
      });
    }
    if (jobsRefresh) {
      jobsRefresh.addEventListener('click', () => refreshList({ silent: false }));
    }
    if (detailCancel) detailCancel.addEventListener('click', handleCancel);
    if (detailRetry) detailRetry.addEventListener('click', handleRetry);

    if (logPanel) {
      logPanel.addEventListener('toggle', () => {
        if (logPanel.open) {
          loadLogs();
          ensureLogPolling();
        } else {
          clearLogTimer();
        }
      });
    }
    if (logStreamSegment) {
      logStreamSegment.addEventListener('click', (event) => {
        const button = event.target.closest('[data-stream]');
        if (!button || button.dataset.stream === state.logStream) return;
        state.logStream = button.dataset.stream;
        logStreamSegment.querySelectorAll('[data-stream]').forEach((btn) => {
          btn.classList.toggle('active', btn.dataset.stream === state.logStream);
        });
        loadLogs();
      });
    }
    if (logRefresh) {
      logRefresh.addEventListener('click', () => loadLogs());
    }
    if (logCopy) {
      logCopy.addEventListener('click', async () => {
        const text = state.logLines.join('\n');
        if (!text) {
          toast('暂无日志可复制', 'info');
          return;
        }
        const ok = await copyText(text);
        toast(ok ? `已复制 ${state.logLines.length} 行 ${state.logStream} 日志` : '复制失败，请手动选择文本', ok ? 'success' : 'warn');
      });
    }
  }

  function start() {
    bindEvents();
    refreshList({ silent: true, autoSelect: true });
    if (state.listTimer) window.clearInterval(state.listTimer);
    state.listTimer = window.setInterval(() => {
      if (!document.hidden) refreshList({ silent: true });
    }, 5000);
  }

  function stop() {
    closeEventSource();
    clearLogTimer();
    if (state.listTimer) window.clearInterval(state.listTimer);
    if (state.artifactTimer) window.clearTimeout(state.artifactTimer);
  }

  return {
    start,
    stop,
    refreshList,
    selectJob,
    getSelectedJob: () => state.selectedJob,
  };
}
