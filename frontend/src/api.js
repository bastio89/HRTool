const API_BASE = '/api';
const GRAPHRAG_API_BASE = '/graphrag-api';
const CREDIT_REFRESH_EVENT = 'hrtool-credit-refresh';

function authHeaders() {
  const token = localStorage.getItem('hrtool_token');
  return token ? { Authorization: `Bearer ${token}` } : {};
}

export function parseCsvText(text) {
  const source = String(text || '').replace(/^\uFEFF/, '')
  if (!source.trim()) return []

  const rows = []
  let currentRow = []
  let currentCell = ''
  let inQuotes = false

  const pushCell = () => {
    currentRow.push(currentCell)
    currentCell = ''
  }

  const pushRow = () => {
    if (currentRow.length === 0 && !currentCell) return
    pushCell()
    if (currentRow.some(cell => String(cell).trim() !== '')) {
      rows.push(currentRow)
    }
    currentRow = []
  }

  for (let index = 0; index < source.length; index += 1) {
    const char = source[index]
    if (char === '"') {
      if (inQuotes && source[index + 1] === '"') {
        currentCell += '"'
        index += 1
      } else {
        inQuotes = !inQuotes
      }
      continue
    }

    if (!inQuotes && (char === ',' || char === ';')) {
      pushCell()
      continue
    }

    if (!inQuotes && (char === '\n' || char === '\r')) {
      if (char === '\r' && source[index + 1] === '\n') {
        index += 1
      }
      pushRow()
      continue
    }

    currentCell += char
  }

  pushRow()

  if (rows.length === 0) return []
  const headers = rows.shift().map(header => header.trim())
  return rows.map(row => {
    const record = {}
    headers.forEach((header, index) => {
      record[header] = row[index] ?? ''
    })
    return record
  })
}

function parseFilenameFromDisposition(disposition) {
  if (!disposition) return null
  const utf8Match = disposition.match(/filename\*=UTF-8''([^;]+)/i)
  if (utf8Match?.[1]) {
    try {
      return decodeURIComponent(utf8Match[1])
    } catch {
      return utf8Match[1]
    }
  }
  const quotedMatch = disposition.match(/filename="?([^";]+)"?/i)
  return quotedMatch?.[1] || null
}

function normalizeErrorMessage(error, fallback) {
  if (typeof error === 'string' && error.trim()) return error.trim()
  if (error && typeof error === 'object') {
    if (typeof error.message === 'string' && error.message.trim()) return error.message.trim()
    if (typeof error.error === 'string' && error.error.trim()) return error.error.trim()
    if (error.error && typeof error.error === 'object' && typeof error.error.message === 'string' && error.error.message.trim()) {
      return error.error.message.trim()
    }
    if (typeof error.details === 'string' && error.details.trim()) return error.details.trim()
    if (error.details && typeof error.details === 'object' && typeof error.details.message === 'string' && error.details.message.trim()) {
      return error.details.message.trim()
    }
  }
  return fallback
}

// Fehler aus Backend (error/details) und GraphRAG (detail, ggf. als Objekt
// mit error/code/existing, z. B. bei einer Dublette) einheitlich abbilden.
function apiErrorFromPayload(payload, fallback) {
  const detail = payload?.detail && typeof payload.detail === 'object' ? payload.detail : null
  const source = detail || payload || {}
  // Die genauere Angabe (details/detail) geht vor der allgemeinen (error).
  const text = (value) => (typeof value === 'string' && value.trim() ? value.trim() : null)
  const message = text(payload?.details) || text(payload?.detail) || normalizeErrorMessage(source, null) || fallback
  const failure = new Error(message)
  failure.code = source.code
  failure.existing = source.existing
  failure.field = source.field
  return failure
}

function notifyCreditRefresh(detail = {}) {
  if (typeof window === 'undefined') return;
  window.dispatchEvent(new CustomEvent(CREDIT_REFRESH_EVENT, { detail }));
}

export function subscribeCreditRefresh(handler) {
  if (typeof window === 'undefined') return () => {};
  const listener = (event) => handler(event.detail || {});
  window.addEventListener(CREDIT_REFRESH_EVENT, listener);
  return () => window.removeEventListener(CREDIT_REFRESH_EVENT, listener);
}

async function request(url, options = {}) {
  const { timeout, signal, ...fetchOptions } = options;
  let controller, timeoutId;
  let timedOut = false;
  const abort = () => controller.abort(signal.reason);
  if (timeout) {
    controller = new AbortController();
    if (signal?.aborted) controller.abort(signal.reason);
    else signal?.addEventListener('abort', abort, { once: true });
    timeoutId = setTimeout(() => { timedOut = true; controller.abort(); }, timeout);
  }

  try {
    const response = await fetch(`${API_BASE}${url}`, {
      ...fetchOptions,
      headers: { 'Content-Type': 'application/json', ...authHeaders(), ...fetchOptions.headers },
      signal: controller?.signal || signal,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({ error: 'Netzwerkfehler' }));
      const failure = apiErrorFromPayload(error, `HTTP ${response.status ?? 'unknown'}`);
      failure.status = response.status;
      throw failure;
    }
    return await response.json();
  } catch (err) {
    if (err.name === 'AbortError' && timedOut) {
      throw new Error('Zeitüberschreitung — die Anfrage hat zu lange gedauert. Bitte erneut versuchen.');
    }
    throw err;
  } finally {
    if (timeoutId) clearTimeout(timeoutId);
    signal?.removeEventListener('abort', abort);
  }
}

function waitForMatchingPoll(signal) {
  return new Promise((resolve, reject) => {
    const abort = () => {
      clearTimeout(timer);
      signal?.removeEventListener('abort', abort);
      reject(new DOMException('Matching-Abfrage abgebrochen', 'AbortError'));
    };
    const timer = setTimeout(() => {
      signal?.removeEventListener('abort', abort);
      resolve();
    }, 3000);
    if (signal?.aborted) abort();
    else signal?.addEventListener('abort', abort, { once: true });
  });
}

export async function resolveMatchingResult(initial, { signal, onProgress } = {}) {
  if (initial?.status !== 'pending') return initial;
  const runId = initial.runId;
  if (typeof runId !== 'string' || !runId) throw new Error('Pending-Antwort ohne Matching-Lauf-ID');
  const loadStatus = async previous => {
    try {
      return await request(`/matching/runs/${encodeURIComponent(runId)}`, { signal });
    } catch (error) {
      error.runId = runId;
      error.progress = previous;
      throw error;
    }
  };
  let current = initial;
  if (current.stage) {
    if (signal?.aborted) throw new DOMException('Matching-Abfrage abgebrochen', 'AbortError');
    onProgress?.(current);
    current = await loadStatus(current);
  }
  while (true) {
    if (signal?.aborted) throw new DOMException('Matching-Abfrage abgebrochen', 'AbortError');
    onProgress?.(current);
    if (['completed', 'completed_with_errors'].includes(current.stage)) {
      const payload = current.resultPayload;
      const hasResultRows = Array.isArray(payload?.results)
        || Array.isArray(payload?.matrix)
        || Array.isArray(payload?.results?.results)
        || Array.isArray(payload?.results?.matrix);
      if (!hasResultRows) {
        throw Object.assign(new Error('Matching-Abschluss ohne vollstaendiges Ergebnis'), { runId, progress: current });
      }
      return payload;
    }
    if (['failed', 'needs_review', 'blocked_credits'].includes(current.stage)) {
      throw Object.assign(new Error(current.errorCode || `Matching: ${current.stage}`), {
        runId, stage: current.stage, progress: current,
      });
    }
    if (current !== initial && !['queued', 'preparing', 'matching'].includes(current.stage)) {
      throw Object.assign(new Error('Unbekannter Matching-Laufstatus'), { runId, progress: current });
    }
    await waitForMatchingPoll(signal);
    current = await loadStatus(current);
  }
}

