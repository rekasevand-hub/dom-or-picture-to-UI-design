/* 任务队列 + 详情动作条 / 内联步骤 / 单行指标带 / SSE / 底部日志抽屉 */

import {
  cancelJob,
  eventsUrl,
  getArtifacts,
  getJob,
  getLogs,
  getReport,
  listJobs,
  retryJob,
  submitFeedback,
} from './api.js';
import {
  copyText,
  escapeHtml,
  formatBytes,
  formatDuration,
  formatMoney,
  formatPercent,
  formatTime,
  icon,
  routeShort,
  STAGE_INDEX,
  STAGE_META,
  STAGE_ORDER,
  statusDotClass,
  statusLabel,
  stageLabel,
  TERMINAL_STATUSES,
  toast,
} from './ui.js';

function escapeAttr(value) {
  return escapeHtml(value).replace(/\n/g, ' ');
}

export function createJobsController({ onContext, onQueueChange } = {}) {
  const jobList = document.getElementById('job-list');
  const jobCount = document.getElementById('job-count');
  const jobFilter = document.getElementById('job-filter');
  const jobsRefresh = document.getElementById('jobs-refresh');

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
  const logToggle = document.getElementById('log-toggle');
  const logMeta = document.getElementById('log-meta');
  const logOutput = document.getElementById('log-output');
  const logStreamSegment = document.getElementById('log-stream-segment');
  const logAutoscroll = document.getElementById('log-autoscroll');
  const logRefresh = document.getElementById('log-refresh');
  const logCopy = document.getElementById('log-copy');

  const feedbackGroup = document.getElementById('feedback-group');
  const fbUp = document.getElementById('feedback-btn-up');
  const fbDown = document.getElementById('feedback-btn-down');
  const fbPopover = document.getElementById('feedback-popover');
  const fbClose = document.getElementById('feedback-close');
  const fbTags = document.getElementById('feedback-tags');
  const fbNote = document.getElementById('feedback-note');
  const fbError = document.getElementById('feedback-error');
  const fbCount = document.getElementById('feedback-count');
  const fbSubmit = document.getElementById('feedback-submit');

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
    liveJobs: new Set(),
    lastEventIds: new Map(),
    runtimeStages: new Map(),
    stageMessages: new Map(),
    logOpen: false,
    logStream: 'stdout',
    logLines: [],
    logCounts: { stdout: 0, stderr: 0 },
    logCountsLoaded: false,
    logTimer: null,
    artifactTimer: null,
    listTimer: null,
    actionBusy: false,
    feedbackOpen: false,
    feedbackBusy: false,
  };

  function notifyQueueChange() {
    if (typeof onQueueChange === 'function') onQueueChange();
  }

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
    if (summary && summary.total_seconds !== null && summary.total_seconds !== undefined) {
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

  // ── 任务列表（Linear 风高密度两行） ──────────────────────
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
        const summary = job.result_summary || {};
        const dur = summary.total_seconds !== null && summary.total_seconds !== undefined
          ? formatDuration(summary.total_seconds)
          : durationOf(job);
        const toolText = String(job.tool || '').toUpperCase();
        const presetBits = [job.preset, job.tier].filter(Boolean).join(' · ');
        const pos = job.status === 'queued' && job.queue_position
          ? `<span class="job-pos">排队 #${escapeHtml(job.queue_position)}</span>`
          : '';
        return `
          <button type="button" class="job-item ${selected ? 'is-selected' : ''}" data-job-id="${escapeAttr(job.id)}" role="listitem" aria-pressed="${selected ? 'true' : 'false'}">
            <span class="job-row1">
              <span class="${statusDotClass(job.status)}"></span>
              <span class="job-id">#${escapeHtml(String(job.id).slice(0, 6))}</span>
              <span class="job-route">${escapeHtml(routeShort(job.route))}</span>
              <span class="job-tool">${escapeHtml(toolText)}</span>
              <span class="job-dur">${escapeHtml(dur)}</span>
            </span>
            <span class="job-row2">
              <span class="job-sub">${escapeHtml(job.submitted_by || 'anonymous')}${presetBits ? ` · ${escapeHtml(presetBits)}` : ''}</span>
              ${pos}
              <span class="job-time">${escapeHtml(formatTime(job.created_at))}</span>
            </span>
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
          state.selectedJob = {
            ...state.selectedJob,
            ...cached,
            result_summary: state.selectedJob.result_summary || cached.result_summary,
          };
        }
      }
      if (autoSelect && !state.selectedJobId && state.jobs.length > 0) {
        selectJob(state.jobs[0].id);
      }
    } catch (err) {
      if (!silent) toast((err && (err.detail || err.message)) || '任务列表刷新失败', 'error');
    }
  }

  // ── 动作条 / 步骤 / 错误 ─────────────────────────────────
  function effectiveStage(job) {
    if (!job) return 'queued';
    if (job.status === 'succeeded') return 'done';
    if (job.status === 'queued') return 'queued';
    if (job.status === 'running') return job.stage === 'done' ? 'preparing' : job.stage || 'preparing';
    return state.runtimeStages.get(job.id) || (job.stage && job.stage !== 'done' ? job.stage : 'preparing');
  }

  function completionSummary(job) {
    if (!job) return '';
    const summary = job.result_summary || {};
    const dur = summary.total_seconds ?? (job.started_at && job.finished_at ? Math.max(0, job.finished_at - job.started_at) : null);
    if (job.status === 'succeeded') return dur !== null && dur !== undefined ? `已完成 · ${formatDuration(dur)}` : '已完成';
    if (job.status === 'failed') return `失败于 ${stageLabel(effectiveStage(job))}`;
    if (job.status === 'cancelled') return '已取消';
    if (job.status === 'interrupted') return '已中断';
    if (job.status === 'queued') return '排队中 · 等待前序任务';
    if (job.status === 'running') {
      const msg = state.stageMessages.get(job.id);
      if (msg) return msg;
      return `当前阶段 · ${stageLabel(effectiveStage(job))}`;
    }
    return '';
  }

  function renderHeader() {
    const job = state.selectedJob;
    if (!job) {
      if (detailId) detailId.textContent = '未选择任务';
      if (detailStatus) {
        detailStatus.className = 'status-inline';
        detailStatus.innerHTML = '';
      }
      if (detailRoute) detailRoute.textContent = '';
      if (detailTool) detailTool.textContent = '';
      if (detailSubmitter) detailSubmitter.textContent = '';
      if (detailTime) detailTime.textContent = '';
      if (progressTrack) progressTrack.innerHTML = '';
      if (stageMessage) stageMessage.textContent = '从左侧提交任务开始';
      if (detailCancel) detailCancel.classList.add('hidden');
      if (detailRetry) detailRetry.classList.add('hidden');
      if (detailError) {
        detailError.classList.add('hidden');
        detailError.innerHTML = '';
      }
      if (ledgerCard) {
        ledgerCard.classList.add('hidden');
        ledgerCard.innerHTML = '';
      }
      if (sseStatus) {
        sseStatus.textContent = '';
        sseStatus.className = 'sse-status';
      }
      return;
    }
    if (detailId) detailId.textContent = `#${String(job.id).slice(0, 8)}`;
    if (detailStatus) {
      detailStatus.className = `status-inline is-${job.status}`;
      detailStatus.innerHTML = `<span class="${statusDotClass(job.status)}"></span><span>${escapeHtml(statusLabel(job.status))}</span>`;
    }
    if (detailRoute) detailRoute.textContent = routeShort(job.route);
    if (detailTool) detailTool.textContent = String(job.tool || '').toUpperCase();
    if (detailSubmitter) detailSubmitter.textContent = job.submitted_by ? `@${job.submitted_by}` : '';
    if (detailTime) detailTime.textContent = `提交 ${formatTime(job.created_at)}`;
    const isTerminal = TERMINAL_STATUSES.has(job.status);
    if (detailCancel) detailCancel.classList.toggle('hidden', !(job.status === 'queued' || job.status === 'running'));
    if (detailRetry) detailRetry.classList.toggle('hidden', !isTerminal);
  }

  function renderProgress() {
    const job = state.selectedJob;
    if (!job || !progressTrack) return;
    const current = effectiveStage(job);
    const currentIdx = STAGE_INDEX[current] !== undefined ? STAGE_INDEX[current] : 0;
    const terminal = TERMINAL_STATUSES.has(job.status);
    const failed = job.status === 'failed' || job.status === 'interrupted';
    const cancelled = job.status === 'cancelled';
    const skipped = job.route !== 'hybrid' ? new Set(['r1', 'loop']) : new Set();
    progressTrack.innerHTML = STAGE_ORDER.map((stage) => {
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
      return `<div class="stage-node ${cls}" data-stage="${stage}" title="${escapeAttr(meta.full)}"><span class="stage-dot"></span><span class="stage-label">${escapeHtml(meta.label)}</span></div>`;
    }).join('');
    if (stageMessage) stageMessage.textContent = completionSummary(job);
  }

  function renderError() {
    if (!detailError) return;
    const job = state.selectedJob;
    if (!job || !job.error) {
      detailError.classList.add('hidden');
      detailError.innerHTML = '';
      return;
    }
    const err = job.status === 'failed';
    detailError.className = `detail-error ${err ? 'is-err' : 'is-warn'}`;
    detailError.innerHTML = `<span class="dot ${err ? 'err' : 'warn'}"></span><span class="de-stage">${escapeHtml(stageLabel(effectiveStage(job)))}</span><span class="de-msg" title="${escapeAttr(job.error)}">${escapeHtml(job.error)}</span>`;
  }

  // ── 指标带（单行紧凑，只展示有数据的指标） ────────────────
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
    if (emit.figma_export && emit.figma_export.mode !== 'plan' && !emit.figma_export.reused_dom_export && Number.isFinite(Number(emit.figma_export.seconds))) {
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

  function metricTile(label, value, sub = '', title = '') {
    const titleAttr = title ? ` title="${escapeAttr(title)}"` : '';
    return `<div class="metric"${titleAttr}><span class="m-label">${escapeHtml(label)}</span><span class="m-value">${escapeHtml(value)}</span><span class="m-sub">${escapeHtml(sub)}</span></div>`;
  }

  function renderLedger() {
    if (!ledgerCard) return;
    const job = state.selectedJob;
    if (!job) {
      ledgerCard.classList.add('hidden');
      ledgerCard.innerHTML = '';
      return;
    }
    ledgerCard.classList.remove('hidden');
    const reportEnvelope = state.selectedReport;
    const summary = (reportEnvelope && reportEnvelope.result_summary) || job.result_summary || null;
    const raw = (reportEnvelope && reportEnvelope.report) || null;
    if (!summary || (!summary.report_type && !raw)) {
      const waiting = job.status === 'queued' || job.status === 'running';
      ledgerCard.innerHTML = `<div class="metrics-empty">${waiting ? '任务运行中，完成后汇总耗时 / 可编辑率 / 成本 / Axure 控件' : '暂无指标报告'}</div>`;
      return;
    }
    const figRef = summary.figma_vs_ref || null;
    const figBrowser = summary.figma_vs_browser || null;
    const refBrowser = findRefBrowserMetrics(raw);
    const quality = summary.quality || {};
    const editability = summary.editability ?? quality.editability;
    const completeness = summary.text_completeness ?? quality.text_completeness;
    const elements = summary.elements ?? quality.elements;
    const totalSeconds = summary.total_seconds ?? summary.duration_seconds
      ?? (job.started_at && job.finished_at ? Math.max(0, job.finished_at - job.started_at) : null);
    const perception = summary.perception_seconds ?? (raw && raw.pack && raw.pack.perception_seconds);
    const llm = raw && raw.cost && Number.isFinite(Number(raw.cost.vlm_seconds_total)) ? Number(raw.cost.vlm_seconds_total) : null;
    const emit = emitSeconds(raw);
    let breakdown = [
      perception !== null && perception !== undefined ? `感知 ${Number(perception).toFixed(1)}s` : null,
      llm !== null ? `模型 ${llm.toFixed(1)}s` : null,
      emit !== null ? `发射 ${emit.toFixed(1)}s` : null,
    ].filter(Boolean).join(' · ');
    if (!breakdown && (summary.cost_usd === null || summary.cost_usd === undefined || Number(summary.cost_usd) === 0)) {
      breakdown = '零 Token · 无模型调用';
    }

    const tiles = [];
    if (totalSeconds !== null && totalSeconds !== undefined) {
      tiles.push(metricTile('总耗时', formatDuration(totalSeconds), breakdown, breakdown || '总耗时'));
    }
    const scoreTile = (label, metric) => {
      if (!metric) return null;
      const within30 = Number(metric.within30);
      if (!Number.isFinite(within30)) return null;
      const parts = [];
      if (metric.within15 !== null && metric.within15 !== undefined && Number.isFinite(Number(metric.within15))) {
        parts.push(`w15 ${Number(metric.within15).toFixed(1)}%`);
      }
      if (metric.mean !== null && metric.mean !== undefined && Number.isFinite(Number(metric.mean))) {
        parts.push(`mean ${Number(metric.mean).toFixed(1)}`);
      }
      return metricTile(label, `${within30.toFixed(1)}%`, parts.join(' · ') || 'w30');
    };
    for (const [label, metric] of [['Ref→Figma', figRef], ['b→f', figBrowser], ['Ref→browser', refBrowser]]) {
      const tile = scoreTile(label, metric);
      if (tile) tiles.push(tile);
    }
    if (editability !== null && editability !== undefined) {
      tiles.push(metricTile('可编辑率', formatPercent(editability), elements !== null && elements !== undefined ? `元素 ${elements}` : ''));
    }
    if (completeness !== null && completeness !== undefined) {
      tiles.push(metricTile('文案完整率', formatPercent(completeness), ''));
    }
    const cost = summary.cost_usd;
    if (cost !== null && cost !== undefined) {
      let costSub = '零 Token';
      const rawCost = summary.raw_cost_usd;
      if (Number(cost) > 0) {
        costSub = rawCost !== null && rawCost !== undefined && Number(rawCost) > Number(cost)
          ? `原价 ${formatMoney(rawCost)}`
          : '折后价';
      }
      tiles.push(metricTile('折后成本', formatMoney(cost), costSub));
    }
    const figmaPlan = summary.figma_plan || null;
    if (figmaPlan && (figmaPlan.ops !== undefined || figmaPlan.images !== undefined)) {
      const planOps = Number(figmaPlan.ops || 0);
      const planImages = Number(figmaPlan.images || 0);
      const planFonts = Number(figmaPlan.fonts || 0);
      const planSize = figmaPlan.size_bytes ? formatBytes(figmaPlan.size_bytes) : '';
      tiles.push(
        metricTile(
          'Figma 计划包',
          `${planOps} ops · ${planImages} 图`,
          planSize ? `字体 ${planFonts} · ${planSize}` : `字体 ${planFonts}`,
          'figma_plan.json 无头导入包（与 Figma 批次物化同源）'
        )
      );
    }
    const axure = summary.axure || {};
    const axureWidgets = summary.axure_widgets ?? axure.widgets;
    if (axureWidgets !== null && axureWidgets !== undefined) {
      let axureSub = 'Axure 产物';
      if (axure.identical === true) axureSub = '双跑一致';
      else if (axure.identical === false) axureSub = '双跑不一致';
      else if (axure.comparison_ok || axure.integrity_ok) axureSub = '校验通过';
      if (axure.content_mismatches !== null && axure.content_mismatches !== undefined) {
        axureSub += ` · 错配 ${axure.content_mismatches}`;
      }
      tiles.push(metricTile('Axure 控件', String(axureWidgets), axureSub));
    }
    if (elements !== null && elements !== undefined) {
      tiles.push(metricTile('元素数', String(elements), `${routeShort(job.route)} · ${String(job.tool || '').toUpperCase()}`));
    }
    ledgerCard.innerHTML = tiles.length
      ? tiles.join('')
      : `<div class="metrics-empty">暂无可展示指标</div>`;
  }

  // ── 用户轻量反馈（赞 / 踩） ───────────────────────────────
  function setFeedbackError(message) {
    if (!fbError) return;
    if (!message) {
      fbError.classList.add('hidden');
      fbError.textContent = '';
      return;
    }
    fbError.textContent = message;
    fbError.classList.remove('hidden');
  }

  function selectedFeedbackTags() {
    if (!fbTags) return [];
    return Array.from(fbTags.querySelectorAll('.fb-tag.is-active')).map((el) => el.dataset.fbTag);
  }

  function applyFeedbackControls(feedback) {
    if (fbUp) {
      const active = Boolean(feedback && feedback.verdict === 'up');
      fbUp.classList.toggle('is-active', active);
      fbUp.setAttribute('aria-pressed', active ? 'true' : 'false');
    }
    if (fbDown) {
      const active = Boolean(feedback && feedback.verdict === 'down');
      fbDown.classList.toggle('is-active', active);
      fbDown.setAttribute('aria-pressed', active ? 'true' : 'false');
    }
  }

  function updateFeedbackCount() {
    if (fbCount && fbNote) fbCount.textContent = `${fbNote.value.length}/500`;
  }

  function fillFeedbackPopover() {
    const job = state.selectedJob;
    const feedback = job && job.feedback && job.feedback.verdict === 'down' ? job.feedback : null;
    const tags = new Set(feedback && Array.isArray(feedback.tags) ? feedback.tags : []);
    if (fbTags) {
      fbTags.querySelectorAll('.fb-tag').forEach((el) => {
        el.classList.toggle('is-active', tags.has(el.dataset.fbTag));
      });
    }
    if (fbNote) fbNote.value = feedback && feedback.note ? String(feedback.note) : '';
    updateFeedbackCount();
    setFeedbackError('');
  }

  function closeFeedbackPopover() {
    state.feedbackOpen = false;
    if (fbPopover) fbPopover.classList.add('hidden');
    if (fbDown) fbDown.setAttribute('aria-expanded', 'false');
    setFeedbackError('');
  }

  function openFeedbackPopover() {
    if (!fbPopover || state.feedbackBusy) return;
    fillFeedbackPopover();
    fbPopover.classList.remove('hidden');
    state.feedbackOpen = true;
    if (fbDown) fbDown.setAttribute('aria-expanded', 'true');
    window.setTimeout(() => {
      if (fbNote) fbNote.focus();
    }, 20);
  }

  function setFeedbackBusy(busy) {
    state.feedbackBusy = Boolean(busy);
    if (fbSubmit) {
      fbSubmit.disabled = state.feedbackBusy;
      fbSubmit.textContent = state.feedbackBusy ? '提交中…' : '提交吐槽';
    }
    if (fbUp) fbUp.disabled = state.feedbackBusy;
    if (fbDown) fbDown.disabled = state.feedbackBusy;
  }

  function renderFeedback() {
    const job = state.selectedJob;
    const terminal = Boolean(job && TERMINAL_STATUSES.has(job.status));
    if (feedbackGroup) feedbackGroup.classList.toggle('hidden', !terminal);
    if (!terminal) {
      closeFeedbackPopover();
      applyFeedbackControls(null);
      return;
    }
    applyFeedbackControls(job.feedback || null);
  }

  async function submitJobFeedback(payload, successMessage) {
    const job = state.selectedJob;
    if (!job) return null;
    const jobId = job.id;
    const result = await submitFeedback(jobId, payload);
    const feedback = result && result.feedback ? result.feedback : null;
    if (state.selectedJob && state.selectedJob.id === jobId) {
      state.selectedJob.feedback = feedback;
      upsertCachedJob({ id: jobId, feedback });
      applyFeedbackControls(feedback);
    }
    if (successMessage) toast(successMessage, 'success', 2400);
    return feedback;
  }

  async function handleFeedbackUp() {
    const job = state.selectedJob;
    if (!job || state.feedbackBusy) return;
    closeFeedbackPopover();
    setFeedbackBusy(true);
    try {
      await submitJobFeedback({ verdict: 'up' }, '已记录：赞');
    } catch (err) {
      toast((err && (err.detail || err.message)) || '反馈提交失败', 'error');
    } finally {
      setFeedbackBusy(false);
    }
  }

  function handleFeedbackDown() {
    if (!state.selectedJob || state.feedbackBusy) return;
    if (state.feedbackOpen) closeFeedbackPopover();
    else openFeedbackPopover();
  }

  async function handleFeedbackSubmit() {
    if (!state.selectedJob || state.feedbackBusy) return;
    const note = fbNote ? fbNote.value.trim() : '';
    if (note.length > 500) {
      setFeedbackError('吐槽内容最多 500 字');
      return;
    }
    const tags = selectedFeedbackTags();
    if (!tags.length && !note) {
      setFeedbackError('请选择至少一个槽点标签，或填写吐槽内容');
      return;
    }
    setFeedbackBusy(true);
    setFeedbackError('');
    try {
      await submitJobFeedback({ verdict: 'down', tags, note }, '吐槽已记录，感谢反馈');
      closeFeedbackPopover();
    } catch (err) {
      setFeedbackError((err && (err.detail || err.message)) || '反馈提交失败');
    } finally {
      setFeedbackBusy(false);
    }
  }

  function renderDetail() {
    renderHeader();
    renderProgress();
    renderError();
    renderLedger();
    renderFeedback();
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

  // ── 日志抽屉 ─────────────────────────────────────────────
  function renderLogMeta() {
    if (!logMeta) return;
    const counts = state.logCounts;
    logMeta.textContent = `stdout ${counts.stdout} · stderr ${counts.stderr} 行`;
  }

  function syncLogStreamButtons() {
    if (!logStreamSegment) return;
    logStreamSegment.querySelectorAll('[data-stream]').forEach((btn) => {
      btn.classList.toggle('active', btn.dataset.stream === state.logStream);
    });
  }

  function renderLogs() {
    if (!logOutput) return;
    logOutput.textContent = state.logLines.length ? state.logLines.join('\n') : '（暂无日志）';
    if (logAutoscroll && logAutoscroll.checked) logOutput.scrollTop = logOutput.scrollHeight;
  }

  async function refreshLogs() {
    const job = state.selectedJob;
    if (!job) return;
    const jobId = job.id;
    try {
      const [outData, errData] = await Promise.all([
        getLogs(jobId, 'stdout', 500),
        getLogs(jobId, 'stderr', 500),
      ]);
      if (!state.selectedJob || state.selectedJob.id !== jobId) return;
      const outLines = outData.lines || [];
      const errLines = errData.lines || [];
      state.logCounts = { stdout: outLines.length, stderr: errLines.length };
      state.logCountsLoaded = true;
      // 展开时自动优先切到有日志的流
      if (state.logOpen && state.logStream === 'stdout' && outLines.length === 0 && errLines.length > 0) {
        state.logStream = 'stderr';
        syncLogStreamButtons();
      } else if (state.logOpen && state.logStream === 'stderr' && errLines.length === 0 && outLines.length > 0) {
        state.logStream = 'stdout';
        syncLogStreamButtons();
      }
      state.logLines = state.logStream === 'stderr' ? errLines : outLines;
      renderLogMeta();
      if (state.logOpen) renderLogs();
    } catch (err) {
      if (state.logOpen && logOutput) {
        logMeta.textContent = '日志加载失败';
        logOutput.textContent = (err && (err.detail || err.message)) || '日志加载失败';
      }
    }
  }

  function clearLogTimer() {
    if (state.logTimer) {
      window.clearInterval(state.logTimer);
      state.logTimer = null;
    }
  }

  function ensureLogTimer() {
    clearLogTimer();
    const job = state.selectedJob;
    if (!job || !(job.status === 'queued' || job.status === 'running')) return;
    const jobId = job.id;
    state.logTimer = window.setInterval(() => {
      const current = state.selectedJob;
      if (!current || current.id !== jobId || !(current.status === 'queued' || current.status === 'running')) {
        clearLogTimer();
        return;
      }
      refreshLogs();
    }, 2200);
  }

  function toggleLogs() {
    if (!state.selectedJob) return;
    state.logOpen = !state.logOpen;
    if (logPanel) logPanel.classList.toggle('is-open', state.logOpen);
    if (logToggle) logToggle.setAttribute('aria-expanded', state.logOpen ? 'true' : 'false');
    if (state.logOpen) refreshLogs();
  }

  function resetLogState() {
    clearLogTimer();
    state.logStream = 'stdout';
    state.logLines = [];
    state.logCounts = { stdout: 0, stderr: 0 };
    state.logCountsLoaded = false;
    syncLogStreamButtons();
    renderLogMeta();
    renderLogs();
  }

  // ── SSE 订阅 ─────────────────────────────────────────────
  function setSseStatus(text, cls = '') {
    if (!sseStatus) return;
    sseStatus.textContent = text;
    sseStatus.className = `sse-status${cls ? ` ${cls}` : ''}`;
  }

  function hideSseStatus() {
    if (!sseStatus) return;
    sseStatus.textContent = '';
    sseStatus.className = 'sse-status';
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
    if (TERMINAL_STATUSES.has(job.status) || state.sseFinished.has(job.id)) {
      hideSseStatus();
      return;
    }
    const afterId = state.lastEventIds.get(job.id) || 0;
    let source;
    try {
      source = new EventSource(eventsUrl(job.id, afterId));
    } catch {
      setSseStatus('● 不可用', 'is-wait');
      return;
    }
    state.eventSource = source;
    const liveEligible = job.status === 'queued' || job.status === 'running';
    if (liveEligible) state.liveJobs.add(job.id);
    setSseStatus('● 连接中', 'is-wait');

    source.addEventListener('open', () => {
      if (state.eventSource !== source) return;
      setSseStatus('● 实时', 'is-live');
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
          if (liveEligible && (data.status === 'queued' || data.status === 'running')) state.liveJobs.add(job.id);
          state.selectedJob.status = data.status;
          if (data.stage && data.status === 'running') state.selectedJob.stage = data.stage;
          upsertCachedJob({ ...state.selectedJob });
          renderHeader();
          renderProgress();
          renderList();
          notifyQueueChange();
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
      hideSseStatus();
      handleJobDone(job.id, data);
    });

    source.onerror = () => {
      if (state.eventSource !== source) return;
      if (state.sseFinished.has(job.id)) {
        closeEventSource();
        hideSseStatus();
        return;
      }
      setSseStatus('● 重连中', 'is-wait');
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
          upsertCachedJob(fresh);
          refreshList({ silent: true });
          return;
        }
        state.selectedJob = fresh;
        upsertCachedJob(fresh);
        renderDetail();
        await loadExtras(fresh, token);
        clearLogTimer();
        await refreshLogs();
      } catch (err) {
        toast((err && (err.detail || err.message)) || '任务结果刷新失败', 'error');
      }
      if (state.liveJobs.has(jobId)) {
        state.liveJobs.delete(jobId);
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
    }
    refreshList({ silent: true });
    notifyQueueChange();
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
    resetLogState();
    renderDetail();
    notifyContext();
    if (!job) hideSseStatus();
    else if (TERMINAL_STATUSES.has(job.status)) hideSseStatus();
    else setSseStatus('● 连接中', 'is-wait');
  }

  async function selectJob(jobId, { force = false } = {}) {
    if (!jobId) return;
    const jobKey = String(jobId);
    if (!force && state.selectedJobId === jobKey && state.selectedJob) {
      try {
        const fresh = await getJob(jobKey);
        state.selectedJob = fresh;
        upsertCachedJob(fresh);
        renderDetail();
        await loadExtras(fresh, state.loadToken);
        refreshLogs();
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
      renderDetail();
      notifyContext();
    }
    try {
      const job = await getJob(jobKey);
      if (token !== state.loadToken || state.selectedJobId !== jobKey) return;
      state.selectedJob = job;
      upsertCachedJob(job);
      resetDetailForJob(job);
      connectSSE(job);
      await loadExtras(job, token);
      refreshLogs();
      ensureLogTimer();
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
      notifyQueueChange();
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
      notifyQueueChange();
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

    if (fbUp) fbUp.addEventListener('click', handleFeedbackUp);
    if (fbDown) fbDown.addEventListener('click', handleFeedbackDown);
    if (fbClose) fbClose.addEventListener('click', closeFeedbackPopover);
    if (fbSubmit) fbSubmit.addEventListener('click', handleFeedbackSubmit);
    if (fbTags) {
      fbTags.addEventListener('click', (event) => {
        const tag = event.target.closest('.fb-tag');
        if (!tag) return;
        tag.classList.toggle('is-active');
        setFeedbackError('');
      });
    }
    if (fbNote) {
      fbNote.addEventListener('input', () => {
        if (fbNote.value.length > 500) fbNote.value = fbNote.value.slice(0, 500);
        updateFeedbackCount();
        setFeedbackError('');
      });
      fbNote.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' && (event.metaKey || event.ctrlKey)) {
          event.preventDefault();
          handleFeedbackSubmit();
        }
      });
    }
    document.addEventListener('click', (event) => {
      if (state.feedbackOpen && !event.target.closest('#feedback-group')) closeFeedbackPopover();
    });
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' || !state.feedbackOpen) return;
      closeFeedbackPopover();
      if (fbDown) fbDown.focus();
    });

    if (logToggle) logToggle.addEventListener('click', toggleLogs);
    if (logStreamSegment) {
      logStreamSegment.addEventListener('click', (event) => {
        const button = event.target.closest('[data-stream]');
        if (!button || button.dataset.stream === state.logStream) return;
        state.logStream = button.dataset.stream;
        syncLogStreamButtons();
        refreshLogs();
      });
    }
    if (logRefresh) logRefresh.addEventListener('click', () => refreshLogs());
    if (logAutoscroll) {
      logAutoscroll.addEventListener('change', () => {
        if (logAutoscroll.checked && logOutput) logOutput.scrollTop = logOutput.scrollHeight;
      });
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
    renderDetail();
    renderLogMeta();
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
