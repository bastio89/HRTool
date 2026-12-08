const express = require('express');
const request = require('supertest');

describe('settings AI llm-test route', () => {
  const nativeFetch = globalThis.fetch;

  afterEach(() => {
    jest.resetModules();
    jest.restoreAllMocks();
    global.fetch = nativeFetch;
  });

  test('accepts Ollama thinking-only responses as a successful model answer', async () => {
    jest.doMock('../database', () => ({
      prepare: () => ({ get: () => undefined, all: () => [], run: () => ({}) }),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    global.fetch = jest.fn(async (url, options) => {
      expect(String(url)).toBe('http://fake-ai/api/generate');
      expect(options?.method).toBe('POST');
      const payload = JSON.parse(options.body);
      expect(payload.model).toBe('gemma4:26b');
      expect(payload.options).toEqual(expect.objectContaining({ think: false, num_predict: 128 }));
      expect(payload.prompt).toContain('Reply with exactly: OK');

      return {
        ok: true,
        json: async () => ({
          thinking: 'OK',
          response: '',
        }),
      };
    });

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use('/api/settings', settingsRouter);

    const response = await request(app)
      .post('/api/settings/ai/llm-test')
      .send({
        baseUrl: 'http://fake-ai',
        provider: 'ollama',
        model: 'gemma4:26b',
        prompt: 'Reply with exactly: OK',
      });

    expect(response.status).toBe(200);
    expect(response.body).toEqual(expect.objectContaining({
      reachable: true,
      provider: 'ollama',
      baseUrl: 'http://fake-ai',
      model: 'gemma4:26b',
      response: 'OK',
    }));
    expect(global.fetch).toHaveBeenCalledTimes(1);
  });

  test('returns a provider-specific message when Ollama responds without answer text', async () => {
    jest.doMock('../database', () => ({
      prepare: () => ({ get: () => undefined, all: () => [], run: () => ({}) }),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    global.fetch = jest.fn(async () => ({
      ok: true,
      json: async () => ({
        response: '',
        thinking: '',
      }),
    }));

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use('/api/settings', settingsRouter);

    const response = await request(app)
      .post('/api/settings/ai/llm-test')
      .send({
        baseUrl: 'http://fake-ai',
        provider: 'ollama',
        model: 'gemma4:26b',
        prompt: 'Reply with exactly: OK',
      });

    expect(response.status).toBe(502);
    expect(response.body.error).toMatch(/Ollama hat keine verwertbare Modellantwort geliefert/);
  });

  test('uses the docker runtime host for Ollama embedding tests', async () => {
    jest.doMock('fs', () => ({
      existsSync: (path) => path === '/.dockerenv',
    }));
    jest.doMock('../database', () => ({
      prepare: () => ({ get: () => undefined, all: () => [], run: () => ({}) }),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    global.fetch = jest.fn(async (url, options) => {
      expect(String(url)).toBe('http://host.docker.internal:11434/api/embeddings');
      expect(options?.method).toBe('POST');
      const payload = JSON.parse(options.body);
      expect(payload.model).toBe('nomic-embed-text');
      expect(payload.prompt).toBe('Kubernetes');
      return {
        ok: true,
        json: async () => ({ embedding: [0.1, 0.2, 0.3] }),
      };
    });

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use('/api/settings', settingsRouter);

    const response = await request(app)
      .post('/api/settings/ai/embedding-test')
      .send({
        baseUrl: 'http://localhost:11434',
        provider: 'ollama',
        embeddingModel: 'nomic-embed-text',
        sampleText: 'Kubernetes',
      });

    expect(response.status).toBe(200);
    expect(response.body).toEqual(expect.objectContaining({
      reachable: true,
      provider: 'ollama',
      baseUrl: 'http://localhost:11434',
      embeddingModel: 'nomic-embed-text',
      dims: 3,
    }));
  });

  test('forces Ollama dialect for the local Ollama port even if the request says openai', async () => {
    jest.doMock('fs', () => ({
      existsSync: (path) => path === '/.dockerenv',
    }));
    jest.doMock('../database', () => ({
      prepare: () => ({ get: () => undefined, all: () => [], run: () => ({}) }),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    global.fetch = jest.fn(async (url, options) => {
      expect(String(url)).toBe('http://host.docker.internal:11434/api/embeddings');
      expect(options?.method).toBe('POST');
      return {
        ok: true,
        json: async () => ({ embedding: [1, 2, 3] }),
      };
    });

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use('/api/settings', settingsRouter);

    const response = await request(app)
      .post('/api/settings/ai/embedding-test')
      .send({
        baseUrl: 'http://localhost:11434',
        provider: 'openai',
        embeddingModel: 'nomic-embed-text',
        sampleText: 'Kubernetes',
      });

    expect(response.status).toBe(200);
    expect(response.body.provider).toBe('ollama');
  });

  test('replaces OpenAI embedding names with a discovered Ollama embedding on local Ollama', async () => {
    jest.doMock('fs', () => ({
      existsSync: (path) => path === '/.dockerenv',
    }));
    jest.doMock('../database', () => ({
      prepare: () => ({ get: () => undefined, all: () => [], run: () => ({}) }),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    global.fetch = jest.fn(async (url, options) => {
      const requestUrl = String(url);
      if (requestUrl === 'http://host.docker.internal:11434/api/tags') {
        return {
          ok: true,
          json: async () => ({
            models: [{ name: 'nomic-embed-text' }],
          }),
        };
      }

      expect(requestUrl).toBe('http://host.docker.internal:11434/api/embeddings');
      expect(options?.method).toBe('POST');
      const payload = JSON.parse(options.body);
      expect(payload.model).toBe('nomic-embed-text');
      return {
        ok: true,
        json: async () => ({ embedding: [1, 2, 3] }),
      };
    });

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use('/api/settings', settingsRouter);

    const response = await request(app)
      .post('/api/settings/ai/embedding-test')
      .send({
        baseUrl: 'http://localhost:11434',
        provider: 'ollama',
        embeddingModel: 'openai/text-embedding-3-small',
        sampleText: 'Kubernetes',
      });

    expect(response.status).toBe(200);
    expect(response.body).toEqual(expect.objectContaining({
      provider: 'ollama',
      embeddingModel: 'nomic-embed-text',
      dims: 3,
    }));
    expect(response.body.warning).toContain('wurde für Ollama auf nomic-embed-text abgebildet');
  });

  test('returns a warning when the embedding test maps to a different local model', async () => {
    jest.doMock('fs', () => ({
      existsSync: (path) => path === '/.dockerenv',
    }));
    jest.doMock('../database', () => ({
      prepare: () => ({ get: () => undefined, all: () => [], run: () => ({}) }),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    global.fetch = jest.fn(async (url, options) => {
      const requestUrl = String(url);
      if (requestUrl === 'http://host.docker.internal:11434/api/tags') {
        return {
          ok: true,
          json: async () => ({
            models: [{ name: 'nomic-embed-text' }],
          }),
        };
      }

      expect(requestUrl).toBe('http://host.docker.internal:11434/api/embeddings');
      expect(options?.method).toBe('POST');
      const payload = JSON.parse(options.body);
      expect(payload.model).toBe('nomic-embed-text');
      return {
        ok: true,
        json: async () => ({ embedding: [1, 2, 3] }),
      };
    });

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use((req, _res, next) => {
      req.user = { role: 'admin' };
      next();
    });
    app.use('/api/settings', settingsRouter);

    const response = await request(app)
      .post('/api/settings/ai/embedding-test')
      .send({
        baseUrl: 'http://localhost:11434',
        provider: 'ollama',
        embeddingModel: 'openai/text-embedding-3-small',
        sampleText: 'Kubernetes',
      });

    expect(response.status).toBe(200);
    expect(response.body).toEqual(expect.objectContaining({
      provider: 'ollama',
      embeddingModel: 'nomic-embed-text',
      requestedEmbeddingModel: 'openai/text-embedding-3-small',
    }));
    expect(response.body.warning).toContain('wurde für Ollama auf nomic-embed-text abgebildet');
  });

  test('falls back to embedding suggestions when the host advertises no embedding models', async () => {
    jest.doMock('../database', () => ({
      prepare: () => ({ get: () => undefined, all: () => [], run: () => ({}) }),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    global.fetch = jest.fn(async (url) => {
      expect(String(url)).toBe('https://openrouter.ai/api/v1/models');
      return {
        ok: true,
        json: async () => ({
          models: [{ name: 'openai/gpt-mini-latest' }, { name: 'openai/gpt-4o-mini' }],
        }),
      };
    });

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use('/api/settings', settingsRouter);

    const response = await request(app)
      .get('/api/settings/ai/embedding-models')
      .query({ baseUrl: 'https://openrouter.ai/api/v1', provider: 'openai' });

    expect(response.status).toBe(200);
    expect(response.body.models.map((m) => m.name)).toEqual([
      'openai/text-embedding-3-small',
      'openai/text-embedding-3-large',
      'qwen/qwen3-embedding-4b',
      'jinaai/jina-embeddings-v3',
      'BAAI/bge-m3',
    ]);
  });

  test('lists only Infomaniak-supported embedding models and recommends the multilingual model', async () => {
    jest.doMock('../database', () => ({
      prepare: () => ({ get: () => undefined, all: () => [], run: () => ({}) }),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));
    global.fetch = jest.fn();

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use('/api/settings', settingsRouter);

    const response = await request(app)
      .get('/api/settings/ai/embedding-models')
      .query({ baseUrl: 'https://api.infomaniak.com/2/ai/114669/openai', provider: 'openai' });

    expect(response.status).toBe(200);
    expect(response.body.models.map((m) => m.name)).toEqual([
      'bge_multilingual_gemma2',
      'mini_lm_l12_v2',
    ]);
    expect(response.body.recommendedModel).toBe('bge_multilingual_gemma2');
    expect(global.fetch).not.toHaveBeenCalled();
  });
});
