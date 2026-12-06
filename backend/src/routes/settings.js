const express = require('express');
const db = require('../database');
const { logAudit } = require('./audit');
const { deleteCandidateTexts, deleteGraphCandidates } = require('../utils/graphRagCandidate');
const { cleanupCandidateFiles } = require('../utils/candidateFiles');
const { getAiConfig, normalizeAiBaseUrl, resolveAiProvider, resolveAiRuntimeBaseUrl, buildAiRequest, extractAiText, stripReasoningTags, fetchAiModels, filterModelsByKind, pingAiService, invalidateProviderCache, invalidateAiConfigCache, OPENROUTER_BASE_URL } = require('../aiConfig');
const {
  buildInfomaniakBaseUrl, getInfomaniakProductId, isInfomaniakHost, PRODUCT_ID_PATTERN,
} = require('../infomaniakConfig');

const router = express.Router();

const isAdmin = (req) => req.user?.role === 'admin';
const APIFY_TOKEN_SETTING_KEY = 'apify_token';

function isInfomaniakAiBaseUrl(baseUrl) {
  return Boolean(getInfomaniakProductId(baseUrl));
}

function forceOllamaForKnownLocalHost(baseUrl, provider) {
  try {
    const url = new URL(baseUrl);
    const isKnownOllamaHost = ['localhost', '127.0.0.1', 'host.docker.internal'].includes(url.hostname)
      && (url.port === '11434' || url.port === '');
    return isKnownOllamaHost && provider === 'openai' ? 'ollama' : provider;
  } catch {
    return provider;
  }
}

function embeddingModelSuggestions(provider, baseUrl) {
  const normalized = String(provider || '').trim().toLowerCase();
  if (normalized === 'openai' && isInfomaniakAiBaseUrl(baseUrl)) {
    return [
      { name: 'bge_multilingual_gemma2' },
      { name: 'mini_lm_l12_v2' },
    ];
  }

  if (normalized === 'ollama') {
    return [
      { name: 'nomic-embed-text' },
      { name: 'mxbai-embed-large' },
      { name: 'bge-m3' },
    ];
  }

  return [
    { name: 'openai/text-embedding-3-small' },
    { name: 'openai/text-embedding-3-large' },
    { name: 'qwen/qwen3-embedding-4b' },
    { name: 'jinaai/jina-embeddings-v3' },
    { name: 'BAAI/bge-m3' },
  ];
}

function looksLikeOpenAiEmbeddingModel(modelName) {
  const normalized = String(modelName || '').trim().toLowerCase();
  if (!normalized) return false;
  return normalized.startsWith('openai/')
    || normalized.includes('text-embedding')
    || normalized.includes('embedding-3')
    || normalized.includes('openrouter');
}

function readApifyToken() {
  const row = db.prepare('SELECT value FROM settings WHERE key = ?').get(APIFY_TOKEN_SETTING_KEY);
  const stored = typeof row?.value === 'string' ? row.value.trim() : '';
  return stored || (typeof process.env.APIFY_TOKEN === 'string' ? process.env.APIFY_TOKEN.trim() : '') || '';
}

async function fetchApifyStatus(token) {
  const response = await fetch('https://api.apify.com/v2/users/me/limits', {
    method: 'GET',
    headers: {
      Accept: 'application/json',
      Authorization: `Bearer ${token}`,
    },
  });

  const payload = await response.json().catch(() => ({}));
  if (!response.ok) {
    const message = payload?.error?.message || payload?.message || `HTTP ${response.status}`;
    throw new Error(message);
  }

  const data = payload?.data || payload;
  const limits = data?.limits || {};
  const current = data?.current || {};
  const maxMonthlyUsageUsd = Number(limits.maxMonthlyUsageUsd ?? 0);
  const monthlyUsageUsd = Number(current.monthlyUsageUsd ?? 0);
  const remainingMonthlyUsageUsd = Math.max(0, maxMonthlyUsageUsd - monthlyUsageUsd);

  return {
    reachable: true,
    usageCycle: data?.monthlyUsageCycle || null,
    maxMonthlyUsageUsd,
    monthlyUsageUsd,
    remainingMonthlyUsageUsd,
  };
}

