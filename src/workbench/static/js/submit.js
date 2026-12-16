/* 提交台：截图上传/拖拽/粘贴 + 网页零 Token URL 提交 */

import { createJobWithImage, createJobWithUrl } from './api.js';
import { escapeHtml, formatBytes, toast } from './ui.js';

const MAX_UPLOAD_BYTES = 20 * 1024 * 1024;
const ALLOWED_MIME = new Set(['image/png', 'image/jpeg', 'image/webp']);
const ALLOWED_EXT = /\.(png|jpe?g|webp)$/i;
const STORAGE_KEY = 'workbench.submittedBy';

const TIER_HINTS = {
  economy: '$0.20',
  medium: '$0.50',
  flagship: '$0.70',
};

const PRESET_HINTS = {
  fast: '~2 min',
  quality: '~8 min',
  refine: '4 轮',
};

export function createSubmitController({ getHealth, onJobCreated } = {}) {
  const form = document.getElementById('submit-form');
  const tabs = Array.from(document.querySelectorAll('#main-tabs [data-tab]'));
  const panels = {
    screenshot: document.getElementById('panel-screenshot'),
    webpage: document.getElementById('panel-webpage'),
  };
  const dropzone = document.getElementById('dropzone');
  const dropzoneEmpty = document.getElementById('dropzone-empty');
  const dropzonePreview = document.getElementById('dropzone-preview');
  const imageInput = document.getElementById('image-input');
  const previewImg = document.getElementById('preview-img');
  const previewName = document.getElementById('preview-name');
  const previewSub = document.getElementById('preview-sub');
  const clearImageBtn = document.getElementById('clear-image-btn');
  const routeSegment = document.getElementById('route-segment');
  const hybridOptions = document.getElementById('hybrid-options');
  const hybridTier = document.getElementById('hybrid-tier');
  const hybridPreset = document.getElementById('hybrid-preset');
  const tierHint = document.getElementById('tier-hint');
  const presetHint = document.getElementById('preset-hint');
  const imageTool = document.getElementById('image-tool');
  const pageUrl = document.getElementById('page-url');
  const pageTool = document.getElementById('page-tool');
  const figmaWarning = document.getElementById('figma-warning');
  const pageFigmaWarning = document.getElementById('page-figma-warning');
  const submittedBy = document.getElementById('submitted-by');
  const submitBtn = document.getElementById('submit-btn');
  const submitLabel = document.getElementById('submit-label');
  const formError = document.getElementById('form-error');

  const state = {
    activeTab: 'screenshot',
    route: 'hybrid',
    imageFile: null,
    previewUrl: null,
    imageWidth: null,
    imageHeight: null,
    submitting: false,
    health: null,
    dragDepth: 0,
  };

  function setFormError(message) {
    if (!formError) return;
    if (!message) {
      formError.classList.add('hidden');
      formError.textContent = '';
      return;
    }
    formError.textContent = message;
    formError.classList.remove('hidden');
  }

  function updateSubmitLabel() {
    if (!submitLabel) return;
    if (state.submitting) {
      submitLabel.textContent = '提交中…';
      return;
    }
    if (state.activeTab === 'webpage') {
      submitLabel.textContent = '提交网页直出';
    } else if (state.route === 'hybrid') {
      submitLabel.textContent = '提交截图复刻';
    } else {
      submitLabel.textContent = '提交 Omni-CV 任务';
    }
  }

  function setSubmitting(value) {
    state.submitting = Boolean(value);
    if (submitBtn) submitBtn.disabled = state.submitting;
    updateSubmitLabel();
  }

  function setActiveTab(tab) {
    state.activeTab = tab;
    tabs.forEach((button) => {
      const active = button.dataset.tab === tab;
      button.classList.toggle('active', active);
      button.setAttribute('aria-selected', active ? 'true' : 'false');
    });
    Object.entries(panels).forEach(([name, panel]) => {
      if (!panel) return;
      panel.classList.toggle('hidden', name !== tab);
    });
    setFormError('');
    updateSubmitLabel();
    updateFigmaWarnings();
  }

  function isAllowedImage(file) {
    if (!file) return false;
    const typeOk = ALLOWED_MIME.has(String(file.type || '').toLowerCase());
    const nameOk = ALLOWED_EXT.test(String(file.name || ''));
    return typeOk || nameOk;
  }

  function showImagePreview() {
    if (!dropzoneEmpty || !dropzonePreview) return;
    const hasImage = Boolean(state.imageFile && state.previewUrl);
    dropzoneEmpty.classList.toggle('hidden', hasImage);
    dropzonePreview.classList.toggle('hidden', !hasImage);
    if (!hasImage) return;
    previewImg.src = state.previewUrl;
    previewName.textContent = state.imageFile.name || 'clipboard.png';
    const dims = state.imageWidth && state.imageHeight ? `${state.imageWidth}×${state.imageHeight} · ` : '';
    previewSub.textContent = `${dims}${formatBytes(state.imageFile.size)}`;
  }

  function clearImage({ revoke = true } = {}) {
    if (revoke && state.previewUrl) {
      try {
        URL.revokeObjectURL(state.previewUrl);
      } catch {
        /* ignore */
      }
    }
    state.imageFile = null;
    state.previewUrl = null;
    state.imageWidth = null;
    state.imageHeight = null;
    if (imageInput) imageInput.value = '';
    showImagePreview();
  }

  function acceptImageFile(file, sourceLabel = '') {
    if (!file) return;
    if (!isAllowedImage(file)) {
      const message = '仅支持 PNG / JPEG / WebP 图片';
      setFormError(message);
      toast(message, 'warn');
      return;
    }
    if (file.size > MAX_UPLOAD_BYTES) {
      const message = '图片超过 20MB 上限，请压缩后重试';
      setFormError(message);
      toast(message, 'warn');
      return;
    }
    if (state.previewUrl) {
      try {
        URL.revokeObjectURL(state.previewUrl);
      } catch {
        /* ignore */
      }
    }
    const name = file.name && file.name.trim() ? file.name : 'clipboard.png';
    const normalized = file.name && file.name.trim() ? file : new File([file], name, { type: file.type || 'image/png' });
    const url = URL.createObjectURL(normalized);
    state.imageFile = normalized;
    state.previewUrl = url;
    state.imageWidth = null;
    state.imageHeight = null;
    setFormError('');
    const probe = new Image();
    probe.onload = () => {
      if (state.previewUrl !== url) return;
      state.imageWidth = probe.naturalWidth;
      state.imageHeight = probe.naturalHeight;
      showImagePreview();
    };
    probe.onerror = () => {
      if (state.previewUrl !== url) return;
      showImagePreview();
    };
    probe.src = url;
    showImagePreview();
    if (sourceLabel) toast(`已载入${sourceLabel}：${name}`, 'success', 2200);
  }

  function updateFigmaWarnings() {
    const bridge = state.health && state.health.services && state.health.services.figma_bridge;
    const offline = Boolean(state.health && bridge && bridge.ok === false);
    const showImage = offline && state.activeTab === 'screenshot' && imageTool && imageTool.value === 'figma';
    const showPage = offline && state.activeTab === 'webpage' && pageTool && pageTool.value === 'figma';
    if (figmaWarning) figmaWarning.classList.toggle('hidden', !showImage);
    if (pageFigmaWarning) pageFigmaWarning.classList.toggle('hidden', !showPage);
  }

  function updateHints() {
    if (tierHint) tierHint.textContent = TIER_HINTS[hybridTier.value] || '';
    if (presetHint) presetHint.textContent = PRESET_HINTS[hybridPreset.value] || '';
  }

  function syncToolOptions() {
    if (!imageTool) return;
    const svgOption = imageTool.querySelector('option[value="svg"]');
    if (svgOption) svgOption.disabled = state.route === 'hybrid';
    if (state.route === 'hybrid' && imageTool.value === 'svg') {
      imageTool.value = 'figma';
    }
    if (hybridOptions) hybridOptions.classList.toggle('hidden', state.route !== 'hybrid');
    updateFigmaWarnings();
    updateSubmitLabel();
  }

  function setRoute(route) {
    state.route = route === 'omni-cv' ? 'omni-cv' : 'hybrid';
    if (routeSegment) {
      routeSegment.querySelectorAll('[data-route]').forEach((button) => {
        button.classList.toggle('active', button.dataset.route === state.route);
      });
    }
    syncToolOptions();
  }

  function validatePageUrl() {
    const raw = (pageUrl.value || '').trim();
    if (!raw) return { ok: false, message: '请输入网页 URL（http:// 或 https://）' };
    let parsed;
    try {
      parsed = new URL(raw);
    } catch {
      return { ok: false, message: 'URL 格式不正确，例如 http://192.168.1.20:3000/page' };
    }
    if (!['http:', 'https:'].includes(parsed.protocol)) {
      return { ok: false, message: '仅支持 http:// 或 https:// 协议（拒绝 file:// / javascript: / data:）' };
    }
    if (!parsed.hostname) return { ok: false, message: 'URL 缺少主机名' };
    return { ok: true, url: raw };
  }

  function currentSubmittedBy() {
    return (submittedBy.value || '').trim() || 'anonymous';
  }

  async function handleSubmit(event) {
    event.preventDefault();
    if (state.submitting) return;
    setFormError('');
    if (pageUrl) pageUrl.classList.remove('is-invalid');

    try {
      setSubmitting(true);
      let job;
      let refInfo = null;
      if (state.activeTab === 'screenshot') {
        if (!state.imageFile) {
          const message = '请先上传、拖拽或按 Ctrl+V 粘贴一张截图';
          setFormError(message);
          toast(message, 'warn');
          return;
        }
        const formData = new FormData();
        formData.append('image', state.imageFile, state.imageFile.name || 'clipboard.png');
        formData.append('route', state.route);
        formData.append('tool', imageTool.value);
        if (state.route === 'hybrid') {
          formData.append('preset', hybridPreset.value);
          if (hybridTier.value) formData.append('tier', hybridTier.value);
        }
        formData.append('submitted_by', currentSubmittedBy());
        refInfo = {
          previewUrl: state.previewUrl,
          fileName: state.imageFile.name || 'clipboard.png',
          width: state.imageWidth,
          height: state.imageHeight,
          size: state.imageFile.size,
        };
        job = await createJobWithImage(formData);
        // 移交 object URL 给本任务的 REF 对比视图，不再撤销
        clearImage({ revoke: false });
      } else {
        const validation = validatePageUrl();
        if (!validation.ok) {
          pageUrl.classList.add('is-invalid');
          setFormError(validation.message);
          toast(validation.message, 'warn');
          return;
        }
        job = await createJobWithUrl({
          url: validation.url,
          route: 'dom',
          tool: pageTool.value,
          submitted_by: currentSubmittedBy(),
        });
      }
      setFormError('');
      toast(`任务已提交 · #${String(job.id).slice(0, 6)} 进入单车道队列`, 'success');
      if (typeof onJobCreated === 'function') {
        await onJobCreated(job, refInfo);
      }
    } catch (err) {
      const message = err && err.detail ? err.detail : err && err.message ? err.message : '提交失败';
      setFormError(message);
      toast(message, 'error');
    } finally {
      setSubmitting(false);
    }
  }

  function bindEvents() {
    tabs.forEach((button) => {
      button.addEventListener('click', () => setActiveTab(button.dataset.tab));
    });

    if (routeSegment) {
      routeSegment.addEventListener('click', (event) => {
        const button = event.target.closest('[data-route]');
        if (!button) return;
        setRoute(button.dataset.route);
      });
    }
    if (hybridTier) hybridTier.addEventListener('change', updateHints);
    if (hybridPreset) hybridPreset.addEventListener('change', updateHints);
    if (imageTool) imageTool.addEventListener('change', updateFigmaWarnings);
    if (pageTool) pageTool.addEventListener('change', updateFigmaWarnings);

    if (dropzone) {
      dropzone.addEventListener('click', (event) => {
        if (event.target.closest('#clear-image-btn')) return;
        imageInput.click();
      });
      dropzone.addEventListener('keydown', (event) => {
        if (event.key === 'Enter' || event.key === ' ') {
          event.preventDefault();
          imageInput.click();
        }
      });
      dropzone.addEventListener('dragenter', (event) => {
        event.preventDefault();
        state.dragDepth += 1;
        dropzone.classList.add('is-dragging');
      });
      dropzone.addEventListener('dragover', (event) => {
        event.preventDefault();
        if (event.dataTransfer) event.dataTransfer.dropEffect = 'copy';
        dropzone.classList.add('is-dragging');
      });
      dropzone.addEventListener('dragleave', (event) => {
        event.preventDefault();
        state.dragDepth = Math.max(0, state.dragDepth - 1);
        if (state.dragDepth === 0) dropzone.classList.remove('is-dragging');
      });
      dropzone.addEventListener('drop', (event) => {
        event.preventDefault();
        state.dragDepth = 0;
        dropzone.classList.remove('is-dragging');
        const files = event.dataTransfer && event.dataTransfer.files;
        if (files && files.length > 0) {
          setActiveTab('screenshot');
          acceptImageFile(files[0], '拖入截图');
        }
      });
    }
    if (imageInput) {
      imageInput.addEventListener('change', () => {
        const file = imageInput.files && imageInput.files[0];
        if (file) acceptImageFile(file, '本地截图');
      });
    }
    if (clearImageBtn) {
      clearImageBtn.addEventListener('click', (event) => {
        event.stopPropagation();
        clearImage();
        setFormError('');
      });
    }

    document.addEventListener('paste', (event) => {
      const items = (event.clipboardData && event.clipboardData.items) || [];
      for (const item of items) {
        if (item.kind === 'file' && String(item.type || '').startsWith('image/')) {
          const file = item.getAsFile();
          if (file) {
            event.preventDefault();
            setActiveTab('screenshot');
            acceptImageFile(file, '剪贴板截图');
            return;
          }
        }
      }
    });

    if (pageUrl) {
      pageUrl.addEventListener('input', () => {
        pageUrl.classList.remove('is-invalid');
        setFormError('');
      });
    }

    if (submittedBy) {
      try {
        submittedBy.value = window.localStorage.getItem(STORAGE_KEY) || '';
      } catch {
        /* ignore storage errors */
      }
      const persist = () => {
        try {
          const value = submittedBy.value.trim();
          if (value) window.localStorage.setItem(STORAGE_KEY, value);
          else window.localStorage.removeItem(STORAGE_KEY);
        } catch {
          /* ignore */
        }
      };
      submittedBy.addEventListener('input', persist);
      submittedBy.addEventListener('blur', persist);
    }

    if (form) {
      form.addEventListener('submit', handleSubmit);
    }
  }

  function setHealth(health) {
    state.health = health || null;
    updateFigmaWarnings();
  }

  function init() {
    bindEvents();
    updateHints();
    syncToolOptions();
    showImagePreview();
  }

  return {
    init,
    setHealth,
    switchTab: setActiveTab,
    getHealth: () => state.health,
    getSelectedFile: () => state.imageFile,
  };
}

export { escapeHtml };
