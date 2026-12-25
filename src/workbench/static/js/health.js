/* 顶部状态条：10s 轮询 /api/health，内联展示 Bridge :8765 / OmniParser :8000 / LLM / 队列 */

import { getHealth, startService } from './api.js';
import { escapeHtml, toast } from './ui.js';

function itemHtml({ id, dotClass, label, title, startName, starting }) {
  const startBtn = startName
    ? `<button type="button" class="h-start" data-start-service="${startName}" ${starting.has(startName) ? 'disabled' : ''}>${starting.has(startName) ? '启动中' : '启动'}</button>`
    : '';
  return `<span class="h-item" id="${id}" title="${escapeHtml(title)}"><span class="dot ${dotClass}"></span><span class="h-label">${escapeHtml(label)}</span>${startBtn}</span>`;
}

function loadingHtml() {
  return ['Bridge :8765', 'OmniParser :8000', 'LLM']
    .map(
      (label, i) =>
        `<span class="h-item is-loading" id="${['pill-figma', 'pill-omniparser', 'pill-llm'][i]}"><span class="dot"></span><span class="h-label">${label}</span></span>`
    )
    .join('');
}

export function createHealthController({ onUpdate } = {}) {
  const bar = document.getElementById('health-bar');
  const queueDot = document.getElementById('queue-dot');
  const queueText = document.getElementById('queue-text');
  const refreshBtn = document.getElementById('health-refresh');
  const brandVer = document.getElementById('brand-ver');

  let timer = null;
  let lastHealth = null;
  let loading = false;
  const starting = new Set();

  function renderItems(health) {
    if (!bar) return;
    if (!health) {
      bar.innerHTML = loadingHtml();
      return;
    }
    const services = health.services || {};
    const bridge = services.figma_bridge || {};
    const omni = services.omniparser || {};
    const llm = services.llm_key || {};
    const local = Boolean(health.client_is_local);
    const headless = health.figma_headless === true || health.figma_emitter === 'plan';

    const bridgeOk = Boolean(bridge.ok);
    const bridgeSub = bridgeOk
      ? `在线 · ${bridge.plugin_connected === true ? '插件已连接' : bridge.plugin_connected === false ? '插件未连接' : '插件连接态未知'}`
      : '离线 · :8765 不可达';
    const figmaItem = headless
      ? itemHtml({
          id: 'pill-figma',
          dotClass: '',
          label: 'Figma 无头',
          title: 'Figma 无头交付：figma_plan.json 导入包 + prototype.svg 零插件兜底（插件可选，旧 Bridge :8765 为高级选项）',
          startName: '',
          starting,
        })
      : itemHtml({
          id: 'pill-figma',
          dotClass: bridgeOk ? 'ok' : '',
          label: 'Bridge :8765',
          title: `Figma Bridge · ${bridgeSub}（${bridge.url || 'ws://127.0.0.1:8765'}）`,
          startName: local && !bridgeOk ? 'figma_bridge' : '',
          starting,
        });
    const omniOk = Boolean(omni.ok);
    const omniReady = omniOk && Boolean(omni.model_loaded);
    const omniSub = omniOk ? (omniReady ? '就绪 · 模型已加载' : '运行中 · 模型加载中') : '离线 · :8000 不可达';
    const llmReady = Boolean(llm.present ?? llm.ok);
    const llmSub = llmReady ? 'LLM Key 已配置' : 'LLM Key 未配置 · hybrid 不可用';

    bar.innerHTML = [
      figmaItem,
      itemHtml({
        id: 'pill-omniparser',
        dotClass: omniReady ? 'ok' : omniOk ? 'warn' : '',
        label: 'OmniParser :8000',
        title: `OmniParser · ${omniSub}（${omni.url || 'http://127.0.0.1:8000'}）`,
        startName: local && !omniReady ? 'omniparser' : '',
        starting,
      }),
      itemHtml({
        id: 'pill-llm',
        dotClass: llmReady ? 'ok' : 'warn',
        label: 'LLM',
        title: `LLM Key · ${llmSub}`,
        startName: '',
        starting,
      }),
    ].join('');
  }

  function renderQueue(health) {
    const queue = (health && health.queue) || {};
    const running = Boolean(queue.running_job_id);
    const queued = Number(queue.queued || 0);
    if (queueDot) queueDot.className = `dot ${running ? 'run' : ''}`;
    if (queueText) queueText.textContent = running ? `队列 1 运行 · ${queued} 等待` : `队列 ${queued}`;
  }

  function render(health) {
    renderItems(health);
    renderQueue(health);
    if (brandVer && health && health.version) {
      brandVer.textContent = `v${health.version}`;
    }
    if (refreshBtn) {
      refreshBtn.title = `刷新服务与队列状态${health ? ` · 更新于 ${new Date().toLocaleTimeString('zh-CN', { hour12: false })}` : ''}`;
    }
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
      if (manual) toast((err && (err.detail || err.message)) || '健康状态刷新失败', 'error');
      if (!lastHealth) render(null);
      return null;
    } finally {
      loading = false;
      if (refreshBtn) refreshBtn.classList.remove('is-spinning');
    }
  }

  async function handleStart(serviceName, button) {
    if (starting.has(serviceName)) return;
    starting.add(serviceName);
    if (button) {
      button.disabled = true;
      button.textContent = '启动中';
    }
    const label = serviceName === 'figma_bridge' ? 'Figma Bridge' : 'OmniParser';
    try {
      const result = await startService(serviceName);
      if (result && result.started) {
        toast(`${label} 已拉起${result.pid ? `（PID ${result.pid}）` : ''}，稍候自动刷新状态`, 'success');
      } else if (result && result.already_running) {
        toast(`${label} 已在运行`, 'info');
      } else {
        toast(`${label} 启动请求已提交`, 'info');
      }
    } catch (err) {
      toast((err && (err.detail || err.message)) || `${label} 启动失败`, 'error');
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