/**
 * @swagger
 * /settings:
 *   get:
 *     summary: Alle Einstellungen laden
 *     tags: [Settings]
 *     responses:
 *       200: { description: Key-Value Einstellungen }
 */
router.get('/', (req, res) => {
  try {
    const rows = db.prepare('SELECT key, value FROM settings').all();
    const settings = {};
    for (const row of rows) {
      if (row.key === 'ai_api_key' || row.key === APIFY_TOKEN_SETTING_KEY) continue;
      settings[row.key] = row.value;
    }
    res.json(settings);
  } catch (error) {
    console.error('Error fetching settings:', error);
    res.status(500).json({ error: 'Fehler beim Laden der Einstellungen' });
  }
});

router.get('/apify/status', async (req, res) => {
  try {
    res.setHeader('Cache-Control', 'no-store, no-cache, must-revalidate, max-age=0');
    res.setHeader('Pragma', 'no-cache');
    // Zeigt den Monatsverbrauch in Dollar - das ist keine Information fuer
    // jeden eingeloggten Nutzer.
    if (!isAdmin(req)) {
      return res.status(403).json({ error: 'Nur Administratoren duerfen den Apify-Status einsehen' });
    }
    const token = readApifyToken();
    if (!token) {
      return res.json({
        tokenConfigured: false,
        reachable: false,
        usageCycle: null,
        maxMonthlyUsageUsd: null,
        monthlyUsageUsd: null,
        remainingMonthlyUsageUsd: null,
      });
    }

    try {
      const status = await fetchApifyStatus(token);
      return res.json({ tokenConfigured: true, ...status });
    } catch (error) {
      return res.json({
        tokenConfigured: true,
        reachable: false,
        usageCycle: null,
        maxMonthlyUsageUsd: null,
        monthlyUsageUsd: null,
        remainingMonthlyUsageUsd: null,
        error: error.message || 'Apify-Status konnte nicht geladen werden',
      });
    }
  } catch (error) {
    console.error('Error fetching Apify status:', error);
    res.status(500).json({ error: 'Fehler beim Laden des Apify-Status' });
  }
});

router.put('/apify/config', (req, res) => {
  try {
    if (!isAdmin(req)) {
      return res.status(403).json({ error: 'Nur Administratoren dürfen die Apify-Konfiguration ändern' });
    }

    const apiToken = typeof req.body?.apiToken === 'string' ? req.body.apiToken.trim() : '';
    const deleteToken = !apiToken;

    if (deleteToken) {
      db.prepare('DELETE FROM settings WHERE key = ?').run(APIFY_TOKEN_SETTING_KEY);
    } else {
      db.prepare(`INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now'))`).run(APIFY_TOKEN_SETTING_KEY, apiToken);
    }

    logAudit(req, 'apify-konfiguration-geändert', 'Setting', null, APIFY_TOKEN_SETTING_KEY, {
      configured: !deleteToken,
    });

    res.json({ success: true, tokenConfigured: !deleteToken });
  } catch (error) {
    console.error('Error saving Apify config:', error);
    res.status(500).json({ error: 'Fehler beim Speichern der Apify-Konfiguration' });
  }
});

/**
 * @swagger
 * /settings/ai/config:
 *   get:
 *     summary: Aktuelle KI-Konfiguration (Host & Modell) laden
 *     tags: [Settings]
 *     responses:
 *       200: { description: Base-URL, Modell und Herkunft der Werte }
 */
router.get('/ai/config', (req, res) => {
  try {
    const config = getAiConfig();
    res.json({
      baseUrl: config.baseUrl,
      infomaniakProductId: config.infomaniakProductId,
      model: config.model,
      embeddingModel: config.embeddingModel,
      provider: config.provider,
      apiKeyConfigured: Boolean(config.apiKey),
      loggingEnabled: Boolean(config.loggingEnabled),
      reasoningLevel: config.reasoningLevel,
      source: config.source,
    });
  } catch (error) {
    console.error('Error fetching AI config:', error);
    res.status(500).json({ error: 'Fehler beim Laden der KI-Konfiguration' });
  }
});

