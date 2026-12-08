import { fireEvent, render, screen, within } from '@testing-library/react'
import { MemoryRouter } from 'react-router-dom'
import { vi } from 'vitest'
import CandidateMatchingResults from './CandidateMatchingResults'
import { I18nProvider } from '../I18nContext'
import { candidatesApi } from '../api'

vi.mock('../api', () => ({
  candidatesApi: { getMatchings: vi.fn() },
}))

function renderResults() {
  localStorage.setItem('hr-locale', 'de')
  return render(
    <MemoryRouter>
      <I18nProvider>
        <CandidateMatchingResults candidateId="2" />
      </I18nProvider>
    </MemoryRouter>,
  )
}

beforeEach(() => {
  candidatesApi.getMatchings.mockReset()
})

test('zeigt je Stelle Skill- und KI-Matching, fehlende Werte als nicht berechnet', async () => {
  candidatesApi.getMatchings.mockResolvedValue({
    data: [
      {
        jobId: 1, jobTitle: 'Business Analyst', jobCompany: 'Bank AG', jobLocation: 'Lenzburg', jobStatus: 'Aktiv',
        skill: { score: 13, hardSkillScore: 16, softSkillScore: 0, qualified: false, summary: 'Deckt 2/13 Skills ab.', matchedAt: '2026-12-08T19:36:31Z', matchingResultId: null },
        ai: { score: 64, summary: 'Passung mittel bis gut.', strengths: ['Bankfachliche Praxis'], weaknesses: ['Keine IREB-Zertifizierung'], matchedAt: '2026-12-08T19:40:00Z', matchingResultId: 24 },
      },
      {
        jobId: 7, jobTitle: 'Projektleitung', jobCompany: null, jobLocation: null, jobStatus: null,
        skill: { score: 87.5, hardSkillScore: null, softSkillScore: null, qualified: true, summary: null, matchedAt: '2026-12-01T10:00:00Z', matchingResultId: null },
        ai: null,
      },
    ],
  })

  renderResults()

  expect(await screen.findByRole('link', { name: 'Business Analyst' })).toHaveAttribute('href', '/jobs/1/edit')
  expect(candidatesApi.getMatchings).toHaveBeenCalledWith('2')
  expect(screen.getByRole('img', { name: 'Skill-Matching: 13 %' })).toBeInTheDocument()
  expect(screen.getByRole('img', { name: 'KI-Matching: 64 %' })).toBeInTheDocument()
  expect(screen.getByRole('img', { name: 'Skill-Matching: 87.5 %' })).toBeInTheDocument()
  expect(screen.getByText('Nicht berechnet')).toBeInTheDocument()
  expect(screen.getByRole('link', { name: /Im Matching öffnen/ })).toHaveAttribute('href', '/matching/results/24')

  // Details erst auf Klick: Skill-Werte, Zusammenfassung, Staerken und Schwaechen.
  expect(screen.queryByText('Bankfachliche Praxis')).not.toBeInTheDocument()
  const firstEntry = screen.getByRole('link', { name: 'Business Analyst' }).closest('div.p-5')
  fireEvent.click(within(firstEntry).getByRole('button', { name: 'Details anzeigen' }))
  expect(screen.getByText('HardSkill: 0.160')).toBeInTheDocument()
  expect(screen.getByText('Nicht alle Muss-Skills abgedeckt')).toBeInTheDocument()
  expect(screen.getByText('Passung mittel bis gut.')).toBeInTheDocument()
  expect(screen.getByText('Bankfachliche Praxis')).toBeInTheDocument()
  expect(screen.getByText('Keine IREB-Zertifizierung')).toBeInTheDocument()
})

test('sagt, wenn der Bewerber noch nicht gematcht wurde', async () => {
  candidatesApi.getMatchings.mockResolvedValue({ data: [] })
  renderResults()
  expect(await screen.findByText('Dieser Bewerber wurde noch mit keiner Stelle gematcht.')).toBeInTheDocument()
})

test('meldet einen Ladefehler', async () => {
  candidatesApi.getMatchings.mockRejectedValue(new Error('boom'))
  renderResults()
  expect(await screen.findByRole('alert')).toHaveTextContent('Die Matching-Ergebnisse konnten nicht geladen werden.')
})
