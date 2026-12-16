/* 卷帘像素验收台（卷帘拖拽 / 并排 / 适应画布 / 100%）+ 一键交付栏 */

import { bundleUrl } from './api.js';
import { escapeHtml, formatBytes, icon, toast } from './ui.js';

export function createCompareController({ onReuse } = {}) {
  const panel = document.getElementById('compare-panel');
  const jobLabel = document.getElementById('compare-job-label');
  const compareEmpty = document.getElementById('compare-empty');
  const compareBody = document.getElementById('compare-body');
  const selectors = document.getElementById('compare-selectors');
  const baseSelect = document.getElementById('compare-base-select');
  const overlaySelect = document.getElementById('compare-overlay-select');
  const note = document.getElementById('compare-note');
  const stage = document.getElementById('compare-stage');
  const frame = document.getElementById('compare-frame');
  const imgA = document.getElementById('compare-img-a');
  const imgB = document.getElementById('compare-img-b');
  const overlayWrap = document.getElementById('compare-overlay-wrap');
  const divider = document.getElementById('compare-divider');
  const labelA = document.getElementById('compare-label-a');
  const labelB = document.getElementById('compare-label-b');
  const percent = document.getElementById('compare-percent');
  const ruler = document.getElementById('compare-ruler');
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
        label: `上传原图 REF${refInfo.fileName ? ` · ${refInfo.fileName}` : ''}`,
        url: refInfo.previewUrl,
      });
      seen.add('ref');
    }
    for (const artifact of artifacts || []) {
      if (!artifact || artifact.kind !== 'image' || !artifact.url) continue;
      const key = `art:${artifact.path}`;
      if (seen.has(key)) continue;
      seen.add(key);
      let label;
      if (artifact.role === 'screenshot') {
        label = artifact.path.startsWith('run_figma/')
          ? '浏览器截图 · final.html'
          : '浏览器截图 · 00_screenshot.png';
      } else if (artifact.role === 'figma_export') {
        label = 'Figma 导出图 · export.png';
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
    if (ruler) ruler.classList.toggle('is-hidden', state.mode !== 'curtain');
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
    if (count <= 1) {
      note.textContent = '仅检测到 1 张图像，已同图对照占位（等待更多产物）';
    } else if (state.zoom === '100') {
      note.textContent = `100% 原始像素 · ${state.natural.width}×${state.natural.height} · 可滚动查看`;
    } else {
      note.textContent = `${count} 个图像视图 · 拖拽分割线 0%–100% 对比`;
    }
  }

  function renderImages() {
    const viewA = currentView(state.selectedA) || state.views[0];
    const viewB = currentView(state.selectedB) || viewA;
    if (!viewA || !imgA || !imgB) return;
    if (imgA.getAttribute('src') !== viewA.url) imgA.src = viewA.url;
    if (imgB.getAttribute('src') !== viewB.url) imgB.src = viewB.url;
    if (labelA) labelA.textContent = `A · ${viewA.label}`;
    if (labelB) labelB.textContent = `B · ${viewB.label}`;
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
    if (jobLabel) jobLabel.textContent = state.job ? `#${String(state.job.id).slice(0, 8)}` : '';
    renderSelectors();
    if (!views.length) {
      if (compareBody) compareBody.classList.add('hidden');
      if (compareEmpty) {
        compareEmpty.classList.remove('hidden');
        const emptyText = compareEmpty.querySelector('span');
        if (emptyText) {
          if (!state.job) emptyText.textContent = '选择一个任务后，这里会加载上传原图 / 浏览器截图 / Figma 导出图用于卷帘验收';
          else if (state.job.status === 'queued' || state.job.status === 'running') emptyText.textContent = '任务运行中，图像产物生成后会自动出现在这里';
          else emptyText.textContent = '该任务暂无可用于对比的图像产物（上传原图 / 浏览器截图 / Figma 导出图）';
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
      deliveryCard.innerHTML = `
        <div class="card-head"><div class="card-title">${icon('i-package')}一键交付</div></div>
        <div class="ledger-empty">提交任务并完成后，这里会按实际产物点亮下载按钮。</div>
      `;
      return;
    }
    const rp = findArtifact(artifacts, 'prototype_rp', 'axure');
    const finalHtml = findArtifact(artifacts, 'final_html');
    const bundleReady = artifacts.length > 0;
    const rpLabel = rp ? `下载 Axure .rp <span class="deliver-meta">${formatBytes(rp.size)}</span>` : 'Axure .rp <span class="deliver-meta">暂无</span>';
    const htmlLabel = finalHtml ? `新标签预览 final.html <span class="deliver-meta">沙箱只读</span>` : 'final.html <span class="deliver-meta">暂无</span>';
    const bundleLabel = bundleReady ? `下载整包 bundle.zip <span class="deliver-meta">${artifacts.length} 个产物</span>` : 'bundle.zip <span class="deliver-meta">暂无</span>';

    const rpButton = rp
      ? `<a class="deliver-btn is-primary" href="${escapeHtml(rp.url)}" download data-artifact-role="prototype_rp">${icon('i-download')}<span>${rpLabel}</span></a>`
      : `<span class="deliver-btn is-disabled" data-artifact-role="prototype_rp">${icon('i-download')}<span>${rpLabel}</span></span>`;
    const htmlButton = finalHtml
      ? `<a class="deliver-btn" href="${escapeHtml(finalHtml.url)}" target="_blank" rel="noopener" data-action="preview_html">${icon('i-external')}<span>${htmlLabel}</span></a>`
      : `<span class="deliver-btn is-disabled" data-action="preview_html">${icon('i-external')}<span>${htmlLabel}</span></span>`;
    const bundleButton = bundleReady
      ? `<a class="deliver-btn" href="${bundleUrl(job.id)}" download data-action="bundle">${icon('i-package')}<span>${bundleLabel}</span></a>`
      : `<span class="deliver-btn is-disabled" data-action="bundle">${icon('i-package')}<span>${bundleLabel}</span></span>`;

    const showReuse = job.route === 'hybrid' && job.status === 'succeeded';
    const reuseHtml = showReuse
      ? `<div class="reuse-row">
           <button type="button" class="reuse-btn" data-reuse-tool="axure" ${state.reusing ? 'disabled' : ''}>${icon('i-zap')}<span>零成本补发 Axure</span></button>
           <button type="button" class="reuse-btn" data-reuse-tool="figma" ${state.reusing ? 'disabled' : ''}>${icon('i-zap')}<span>零成本补发 Figma</span></button>
         </div>
         <div class="delivery-hint">--hybrid-reuse 复用既有真值包与 final.html，不再调用视觉模型。</div>`
      : '';
    let hint = '';
    if (job.status === 'queued' || job.status === 'running') hint = '任务运行中，产物生成后按钮会自动点亮。';
    else if (job.status === 'succeeded') hint = '按钮按实际产物点亮；bundle.zip 打包关键交付物。';
    else hint = `任务状态：${job.status}，暂无完整交付物。`;

    deliveryCard.innerHTML = `
      <div class="card-head"><div class="card-title">${icon('i-package')}一键交付</div><span class="card-tag">artifacts</span></div>
      <div class="delivery-actions" id="delivery-actions">
        ${rpButton}
        ${htmlButton}
        ${bundleButton}
      </div>
      ${reuseHtml}
      <div class="delivery-hint">${escapeHtml(hint)}</div>
    `;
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
    const reuseButton = event.target.closest('[data-reuse-tool]');
    if (!reuseButton || state.reusing || !state.job) return;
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