/**
 * @swagger
 * /settings/ai/config:
 *   put:
 *     summary: KI-Konfiguration (Host & Modell) speichern (nur Admin)
 *     tags: [Settings]
 *     requestBody:
 *       required: true
 *       content:
 *         application/json:
 *           schema:
 *             properties:
 *               baseUrl: { type: string }
 *               infomaniakProductId: { type: string, description: ProductID für api.infomaniak.com }
 *               model: { type: string }
 *     responses:
 *       200: { description: Konfiguration gespeichert }
 */
router.put('/ai/config', (req, res) => {
  try {
    if (!isAdmin(req)) {
      return res.status(403).json({ error: 'Nur Administratoren dürfen die KI-Konfiguration ändern' });
    }

    const {
      baseUrl, model, embeddingModel, provider, apiKey, loggingEnabled, reasoningLevel,
      infomaniakProductId,
    } = req.body;

    if (typeof baseUrl !== 'string' || !baseUrl.trim()) {
      return res.status(400).json({ error: 'Host / Base-URL ist erforderlich' });
    }
    if (typeof model !== 'string' || !model.trim()) {
      return res.status(400).json({ error: 'Modell ist erforderlich' });
    }
    const validProviders = ['auto', 'ollama', 'openai'];
    const normalizedProvider = (typeof provider === 'string' && validProviders.includes(provider.trim())) ? provider.trim() : 'auto';
    const normalizedReasoningLevel = ['none', 'low', 'medium', 'high'].includes(String(reasoningLevel || '').trim().toLowerCase())
      ? String(reasoningLevel).trim().toLowerCase()
      : 'none';

    let trimmedUrl = baseUrl.trim().replace(/\/+$/, '');
    try {
      const parsed = new URL(trimmedUrl);
      if (!['http:', 'https:'].includes(parsed.protocol)) {
        return res.status(400).json({ error: 'Host muss mit http:// oder https:// beginnen' });
      }
    } catch (_) {
      return res.status(400).json({ error: 'Ungültige Host-URL' });
    }

    const requestedProductId = infomaniakProductId == null
      ? ''
      : String(infomaniakProductId).trim();
    const productId = requestedProductId || getInfomaniakProductId(trimmedUrl);
    if (requestedProductId && !PRODUCT_ID_PATTERN.test(requestedProductId)) {
      return res.status(400).json({ error: 'Infomaniak ProductID muss eine positive Zahl sein' });
    }
    if (isInfomaniakHost(trimmedUrl)) {
      if (!PRODUCT_ID_PATTERN.test(productId)) {
        return res.status(400).json({ error: 'Infomaniak ProductID ist erforderlich und muss eine positive Zahl sein' });
      }
      trimmedUrl = buildInfomaniakBaseUrl(productId);
    }

    const normalizedEmbeddingModel = typeof embeddingModel === 'string' ? embeddingModel.trim() : '';
    const upsert = db.prepare(`INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now'))`);
    db.transaction(() => {
      upsert.run('ai_base_url', trimmedUrl);
      upsert.run('ai_model', model.trim());
      if (normalizedEmbeddingModel) upsert.run('ai_embedding_model', normalizedEmbeddingModel);
      upsert.run('ai_provider', normalizedProvider);
      if (infomaniakProductId != null || productId) {
        upsert.run('ai_infomaniak_product_id', productId);
      }
      upsert.run('ai_reasoning_level', normalizedReasoningLevel);
      if (typeof apiKey === 'string' && apiKey.trim()) upsert.run('ai_api_key', apiKey.trim());
      if (typeof loggingEnabled === 'boolean') upsert.run('ai_log_llm_calls', loggingEnabled ? '1' : '0');
    })();

    // Invalidate cached provider detection for the old and new URLs
    invalidateProviderCache();
    invalidateAiConfigCache();

    logAudit(req, 'ki-konfiguration-geändert', 'Setting', null, 'ai_config', {
      baseUrl: trimmedUrl,
      infomaniakProductId: productId,
      model: model.trim(),
      embeddingModel: typeof embeddingModel === 'string' ? embeddingModel.trim() : undefined,
      provider: normalizedProvider,
      loggingEnabled: typeof loggingEnabled === 'boolean' ? loggingEnabled : undefined,
    });

    const updatedConfig = getAiConfig();
    res.json({
      success: true,
      baseUrl: trimmedUrl,
      infomaniakProductId: updatedConfig.infomaniakProductId,
      model: model.trim(),
      embeddingModel: normalizedEmbeddingModel || updatedConfig.embeddingModel,
      provider: normalizedProvider,
      apiKeyConfigured: Boolean(updatedConfig.apiKey),
      loggingEnabled: Boolean(updatedConfig.loggingEnabled),
      reasoningLevel: updatedConfig.reasoningLevel,
    });
  } catch (error) {
    console.error('Error saving AI config:', error);
    res.status(500).json({ error: 'Fehler beim Speichern der KI-Konfiguration' });
  }
});

