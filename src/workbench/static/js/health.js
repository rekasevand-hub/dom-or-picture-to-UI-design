/* 顶部健康条：10s 轮询 /api/health，宿主机本机可按需一键拉起前置服务 */

import { getHealth, startService } from './api.js';
import { escapeHtml, icon, toast } from './ui.js';

export function createHealthController({ onUpdate } = {}) {
  const bar = document.getElementById('health-bar');
  const queuePill = document.getElementById('queue-pill');
  const queueText = document.getElementById('queue-text');
  const refreshBtn = document.getElementById('health-refresh');

  let timer = null;
  let lastHealth = null;
  let loading = false;
  const starting = new Set();

  function servicePills(health) {
    const services = health.services || {};
    const bridge = services.figma_bridge || {};
    const omni = services.omniparser || {};
    const llm = services.llm_key || {};
    const local = Boolean(health.client_is_local);

    const bridgeOnline = Boolean(bridge.ok);
    const bridgeSub = bridgeOnline
      ? `在线 · ${bridge.plugin_connected === true ? '插件已连接' : bridge.plugin_connected === false ? '插件未连接' : '插件连接态未知'}`
      : '离线 · :8765 不可达';
    const bridgeBtn = local && !bridgeOnline
      ? `<button type="button" class="pill-start-btn" data-start-service="figma_bridge" ${starting.has('figma_bridge') ? 'disabled' : ''}>${starting.has('figma_bridge') ? '启动中…' : '一键拉起'}</button>`
      : '';

    const omniOk = Boolean(omni.ok);
    const omniReady = Boolean(omni.model_loaded);
    const omniClass = omniOk && omniReady ? 'is-ok' : omniOk ? 'is-warn' : 'is-off';
    const omniSub = omniOk && omniReady
      ? '就绪 · 模型已加载'
      : omniOk
        ? '运行中 · 模型加载中'
        : '离线 · :8000 不可达';
    const omniBtn = local && !(omniOk && omniReady)
      ? `<button type="button" class="pill-start-btn" data-start-service="omniparser" ${starting.has('omniparser') ? 'disabled' : ''}>${starting.has('omniparser') ? '启动中…' : '一键拉起'}</button>`
      : '';

    const llmReady = Boolean(llm.present ?? llm.ok);
    const llmClass = llmReady ? 'is-ok' : 'is-warn';
    const llmSub = llmReady ? '已配置 · VISION_API_KEY' : '未配置 · hybrid 不可用';

    return `
      <div class="health-pill ${bridgeOnline ? 'is-ok' : 'is-off'}" id="pill-figma" title="${escapeHtml(bridge.url || 'ws://127.0.0.1:8765')}">
        <span class="pill-dot"></span>
        <div class="pill-text">
          <div class="pill-name">Figma Bridge</div>
          <div class="pill-sub">${escapeHtml(bridgeSub)}</div>
        </div>
        ${bridgeBtn}
      </div>
      <div class="health-pill ${omniClass}" id="pill-omniparser" title="${escapeHtml(omni.url || 'http://127.0.0.1:8000')}">
        <span class="pill-dot"></span>
        <div class="pill-text">
          <div class="pill-name">OmniParser</div>
          <div class="pill-sub">${escapeHtml(omniSub)}</div>
        </div>
        ${omniBtn}
      </div>
      <div class="health-pill ${llmClass}" id="pill-llm" title="${escapeHtml(llm.error || 'hybrid 路线需要视觉模型 Key')}">
        <span class="pill-dot"></span>
        <div class="pill-text">
          <div class="pill-name">LLM Key</div>
          <div class="pill-sub">${escapeHtml(llmSub)}</div>
        </div>
      </div>
    `;
  }

  function render(health) {
    if (!bar) return;
    if (!health) {
      bar.innerHTML = `
        <div class="health-pill is-loading" id="pill-figma"><span class="pill-dot"></span><div class="pill-text"><div class="pill-name">Figma Bridge</div><div class="pill-sub">探测中…</div></div></div>
        <div class="health-pill is-loading" id="pill-omniparser"><span class="pill-dot"></span><div class="pill-text"><div class="pill-name">OmniParser</div><div class="pill-sub">探测中…</div></div></div>
        <div class="health-pill is-loading" id="pill-llm"><span class="pill-dot"></span><div class="pill-text"><div class="pill-name">LLM Key</div><div class="pill-sub">探测中…</div></div></div>
      `;
      if (queueText) queueText.textContent = '队列 —';
      return;
    }
    bar.innerHTML = servicePills(health);
    const queue = health.queue || {};
    const running = Boolean(queue.running_job_id);
    const queued = Number(queue.queued || 0);
    if (queueText) {
      queueText.textContent = running
        ? `运行中 1 · 排队 ${queued}`
        : `空闲 · 排队 ${queued}`;
    }
    if (queuePill) queuePill.classList.toggle('is-busy', running || queued > 0);
    if (refreshBtn) refreshBtn.title = `刷新服务与队列状态 · 更新于 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}`;
  }

  async function refresh({ manual = false } = {}) {
    if (loading) return lastHealth;
    loading = true;
    if (refreshBtn) refreshBtn.classList.add('is-spinning');
    try {
      const health = await getHealth();
      lastHealth = health;
      render(health);
      if (onUpdate) onUpdate(health);
      if (manual) toast('健康状态已刷新', 'info', 1600);
      return health;
    } catch (err) {
      if (manual) toast(err.detail || '健康状态刷新失败', 'error');
      if (!lastHealth) {
        render(null);
      }
      return null;
    } finally {
      loading = false;
      if (refreshBtn) refreshBtn.classList.remove('is-spinning');
    }
  }

  async function handleStart(serviceName, button) {
    if (starting.has(serviceName)) return;
    starting.add(serviceName);
    button.disabled = true;
    button.textContent = '启动中…';
    const label = serviceName === 'figma_bridge' ? 'Figma Bridge' : 'OmniParser';
    try {
      const result = await startService(serviceName);
      if (result.started) {
        toast(`${label} 已拉起${result.pid ? `（PID ${result.pid}）` : ''}，稍候自动刷新状态`, 'success');
      } else if (result.already_running) {
        toast(`${label} 已在运行`, 'info');
      } else {
        toast(`${label} 启动请求已提交`, 'info');
      }
    } catch (err) {
      toast(err.detail || `${label} 启动失败`, 'error');
    } finally {
      starting.delete(serviceName);
      window.setTimeout(() => refresh(), 350);
    }
  }

  function bind() {
    if (bar) {
      bar.addEventListener('click', (event) => {
        const button = event.target.closest('[data-start-service]');
        if (!button) return;
        event.stopPropagation();
        handleStart(button.dataset.startService, button);
      });
    }
    if (refreshBtn) {
      refreshBtn.addEventListener('click', () => refresh({ manual: true }));
    }
  }

  function start() {
    bind();
    refresh();
    if (timer) window.clearInterval(timer);
    timer = window.setInterval(() => refresh(), 10000);
  }

  function stop() {
    if (timer) window.clearInterval(timer);
    timer = null;
  }

  function getLastHealth() {
    return lastHealth;
  }

  return { start, stop, refresh, getLastHealth, render };
}
