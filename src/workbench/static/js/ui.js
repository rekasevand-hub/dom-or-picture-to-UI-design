/* 共享 UI 工具：转义、图标、Toast、格式化、状态与阶段映射 */

export const $ = (selector, root = document) => root.querySelector(selector);
export const $$ = (selector, root = document) => Array.from(root.querySelectorAll(selector));

const ESCAPE_MAP = {
  '&': '&amp;',
  '<': '&lt;',
  '>': '&gt;',
  '"': '&quot;',
  "'": '&#39;',
};

export function escapeHtml(value) {
  return String(value ?? '').replace(/[&<>"']/g, (ch) => ESCAPE_MAP[ch]);
}

export function icon(id, cls = 'icon') {
  return `<svg class="${cls}" aria-hidden="true"><use href="#${id}"></use></svg>`;
}

export const STATUS_META = {
  queued: { label: '排队中', cls: 'queued' },
  running: { label: '运行中', cls: 'running' },
  succeeded: { label: '已成功', cls: 'succeeded' },
  failed: { label: '失败', cls: 'failed' },
  cancelled: { label: '已取消', cls: 'cancelled' },
  interrupted: { label: '已中断', cls: 'interrupted' },
};

export const TERMINAL_STATUSES = new Set(['succeeded', 'failed', 'cancelled', 'interrupted']);

export function statusDotClass(status) {
  if (status === 'running') return 'dot run';
  if (status === 'succeeded') return 'dot ok';
  if (status === 'failed') return 'dot err';
  if (status === 'cancelled' || status === 'interrupted') return 'dot warn';
  return 'dot';
}

export const STAGE_META = {
  queued: { label: '排队', full: '排队中' },
  preparing: { label: '准备', full: '准备中' },
  perception: { label: '感知', full: '感知/采集' },
  r1: { label: 'R1', full: '首轮生成' },
  loop: { label: '闭环', full: '局部闭环' },
  emit: { label: '发射', full: '发射/导出' },
  done: { label: '完成', full: '完成' },
};

export const STAGE_ORDER = ['queued', 'preparing', 'perception', 'r1', 'loop', 'emit', 'done'];
export const STAGE_INDEX = Object.fromEntries(STAGE_ORDER.map((s, i) => [s, i]));

export const ROUTE_LABELS = {
  hybrid: 'Hybrid 可编辑',
  'omni-cv': 'Omni-CV 纯视觉',
  dom: 'DOM 零 Token',
};

export const ROUTE_SHORTS = {
  hybrid: 'Hybrid',
  'omni-cv': 'Omni-CV',
  dom: 'DOM',
};

export function statusLabel(status) {
  return (STATUS_META[status] && STATUS_META[status].label) || status || '未知';
}

export function stageLabel(stage) {
  return (STAGE_META[stage] && STAGE_META[stage].full) || stage || '—';
}

export function routeLabel(route) {
  return ROUTE_LABELS[route] || route || '—';
}

export function routeShort(route) {
  return ROUTE_SHORTS[route] || route || '—';
}

export function formatDuration(seconds) {
  if (seconds === null || seconds === undefined || Number.isNaN(Number(seconds))) return '—';
  const value = Number(seconds);
  if (value < 0) return '—';
  if (value < 60) return `${value.toFixed(1)}s`;
  const total = Math.round(value);
  const minutes = Math.floor(total / 60);
  const rest = total % 60;
  return `${minutes}m ${String(rest).padStart(2, '0')}s`;
}

export function formatBytes(bytes) {
  const value = Number(bytes);
  if (!Number.isFinite(value) || value < 0) return '—';
  if (value < 1024) return `${value}B`;
  if (value < 1024 * 1024) return `${(value / 1024).toFixed(1)}KB`;
  return `${(value / 1024 / 1024).toFixed(2)}MB`;
}

export function formatPercent(value, digits = 1) {
  const num = Number(value);
  if (value === null || value === undefined || Number.isNaN(num)) return '—';
  const pct = num <= 1 ? num * 100 : num;
  return `${pct.toFixed(digits)}%`;
}

export function formatClock(ts) {
  if (!ts) return '—';
  const date = new Date(Number(ts) * 1000);
  if (Number.isNaN(date.getTime())) return '—';
  return date.toLocaleTimeString('zh-CN', { hour12: false, hour: '2-digit', minute: '2-digit', second: '2-digit' });
}

export function formatTime(ts) {
  if (!ts) return '—';
  const date = new Date(Number(ts) * 1000);
  if (Number.isNaN(date.getTime())) return '—';
  return date.toLocaleString('zh-CN', {
    hour12: false,
    month: '2-digit',
    day: '2-digit',
    hour: '2-digit',
    minute: '2-digit',
  });
}

export function formatMoney(value) {
  if (value === null || value === undefined) return '—';
  const num = Number(value);
  if (!Number.isFinite(num)) return '—';
  return `$${num.toFixed(4)}`;
}

export function toast(message, type = 'info', timeout = 3600) {
  const container = document.getElementById('toast-container');
  if (!container) return;
  const el = document.createElement('div');
  el.className = `toast is-${type}`;
  const iconId = type === 'success' ? 'i-check' : type === 'error' || type === 'warn' ? 'i-alert' : 'i-info';
  el.innerHTML = `${icon(iconId)}<span></span>`;
  el.querySelector('span').textContent = String(message ?? '');
  container.appendChild(el);
  window.setTimeout(() => {
    el.classList.add('is-out');
    window.setTimeout(() => el.remove(), 220);
  }, timeout);
}

export async function copyText(text) {
  const value = String(text ?? '');
  if (navigator.clipboard && window.isSecureContext) {
    try {
      await navigator.clipboard.writeText(value);
      return true;
    } catch {
      /* fall back */
    }
  }
  const textarea = document.createElement('textarea');
  textarea.value = value;
  textarea.style.position = 'fixed';
  textarea.style.opacity = '0';
  document.body.appendChild(textarea);
  textarea.select();
  let ok = false;
  try {
    ok = document.execCommand('copy');
  } catch {
    ok = false;
  }
  textarea.remove();
  return ok;
}