/**
 * @swagger
 * /settings/ai/models:
 *   get:
 *     summary: Verfügbare Modelle vom KI-Host laden (Ollama /api/tags)
 *     tags: [Settings]
 *     parameters:
 *       - in: query
 *         name: baseUrl
 *         schema: { type: string }
 *         description: Optionaler Host zum Testen, bevor er gespeichert wird
 *     responses:
 *       200: { description: Liste verfügbarer Modelle }
 */
router.get('/ai/models', async (req, res) => {
  try {
    const override = typeof req.query.baseUrl === 'string' && req.query.baseUrl.trim()
      ? normalizeAiBaseUrl(req.query.baseUrl)
      : null;
    const cfg = getAiConfig();
    const baseUrl = override || cfg.baseUrl;
    const requestApiKey = req.get('X-OpenRouter-Key') || cfg.apiKey;
    const requestedProvider = typeof req.query.provider === 'string' ? req.query.provider.trim() : '';
    const configuredProvider = ['auto', 'ollama', 'openai'].includes(requestedProvider) ? requestedProvider : cfg.provider;

    // Resolve provider (may auto-detect via /api/tags probe)
    let provider;
    try {
      provider = await resolveAiProvider(baseUrl, configuredProvider);
    } catch {
      provider = 'ollama';
    }

    let models = [];
    try {
      models = filterModelsByKind(await fetchAiModels(baseUrl, provider, 5000, requestApiKey), 'chat');
    } catch (err) {
      return res.status(502).json({
        error: 'KI-Host nicht erreichbar',
        reachable: false,
        baseUrl,
        provider,
        details: err.name === 'AbortError' ? 'Zeitüberschreitung' : err.message,
        models: [],
      });
    }

    res.json({ reachable: true, baseUrl, provider, models });
  } catch (error) {
    console.error('Error listing AI models:', error);
    res.status(500).json({ error: 'Fehler beim Laden der Modelle', models: [] });
  }
});

/**
 * @swagger
 * /settings/ai/test:
 *   post:
 *     summary: Verbindung zum KI-Host testen
 *     tags: [Settings]
 *     responses:
 *       200: { description: Erreichbarkeitsstatus }
 */
router.post('/ai/test', async (req, res) => {
  try {
    const override = typeof req.body?.baseUrl === 'string' && req.body.baseUrl.trim()
      ? normalizeAiBaseUrl(req.body.baseUrl)
      : null;
    const cfg = getAiConfig();
    const requestApiKey = typeof req.body?.apiKey === 'string' && req.body.apiKey.trim() ? req.body.apiKey.trim() : cfg.apiKey;
    const baseUrl = override || cfg.baseUrl;
    const configuredProvider = ['auto', 'ollama', 'openai'].includes(req.body?.provider) ? req.body.provider : cfg.provider;

    // Detect provider
    let provider;
    try {
      provider = await resolveAiProvider(baseUrl, configuredProvider);
    } catch {
      provider = 'auto';
    }

    const started = Date.now();
    let models = [];
    let reachable = false;
    let errorMsg = null;
    try {
      models = filterModelsByKind(await fetchAiModels(baseUrl, provider === 'auto' ? 'ollama' : provider, 5000, requestApiKey), 'chat');
      reachable = true;
    } catch (err) {
      errorMsg = err.name === 'AbortError' ? 'Zeitüberschreitung (>5s)' : err.message;
    }

    res.json({ reachable, baseUrl, provider, latencyMs: Date.now() - started, modelCount: models.length, ...(errorMsg ? { error: errorMsg } : {}) });
  } catch (error) {
    console.error('Error testing AI connection:', error);
    res.status(500).json({ error: 'Fehler beim Verbindungstest' });
  }
});

