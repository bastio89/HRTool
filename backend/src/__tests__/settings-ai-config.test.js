const express = require('express');
const request = require('supertest');

describe('settings ai config save route', () => {
  afterEach(() => {
    jest.resetModules();
    jest.restoreAllMocks();
  });

  test('persists the embedding model in the settings table', async () => {
    const settingsStore = {};

    jest.doMock('../database', () => ({
      prepare: (sql) => {
        const normalizedSql = String(sql || '');
        if (normalizedSql.includes('SELECT value FROM settings WHERE key = ?')) {
          return {
            get: (key) => (settingsStore[key] !== undefined ? { value: settingsStore[key] } : undefined),
          };
        }

        if (normalizedSql.includes('INSERT OR REPLACE INTO settings')) {
          return {
            run: (key, value) => {
              settingsStore[key] = value;
              return { changes: 1 };
            },
          };
        }

        return {
          get: () => undefined,
          all: () => [],
          run: () => ({ changes: 0 }),
        };
      },
      transaction: (callback) => (...args) => callback(...args),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use((req, _res, next) => {
      req.user = { role: 'admin' };
      next();
    });
    app.use('/api/settings', settingsRouter);

    const response = await request(app)
      .put('/api/settings/ai/config')
      .send({
        baseUrl: 'http://localhost:11434',
        model: 'llama3.2',
        embeddingModel: 'nomic-embed-text',
        provider: 'ollama',
        loggingEnabled: true,
        reasoningLevel: 'none',
      });

    expect(response.status).toBe(200);
    expect(response.body).toEqual(expect.objectContaining({
      baseUrl: 'http://localhost:11434',
      model: 'llama3.2',
      embeddingModel: 'nomic-embed-text',
      provider: 'ollama',
    }));
    expect(settingsStore.ai_embedding_model).toBe('nomic-embed-text');
    expect(settingsStore.ai_base_url).toBe('http://localhost:11434');
    expect(settingsStore.ai_model).toBe('llama3.2');
    expect(settingsStore.ai_provider).toBe('ollama');
  });

  test('stores the Infomaniak product ID separately and builds the endpoint URL', async () => {
    const settingsStore = {};

    jest.doMock('../database', () => ({
      prepare: (sql) => {
        const normalizedSql = String(sql || '');
        if (normalizedSql.includes('SELECT value FROM settings WHERE key = ?')) {
          return {
            get: (key) => (settingsStore[key] !== undefined ? { value: settingsStore[key] } : undefined),
          };
        }

        if (normalizedSql.includes('INSERT OR REPLACE INTO settings')) {
          return {
            run: (key, value) => {
              settingsStore[key] = value;
              return { changes: 1 };
            },
          };
        }

        return {
          get: () => undefined,
          all: () => [],
          run: () => ({ changes: 0 }),
        };
      },
      transaction: (callback) => (...args) => callback(...args),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use((req, _res, next) => {
      req.user = { role: 'admin' };
      next();
    });
    app.use('/api/settings', settingsRouter);

    const invalid = await request(app)
      .put('/api/settings/ai/config')
      .send({
        baseUrl: 'https://api.infomaniak.com',
        infomaniakProductId: 'not-a-product-id',
        model: 'qwen3.8-27b',
        provider: 'openai',
      });
    expect(invalid.status).toBe(400);

    const response = await request(app)
      .put('/api/settings/ai/config')
      .send({
        baseUrl: 'https://api.infomaniak.com',
        infomaniakProductId: '987654',
        model: 'qwen3.8-27b',
        embeddingModel: 'bge_multilingual_gemma2',
        provider: 'openai',
      });

    expect(response.status).toBe(200);
    expect(response.body).toEqual(expect.objectContaining({
      baseUrl: 'https://api.infomaniak.com/2/ai/987654/openai',
      infomaniakProductId: '987654',
      provider: 'openai',
    }));
    expect(settingsStore.ai_infomaniak_product_id).toBe('987654');
    expect(settingsStore.ai_base_url).toBe('https://api.infomaniak.com/2/ai/987654/openai');
  });

  test('persists the docker ollama host with ollama provider', async () => {
    const settingsStore = {};

    jest.doMock('../database', () => ({
      prepare: (sql) => {
        const normalizedSql = String(sql || '');
        if (normalizedSql.includes('SELECT value FROM settings WHERE key = ?')) {
          return {
            get: (key) => (settingsStore[key] !== undefined ? { value: settingsStore[key] } : undefined),
          };
        }

        if (normalizedSql.includes('INSERT OR REPLACE INTO settings')) {
          return {
            run: (key, value) => {
              settingsStore[key] = value;
              return { changes: 1 };
            },
          };
        }

        return {
          get: () => undefined,
          all: () => [],
          run: () => ({ changes: 0 }),
        };
      },
      transaction: (callback) => (...args) => callback(...args),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use((req, _res, next) => {
      req.user = { role: 'admin' };
      next();
    });
    app.use('/api/settings', settingsRouter);

    const response = await request(app)
      .put('/api/settings/ai/config')
      .send({
        baseUrl: 'http://host.docker.internal:11434',
        model: 'llama3.2',
        embeddingModel: 'nomic-embed-text',
        provider: 'ollama',
        loggingEnabled: true,
        reasoningLevel: 'none',
      });

    expect(response.status).toBe(200);
    expect(response.body).toEqual(expect.objectContaining({
      baseUrl: 'http://host.docker.internal:11434',
      provider: 'ollama',
    }));
    expect(settingsStore.ai_base_url).toBe('http://host.docker.internal:11434');
    expect(settingsStore.ai_provider).toBe('ollama');
  });

  test('returns the docker ollama host and provider from settings on GET', async () => {
    const settingsStore = {
      ai_base_url: 'http://host.docker.internal:11434',
      ai_model: 'llama3.2',
      ai_embedding_model: 'nomic-embed-text',
      ai_provider: 'ollama',
      ai_reasoning_level: 'none',
      ai_log_llm_calls: '1',
    };

    jest.doMock('../database', () => ({
      prepare: (sql) => {
        const normalizedSql = String(sql || '');
        if (normalizedSql.includes('SELECT value FROM settings WHERE key = ?')) {
          return {
            get: (key) => (settingsStore[key] !== undefined ? { value: settingsStore[key] } : undefined),
          };
        }

        return {
          get: () => undefined,
          all: () => [],
          run: () => ({ changes: 0 }),
        };
      },
      transaction: (callback) => (...args) => callback(...args),
    }));
    jest.doMock('../routes/audit', () => ({ logAudit: jest.fn() }));

    const settingsRouter = require('../routes/settings');
    const app = express();
    app.use(express.json());
    app.use((req, _res, next) => {
      req.user = { role: 'admin' };
      next();
    });
    app.use('/api/settings', settingsRouter);

    const response = await request(app).get('/api/settings/ai/config');

    expect(response.status).toBe(200);
    expect(response.body).toEqual(expect.objectContaining({
      baseUrl: 'http://host.docker.internal:11434',
      model: 'llama3.2',
      embeddingModel: 'nomic-embed-text',
      provider: 'ollama',
      loggingEnabled: true,
      reasoningLevel: 'none',
    }));
  });
});