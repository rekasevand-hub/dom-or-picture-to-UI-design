/* 应用入口：主题切换 / 鉴权编排 / 健康条 / 提交台 / 队列详情 / 卷帘验收台 */

import {
  getAuthStatus,
  login,
  logout,
  reuseJob,
} from './api.js';
import { createHealthController } from './health.js';
import { createSubmitController } from './submit.js';
import { createJobsController } from './jobs.js';
import { createCompareController } from './compare.js';
import { initPluginGuide } from './plugin.js';
import { toast } from './ui.js';

const authOverlay = document.getElementById('auth-overlay');
const authForm = document.getElementById('auth-form');
const authToken = document.getElementById('auth-token');
const authError = document.getElementById('auth-error');
const authLoginBtn = document.getElementById('auth-login-btn');
const logoutBtn = document.getElementById('logout-btn');
const themeToggle = document.getElementById('theme-toggle');

const refStore = new Map();
let healthCtl = null;
let submitCtl = null;
let jobsCtl = null;
let compareCtl = null;
let started = false;

function applyTheme(theme) {
  const next = theme === 'dark' ? 'dark' : 'light';
  document.documentElement.setAttribute('data-theme', next);
  if (themeToggle) {
    const label = next === 'dark' ? '切换到浅色主题' : '切换到暗色主题';
    themeToggle.title = label;
    themeToggle.setAttribute('aria-label', label);
  }
}

function initTheme() {
  let saved = 'light';
  try {
    saved = window.localStorage.getItem('workbench.theme') || 'light';
  } catch {
    saved = 'light';
  }
  applyTheme(saved === 'dark' ? 'dark' : 'light');
  if (themeToggle) {
    themeToggle.addEventListener('click', () => {
      const current = document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light';
      const next = current === 'dark' ? 'light' : 'dark';
      applyTheme(next);
      try {
        window.localStorage.setItem('workbench.theme', next);
      } catch {
        /* ignore */
      }
    });
  }
}

function showAuthOverlay(message = '') {
  if (!authOverlay) return;
  authOverlay.classList.remove('hidden');
  if (authError) {
    if (message) {
      authError.textContent = message;
      authError.classList.remove('hidden');
    } else {
      authError.classList.add('hidden');
      authError.textContent = '';
    }
  }
  if (authToken) {
    authToken.value = '';
    window.setTimeout(() => authToken.focus(), 30);
  }
}

function hideAuthOverlay() {
  if (authOverlay) authOverlay.classList.add('hidden');
}

function startWorkbench() {
  if (started) return;
  started = true;

  jobsCtl = createJobsController({
    onContext: ({ job, artifacts, report }) => {
      if (!compareCtl) return;
      compareCtl.update({
        job,
        artifacts,
        report,
        refInfo: job ? refStore.get(job.id) : null,
      });
    },
    onQueueChange: () => {
      if (healthCtl) healthCtl.refresh();
    },
  });

  compareCtl = createCompareController({
    onReuse: async (jobId, tool) => {
      const newJob = await reuseJob(jobId, tool);
      toast(`已创建零成本复用任务（${tool === 'axure' ? 'Axure' : 'Figma'}）`, 'success');
      if (jobsCtl) {
        await jobsCtl.refreshList({ silent: true });
        await jobsCtl.selectJob(newJob.id);
      }
      if (healthCtl) healthCtl.refresh();
    },
  });

  submitCtl = createSubmitController({
    getHealth: () => (healthCtl ? healthCtl.getLastHealth() : null),
    onJobCreated: async (job, refInfo) => {
      if (refInfo && refInfo.previewUrl) refStore.set(job.id, refInfo);
      if (jobsCtl) {
        await jobsCtl.refreshList({ silent: true });
        await jobsCtl.selectJob(job.id);
      }
      if (healthCtl) healthCtl.refresh();
    },
  });

  initPluginGuide();
  submitCtl.init();
  compareCtl.init();

  healthCtl = createHealthController({
    onUpdate: (health) => {
      if (submitCtl) submitCtl.setHealth(health);
    },
  });
  healthCtl.start();
  jobsCtl.start();
}

async function checkAuthAndBoot() {
  try {
    const status = await getAuthStatus();
    const needLogin = Boolean(status && status.auth_required && !status.authenticated);
    if (logoutBtn) logoutBtn.classList.toggle('hidden', !(status && status.auth_required));
    if (needLogin) {
      showAuthOverlay();
      return;
    }
    hideAuthOverlay();
    startWorkbench();
  } catch (err) {
    showAuthOverlay((err && (err.detail || err.message)) || '无法连接工作台服务');
  }
}

function bindGlobalEvents() {
  if (authForm) {
    authForm.addEventListener('submit', async (event) => {
      event.preventDefault();
      const token = authToken && authToken.value ? authToken.value.trim() : '';
      if (!token) {
        if (authError) {
          authError.textContent = '请输入访问口令';
          authError.classList.remove('hidden');
        }
        return;
      }
      if (authLoginBtn) authLoginBtn.disabled = true;
      try {
        await login(token);
        window.location.reload();
      } catch (err) {
        if (authError) {
          authError.textContent = err && err.status === 401 ? '访问口令错误，请重试' : (err && (err.detail || err.message)) || '登录失败';
          authError.classList.remove('hidden');
        }
        if (authLoginBtn) authLoginBtn.disabled = false;
        if (authToken) authToken.select();
      }
    });
  }
  if (logoutBtn) {
    logoutBtn.addEventListener('click', async () => {
      logoutBtn.disabled = true;
      try {
        await logout();
      } catch {
        /* 即使接口失败也刷新回登录态 */
      }
      window.location.reload();
    });
  }
  window.addEventListener('workbench:unauthorized', () => {
    if (authOverlay && authOverlay.classList.contains('hidden')) {
      showAuthOverlay('登录已失效，请重新输入访问口令');
    }
  });
}

function main() {
  initTheme();
  bindGlobalEvents();
  checkAuthAndBoot();
}

if (document.readyState === 'loading') {
  document.addEventListener('DOMContentLoaded', main);
} else {
  main();
}