/**
 * Test the configured chat model with a real completion request.
 */
router.post('/ai/llm-test', async (req, res) => {
  try {
    const override = typeof req.body?.baseUrl === 'string' && req.body.baseUrl.trim()
      ? normalizeAiBaseUrl(req.body.baseUrl)
      : null;
    const cfg = getAiConfig();
    const requestApiKey = typeof req.body?.apiKey === 'string' && req.body.apiKey.trim() ? req.body.apiKey.trim() : cfg.apiKey;
    const baseUrl = override || cfg.baseUrl;
    const configuredProvider = ['auto', 'ollama', 'openai'].includes(req.body?.provider) ? req.body.provider : cfg.provider;
    const model = typeof req.body?.model === 'string' && req.body.model.trim() ? req.body.model.trim() : cfg.model;
    const prompt = typeof req.body?.prompt === 'string' && req.body.prompt.trim()
      ? req.body.prompt.trim()
      : 'Reply with exactly: OK';
    const runtimeBaseUrl = resolveAiRuntimeBaseUrl(baseUrl);

    let provider;
    try {
      provider = await resolveAiProvider(baseUrl, configuredProvider);
    } catch {
      provider = configuredProvider === 'ollama' ? 'ollama' : 'openai';
    }
    provider = forceOllamaForKnownLocalHost(runtimeBaseUrl, provider);

    const started = Date.now();
    const ctrl = new AbortController();
    const timeout = setTimeout(() => ctrl.abort(), 30000);

    function describeAiPayload(payload) {
      if (!payload || typeof payload !== 'object') return '';
      const parts = [];
      if (typeof payload.response === 'string' && payload.response.trim()) parts.push('response vorhanden');
      if (typeof payload.thinking === 'string' && payload.thinking.trim()) parts.push('thinking vorhanden');
      if (Array.isArray(payload.choices) && payload.choices.length > 0) parts.push('choices vorhanden');
      if (Array.isArray(payload.data) && payload.data.length > 0) parts.push('data vorhanden');
      return parts.length > 0 ? ` (Payload: ${parts.join(', ')})` : '';
    }

    function emptyResponseError(payload) {
      const suffix = describeAiPayload(payload);
      if (provider === 'ollama') {
        return `Ollama hat keine verwertbare Modellantwort geliefert${suffix}`;
      }
      return `OpenAI-kompatible API hat keine verwertbare Modellantwort geliefert${suffix}`;
    }

    try {
      const { url, body, headers } = buildAiRequest({
        baseUrl: runtimeBaseUrl,
        model,
        provider,
        prompt,
        apiKey: requestApiKey,
        options: { think: false, num_predict: 128 },
      });

      const response = await fetch(url, { method: 'POST', headers, signal: ctrl.signal, body: JSON.stringify(body) });
      const payload = await response.json().catch(() => ({}));
      const text = stripReasoningTags(extractAiText(payload, provider).text);
      if (!response.ok || typeof text !== 'string' || !text.trim()) {
        return res.status(response.ok ? 502 : response.status).json({
          reachable: false,
          provider,
          baseUrl,
          model,
          latencyMs: Date.now() - started,
          error: payload?.error?.message || payload?.error || payload?.message || (response.ok ? emptyResponseError(payload) : `HTTP ${response.status}`),
        });
      }

      return res.json({ reachable: true, provider, baseUrl, model, latencyMs: Date.now() - started, response: text.trim() });
    } finally {
      clearTimeout(timeout);
    }
  } catch (error) {
    console.error('Error testing LLM model:', error);
    res.status(500).json({ reachable: false, error: error.name === 'AbortError' ? 'Zeitüberschreitung (>30s)' : error.message || 'Fehler beim LLM-Test' });
  }
});

/**
 * @swagger
 * /settings/ai/embedding-test:
 *   post:
 *     summary: Embedding-Modell mit einem konkreten Beispiel testen
 *     tags: [Settings]
 *     responses:
 *       200: { description: Embedding-Teststatus }
 */
