/* API 访问层：所有请求走同源 fetch，401 触发全局未授权事件 */

export class ApiError extends Error {
  constructor(status, detail, payload = null) {
    super(detail || `HTTP ${status}`);
    this.name = 'ApiError';
    this.status = status;
    this.detail = detail || `请求失败（HTTP ${status}）`;
    this.payload = payload;
  }
}

async function request(path, { method = 'GET', body, headers = {} } = {}) {
  const options = {
    method,
    credentials: 'same-origin',
    headers: { Accept: 'application/json', ...headers },
  };
  if (body instanceof FormData) {
    options.body = body;
  } else if (body !== undefined) {
    options.headers['Content-Type'] = 'application/json';
    options.body = JSON.stringify(body);
  }
  let response;
  try {
    response = await fetch(path, options);
  } catch {
    throw new ApiError(0, '网络连接失败，请确认工作台服务仍在运行');
  }
  const contentType = response.headers.get('content-type') || '';
  let payload = null;
  try {
    if (contentType.includes('application/json')) {
      payload = await response.json();
    } else {
      const text = await response.text();
      payload = text || null;
    }
  } catch {
    payload = null;
  }
  if (!response.ok) {
    let detail = '';
    if (payload && typeof payload === 'object') {
      const raw = payload.detail ?? payload.message ?? '';
      detail = typeof raw === 'string' ? raw : JSON.stringify(raw);
    } else if (typeof payload === 'string') {
      detail = payload;
    }
    if (response.status === 401 && !path.endsWith('/auth/login') && !path.endsWith('/auth/status')) {
      window.dispatchEvent(new CustomEvent('workbench:unauthorized'));
    }
    throw new ApiError(
      response.status,
      detail || `请求失败（HTTP ${response.status}）`,
      payload
    );
  }
  return payload;
}

export const apiGet = (path) => request(path, { method: 'GET' });
export const apiPost = (path, body) => request(path, { method: 'POST', body });

export function getHealth() {
  return apiGet('/api/health');
}

export function getAuthStatus() {
  return apiGet('/api/auth/status');
}

export function login(token) {
  return apiPost('/api/auth/login', { token });
}

export function logout() {
  return apiPost('/api/auth/logout');
}

export function getMeta() {
  return apiGet('/api/meta');
}

export function startService(name) {
  return apiPost(`/api/services/${encodeURIComponent(name)}/start`);
}

export function getPluginInfo() {
  return apiGet('/api/plugin/info');
}

export function createJobWithImage(formData) {
  return request('/api/jobs', { method: 'POST', body: formData });
}

export function createJobWithUrl(payload) {
  return apiPost('/api/jobs', payload);
}

export function listJobs({ status = '', submittedBy = '', limit = 50, offset = 0 } = {}) {
  const params = new URLSearchParams();
  if (status) params.set('status', status);
  if (submittedBy) params.set('submitted_by', submittedBy);
  params.set('limit', String(limit));
  params.set('offset', String(offset));
  return apiGet(`/api/jobs?${params.toString()}`);
}

export function getJob(jobId) {
  return apiGet(`/api/jobs/${encodeURIComponent(jobId)}`);
}

export function cancelJob(jobId) {
  return apiPost(`/api/jobs/${encodeURIComponent(jobId)}/cancel`);
}

export function retryJob(jobId) {
  return apiPost(`/api/jobs/${encodeURIComponent(jobId)}/retry`);
}

export function reuseJob(jobId, tool) {
  return apiPost(`/api/jobs/${encodeURIComponent(jobId)}/reuse`, { tool });
}

export function submitFeedback(jobId, payload) {
  return apiPost(`/api/jobs/${encodeURIComponent(jobId)}/feedback`, payload);
}

export function getFeedback(jobId) {
  return apiGet(`/api/jobs/${encodeURIComponent(jobId)}/feedback`);
}

export function getLogs(jobId, stream = 'stdout', tail = 500) {
  const params = new URLSearchParams({ stream, tail: String(tail) });
  return apiGet(`/api/jobs/${encodeURIComponent(jobId)}/logs?${params.toString()}`);
}

export function getReport(jobId) {
  return apiGet(`/api/jobs/${encodeURIComponent(jobId)}/report`);
}

export function getArtifacts(jobId) {
  return apiGet(`/api/jobs/${encodeURIComponent(jobId)}/artifacts`);
}

export function bundleUrl(jobId) {
  return `/api/jobs/${encodeURIComponent(jobId)}/bundle.zip`;
}

export function eventsUrl(jobId, afterEventId = 0) {
  const base = `/api/jobs/${encodeURIComponent(jobId)}/events`;
  const id = Number(afterEventId) || 0;
  return id > 0 ? `${base}?last_event_id=${id}` : base;
}
