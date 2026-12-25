/* Figma 本地插件引导弹层：仅 COS 分发（未配置时置灰并提示在 .env 配置 WORKBENCH_PLUGIN_DOWNLOAD_URL）+ 3 步导入说明 */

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
  const configured = Boolean(info.configured) || info.source === 'cos';
  const downloadUrl = configured && info.download_url ? info.download_url : null;
  const sourceText = configured ? 'COS 分发' : '未配置';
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
  const downloadControl = downloadUrl
    ? `<a class="btn btn-primary" id="plugin-download-link" href="${escapeHtml(downloadUrl)}" target="_blank" rel="noopener" data-source="cos" title="从 COS 下载 Figma 本地插件包 zip">${icon('i-download')}<span>下载 Figma 插件包</span></a>`
    : `<button type="button" class="btn btn-primary" id="plugin-download-link" disabled title="未配置插件 COS 下载地址（WORKBENCH_PLUGIN_DOWNLOAD_URL）">${icon('i-download')}<span>下载 Figma 插件包</span></button>`;
  const sizeItem = info.size
    ? `<div class="pm-meta-item"><span class="pm-k">大小</span><span class="pm-v">${escapeHtml(formatBytes(info.size))}</span></div>`
    : '';
  const unconfiguredTip = configured
    ? ''
    : `<div class="pm-tip" id="plugin-unconfigured-tip">
        <span class="dot warn"></span>
        <span>未配置插件 COS 下载地址：请在仓库根 <code>.env</code> 中设置 <code>WORKBENCH_PLUGIN_DOWNLOAD_URL=&lt;插件 zip 的 COS 链接&gt;</code> 后重启工作台。管理员可运行 <code>python scripts/build_figma_plugin.py</code> 打包后上传 COS。</span>
      </div>`;
  bodyEl.innerHTML = `
    <div class="pm-meta">
      <div class="pm-meta-item"><span class="pm-k">Build</span><code class="pm-v">${escapeHtml(info.bridge_build || '—')}</code></div>
      <div class="pm-meta-item"><span class="pm-k">文件</span><span class="pm-v">${escapeHtml(info.filename || '—')}</span></div>
      <div class="pm-meta-item"><span class="pm-k">来源</span><span class="pm-v">${escapeHtml(sourceText)} · 零网络（allowedDomains: none）</span></div>
      ${sizeItem}
    </div>
    <div class="pm-actions">
      ${downloadControl}
    </div>
    ${unconfiguredTip}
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