router.post('/ai/embedding-test', async (req, res) => {
  try {
    const override = typeof req.body?.baseUrl === 'string' && req.body.baseUrl.trim()
      ? normalizeAiBaseUrl(req.body.baseUrl)
      : null;
    const cfg = getAiConfig();
    const requestApiKey = typeof req.body?.apiKey === 'string' && req.body.apiKey.trim() ? req.body.apiKey.trim() : cfg.apiKey;
    const baseUrl = override || cfg.baseUrl;
    const configuredProvider = ['auto', 'ollama', 'openai'].includes(req.body?.provider) ? req.body.provider : cfg.provider;
    const embeddingModel = typeof req.body?.embeddingModel === 'string' && req.body.embeddingModel.trim()
      ? req.body.embeddingModel.trim()
      : cfg.embeddingModel;
    const sampleText = typeof req.body?.sampleText === 'string' && req.body.sampleText.trim()
      ? req.body.sampleText.trim()
      : 'Kubernetes';
    const runtimeBaseUrl = resolveAiRuntimeBaseUrl(baseUrl);

    let provider;
    try {
      provider = await resolveAiProvider(baseUrl, configuredProvider);
    } catch {
      provider = configuredProvider === 'ollama' ? 'ollama' : 'openai';
    }
    provider = forceOllamaForKnownLocalHost(runtimeBaseUrl, provider);

    const started = Date.now();
    const ctrl = new AbortController();
    const timeout = setTimeout(() => ctrl.abort(), 15000);
    try {
      let resolvedEmbeddingModel = embeddingModel;
      let warning = null;
      if (provider === 'ollama' && looksLikeOpenAiEmbeddingModel(resolvedEmbeddingModel)) {
        const localModels = filterModelsByKind(await fetchAiModels(runtimeBaseUrl, provider, 5000, requestApiKey), 'embedding');
        const suggestedModel = localModels.find((m) => m.name)?.name || resolvedEmbeddingModel;
        if (suggestedModel !== resolvedEmbeddingModel) {
          warning = `Das ausgewählte Modell ${resolvedEmbeddingModel} wurde für Ollama auf ${suggestedModel} abgebildet.`;
        }
        resolvedEmbeddingModel = suggestedModel;
      }

      let response;
      if (provider === 'openai') {
        const headers = { 'Content-Type': 'application/json' };
        if (requestApiKey) headers.Authorization = `Bearer ${requestApiKey}`;
        if (runtimeBaseUrl.includes('openrouter.ai')) {
          headers['HTTP-Referer'] = process.env.OPENROUTER_SITE_URL || 'http://localhost:5173';
          headers['X-Title'] = process.env.OPENROUTER_APP_NAME || 'HRTool';
        }
        const embeddingUrl = runtimeBaseUrl.endsWith('/v1') ? `${runtimeBaseUrl}/embeddings` : `${runtimeBaseUrl}/v1/embeddings`;
        response = await fetch(embeddingUrl, {
          method: 'POST',
          headers,
          signal: ctrl.signal,
          body: JSON.stringify({ model: resolvedEmbeddingModel, input: sampleText }),
        });
      } else {
        response = await fetch(`${runtimeBaseUrl}/api/embeddings`, {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          signal: ctrl.signal,
          body: JSON.stringify({ model: resolvedEmbeddingModel, prompt: sampleText }),
        });
      }

      const payload = await response.json().catch(() => ({}));
      if (!response.ok) {
        return res.status(response.status).json({
          reachable: false,
          provider,
          baseUrl,
          embeddingModel: resolvedEmbeddingModel,
          sampleText,
          latencyMs: Date.now() - started,
          error: payload?.error || payload?.message || `HTTP ${response.status}`,
        });
      }

      const embedding = provider === 'openai'
        ? payload?.data?.[0]?.embedding ?? payload?.embedding
        : payload?.embedding ?? payload?.embeddings ?? payload?.data?.[0]?.embedding;

      if (!Array.isArray(embedding) || embedding.length === 0) {
        return res.status(502).json({
          reachable: false,
          provider,
          baseUrl,
          embeddingModel: resolvedEmbeddingModel,
          sampleText,
          latencyMs: Date.now() - started,
          error: payload?.error?.message || payload?.error || payload?.message || 'Keine Embedding-Antwort vom Modell erhalten',
        });
      }

      res.json({
        reachable: true,
        provider,
        baseUrl,
        requestedEmbeddingModel: embeddingModel,
        embeddingModel: resolvedEmbeddingModel,
        sampleText,
        latencyMs: Date.now() - started,
        dims: Array.isArray(embedding) ? embedding.length : 0,
        ...(warning ? { warning } : {}),
      });
    } finally {
      clearTimeout(timeout);
    }
  } catch (error) {
    console.error('Error testing embedding model:', error);
    res.status(500).json({ error: 'Fehler beim Embedding-Test' });
  }
});

