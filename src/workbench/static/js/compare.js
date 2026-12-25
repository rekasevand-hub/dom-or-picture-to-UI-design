/* 卷帘像素验收台（卷帘 / 并排 / 适应 / 100%）+ 动作条内联交付按钮 */

import { bundleUrl } from './api.js';
import { openPluginGuide } from './plugin.js';
import { escapeHtml, formatBytes, icon, toast } from './ui.js';

function openReuseMenu(open) {
  const menu = document.getElementById('reuse-menu');
  const btn = document.getElementById('reuse-menu-btn');
  if (!menu) return;
  menu.classList.toggle('hidden', !open);
  if (btn) btn.setAttribute('aria-expanded', open ? 'true' : 'false');
}

export function createCompareController({ onReuse } = {}) {
  const panel = document.getElementById('compare-panel');
  const compareEmpty = document.getElementById('compare-empty');
  const compareBody = document.getElementById('compare-body');
  const baseSelect = document.getElementById('compare-base-select');
  const overlaySelect = document.getElementById('compare-overlay-select');
  const note = document.getElementById('compare-note');
  const stage = document.getElementById('compare-stage');
  const frame = document.getElementById('compare-frame');
  const imgA = document.getElementById('compare-img-a');
  const imgB = document.getElementById('compare-img-b');
  const overlayWrap = document.getElementById('compare-overlay-wrap');
  const divider = document.getElementById('compare-divider');
  const percent = document.getElementById('compare-percent');
  const modeGroup = document.getElementById('compare-mode');
  const zoomGroup = document.getElementById('compare-zoom');
  const deliveryCard = document.getElementById('delivery-card');

  const state = {
    job: null,
    artifacts: [],
    report: null,
    refInfo: null,
    views: [],
    selectedA: '',
    selectedB: '',
    split: 50,
    mode: 'curtain',
    zoom: 'fit',
    dragging: false,
    natural: { width: 1200, height: 700 },
    reusing: false,
  };

  function currentView(key) {
    return state.views.find((view) => view.key === key) || null;
  }

  function buildViews(job, artifacts, refInfo) {
    const views = [];
    const seen = new Set();
    if (refInfo && refInfo.previewUrl) {
      views.push({
        key: 'ref',
        role: 'ref',
        label: `REF · ${refInfo.fileName || '上传原图'}`,
        url: refInfo.previewUrl,
      });
      seen.add('ref');
    }
    for (const artifact of artifacts || []) {
      if (!artifact || !artifact.url) continue;
      const isImage = artifact.kind === 'image';
      const isSvg = artifact.kind === 'svg' || artifact.role === 'prototype_svg';
      if (!isImage && !isSvg) continue;
      const key = `art:${artifact.path}`;
      if (seen.has(key)) continue;
      seen.add(key);
      let label;
      if (artifact.role === 'screenshot') {
        label = artifact.path.startsWith('run_figma/')
          ? 'final.html 截图'
          : '浏览器截图 · 00_screenshot.png';
      } else if (artifact.role === 'figma_export') {
        label = 'Figma 导出 · export.png';
      } else if (artifact.role === 'prototype_svg') {
        label = 'SVG 兜底 · prototype.svg';
      } else if (artifact.role === 'render_png' || artifact.path === 'render.png') {
        label = '渲染预览 · render.png';
      } else if (artifact.path.endsWith('11_som.png')) {
        label = '感知标注 · 11_som.png';
      } else if (artifact.path.endsWith('figma_pair.png')) {
        label = 'Figma 对照 · figma_pair.png';
      } else if (artifact.path.endsWith('loop_r1/overview.png')) {
        label = '闭环概览 · loop_r1/overview.png';
      } else {
        label = artifact.name || artifact.path;
      }
      views.push({
        key,
        role: artifact.role || '',
        path: artifact.path,
        label,
        url: artifact.url,
      });
    }
    return views;
  }

  function defaultSelections(views) {
    if (!views.length) return ['', ''];
    const base = views.find((v) => v.key === 'ref') || views.find((v) => v.role === 'screenshot') || views[0];
    const overlay =
      views.find((v) => v.role === 'figma_export') ||
      views.find((v) => v.key !== base.key && v.role === 'prototype_svg') ||
      views.find((v) => v.key !== base.key && v.role === 'screenshot') ||
      views.find((v) => v.key !== base.key) ||
      base;
    return [base.key, overlay.key];
  }

  function applySplit() {
    const pct = Math.max(0, Math.min(100, Number(state.split)));
    state.split = pct;
    const rounded = Math.round(pct);
    if (frame) frame.style.setProperty('--split', `${pct}%`);
    if (divider) divider.style.left = `${pct}%`;
    if (overlayWrap) overlayWrap.style.clipPath = `inset(0 0 0 ${pct}%)`;
    if (percent) percent.textContent = `${rounded}%`;
    if (divider) divider.setAttribute('aria-valuenow', String(rounded));
  }

  function applyMode() {
    if (stage) stage.dataset.mode = state.mode;
    if (modeGroup) {
      modeGroup.querySelectorAll('[data-mode]').forEach((button) => {
        button.classList.toggle('active', button.dataset.mode === state.mode);
      });
    }
    if (state.mode === 'curtain') applySplit();
  }

  function applyZoom() {
    if (stage) {
      stage.dataset.zoom = state.zoom;
      stage.style.setProperty('--natural-w', `${state.natural.width || 1200}px`);
      stage.style.setProperty('--natural-h', `${state.natural.height || 700}px`);
    }
    if (zoomGroup) {
      zoomGroup.querySelectorAll('[data-zoom]').forEach((button) => {
        button.classList.toggle('active', button.dataset.zoom === state.zoom);
      });
    }
  }

  function updateNote() {
    if (!note) return;
    const count = state.views.length;
    if (!count) {
      note.textContent = '';
      return;
    }
    if (count <= 1) {
      note.textContent = '单图视图 · 暂无可对照产物';
    } else if (state.mode === 'side') {
      note.textContent = `并排对比 · ${count} 个视图`;
    } else if (state.zoom === '100') {
      note.textContent = `100% 原始像素 · ${state.natural.width}×${state.natural.height}`;
    } else {
      note.textContent = `${count} 个视图 · 拖拽分割线对比`;
    }
  }

  function renderImages() {
    const viewA = currentView(state.selectedA) || state.views[0];
    const viewB = currentView(state.selectedB) || viewA;
    if (!viewA || !imgA || !imgB) return;
    if (imgA.getAttribute('src') !== viewA.url) imgA.src = viewA.url;
    if (imgB.getAttribute('src') !== viewB.url) imgB.src = viewB.url;
    if (baseSelect) baseSelect.value = viewA.key;
    if (overlaySelect) overlaySelect.value = viewB.key;
    applySplit();
    applyZoom();
    updateNote();
  }

  function renderSelectors() {
    if (!baseSelect || !overlaySelect) return;
    const options = state.views
      .map((view) => `<option value="${escapeHtml(view.key)}">${escapeHtml(view.label)}</option>`)
      .join('');
    baseSelect.innerHTML = options;
    overlaySelect.innerHTML = options;
    baseSelect.disabled = state.views.length === 0;
    overlaySelect.disabled = state.views.length === 0;
  }

  function renderCompare() {
    const views = state.views;
    renderSelectors();
    if (!views.length) {
      if (compareBody) compareBody.classList.add('hidden');
      if (compareEmpty) {
        compareEmpty.classList.remove('hidden');
        const emptyText = compareEmpty.querySelector('span');
        if (emptyText) {
          if (!state.job) emptyText.textContent = '选择或提交一个任务，完成后在此卷帘对比像素产物';
          else if (state.job.status === 'queued' || state.job.status === 'running') emptyText.textContent = '任务运行中，图像产物生成后会自动出现在这里';
          else emptyText.textContent = '该任务暂无可用于对比的图像产物';
        }
      }
      return;
    }
    if (compareEmpty) compareEmpty.classList.add('hidden');
    if (compareBody) compareBody.classList.remove('hidden');
    renderImages();
  }

  function findArtifact(artifacts, role, kind) {
    return (
      artifacts.find((item) => item && item.role === role) ||
      (kind ? artifacts.find((item) => item && item.kind === kind) : null) ||
      null
    );
  }

  function renderDelivery() {
    if (!deliveryCard) return;
    const job = state.job;
    const artifacts = state.artifacts || [];
    if (!job) {
      deliveryCard.innerHTML = '';
      return;
    }
    const rp = artifacts.find((item) => item && item.role === 'prototype_rp');
    const finalHtml = artifacts.find((item) => item && item.role === 'final_html');
    const figmaPlan = artifacts.find((item) => item && item.role === 'figma_plan');
    const prototypeSvg = artifacts.find((item) => item && item.role === 'prototype_svg');
    const parts = [];
    if (rp) {
      parts.push(
        `<a class="action-btn" href="${escapeHtml(rp.url)}" download data-artifact-role="prototype_rp" title="下载 Axure 原型 .rp">${icon('i-download')}<span>下载 .rp</span><span class="ab-meta">${formatBytes(rp.size)}</span></a>`
      );
    }
    if (figmaPlan) {
      parts.push(
        `<a class="action-btn" href="${escapeHtml(figmaPlan.url)}" download data-artifact-role="figma_plan" title="下载 Figma 计划包，拖入本地插件 1~2 秒原生落画布">${icon('i-download')}<span>下载 .figma-plan.json</span><span class="ab-meta">${formatBytes(figmaPlan.size)}</span></a>`
      );
    }
    if (prototypeSvg) {
      parts.push(
        `<a class="action-btn" href="${escapeHtml(prototypeSvg.url)}" download data-artifact-role="prototype_svg" title="下载零插件兜底 SVG，可直接拖入 Figma">${icon('i-download')}<span>下载 SVG</span><span class="ab-meta">${formatBytes(prototypeSvg.size)}</span></a>`
      );
    }
    if (figmaPlan || String(job.tool || '').toLowerCase() === 'figma') {
      parts.push(
        `<button type="button" class="action-btn" data-action="plugin_guide" title="获取 Figma 本地插件包与导入指南">${icon('i-package')}<span>获取 Figma 插件</span></button>`
      );
    }
    if (finalHtml) {
      parts.push(
        `<a class="action-btn" href="${escapeHtml(finalHtml.url)}" target="_blank" rel="noopener" data-action="preview_html" title="新标签安全预览 final.html">${icon('i-external')}<span>HTML</span></a>`
      );
    }
    if (artifacts.length > 0) {
      parts.push(
        `<a class="action-btn" href="${bundleUrl(job.id)}" download data-action="bundle" title="下载整包 bundle.zip">${icon('i-package')}<span>bundle.zip</span></a>`
      );
    }
    const showReuse = job.route === 'hybrid' && job.status === 'succeeded';
    if (showReuse) {
      parts.push(
        `<div class="reuse-wrap">
           <button type="button" class="action-btn" id="reuse-menu-btn" aria-haspopup="menu" aria-expanded="false" title="--hybrid-reuse 零 LLM 复用既有真值包" ${state.reusing ? 'disabled' : ''}>${icon('i-zap')}<span>${state.reusing ? '复用中…' : '零成本复用'}</span></button>
           <div class="reuse-menu hidden" id="reuse-menu" role="menu">
             <button type="button" class="menu-item" data-reuse-tool="axure" role="menuitem">补发 Axure</button>
             <button type="button" class="menu-item" data-reuse-tool="figma" role="menuitem">补发 Figma</button>
           </div>
         </div>`
      );
    }
    deliveryCard.innerHTML = parts.join('');
  }

  function update({ job, artifacts, report, refInfo } = {}) {
    const previousJobId = state.job ? state.job.id : null;
    const nextJobId = job ? job.id : null;
    state.job = job || null;
    state.artifacts = Array.isArray(artifacts) ? artifacts : [];
    state.report = report || null;
    state.refInfo = refInfo || null;
    const views = job ? buildViews(job, state.artifacts, state.refInfo) : [];
    state.views = views;
    state.reusing = false;

    if (previousJobId !== nextJobId) {
      const [base, overlay] = defaultSelections(views);
      state.selectedA = base;
      state.selectedB = overlay;
      state.split = 50;
      state.zoom = 'fit';
      state.mode = 'curtain';
    } else {
      const keys = new Set(views.map((v) => v.key));
      if (!keys.has(state.selectedA) || !keys.has(state.selectedB)) {
        const [base, overlay] = defaultSelections(views);
        if (!keys.has(state.selectedA)) state.selectedA = base;
        if (!keys.has(state.selectedB)) state.selectedB = overlay;
      }
    }
    renderCompare();
    applyMode();
    renderDelivery();
    if (panel) panel.classList.toggle('is-empty', views.length === 0);
  }

  function handleDeliveryClick(event) {
    const pluginButton = event.target.closest('[data-action="plugin_guide"]');
    if (pluginButton) {
      event.stopPropagation();
      openPluginGuide();
      return;
    }
    const menuButton = event.target.closest('#reuse-menu-btn');
    if (menuButton) {
      event.stopPropagation();
      const menu = document.getElementById('reuse-menu');
      const willOpen = Boolean(menu && menu.classList.contains('hidden'));
      openReuseMenu(willOpen);
      return;
    }
    const reuseButton = event.target.closest('[data-reuse-tool]');
    if (!reuseButton) return;
    openReuseMenu(false);
    if (state.reusing || !state.job) return;
    const tool = reuseButton.dataset.reuseTool;
    if (typeof onReuse !== 'function') return;
    state.reusing = true;
    renderDelivery();
    Promise.resolve()
      .then(() => onReuse(state.job.id, tool))
      .catch((err) => {
        toast((err && (err.detail || err.message)) || '零成本复用失败', 'error');
      })
      .finally(() => {
        state.reusing = false;
        renderDelivery();
      });
  }

  function bindEvents() {
    if (modeGroup) {
      modeGroup.addEventListener('click', (event) => {
        const button = event.target.closest('[data-mode]');
        if (!button) return;
        state.mode = button.dataset.mode === 'side' ? 'side' : 'curtain';
        applyMode();
        updateNote();
      });
    }
    if (zoomGroup) {
      zoomGroup.addEventListener('click', (event) => {
        const button = event.target.closest('[data-zoom]');
        if (!button) return;
        state.zoom = button.dataset.zoom === '100' ? '100' : 'fit';
        applyZoom();
        updateNote();
      });
    }
    if (baseSelect) {
      baseSelect.addEventListener('change', () => {
        state.selectedA = baseSelect.value;
        renderImages();
      });
    }
    if (overlaySelect) {
      overlaySelect.addEventListener('change', () => {
        state.selectedB = overlaySelect.value;
        renderImages();
      });
    }
    if (imgA) {
      imgA.addEventListener('load', () => {
        if (imgA.naturalWidth > 0) {
          state.natural = { width: imgA.naturalWidth, height: imgA.naturalHeight };
          applyZoom();
          updateNote();
        }
      });
    }
    if (frame) {
      const percentFromEvent = (event) => {
        const rect = frame.getBoundingClientRect();
        if (!rect.width) return 50;
        return ((event.clientX - rect.left) / rect.width) * 100;
      };
      const startDrag = (event) => {
        if (state.mode !== 'curtain') return;
        if (event.button !== undefined && event.button !== 0) return;
        state.dragging = true;
        frame.classList.add('is-dragging');
        state.split = percentFromEvent(event);
        applySplit();
        event.preventDefault();
      };
      frame.addEventListener('pointerdown', startDrag);
      window.addEventListener('pointermove', (event) => {
        if (!state.dragging) return;
        state.split = percentFromEvent(event);
        applySplit();
      });
      const endDrag = () => {
        if (!state.dragging) return;
        state.dragging = false;
        frame.classList.remove('is-dragging');
      };
      window.addEventListener('pointerup', endDrag);
      window.addEventListener('pointercancel', endDrag);
    }
    if (divider) {
      divider.addEventListener('keydown', (event) => {
        if (state.mode !== 'curtain') return;
        let delta = 0;
        if (event.key === 'ArrowLeft') delta = -2;
        else if (event.key === 'ArrowRight') delta = 2;
        else if (event.key === 'PageUp') delta = 10;
        else if (event.key === 'PageDown') delta = -10;
        else if (event.key === 'Home') delta = -100;
        else if (event.key === 'End') delta = 100;
        else return;
        event.preventDefault();
        state.split = Math.max(0, Math.min(100, state.split + delta));
        applySplit();
      });
    }
    if (deliveryCard) {
      deliveryCard.addEventListener('click', handleDeliveryClick);
    }
    document.addEventListener('click', (event) => {
      if (!event.target.closest('.reuse-wrap')) openReuseMenu(false);
    });
  }

  function init() {
    bindEvents();
    applySplit();
    applyMode();
    applyZoom();
    update({});
  }

  return { init, update };
}