async function matchingRequest(url, options, progressOptions = {}) {
  const initial = await request(url, { ...options, signal: progressOptions.signal });
  if (initial?.status === 'pending') notifyCreditRefresh({ source: 'matching-pending' });
  return resolveMatchingResult(initial, progressOptions);
}

export const batchesApi = {
  summary: (options = {}) => request('/batches/summary', options),
  list: (params = {}, options = {}) => {
    const query = new URLSearchParams(Object.entries(params).filter(([, value]) => value != null && value !== ''));
    return request(`/batches${query.size ? `?${query}` : ''}`, options);
  },
  get: (runId, params = {}, options = {}) => {
    const query = new URLSearchParams(Object.entries(params).filter(([, value]) => value != null && value !== ''));
    return request(`/batches/${encodeURIComponent(runId)}${query.size ? `?${query}` : ''}`, options);
  },
  delete: (runId, options = {}) =>
    request(`/batches/${encodeURIComponent(runId)}`, { ...options, method: 'DELETE' }),
  retry: (runId, pairIds, confirmUncertain = false, options = {}) =>
    request(`/batches/${encodeURIComponent(runId)}/retry`, {
      ...options, method: 'POST', body: JSON.stringify({ pairIds, confirmUncertain }),
    }),
};

// Auth API
export const authApi = {
  login: (username, password) =>
    request('/auth/login', { method: 'POST', body: JSON.stringify({ username, password }) }),
  getMe: () => request('/auth/me'),
  getUsers: () => request('/auth/users'),
  createUser: (data) =>
    request('/auth/users', { method: 'POST', body: JSON.stringify(data) }),
  deleteUser: (id) => request(`/auth/users/${id}`, { method: 'DELETE' }),
  createLoginToken: (id) => request(`/auth/users/${id}/login-token`, { method: 'POST' }),
  revokeLoginToken: (id) => request(`/auth/users/${id}/login-token`, { method: 'DELETE' }),
  resetPassword: (id, newPassword) =>
    request(`/auth/users/${id}/reset-password`, { method: 'PUT', body: JSON.stringify({ newPassword }) }),
  changePassword: (currentPassword, newPassword) =>
    request('/auth/change-password', { method: 'PUT', body: JSON.stringify({ currentPassword, newPassword }) }),
  assignJobs: (id, job_ids) =>
    request(`/auth/users/${id}/jobs`, { method: 'PUT', body: JSON.stringify({ job_ids }) }),
};