/**
 * @swagger
 * /settings/ai/embedding-models:
 *   get:
 *     summary: Verfügbare Embedding-Modelle vom KI-Host laden
 *     tags: [Settings]
 *     responses:
 *       200: { description: Liste verfügbarer Embedding-Modelle }
 */
router.get('/ai/embedding-models', async (req, res) => {
  try {
    const override = typeof req.query.baseUrl === 'string' && req.query.baseUrl.trim()
      ? normalizeAiBaseUrl(req.query.baseUrl)
      : null;
    const cfg = getAiConfig();
    const baseUrl = override || cfg.baseUrl;
    const requestApiKey = req.get('X-OpenRouter-Key') || cfg.apiKey;
    const requestedProvider = typeof req.query.provider === 'string' ? req.query.provider.trim() : '';
    const configuredProvider = ['auto', 'ollama', 'openai'].includes(requestedProvider) ? requestedProvider : cfg.provider;

    let provider;
    try {
      provider = await resolveAiProvider(baseUrl, configuredProvider);
    } catch {
      provider = 'ollama';
    }

    let models = [];
    const isInfomaniak = provider === 'openai' && isInfomaniakAiBaseUrl(baseUrl);
    const infomaniakModels = isInfomaniak ? embeddingModelSuggestions(provider, baseUrl) : [];
    try {
      if (isInfomaniak) {
        models = infomaniakModels;
      } else {
        models = filterModelsByKind(await fetchAiModels(baseUrl, provider, 5000, requestApiKey), 'embedding');
        if (models.length === 0) {
          models = embeddingModelSuggestions(provider);
        }
      }
    } catch (err) {
      return res.status(502).json({
        error: 'KI-Host nicht erreichbar',
        reachable: false,
        baseUrl,
        provider,
        details: err.name === 'AbortError' ? 'Zeitüberschreitung' : err.message,
        models: [],
      });
    }

    res.json({
      reachable: true,
      baseUrl,
      provider,
      models,
      ...(isInfomaniak ? { recommendedModel: models[0]?.name } : {}),
    });
  } catch (error) {
    console.error('Error listing embedding models:', error);
    res.status(500).json({ error: 'Fehler beim Laden der Embedding-Modelle', models: [] });
  }
});

/**
 * @swagger
 * /settings/{key}:
 *   put:
 *     summary: Einstellung aktualisieren
 *     tags: [Settings]
 *     parameters:
 *       - in: path
 *         name: key
 *         required: true
 *         schema: { type: string }
 *     requestBody:
 *       required: true
 *       content:
 *         application/json:
 *           schema:
 *             properties:
 *               value: { type: string }
 *     responses:
 *       200: { description: Einstellung aktualisiert }
 */
router.put('/:key', (req, res) => {
  try {
    const { key } = req.params;
    const { value } = req.body;

    if (value === undefined || value === null) {
      return res.status(400).json({ error: 'Wert erforderlich' });
    }

    // Validate specific settings
    if (key === 'dsgvo_retention_months') {
      const months = parseInt(value);
      if (isNaN(months) || months < 1 || months > 24) {
        return res.status(400).json({ error: 'Aufbewahrungsfrist muss zwischen 1 und 24 Monaten liegen' });
      }
    }

    db.prepare(`INSERT OR REPLACE INTO settings (key, value, updated_at) VALUES (?, ?, datetime('now'))`).run(key, String(value));

    logAudit(req, 'einstellung-geändert', 'Setting', null, key, { value });

    res.json({ success: true, key, value: String(value) });
  } catch (error) {
    console.error('Error updating setting:', error);
    res.status(500).json({ error: 'Fehler beim Speichern der Einstellung' });
  }
});

