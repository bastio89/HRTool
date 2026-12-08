import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { vi } from 'vitest'
import AISettings from './AISettings'
import { I18nProvider } from '../I18nContext'
import { settingsApi } from '../api'

vi.mock('../api', () => ({
  settingsApi: {
    getAiConfig: vi.fn(),
    getAiModels: vi.fn(),
    getAiEmbeddingModels: vi.fn(),
    testAiConnection: vi.fn(),
    saveAiConfig: vi.fn(),
  },
}))

describe('AISettings', () => {
  beforeEach(() => {
    localStorage.setItem('hr-locale', 'de')
    vi.clearAllMocks()
  })

  test('keeps a custom model when the host model list does not include it', async () => {
    settingsApi.getAiConfig.mockResolvedValue({
      baseUrl: 'https://openrouter.ai/api/v1',
      model: 'qwen/qwen3.8-27b',
      embeddingModel: 'nomic-embed-text',
      provider: 'openai',
      apiKeyConfigured: true,
      loggingEnabled: false,
      source: { baseUrl: 'settings', model: 'settings', embeddingModel: 'settings' },
    })
    settingsApi.getAiModels.mockResolvedValue({ models: [{ name: 'qwen/qwen3.8-flash' }] })
    settingsApi.getAiEmbeddingModels.mockResolvedValue({ models: [{ name: 'nomic-embed-text' }] })

    render(
      <I18nProvider>
        <AISettings />
      </I18nProvider>
    )

    await waitFor(() => {
      expect(screen.getByDisplayValue('qwen/qwen3.8-27b')).toBeInTheDocument()
    })

    await screen.findByRole('button', { name: /Speichern/i })
    settingsApi.saveAiConfig.mockClear()

    screen.getByRole('button', { name: /Speichern/i }).click()

    await waitFor(() => {
      expect(settingsApi.saveAiConfig).toHaveBeenCalledWith(
        expect.objectContaining({
          model: 'qwen/qwen3.8-27b',
        })
      )
    })
  })

  test('switching to ollama reloads embedding models from the local ollama host', async () => {
    settingsApi.getAiConfig.mockResolvedValue({
      baseUrl: 'https://openrouter.ai/api/v1',
      model: 'qwen/qwen3.8-27b',
      embeddingModel: 'nomic-embed-text',
      provider: 'openai',
      apiKeyConfigured: false,
      loggingEnabled: false,
      source: { baseUrl: 'env', model: 'env', embeddingModel: 'env' },
    })
    settingsApi.getAiModels.mockResolvedValue({ models: [{ name: 'qwen/qwen3.8-27b' }] })
    settingsApi.getAiEmbeddingModels.mockResolvedValue({ models: [{ name: 'openai/text-embedding-3-small' }] })

    render(
      <I18nProvider>
        <AISettings />
      </I18nProvider>
    )

    await waitFor(() => {
      expect(settingsApi.getAiModels).toHaveBeenCalled()
    })

    const ollamaButton = screen
      .getAllByRole('button')
      .find((button) => button.textContent?.includes('Ollama-API'))
    fireEvent.click(ollamaButton)

    await waitFor(() => {
      expect(
        settingsApi.getAiEmbeddingModels.mock.calls.some(
          ([url, apiKey, provider]) => url === 'http://localhost:11434' && apiKey === '' && provider === 'ollama'
        )
      ).toBe(true)
    })
  })

  test('includes an ollama docker preset in the quick selection', async () => {
    settingsApi.getAiConfig.mockResolvedValue({
      baseUrl: 'http://localhost:11434',
      model: 'llama3.2',
      embeddingModel: 'nomic-embed-text',
      provider: 'openai',
      apiKeyConfigured: false,
      loggingEnabled: false,
      source: { baseUrl: 'settings', model: 'settings', embeddingModel: 'settings' },
    })
    settingsApi.getAiModels.mockResolvedValue({ models: [{ name: 'llama3.2' }] })
    settingsApi.getAiEmbeddingModels.mockResolvedValue({ models: [{ name: 'nomic-embed-text' }] })

    render(
      <I18nProvider>
        <AISettings />
      </I18nProvider>
    )

    await waitFor(() => {
      expect(screen.getByRole('button', { name: /Ollama \(Docker\)/i })).toBeInTheDocument()
    })

    fireEvent.click(screen.getByRole('button', { name: /Ollama \(Docker\)/i }))

    await waitFor(() => {
      expect(
        settingsApi.getAiModels.mock.calls.some(
          ([url, apiKey, provider]) => url === 'http://host.docker.internal:11434' && apiKey === '' && provider === 'ollama'
        )
      ).toBe(true)
    })
    expect(settingsApi.getAiEmbeddingModels.mock.calls.some(
      ([url, apiKey, provider]) => url === 'http://host.docker.internal:11434' && apiKey === '' && provider === 'ollama'
    )).toBe(true)
  })

  test('uses the Infomaniak product ID as a separate URL setting', async () => {
    settingsApi.getAiConfig.mockResolvedValue({
      baseUrl: 'https://openrouter.ai/api/v1',
      model: 'qwen/qwen3.8-27b',
      embeddingModel: 'bge_multilingual_gemma2',
      provider: 'openai',
      apiKeyConfigured: false,
      loggingEnabled: false,
      source: { baseUrl: 'settings', model: 'settings', embeddingModel: 'settings' },
    })
    settingsApi.getAiModels.mockResolvedValue({ models: [{ name: 'qwen/qwen3.8-27b' }] })
    settingsApi.getAiEmbeddingModels.mockResolvedValue({ models: [{ name: 'bge_multilingual_gemma2' }] })
    settingsApi.saveAiConfig.mockResolvedValue({
      baseUrl: 'https://api.infomaniak.com/2/ai/987654/openai',
      infomaniakProductId: '987654',
      model: 'qwen/qwen3.8-27b',
      embeddingModel: 'bge_multilingual_gemma2',
      provider: 'openai',
      apiKeyConfigured: false,
      loggingEnabled: false,
      reasoningLevel: 'none',
    })

    render(
      <I18nProvider>
        <AISettings />
      </I18nProvider>
    )

    fireEvent.click(await screen.findByRole('button', { name: /Infomaniak/i }))
    const productId = await screen.findByLabelText('Infomaniak ProductID')
    expect(productId).toHaveValue('')
    fireEvent.change(productId, { target: { value: '987654' } })
    fireEvent.click(screen.getByRole('button', { name: /Speichern/i }))

    await waitFor(() => {
      expect(settingsApi.saveAiConfig).toHaveBeenCalledWith(
        expect.objectContaining({
          baseUrl: 'https://api.infomaniak.com/2/ai/987654/openai',
          infomaniakProductId: '987654',
        })
      )
    })
  })
})