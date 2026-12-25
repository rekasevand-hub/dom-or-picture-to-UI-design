/* Figma 本地插件引导弹层：插件包下载（COS 优先 / 本地兜底）+ 3 步导入说明 */

import { getPluginInfo } from './api.js';
import { escapeHtml, formatBytes, icon, toast } from './ui.js';

let modal = null;
let bodyEl = null;
let closeBtn = null;
let bound = false;
let lastInfo = null;

function ensureModal() {
  if (modal) return true;
  modal = document.getElementById('plugin-modal');
  bodyEl = document.getElementById('plugin-modal-body');
  closeBtn = document.getElementById('plugin-modal-close');
  if (!modal) return false;
  if (!bound) {
    bound = true;
    if (closeBtn) closeBtn.addEventListener('click', closePluginGuide);
    modal.addEventListener('click', (event) => {
      if (event.target === modal) closePluginGuide();
    });
    document.addEventListener('keydown', (event) => {
      if (event.key !== 'Escape' || !modal || modal.classList.contains('hidden')) return;
      closePluginGuide();
    });
  }
  return true;
}

function renderInfo(info) {
  if (!bodyEl) return;
  const sourceText = info.source === 'cos' ? 'COS 分发' : '本地实时打包';
  const steps = Array.isArray(info.import_steps) && info.import_steps.length
    ? info.import_steps
    : [
        '解压插件包到本地新目录（内含 manifest.json / code.js / ui.html / README.txt）。',
        '打开 Figma Desktop → Plugins → Development → Import plugin from manifest...，选择 manifest.json。',
        '运行插件，点击「导入 Figma 计划包（.figma-plan.json）」选择工作台下载的计划包。',
      ];
  const stepsHtml = steps
    .map((step, index) => `<li><span class="pm-step-no">${index + 1}</span><span>${escapeHtml(step)}</span></li>`)
    .join('');
  const localFallback = info.source === 'cos' && info.local_url
    ? `<a class="btn pm-btn-secondary" href="${escapeHtml(info.local_url)}" download title="从工作台直接下载插件包（COS 不可用时的兜底）">${icon('i-download')}<span>使用本地打包兜底</span></a>`
    : '';
  bodyEl.innerHTML = `
    <div class="pm-meta">
      <div class="pm-meta-item"><span class="pm-k">Build</span><code class="pm-v">${escapeHtml(info.bridge_build || '—')}</code></div>
      <div class="pm-meta-item"><span class="pm-k">文件</span><span class="pm-v">${escapeHtml(info.filename || '—')}</span></div>
      <div class="pm-meta-item"><span class="pm-k">大小</span><span class="pm-v">${info.size ? escapeHtml(formatBytes(info.size)) : '—'}</span></div>
      <div class="pm-meta-item"><span class="pm-k">来源</span><span class="pm-v">${escapeHtml(sourceText)} · 零网络（allowedDomains: none）</span></div>
    </div>
    <div class="pm-actions">
      <a class="btn btn-primary" id="plugin-download-link" href="${escapeHtml(info.download_url || '/api/plugin/download')}" download data-source="${escapeHtml(info.source || 'local')}" title="下载 Figma 本地插件包 zip">${icon('i-download')}<span>下载 Figma 插件包</span></a>
      ${localFallback}
    </div>
    <ol class="pm-steps">${stepsHtml}</ol>
    <div class="pm-tip">
      <span class="dot"></span>
      <span>插件仅读取你本地选择的 <code>.figma-plan.json</code>，不联网。仅限 <strong>Figma Desktop</strong>；Figma 网页版请直接下载 <code>prototype.svg</code> 拖入画布。若 Figma 菜单仍显示旧插件，请先在 Plugins → Development 删除旧版再重新导入（同一 manifest.id 会复用旧路径缓存），插件窗口底部 build 号与本卡片一致即为新版。</span>
    </div>
  `;
}

async function loadAndRender() {
  if (!bodyEl) return;
  if (!lastInfo) {
    bodyEl.innerHTML = `<div class="pm-loading">正在获取插件包信息…</div>`;
  }
  try {
    const info = await getPluginInfo();
    lastInfo = info;
    renderInfo(info);
  } catch (err) {
    if (bodyEl) {
      bodyEl.innerHTML = `<div class="pm-error">${escapeHtml((err && (err.detail || err.message)) || '插件信息加载失败')}</div>`;
    }
    toast((err && (err.detail || err.message)) || '插件信息加载失败', 'error');
  }
}

export function openPluginGuide() {
  if (!ensureModal()) return;
  modal.classList.remove('hidden');
  document.body.classList.add('has-modal');
  refreshPluginGuide();
  if (closeBtn) closeBtn.focus();
}

export async function refreshPluginGuide() {
  lastInfo = null;
  await loadAndRender();
}

export function closePluginGuide() {
  if (!modal) return;
  modal.classList.add('hidden');
  document.body.classList.remove('has-modal');
}

export function initPluginGuide() {
  ensureModal();
  const topBtn = document.getElementById('plugin-guide-btn');
  if (topBtn) {
    topBtn.addEventListener('click', () => openPluginGuide());
  }
}