/**
 * @swagger
 * /settings/dsgvo/expired:
 *   get:
 *     summary: Bewerber mit abgelaufener DSGVO-Aufbewahrungsfrist
 *     tags: [Settings]
 *     responses:
 *       200: { description: Liste abgelaufener Bewerber mit Statistiken }
 */
router.get('/dsgvo/expired', (req, res) => {
  try {
    const retentionSetting = db.prepare("SELECT value FROM settings WHERE key = 'dsgvo_retention_months'").get();
    const months = parseInt(retentionSetting?.value) || 6;

    const expired = db.prepare(`
      SELECT id, name, email, location, status, created_at, updated_at,
        ROUND(EXTRACT(EPOCH FROM (CURRENT_TIMESTAMP - COALESCE(updated_at, created_at))) / 86400) as days_since_update
      FROM candidates
      WHERE COALESCE(updated_at, created_at) + (? * INTERVAL '1 month') < CURRENT_TIMESTAMP
      ORDER BY updated_at ASC, created_at ASC
    `).all(months);

    const total = db.prepare('SELECT COUNT(*) as count FROM candidates').get().count;

    res.json({
      expired,
      expiredCount: expired.length,
      totalCandidates: total,
      retentionMonths: months,
      cutoffDate: new Date(Date.now() - months * 30 * 24 * 60 * 60 * 1000).toISOString()
    });
  } catch (error) {
    console.error('Error fetching expired candidates:', error);
    res.status(500).json({ error: 'Fehler beim Laden der abgelaufenen Bewerber' });
  }
});

/**
 * @swagger
 * /settings/dsgvo/delete-expired:
 *   delete:
 *     summary: Alle abgelaufenen Bewerber DSGVO-konform löschen
 *     tags: [Settings]
 *     responses:
 *       200: { description: Anzahl gelöschter Bewerber }
 */
router.delete('/dsgvo/delete-expired', async (req, res) => {
  try {
    const retentionSetting = db.prepare("SELECT value FROM settings WHERE key = 'dsgvo_retention_months'").get();
    const months = parseInt(retentionSetting?.value) || 6;

    const expired = db.prepare(`
      SELECT * FROM candidates
      WHERE COALESCE(updated_at, created_at) + (? * INTERVAL '1 month') < CURRENT_TIMESTAMP
    `).all(months);

    if (expired.length === 0) {
      return res.json({ deleted: 0, message: 'Keine abgelaufenen Bewerber vorhanden' });
    }

    await deleteGraphCandidates(expired, req);
    // Dateien auf der Platte und CV-Volltexte gehoeren zur DSGVO-Loeschung.
    cleanupCandidateFiles(db, expired.map(c => c.id));

    const deleteTransaction = db.transaction(() => {
      const ids = expired.map(c => c.id);

      for (const id of ids) {
        // Delete related data
        db.prepare('DELETE FROM activities WHERE candidate_id = ?').run(id);
        db.prepare('DELETE FROM pipeline_entries WHERE candidate_id = ?').run(id);
        db.prepare('DELETE FROM candidate_files WHERE candidate_id = ?').run(id);
        db.prepare('DELETE FROM candidates WHERE id = ?').run(id);
      }
      deleteCandidateTexts(db, ids);

      return ids.length;
    });

    const deletedCount = deleteTransaction();

    logAudit(req, 'dsgvo-löschung', 'Candidate', null, null, {
      deletedCount,
      retentionMonths: months,
      deletedNames: expired.slice(0, 10).map(c => c.name)
    });

    res.json({
      deleted: deletedCount,
      retentionMonths: months,
      message: `${deletedCount} Bewerber DSGVO-konform gelöscht`
    });
  } catch (error) {
    console.error('Error deleting expired candidates:', error);
    res.status(500).json({ error: 'Fehler beim Löschen der abgelaufenen Bewerber' });
  }
});

module.exports = router;
