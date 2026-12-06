import { beforeEach, describe, expect, it, vi } from 'vitest'
import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'

vi.mock('../api', () => ({
  matchingApi: { getHistory: vi.fn(), deleteResult: vi.fn() },
}))
vi.mock('../components/Toast', () => ({
  useToast: () => ({ error: vi.fn() }),
}))
vi.mock('../I18nContext', () => ({
  useI18n: () => ({
    locale: 'de',
    t: key => ({
      'history.title': 'Matching-Historie',
      'history.subtitle': 'Vergangene Matching-Durchläufe',
      'history.loading': 'Lade Historie',
      'history.search_placeholder': 'Stelle oder Bewerber suchen',
      'history.method_filter': 'Matching-Methode',
      'history.method_all': 'Alle Methoden',
      'history.sort': 'Sortierung',
      'history.sort_newest': 'Neueste zuerst',
      'history.sort_oldest': 'Älteste zuerst',
      'history.sort_score': 'Bester Score',
      'history.sort_candidates': 'Meiste Bewerber',
      'history.search_results': '{count} von {total} Ergebnissen',
      'matching.method_ai': 'KI-Matching',
      'matching.method_skill': 'Skill-Matching',
      'matching.method_unknown': 'Unbekannte Methode',
      'matching.score_missing': 'Nicht berechnet',
    }[key] ?? key),
  }),
}))

import { matchingApi } from '../api'
import History from './History'

const results = [
  {
    id: 1,
    job_title: 'Rolle mit KI',
    created_at: '2026-12-06T12:00:00.000Z',
    summary: { method: 'ai', topScore: 85, averageScore: 80, candidateCount: 1, topCandidates: [] },
  },
  {
    id: 2,
    job_title: 'Rolle mit Skills',
    created_at: '2026-12-06T11:00:00.000Z',
    summary: { method: 'vector', topScore: 75, averageScore: 70, candidateCount: 1, topCandidates: [] },
  },
]

describe('matching history method filter', () => {
  beforeEach(() => {
    vi.clearAllMocks()
    matchingApi.getHistory.mockImplementation(({ method } = {}) => Promise.resolve({
      data: method ? results.filter(result => result.summary.method === method) : results,
    }))
  })

  it('filters history runs by AI matching and skill matching', async () => {
    render(<MemoryRouter><History /></MemoryRouter>)

    await screen.findAllByText('Rolle mit KI')
    const methodFilter = screen.getByRole('combobox', { name: 'Matching-Methode' })

    fireEvent.change(methodFilter, { target: { value: 'ai' } })
    await waitFor(() => {
      expect(matchingApi.getHistory).toHaveBeenLastCalledWith(expect.objectContaining({ method: 'ai' }))
      expect(screen.queryAllByText('Rolle mit KI').length).toBeGreaterThan(0)
      expect(screen.queryAllByText('Rolle mit Skills')).toHaveLength(0)
    })

    fireEvent.change(methodFilter, { target: { value: 'vector' } })
    await waitFor(() => {
      expect(matchingApi.getHistory).toHaveBeenLastCalledWith(expect.objectContaining({ method: 'vector' }))
      expect(screen.queryAllByText('Rolle mit Skills').length).toBeGreaterThan(0)
      expect(screen.queryAllByText('Rolle mit KI')).toHaveLength(0)
    })
  })
})