// Candidates API
export const candidatesApi = {
  getAll: (params = {}) => {
    const q = new URLSearchParams();
    if (params.search) q.set('search', params.search);
    if (params.page) q.set('page', params.page);
    if (params.limit) q.set('limit', params.limit);
    if (params.sort) q.set('sort', params.sort);
    if (params.order) q.set('order', params.order);
    if (params.skills) q.set('skills', params.skills);
    if (params.status) q.set('status', params.status);
    if (params.location) q.set('location', params.location);
    if (params.tags) q.set('tags', params.tags);
    if (params.fields) q.set('fields', params.fields);
    const qs = q.toString();
    return request(`/candidates${qs ? `?${qs}` : ''}`);
  },
  getById: (id) => request(`/candidates/${id}`),
  getHistory: (id) => request(`/candidates/${id}/history`),
  create: (data) => request('/candidates', { method: 'POST', body: JSON.stringify(data) }),
  update: (id, data) => request(`/candidates/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  delete: (id) => request(`/candidates/${id}`, { method: 'DELETE' }),
  batchDelete: (ids) => request('/candidates/batch/delete', { method: 'POST', body: JSON.stringify({ ids }) }),
  batchStatus: (ids, status) => request('/candidates/batch/status', { method: 'POST', body: JSON.stringify({ ids, status }) }),
  importCSV: (rows, skipDuplicates = true) => request('/candidates/import', { method: 'POST', body: JSON.stringify({ rows, skipDuplicates }) }),
  getStats: (days) => request(`/candidates/stats/overview${days ? `?days=${days}` : ''}`),
  getSourceStats: () => request('/candidates/stats/sources'),
  getTimeToHire: () => request('/candidates/stats/time-to-hire'),
  getTags: () => request('/candidates/stats/tags'),
  checkDuplicate: (name, email, excludeId, birthDate) =>
    request('/candidates/check-duplicate', { method: 'POST', body: JSON.stringify({ name, email, excludeId, birth_date: birthDate || undefined }) }),
};

// Matching API
export function matchingScorePercent(value, method) {
  if (value == null) return null;
  if (typeof value !== 'number' || !Number.isFinite(value) || value < 0 || value > 100) {
    throw new Error('Ungueltiger Matching-Score');
  }
  // Nur historische Antworten ohne Methodenvertrag verwendeten auch 0..1.
  return !method && value <= 1 ? value * 100 : value;
}

export const matchingApi = {
  run: async ({ jobId, candidateIds, weights = null } = {}, options = {}) => {
    if (jobId == null || !Array.isArray(candidateIds) || candidateIds.length === 0) {
      throw new Error('Gespeicherte jobId und explizite candidateIds sind erforderlich');
    }
    const result = await matchingRequest('/matching/run', {
      method: 'POST',
      body: JSON.stringify({ candidateIds, weights, jobId }),
      timeout: 200000,
    }, options);
    notifyCreditRefresh({ source: 'matchingApi.run' });
    return result;
  },
  runMatrix: ({ mode = 'all_jobs_all_candidates', jobIds = [], candidateIds = [], weights = null, engine = 'neo4j' } = {}, options = {}) =>
    matchingRequest('/matching/run-matrix', {
      method: 'POST',
      body: JSON.stringify({ mode, jobIds, candidateIds, weights, engine }),
      timeout: 600000,
    }, options).then((result) => { notifyCreditRefresh({ source: 'matchingApi.runMatrix' }); return result; }),
  vectorMatch: (payload = {}, options = {}) =>
    matchingRequest('/matching/vectormatch', {
      method: 'POST',
      body: JSON.stringify(payload),
      timeout: 600000,
    }, options).then((result) => { notifyCreditRefresh({ source: 'matchingApi.vectorMatch' }); return result; }),
  // 3D-Matching ausgewaehlter Paarungen ueber das Backend: Suche per UUID,
  // fehlende Neo4j-Eintraege werden nachgeholt, Uebriges kommt als failures.
  vectorMatchSelected: (pairs = [], engine = 'python', options = {}) =>
    matchingRequest('/matching/vectormatch-selected', {
      method: 'POST',
      body: JSON.stringify({ pairs, engine }),
      timeout: 600000,
    }, options).then((result) => { notifyCreditRefresh({ source: 'matchingApi.vectorMatchSelected' }); return result; }),
  runSelected: async (pairs = [], weights = null, options = {}) => {
    if (!Array.isArray(pairs) || pairs.length === 0 || pairs.length > 20) {
      throw new Error('Fuer AI-Matching 1 bis 20 gespeicherte Paare auswaehlen');
    }
    if (pairs.some(pair => !(pair.jobId ?? pair.sourceJobId) || !(pair.candidateId ?? pair.sourceCandidateId))) {
      throw new Error('Gespeicherte Job- und Profil-IDs sind erforderlich');
    }
    const result = await matchingRequest('/matching/run-selected', {
      method: 'POST',
      body: JSON.stringify({ pairs, weights }),
      timeout: 600000,
    }, options);
    notifyCreditRefresh({ source: 'matchingApi.runSelected' });
    return result;
  },
  getHistory: ({ method, ...options } = {}) => request(
    `/matching/history${method ? `?method=${encodeURIComponent(method)}` : ''}`,
    options,
  ),
  getRun: (runId, options = {}) => request(`/matching/runs/${encodeURIComponent(runId)}`, options),
  getResult: (id, options = {}) => request(`/matching/history/${id}`, options),
  deleteResult: (id) => request(`/matching/history/${id}`, { method: 'DELETE' }),
  reviewResult: (id, notes) => request(`/matching/history/${id}/review`, { method: 'PUT', body: JSON.stringify({ notes }) }),
};

async function graphRagRequest(path, options = {}) {
  const response = await fetch(`${GRAPHRAG_API_BASE}${path}`, {
    ...options,
    headers: { 'Content-Type': 'application/json', ...authHeaders(), ...options.headers },
  })

  if (!response.ok) {
    const error = await response.json().catch(() => ({ error: 'GraphRAG-Anfrage fehlgeschlagen' }))
    throw new Error(error.error || error.detail || `HTTP ${response.status}`)
  }

  return response.json()
}

export const promptsApi = {
  getAll: () => graphRagRequest('/prompts'),
  getById: (id) => graphRagRequest(`/prompts/${id}`),
  update: (id, data) => graphRagRequest(`/prompts/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
};

export const billingApi = {
  getMe: () => graphRagRequest('/credits/me'),
  getOverview: () => graphRagRequest('/credits/admin/overview'),
  getUsers: (search) => {
    const qs = search ? `?${new URLSearchParams({ search }).toString()}` : '';
    return graphRagRequest(`/credits/admin/users${qs}`);
  },
  getTransactions: (userId) => graphRagRequest(`/credits/admin/users/${userId}/transactions`),
  topUp: async (payload) => {
    const result = await graphRagRequest('/credits/admin/top-up', { method: 'POST', body: JSON.stringify(payload) });
    notifyCreditRefresh({ source: 'billingApi.topUp' });
    return result;
  },
};

// Matching Weights API
export const matchingWeightsApi = {
  getProfiles: () => request('/matching-weights/profiles'),
  getProfile: (id) => request(`/matching-weights/profiles/${id}`),
  createProfile: (name, weights) =>
    request('/matching-weights/profiles', { method: 'POST', body: JSON.stringify({ name, weights }) }),
  updateProfile: (id, name, weights) =>
    request(`/matching-weights/profiles/${id}`, { method: 'PUT', body: JSON.stringify({ name, weights }) }),
  deleteProfile: (id) => request(`/matching-weights/profiles/${id}`, { method: 'DELETE' }),
  setDefault: (id) => request(`/matching-weights/profiles/${id}/default`, { method: 'PUT' }),
};

// Jobs API
export const jobsApi = {
  getAll: (params = {}) => {
    const q = new URLSearchParams();
    if (params.status) q.set('status', params.status);
    if (params.search) q.set('search', params.search);
    if (params.page) q.set('page', params.page);
    if (params.limit) q.set('limit', params.limit);
    const qs = q.toString();
    return request(`/jobs${qs ? `?${qs}` : ''}`);
  },
  getById: (id) => request(`/jobs/${id}`),
  create: (data) => request('/jobs', { method: 'POST', body: JSON.stringify(data) }),
  update: (id, data) => request(`/jobs/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  delete: (id) => request(`/jobs/${id}`, { method: 'DELETE' }),
  addPlainTextJob: async (plainText) => {
    const response = await fetch(`${API_BASE}/add/job/`, {
      method: 'POST',
      headers: { ...authHeaders(), 'Content-Type': 'text/plain' },
      body: plainText,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({ error: 'Import fehlgeschlagen' }));
      throw new Error(error.error || error.detail || `HTTP ${response.status}`);
    }
    const json = await response.json();
    notifyCreditRefresh({ source: 'jobsApi.addPlainTextJob' })
    return json;
  },
  parseDescriptionFile: async (file, extractOnly = false, persist = false) => {
    if (!/\.pdf$/i.test(file.name || '') && file.type !== 'application/pdf') {
      throw new Error('Nur PDF-Dateien werden unterstützt');
    }

    const formData = new FormData();
    formData.append('file', file);
    const response = await fetch(`${GRAPHRAG_API_BASE}/api/v1/parse/job`, {
      method: 'POST',
      headers: authHeaders(),
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => null);
      const failure = apiErrorFromPayload(error, `Job-Analyse fehlgeschlagen (HTTP ${response.status})`);
      failure.status = response.status;
      throw failure;
    }
    const parsed = await response.json();
    const profile = parsed.profile || {};
    const filename = file.name || 'job.pdf';
    const title = String(profile.job_title || filename.replace(/\.pdf$/i, '').replace(/[-_]+/g, ' ')).trim();
    const skills = Object.values(profile.required_skills || {})
      .flat()
      .filter(value => typeof value === 'string' && value.trim())
      .join(', ');
    const requirements = [
      profile.workload_pensum && `Pensum: ${profile.workload_pensum}`,
      profile.remote_work && `Arbeitsmodell: ${profile.remote_work}`,
    ].filter(Boolean).join('\n');
    const categorizedSkills = profile.required_skills || {};
    const graphRagProfile = {
      title,
      company: profile.company_name || null,
      location: profile.location || null,
      description: parsed.raw_text || '',
      requirements,
      required_skills: Object.entries(categorizedSkills)
        .filter(([category]) => category !== 'language_skills')
        .flatMap(([category, values]) => (Array.isArray(values) ? values : [])
          .filter(value => typeof value === 'string' && value.trim())
          .map(name => ({
            name,
            category: category === 'soft_skills' ? 'SoftSkill' : 'HardSkill',
            priority: 'Mandatory',
          }))),
      required_languages: (Array.isArray(categorizedSkills.language_skills) ? categorizedSkills.language_skills : [])
        .filter(value => typeof value === 'string' && value.trim())
        .map(name => ({ name })),
    };
    const jobData = {
      title,
      company: profile.company_name || '',
      source: 'Job-Fast-Import',
      about_us: '',
      description: parsed.raw_text || '',
      requirements,
      skills,
      benefits: '',
      location: profile.location || '',
      type: 'Vollzeit',
      status: 'Offen',
      url: '',
      graphRagProfile,
    };

    if (extractOnly) {
      return {
        success: true,
        filename,
        id: null,
        job: null,
        text: parsed.raw_text || '',
        ...jobData,
        graphRag: null,
      };
    }

    const job = persist ? await jobsApi.create(jobData) : null;
    notifyCreditRefresh({ source: 'jobsApi.parseDescriptionFile' })
    return {
      success: true,
      filename,
      id: job?.id || null,
      job,
      profile,
      text: parsed.raw_text || '',
      title: job?.title || title,
      company: job?.company || jobData.company,
      about_us: job?.about_us || jobData.about_us,
      description: job?.description || jobData.description,
      requirements: job?.requirements || jobData.requirements,
      skills: job?.skills || jobData.skills,
      benefits: job?.benefits || jobData.benefits,
      graphRag: job?.graphRag || null,
      matchingRunId: job?.matchingRunId,
      matchingStatus: job?.matchingStatus,
      matchingStatusUrl: job?.matchingStatusUrl,
      importSteps: {
        aiParsed: true,
        graphRagSaved: Boolean(job?.graphRag && !job.graphRag.error),
        dbSaved: Boolean(job?.id),
      },
    };
  },
  parseDescriptionFileLegacy: async (file, extractOnly = false, persist = false) => {
    if (!/\.pdf$/i.test(file.name || '') && file.type !== 'application/pdf') {
      throw new Error('Nur PDF-Dateien werden unterstützt');
    }

    const query = new URLSearchParams({
      extractOnly: extractOnly ? '1' : '0',
      persist: persist ? '1' : '0',
    });
    const formData = new FormData();
    formData.append('file', file);
    const response = await fetch(`${API_BASE}/jobs/parse-description?${query}`, {
      method: 'POST',
      headers: authHeaders(),
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => null);
      const failure = apiErrorFromPayload(error, `Job-Analyse fehlgeschlagen (HTTP ${response.status})`);
      failure.status = response.status;
      throw failure;
    }

    const parsed = await response.json();
    notifyCreditRefresh({ source: 'jobsApi.parseDescriptionFileLegacy' });
    return parsed;
  },
  exportJobsChPdfs: async (links) => {
    const response = await fetch(`${API_BASE}/plugins/jobs_ch/export-pdf`, {
      method: 'POST',
      headers: {
        ...authHeaders(),
        'Content-Type': 'application/json',
        Accept: 'application/zip',
      },
      body: JSON.stringify({ links }),
    })

    if (!response.ok) {
      const error = await response.json().catch(() => ({ error: 'Export fehlgeschlagen' }))
      throw new Error(error.error || error.details || `HTTP ${response.status}`)
    }

    notifyCreditRefresh({ source: 'jobsApi.exportJobsChPdfs' })

    return {
      blob: await response.blob(),
      filename: parseFilenameFromDisposition(response.headers.get('Content-Disposition')) || 'jobs-ch-pdfs.zip',
      warning: response.headers.get('X-HRTool-JobsCh-Warning') || null,
    }
  },
  importJobsChDescriptions: async (links, importMode = 'llm_import') => {
    const response = await fetch(`${API_BASE}/plugins/jobs_ch/import-db`, {
      method: 'POST',
      headers: {
        ...authHeaders(),
        'Content-Type': 'application/json',
        Accept: 'application/json',
      },
      body: JSON.stringify({ links, import_mode: importMode }),
    })

    if (!response.ok) {
      const error = await response.json().catch(() => ({ error: 'Import fehlgeschlagen' }))
      throw new Error(error.error || error.details || `HTTP ${response.status}`)
    }

    notifyCreditRefresh({ source: 'jobsApi.importJobsChDescriptions' })

    return response.json()
  },
  searchJobsCh: (term, limit = 20) => {
    const q = new URLSearchParams()
    q.set('term', term)
    q.set('limit', String(limit))
    return request(`/plugins/jobs_ch/search?${q.toString()}`).then((result) => { notifyCreditRefresh({ source: 'jobsApi.searchJobsCh' }); return result; })
  },
  generateDescription: (data) => request('/jobs/generate-description', { method: 'POST', body: JSON.stringify(data), timeout: 200000 }),
};

// Pipeline API
export const pipelineApi = {
  getActiveJobs: () => request('/pipeline/active-jobs'),
  getByJob: (jobId) => request(`/pipeline/job/${jobId}`),
  addCandidate: (jobId, candidateId, stage) =>
    request(`/pipeline/job/${jobId}/add`, { method: 'POST', body: JSON.stringify({ candidate_id: candidateId, stage }) }),
  updateStage: (entryId, stage, notes) =>
    request(`/pipeline/${entryId}/stage`, { method: 'PUT', body: JSON.stringify({ stage, notes }) }),
  removeEntry: (entryId) => request(`/pipeline/${entryId}`, { method: 'DELETE' }),
  getNotes: (entryId) => request(`/pipeline/${entryId}/notes`),
  addNote: (entryId, content) =>
    request(`/pipeline/${entryId}/notes`, { method: 'POST', body: JSON.stringify({ content }) }),
};

// Activities API
export const activitiesApi = {
  getByCandidate: (candidateId) => request(`/activities/candidate/${candidateId}`),
  create: (candidateId, type, content) =>
    request(`/activities/candidate/${candidateId}`, { method: 'POST', body: JSON.stringify({ type, content }) }),
  delete: (id) => request(`/activities/${id}`, { method: 'DELETE' }),
};

// Health
export const healthApi = {
  check: () => request('/health'),
};

// Audit-Log API
export const auditApi = {
  getLog: (params = {}) => {
    const q = new URLSearchParams();
    if (params.page) q.set('page', params.page);
    if (params.limit) q.set('limit', params.limit);
    if (params.entity_type) q.set('entity_type', params.entity_type);
    if (params.action) q.set('action', params.action);
    if (params.search) q.set('search', params.search);
    if (params.date_from) q.set('date_from', params.date_from);
    if (params.date_to) q.set('date_to', params.date_to);
    const qs = q.toString();
    return request(`/audit${qs ? `?${qs}` : ''}`);
  },
  getStats: () => request('/audit/stats'),
  exportCSV: async (filters = {}) => {
    const q = new URLSearchParams();
    if (filters.entity_type) q.set('entity_type', filters.entity_type);
    if (filters.action) q.set('action', filters.action);
    if (filters.search) q.set('search', filters.search);
    if (filters.date_from) q.set('date_from', filters.date_from);
    if (filters.date_to) q.set('date_to', filters.date_to);
    const qs = q.toString();
    const token = localStorage.getItem('token');
    const resp = await fetch(`/api/audit/export${qs ? `?${qs}` : ''}`, {
      headers: { 'Authorization': `Bearer ${token}` }
    });
    if (!resp.ok) throw new Error('Export fehlgeschlagen');
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `audit-log_${new Date().toISOString().slice(0, 10)}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  },
};

// Generische Export-Schnittstelle
async function downloadExport(url, body) {
  const response = await fetch(`${API_BASE}${url}`, {
    method: 'POST',
    headers: { 'Content-Type': 'application/json', ...authHeaders() },
    body: JSON.stringify(body || {}),
  });
  if (!response.ok) {
    const error = await response.json().catch(() => ({ error: 'Export fehlgeschlagen' }));
    throw new Error(normalizeErrorMessage(error, 'Export fehlgeschlagen'));
  }
  const blob = await response.blob();
  const filename = parseFilenameFromDisposition(response.headers.get('Content-Disposition')) || 'export';
  const href = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = href;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(href);
  return { filename, count: Number(response.headers.get('X-Export-Count')) || 0 };
}

export const exportsApi = {
  getSchema: () => request('/exports/schema'),
  getProfiles: () => request('/exports/profiles'),
  createProfile: (data) => request('/exports/profiles', { method: 'POST', body: JSON.stringify(data) }),
  updateProfile: (id, data) => request(`/exports/profiles/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteProfile: (id) => request(`/exports/profiles/${id}`, { method: 'DELETE' }),
  preview: (spec) => request('/exports/preview', { method: 'POST', body: JSON.stringify(spec) }),
  run: (spec) => downloadExport('/exports/run', spec),
  runProfile: (id, filters = {}) => downloadExport(`/exports/profiles/${id}/run`, { filters }),
};

// Administration -> CRM-Austausch (README, Abschnitt "CRM-Schnittstelle")
async function downloadFile(url, fallbackName) {
  const response = await fetch(`${API_BASE}${url}`, { headers: authHeaders() });
  if (!response.ok) {
    const error = await response.json().catch(() => ({}));
    throw apiErrorFromPayload(error, `Download fehlgeschlagen (HTTP ${response.status})`);
  }
  const blob = await response.blob();
  const filename = parseFilenameFromDisposition(response.headers.get('Content-Disposition')) || fallbackName;
  const href = URL.createObjectURL(blob);
  const link = document.createElement('a');
  link.href = href;
  link.download = filename;
  document.body.appendChild(link);
  link.click();
  link.remove();
  URL.revokeObjectURL(href);
  return { filename };
}

const returnQuery = (method, scoreAbove, extra = {}) => {
  const query = new URLSearchParams({ method, ...extra });
  if (scoreAbove !== undefined && scoreAbove !== null && String(scoreAbove).trim() !== '') query.set('score_above', String(scoreAbove).trim());
  return query.toString();
};

export const crmApi = {
  // ZIP hochladen und pruefen; noch wird nichts angelegt.
  inspectArchive: async (file) => {
    const formData = new FormData();
    formData.append('file', file);
    const response = await fetch(`${API_BASE}/crm/import`, { method: 'POST', headers: authHeaders(), body: formData });
    const payload = await response.json().catch(() => ({}));
    if (!response.ok) throw apiErrorFromPayload(payload, `Prüfung fehlgeschlagen (HTTP ${response.status})`);
    return payload;
  },
  importCandidate: async (token, uuid) => {
    const result = await request(`/crm/import/${encodeURIComponent(token)}/candidates/${encodeURIComponent(uuid)}`, { method: 'POST', body: '{}', timeout: 300000 });
    notifyCreditRefresh({ source: 'crmApi.importCandidate' });
    return result;
  },
  discardImport: (token) => request(`/crm/import/${encodeURIComponent(token)}`, { method: 'DELETE' }),
  previewReturn: (method, scoreAbove) => request(`/crm/return/preview?${returnQuery(method, scoreAbove)}`),
  downloadReturn: (method, scoreAbove, part = 1) => downloadFile(`/crm/return/download?${returnQuery(method, scoreAbove, { part: String(part) })}`, 'hr-matching-rueckgabe.csv'),
};

// Administration -> Dubletten
export const duplicatesApi = {
  getOverview: () => request('/duplicates'),
  mergeCandidates: (keepId, mergeIds) => request('/duplicates/candidates/merge', { method: 'POST', body: JSON.stringify({ keepId, mergeIds }) }),
  mergeJobs: (keepId, mergeIds) => request('/duplicates/jobs/merge', { method: 'POST', body: JSON.stringify({ keepId, mergeIds }) }),
  syncCandidates: () => request('/duplicates/sync-candidates', { method: 'POST', body: '{}' }),
};

export const searchApi = {
  global: (query, limit = 10) => {
    const q = new URLSearchParams();
    q.set('q', query);
    q.set('limit', String(limit));
    return request(`/search?${q.toString()}`);
  },
};

// Uploads API
export const uploadsApi = {
  getByCandidate: (candidateId) => request(`/uploads/candidate/${candidateId}`),
  upload: async (candidateId, file) => {
    const formData = new FormData();
    formData.append('file', file);
    const response = await fetch(`${API_BASE}/uploads/candidate/${candidateId}`, {
      method: 'POST',
      headers: authHeaders(),
      body: formData,
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({ error: 'Upload fehlgeschlagen' }));
      throw new Error(error.error || `HTTP ${response.status}`);
    }
    return response.json();
  },
  getDownloadUrl: (fileId) => {
    const token = localStorage.getItem('hrtool_token');
    return `${API_BASE}/uploads/download/${fileId}${token ? `?token=${token}` : ''}`;
  },
  getPreviewUrl: (fileId) => {
    const token = localStorage.getItem('hrtool_token');
    return `${API_BASE}/uploads/preview/${fileId}${token ? `?token=${token}` : ''}`;
  },
  delete: (fileId) => request(`/uploads/${fileId}`, { method: 'DELETE' }),
};

// CV Parser API
export const cvParserApi = {
  parse: async (file, onProgress, persist = false, importMode = 'fast_import') => {
    const formData = new FormData();
    formData.append('file', file);
    const headers = authHeaders();
    // Use SSE streaming if progress callback provided
    if (onProgress) {
      headers['Accept'] = 'text/event-stream';
    }
    const importUrl = importMode === 'llm_import'
      ? `${API_BASE}/cv-parser/parse?persist=${persist}`
      : `${GRAPHRAG_API_BASE}/cv-fast-importer/import?persist=${persist}`;
    const response = await fetch(importUrl, {
      method: 'POST',
      headers,
      body: formData,
    });
    if (!response.ok) {
      // For SSE error responses, try to read the stream for error events
      if (onProgress && response.headers.get('content-type')?.includes('text/event-stream') && response.body) {
        const reader = response.body.getReader();
        const decoder = new TextDecoder();
        let buf = '';
        while (true) {
          const { done, value } = await reader.read();
          if (done) break;
          buf += decoder.decode(value, { stream: true });
        }
        const errLine = buf.split('\n').find(l => l.startsWith('data: '));
        if (errLine) {
          try {
            const evt = JSON.parse(errLine.slice(6));
            if (evt.details || evt.detail || evt.error) {
              throw apiErrorFromPayload(evt, 'CV-Analyse fehlgeschlagen');
            }
          } catch (e) { if (e.message && !e.message.includes('JSON')) throw e; }
        }
      }
      const error = await response.json().catch(() => null);
      const failure = apiErrorFromPayload(error, `CV-Analyse fehlgeschlagen (HTTP ${response.status})`);
      failure.status = response.status;
      throw failure;
    }
    // Stream mode: parse SSE events (only if server actually returns SSE)
    const contentType = response.headers.get('content-type') || '';
    if (onProgress && contentType.includes('text/event-stream') && response.body) {
      const reader = response.body.getReader();
      const decoder = new TextDecoder();
      let buffer = '';
      let result = null;
      while (true) {
        const { done, value } = await reader.read();
        if (done) break;
        buffer += decoder.decode(value, { stream: true });
        const lines = buffer.split('\n');
        buffer = lines.pop() || '';
        for (const line of lines) {
          if (line.startsWith('data: ')) {
            try {
              const event = JSON.parse(line.slice(6));
              if (event.type === 'progress') {
                onProgress(event);
              } else if (event.type === 'result') {
                result = event;
              } else if (event.type === 'error') {
                throw apiErrorFromPayload(event, 'CV-Analyse fehlgeschlagen');
              }
            } catch (e) {
              if (e.message && !e.message.includes('JSON')) throw e;
            }
          }
        }
      }
      if (!result) throw new Error('Keine Antwort vom Server erhalten');
      return result;
    }
    // Fallback: server returned regular JSON (no SSE) — still works
    const jsonResult = await response.json();
    if (onProgress) {
      onProgress({ type: 'progress', step: 'complete', detail: '', progress: 100 });
    }
    notifyCreditRefresh({ source: 'cvParserApi.parse' })
    return jsonResult;
  },
};

export const pluginsApi = {
  getAll: () => request('/plugins'),
  getPlugin: (pluginId) => request(`/plugins/${pluginId}`),
  setPluginEnabled: (pluginId, enabled) => request(`/plugins/${pluginId}`, { method: 'PUT', body: JSON.stringify({ enabled }) }),
  getSkillMatchingTestCases: () => request('/plugins/skill_matching_tests/cases'),
  createSkillMatchingTestCase: (testCase) => request('/plugins/skill_matching_tests/cases', {
    method: 'POST',
    body: JSON.stringify(testCase),
  }),
  updateSkillMatchingTestCase: (caseId, testCase) => request(`/plugins/skill_matching_tests/cases/${caseId}`, {
    method: 'PUT',
    body: JSON.stringify(testCase),
  }),
  deleteSkillMatchingTestCase: (caseId) => request(`/plugins/skill_matching_tests/cases/${caseId}`, {
    method: 'DELETE',
  }),
  runSkillMatchingCsvTest: () => request('/plugins/skill_matching_tests/run', {
    method: 'POST',
    timeout: 330_000,
  }),
};

export const linkedinApi = {
  searchProfiles: async (payload) => {
    const response = await fetch(`${API_BASE}/plugins/linkedin/people-search.csv`, {
      method: 'POST',
      headers: {
        ...authHeaders(),
        'Content-Type': 'application/json',
        Accept: 'text/csv',
      },
      body: JSON.stringify(payload),
    })

    if (!response.ok) {
      const errorText = await response.text().catch(() => '')
      let detail = errorText || `HTTP ${response.status}`
      try {
        const parsed = JSON.parse(errorText)
        detail = parsed.detail || parsed.error || detail
      } catch (_) {}
      throw new Error(detail)
    }

    const csvText = await response.text()
    notifyCreditRefresh({ source: 'linkedinApi.searchProfiles' })
    return {
      filename: response.headers.get('Content-Disposition') || null,
      rows: parseCsvText(csvText),
    }
  },
  exportProfilesAsPdf: async (links) => {
    const response = await fetch(`${API_BASE}/plugins/linkedin/export-pdf`, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json', ...authHeaders() },
      body: JSON.stringify({ links }),
    })

    if (!response.ok) {
      const error = await response.json().catch(() => ({ error: 'Netzwerkfehler' }))
      throw new Error(error.error || error.details || `HTTP ${response.status}`)
    }

    notifyCreditRefresh({ source: 'linkedinApi.exportProfilesAsPdf' })

    return {
      blob: await response.blob(),
      filename: parseFilenameFromDisposition(response.headers.get('Content-Disposition')) || 'linkedin-profiles.zip',
      warning: response.headers.get('X-HRTool-LinkedIn-Warning') || null,
    }
  },
}

// AI-Logs API (EU AI Act Compliance)
export const aiLogsApi = {
  getAll: (params = {}) => {
    const q = new URLSearchParams();
    if (params.page) q.set('page', params.page);
    if (params.limit) q.set('limit', params.limit);
    if (params.feature) q.set('feature', params.feature);
    if (params.success) q.set('success', params.success);
    if (params.date_from) q.set('date_from', params.date_from);
    if (params.date_to) q.set('date_to', params.date_to);
    const qs = q.toString();
    return request(`/ai-logs${qs ? `?${qs}` : ''}`);
  },
  getById: (id) => request(`/ai-logs/${id}`),
  getStats: () => request('/ai-logs/stats/overview'),
  getBiasReport: () => request('/ai-logs/stats/bias-report'),
  getCompliance: () => request('/ai-logs/compliance/checklist'),
  getModelCard: () => request('/ai-logs/model-card'),
  getRiskRegister: () => request('/ai-logs/risk-register'),
  getBiasTestset: () => request('/ai-logs/bias-testset'),
  runBiasTest: (data) => request('/ai-logs/bias-testset/run', { method: 'POST', body: JSON.stringify(data), timeout: 300000 }),
  getExplanation: (logId) => request(`/ai-logs/explain/${logId}`),
  getBiasAlerts: () => request('/ai-logs/bias-alerts'),
};

export const serverLogsApi = {
  getAll: (params = {}) => {
    const q = new URLSearchParams();
    if (params.limit) q.set('limit', params.limit);
    if (params.level) q.set('level', params.level);
    if (params.search) q.set('search', params.search);
    const qs = q.toString();
    return request(`/server-logs${qs ? `?${qs}` : ''}`);
  },
  download: async () => {
    const response = await fetch(`${API_BASE}/server-logs/download`, {
      headers: { ...authHeaders() },
    });
    if (!response.ok) {
      const error = await response.json().catch(() => ({ error: 'Netzwerkfehler' }));
      throw new Error(error.error || error.details || `HTTP ${response.status}`);
    }
    return {
      blob: await response.blob(),
      filename: parseFilenameFromDisposition(response.headers.get('Content-Disposition')) || 'server-logs.log',
    };
  },
};

// Compliance Actions API
export const complianceApi = {
  getActions: (params = {}) => {
    const q = new URLSearchParams();
    if (params.ref_type) q.set('ref_type', params.ref_type);
    if (params.ref_id) q.set('ref_id', params.ref_id);
    if (params.status) q.set('status', params.status);
    const qs = q.toString();
    return request(`/compliance-actions${qs ? `?${qs}` : ''}`);
  },
  createAction: (data) =>
    request('/compliance-actions', { method: 'POST', body: JSON.stringify(data) }),
  updateAction: (id, data) =>
    request(`/compliance-actions/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteAction: (id) =>
    request(`/compliance-actions/${id}`, { method: 'DELETE' }),
  getSummary: () => request('/compliance-actions/summary'),
  getRiskOverrides: () => request('/compliance-actions/risk-overrides'),
  setRiskOverride: (riskId, manual_status, notes) =>
    request(`/compliance-actions/risk-overrides/${riskId}`, { method: 'PUT', body: JSON.stringify({ manual_status, notes }) }),
};

// Email API
export const emailApi = {
  getSmtpSettings: () => request('/emails/smtp/settings'),
  saveSmtpSettings: (data) =>
    request('/emails/smtp/settings', { method: 'PUT', body: JSON.stringify(data) }),
  testSmtp: () => request('/emails/smtp/test', { method: 'POST' }),
  getTriggers: () => request('/emails/triggers'),
  saveTriggers: (triggers) =>
    request('/emails/triggers', { method: 'PUT', body: JSON.stringify({ triggers }) }),
  getTemplates: () => request('/emails/templates'),
  getTemplate: (id) => request(`/emails/templates/${id}`),
  createTemplate: (data) =>
    request('/emails/templates', { method: 'POST', body: JSON.stringify(data) }),
  updateTemplate: (id, data) =>
    request(`/emails/templates/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteTemplate: (id) => request(`/emails/templates/${id}`, { method: 'DELETE' }),
  generateTemplate: (data) =>
    request('/emails/generate-template', { method: 'POST', body: JSON.stringify(data), timeout: 130000 }),
  send: (data) =>
    request('/emails/send', { method: 'POST', body: JSON.stringify(data) }),
  sendWithTemplate: (data) =>
    request('/emails/send-with-template', { method: 'POST', body: JSON.stringify(data) }),
  preview: (data) =>
    request('/emails/preview', { method: 'POST', body: JSON.stringify(data) }),
  getLog: (params = {}) => {
    const q = new URLSearchParams();
    if (params.candidate_id) q.set('candidate_id', params.candidate_id);
    if (params.page) q.set('page', params.page);
    if (params.limit) q.set('limit', params.limit);
    const qs = q.toString();
    return request(`/emails/log${qs ? `?${qs}` : ''}`);
  },
};

// Settings API
export const settingsApi = {
  getAll: () => request('/settings'),
  update: (key, value) => request(`/settings/${key}`, { method: 'PUT', body: JSON.stringify({ value }) }),
  getExpired: () => request('/settings/dsgvo/expired'),
  deleteExpired: () => request('/settings/dsgvo/delete-expired', { method: 'DELETE' }),
  getApifyStatus: () => request('/settings/apify/status', { cache: 'no-store' }),
  saveApifyConfig: (apiToken) => request('/settings/apify/config', { method: 'PUT', body: JSON.stringify({ apiToken }) }),
  // KI-Konfiguration (Host & Modell)
  getAiConfig: () => request('/settings/ai/config'),
  saveAiConfig: (data) => request('/settings/ai/config', { method: 'PUT', body: JSON.stringify(data) }),
  getAiModels: (baseUrl, apiKey, provider) => request(`/settings/ai/models?${new URLSearchParams({ ...(baseUrl ? { baseUrl } : {}), ...(provider ? { provider } : {}) })}`, { timeout: 8000, headers: apiKey ? { 'X-OpenRouter-Key': apiKey } : {} }),
  getAiEmbeddingModels: (baseUrl, apiKey, provider) => request(`/settings/ai/embedding-models?${new URLSearchParams({ ...(baseUrl ? { baseUrl } : {}), ...(provider ? { provider } : {}) })}`, { timeout: 8000, headers: apiKey ? { 'X-OpenRouter-Key': apiKey } : {} }),
  testAiConnection: (baseUrl, apiKey, provider) => request('/settings/ai/test', { method: 'POST', body: JSON.stringify({ ...(baseUrl ? { baseUrl } : {}), ...(apiKey ? { apiKey } : {}), ...(provider ? { provider } : {}) }), timeout: 8000 }),
  testLlmModel: (baseUrl, apiKey, provider, model, reasoningLevel, prompt = 'Reply with exactly: OK') => request('/settings/ai/llm-test', { method: 'POST', body: JSON.stringify({ ...(baseUrl ? { baseUrl } : {}), ...(apiKey ? { apiKey } : {}), ...(provider ? { provider } : {}), ...(model ? { model } : {}), ...(reasoningLevel ? { reasoningLevel } : {}), prompt }), timeout: 35000 }),
  testEmbeddingModel: (baseUrl, apiKey, provider, embeddingModel, sampleText = 'Kubernetes') => request('/settings/ai/embedding-test', {
    method: 'POST',
    body: JSON.stringify({
      ...(baseUrl ? { baseUrl } : {}),
      ...(apiKey ? { apiKey } : {}),
      ...(provider ? { provider } : {}),
      ...(embeddingModel ? { embeddingModel } : {}),
      ...(sampleText ? { sampleText } : {}),
    }),
    timeout: 20000,
  }),
};

// Ratings API
export const ratingsApi = {
  getByCandidate: (candidateId) => request(`/ratings/candidate/${candidateId}`),
  getAverage: (candidateId) => request(`/ratings/candidate/${candidateId}/average`),
  getBatchAverages: (candidateIds) => request('/ratings/candidates/averages', { method: 'POST', body: JSON.stringify({ candidateIds }) }),
  create: (candidateId, data) => request(`/ratings/candidate/${candidateId}`, { method: 'POST', body: JSON.stringify(data) }),
  delete: (id) => request(`/ratings/${id}`, { method: 'DELETE' }),
};

// Interviews API
export const interviewsApi = {
  getAll: (params = {}) => {
    const q = new URLSearchParams();
    if (params.from) q.set('from', params.from);
    if (params.to) q.set('to', params.to);
    if (params.status) q.set('status', params.status);
    const qs = q.toString();
    return request(`/interviews${qs ? `?${qs}` : ''}`);
  },
  getUpcoming: () => request('/interviews/upcoming'),
  getByPipelineEntry: (entryId) => request(`/interviews/pipeline/${entryId}`),
  create: (data) => request('/interviews', { method: 'POST', body: JSON.stringify(data) }),
  update: (id, data) => request(`/interviews/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  delete: (id) => request(`/interviews/${id}`, { method: 'DELETE' }),
};

// Scorecards API
export const scorecardsApi = {
  getTemplates: (jobId) => request(`/scorecards/templates${jobId ? `?job_id=${jobId}` : ''}`),
  getTemplate: (id) => request(`/scorecards/templates/${id}`),
  createTemplate: (data) => request('/scorecards/templates', { method: 'POST', body: JSON.stringify(data) }),
  updateTemplate: (id, data) => request(`/scorecards/templates/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteTemplate: (id) => request(`/scorecards/templates/${id}`, { method: 'DELETE' }),
  getResponses: (params = {}) => {
    const q = new URLSearchParams();
    if (params.candidate_id) q.set('candidate_id', params.candidate_id);
    if (params.interview_id) q.set('interview_id', params.interview_id);
    if (params.template_id) q.set('template_id', params.template_id);
    return request(`/scorecards/responses?${q.toString()}`);
  },
  createResponse: (data) => request('/scorecards/responses', { method: 'POST', body: JSON.stringify(data) }),
  deleteResponse: (id) => request(`/scorecards/responses/${id}`, { method: 'DELETE' }),
  compareResponses: (candidateId) => request(`/scorecards/responses/compare?candidate_id=${candidateId}`),
  generateQuestions: (data) => request('/scorecards/generate-questions', { method: 'POST', body: JSON.stringify(data), timeout: 180000 }),
};

// Collaboration API (Team-Kollaboration)
export const collaborationApi = {
  getComments: (entityType, entityId) => request(`/collaboration/comments?entity_type=${entityType}&entity_id=${entityId}`),
  createComment: (data) => request('/collaboration/comments', { method: 'POST', body: JSON.stringify(data) }),
  deleteComment: (id) => request(`/collaboration/comments/${id}`, { method: 'DELETE' }),
  getCommentCounts: (entityType, entityIds) => request(`/collaboration/comments/count?entity_type=${entityType}&entity_ids=${entityIds.join(',')}`),
  getNotifications: (params = {}) => {
    const q = new URLSearchParams();
    if (params.page) q.set('page', params.page);
    if (params.unread) q.set('unread', params.unread);
    const qs = q.toString();
    return request(`/collaboration/notifications${qs ? `?${qs}` : ''}`);
  },
  markRead: (id) => request(`/collaboration/notifications/${id}/read`, { method: 'PUT' }),
  markAllRead: () => request('/collaboration/notifications/read-all', { method: 'PUT' }),
  getUnreadCount: () => request('/collaboration/notifications/unread-count'),
  getUsers: () => request('/collaboration/users'),
};

// Candidate Details API (Werdegang, Ausbildung, Foto, Custom Fields, Merge)
export const candidateDetailsApi = {
  // Work History
  getWorkHistory: (candidateId) => request(`/candidate-details/${candidateId}/work-history`),
  addWorkHistory: (candidateId, data) => request(`/candidate-details/${candidateId}/work-history`, { method: 'POST', body: JSON.stringify(data) }),
  updateWorkHistory: (id, data) => request(`/candidate-details/work-history/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteWorkHistory: (id) => request(`/candidate-details/work-history/${id}`, { method: 'DELETE' }),
  bulkWorkHistory: (candidateId, entries) => request(`/candidate-details/${candidateId}/work-history/bulk`, { method: 'POST', body: JSON.stringify({ entries }) }),
  // Education
  getEducation: (candidateId) => request(`/candidate-details/${candidateId}/education`),
  addEducation: (candidateId, data) => request(`/candidate-details/${candidateId}/education`, { method: 'POST', body: JSON.stringify(data) }),
  updateEducation: (id, data) => request(`/candidate-details/education/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteEducation: (id) => request(`/candidate-details/education/${id}`, { method: 'DELETE' }),
  bulkEducation: (candidateId, entries) => request(`/candidate-details/${candidateId}/education/bulk`, { method: 'POST', body: JSON.stringify({ entries }) }),
  // Photo
  uploadPhoto: async (candidateId, file) => {
    const formData = new FormData();
    formData.append('photo', file);
    const response = await fetch(`${API_BASE}/candidate-details/${candidateId}/photo`, { method: 'POST', headers: authHeaders(), body: formData });
    if (!response.ok) { const err = await response.json().catch(() => ({ error: 'Upload fehlgeschlagen' })); throw new Error(err.error); }
    return response.json();
  },
  deletePhoto: (candidateId) => request(`/candidate-details/${candidateId}/photo`, { method: 'DELETE' }),
  getPhotoUrl: (candidateId) => {
    const token = localStorage.getItem('hrtool_token');
    return `${API_BASE}/candidate-details/${candidateId}/photo${token ? `?token=${token}` : ''}`;
  },
  // Custom Fields
  getCustomFieldDefinitions: () => request('/candidate-details/custom-fields/definitions'),
  createCustomField: (data) => request('/candidate-details/custom-fields/definitions', { method: 'POST', body: JSON.stringify(data) }),
  updateCustomField: (id, data) => request(`/candidate-details/custom-fields/definitions/${id}`, { method: 'PUT', body: JSON.stringify(data) }),
  deleteCustomField: (id) => request(`/candidate-details/custom-fields/definitions/${id}`, { method: 'DELETE' }),
  getCustomValues: (candidateId) => request(`/candidate-details/${candidateId}/custom-fields`),
  saveCustomValues: (candidateId, values) => request(`/candidate-details/${candidateId}/custom-fields`, { method: 'PUT', body: JSON.stringify({ values }) }),
  // Merge
  merge: (keepId, mergeId) => request('/candidate-details/merge', { method: 'POST', body: JSON.stringify({ keepId, mergeId }) }),
};

// Reports API (Reporting & Analytics)
export const reportsApi = {
  getOverview: (days) => request(`/reports/overview${days ? `?days=${days}` : ''}`),
  getPipelineFunnel: (jobId) => request(`/reports/pipeline-funnel${jobId ? `?job_id=${jobId}` : ''}`),
  getTimeToHire: () => request('/reports/time-to-hire'),
  getSourceEffectiveness: () => request('/reports/source-effectiveness'),
  getActivityTimeline: (days) => request(`/reports/activity-timeline${days ? `?days=${days}` : ''}`),
  getTeamPerformance: (days) => request(`/reports/team-performance${days ? `?days=${days}` : ''}`),
  exportCSV: async (type) => {
    const token = localStorage.getItem('hrtool_token');
    const resp = await fetch(`/api/reports/export/csv?type=${type}`, {
      headers: { 'Authorization': `Bearer ${token}` }
    });
    if (!resp.ok) throw new Error('Export fehlgeschlagen');
    const blob = await resp.blob();
    const url = URL.createObjectURL(blob);
    const a = document.createElement('a');
    a.href = url;
    a.download = `${type}_${new Date().toISOString().slice(0, 10)}.csv`;
    a.click();
    URL.revokeObjectURL(url);
  },
};
