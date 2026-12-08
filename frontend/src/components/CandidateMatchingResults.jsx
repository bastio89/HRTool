import { useEffect, useState } from 'react'
import { Link } from 'react-router-dom'
import { Briefcase, ChevronDown, ChevronUp, ExternalLink, MapPin, Target } from 'lucide-react'
import { candidatesApi } from '../api'
import { useI18n } from '../I18nContext'
import { ScoreRing } from './UI'
import { localeTag } from '../utils/format'

// Matching-Ergebnisse eines Bewerbers: je Stelle das letzte Ergebnis von
// Skill-Matching und KI-Matching (aus matching_pair_results), damit man sie
// beim Bewerber sieht, ohne ueber das Matching gehen zu muessen.

const formatPercent = (score) => `${Math.round(score * 10) / 10} %`
// HardSkill/SoftSkill wie im Matching-Ergebnis als Anteil 0-1 mit drei Stellen.
const formatFraction = (percent) => (percent === null || percent === undefined ? null : (percent / 100).toFixed(3))

function ScoreTile({ label, result, t }) {
  const score = result?.score
  const hasScore = typeof score === 'number' && Number.isFinite(score)
  return (
    <div className="flex items-center gap-3 min-w-[150px]">
      {hasScore
        ? <div role="img" aria-label={`${label}: ${formatPercent(score)}`}><ScoreRing score={Math.max(0, Math.min(100, score)) / 100} size={48} strokeWidth={4} /></div>
        : <div className="w-12 h-12 rounded-full border-4 border-[var(--apple-surface)]" aria-hidden="true" />}
      <div>
        <p className="text-[12px] font-semibold uppercase tracking-wider text-gray-500 dark:text-gray-400">{label}</p>
        <p className={`text-[17px] font-bold ${hasScore ? 'text-black dark:text-white' : 'text-gray-400 dark:text-gray-500 text-[14px] font-medium'}`}>
          {hasScore ? formatPercent(score) : t('matching.score_missing')}
        </p>
      </div>
    </div>
  )
}

function ResultList({ title, items, color }) {
  if (!items?.length) return null
  return (
    <div>
      <p className="text-[13px] font-semibold mb-1" style={{ color }}>{title}</p>
      <ul className="list-disc ml-5 space-y-0.5 text-[14px] text-gray-700 dark:text-gray-300">
        {items.map((item, index) => <li key={index}>{item}</li>)}
      </ul>
    </div>
  )
}

function MatchingEntry({ entry, t, formatDateTime }) {
  const [open, setOpen] = useState(false)
  const { skill, ai } = entry
  const latest = [skill?.matchedAt, ai?.matchedAt].filter(Boolean).sort().pop()
  const hasDetails = Boolean(skill || ai?.summary || ai?.strengths?.length || ai?.weaknesses?.length)
  const runId = ai?.matchingResultId ?? skill?.matchingResultId ?? null
  const detailsId = `candidate-matching-${entry.jobId}`

  return (
    <div className="p-5 rounded-[20px] bg-[#f5f5f7] dark:bg-[#2c2c2e] flex items-start gap-3">
      <Briefcase className="hidden sm:block w-5 h-5 mt-1 text-gray-500 dark:text-gray-400 flex-shrink-0" aria-hidden="true" />
      <div className="min-w-0 flex-1">
        <div className="flex flex-wrap items-start justify-between gap-4">
          <div className="min-w-0 flex-1 basis-[260px]">
            <div className="flex items-center gap-x-3 gap-y-1 flex-wrap">
              <Link to={`/jobs/${entry.jobId}/edit`} className="text-[17px] font-bold text-black dark:text-white hover:text-[#0071e3] transition-colors">{entry.jobTitle}</Link>
              {entry.jobStatus && <span className="px-3 py-1 rounded-full text-[12px] font-medium bg-gray-200 dark:bg-gray-700 text-gray-600 dark:text-gray-400">{entry.jobStatus}</span>}
            </div>
            <p className="mt-1 text-[14px] text-gray-500 dark:text-gray-400 flex flex-wrap items-center gap-x-3">
              {entry.jobCompany && <span>{entry.jobCompany}</span>}
              {entry.jobLocation && <span className="flex items-center gap-1"><MapPin className="w-3.5 h-3.5" aria-hidden="true" />{entry.jobLocation}</span>}
              <span>{t('jobs.id')}: <span className="font-mono">{entry.jobId}</span></span>
            </p>
          </div>
          <div className="flex flex-wrap gap-5">
            <ScoreTile label={t('matching.skill_result')} result={skill} t={t} />
            <ScoreTile label={t('matching.method_ai')} result={ai} t={t} />
          </div>
        </div>

        <div className="mt-3 flex flex-wrap items-center gap-x-4 gap-y-2 text-[13px] text-gray-500 dark:text-gray-400">
          {latest && <span>{t('detail.matchings_last')}: {formatDateTime(latest)}</span>}
          {hasDetails && (
            <button
              type="button"
              onClick={() => setOpen(value => !value)}
              aria-expanded={open}
              aria-controls={detailsId}
              className="flex items-center gap-1 font-semibold text-[#0071e3] dark:text-[#0a84ff] hover:underline cursor-pointer"
            >
              {open ? <ChevronUp className="w-4 h-4" aria-hidden="true" /> : <ChevronDown className="w-4 h-4" aria-hidden="true" />}
              {open ? t('detail.matchings_details_hide') : t('detail.matchings_details_show')}
            </button>
          )}
          {runId && (
            <Link to={`/matching/results/${runId}`} className="flex items-center gap-1 font-semibold text-[#0071e3] dark:text-[#0a84ff] hover:underline">
              <ExternalLink className="w-3.5 h-3.5" aria-hidden="true" />{t('detail.matchings_open_run')}
            </Link>
          )}
        </div>

        {open && (
          <div id={detailsId} className="mt-4 space-y-4">
            {skill && (
              <div className="rounded-[14px] bg-[#0071e3]/5 border border-[#0071e3]/10 px-4 py-3 text-[14px] space-y-1">
                <p className="flex flex-wrap gap-x-4 gap-y-1">
                  <span className="font-semibold text-[#0071e3]">{t('matching.skill_result')}</span>
                  {formatFraction(skill.hardSkillScore) && <span>{t('matching.hard_skill')}: {formatFraction(skill.hardSkillScore)}</span>}
                  {formatFraction(skill.softSkillScore) && <span>{t('matching.soft_skill')}: {formatFraction(skill.softSkillScore)}</span>}
                  {skill.qualified !== null && skill.qualified !== undefined && (
                    <span className={skill.qualified ? 'text-[#34c759]' : 'text-[#ff9f0a]'}>
                      {skill.qualified ? t('detail.matchings_qualified') : t('detail.matchings_not_qualified')}
                    </span>
                  )}
                </p>
                {skill.summary && <p className="text-gray-600 dark:text-gray-300">{skill.summary}</p>}
                {skill.matchedAt && <p className="text-[12px] text-gray-500 dark:text-gray-400">{t('detail.matchings_calculated_at')}: {formatDateTime(skill.matchedAt)}</p>}
              </div>
            )}
            {ai && (ai.summary || ai.strengths?.length > 0 || ai.weaknesses?.length > 0) && (
              <div className="rounded-[14px] bg-white dark:bg-[#1c1c1e] border border-gray-100 dark:border-gray-700 px-4 py-3 space-y-3">
                <p className="text-[14px] font-semibold text-black dark:text-white">{t('matching.method_ai')}</p>
                {ai.summary && <p className="text-[14px] text-gray-700 dark:text-gray-300">{ai.summary}</p>}
                <div className="grid gap-4 sm:grid-cols-2">
                  <ResultList title={t('matching.strengths')} items={ai.strengths} color="#34c759" />
                  <ResultList title={t('matching.weaknesses')} items={ai.weaknesses} color="#ff3b30" />
                </div>
                {ai.matchedAt && <p className="text-[12px] text-gray-500 dark:text-gray-400">{t('detail.matchings_calculated_at')}: {formatDateTime(ai.matchedAt)}</p>}
              </div>
            )}
          </div>
        )}
      </div>
    </div>
  )
}

export default function CandidateMatchingResults({ candidateId }) {
  const { t, locale } = useI18n()
  const [entries, setEntries] = useState(null)
  const [error, setError] = useState(false)

  useEffect(() => {
    let active = true
    setEntries(null)
    setError(false)
    Promise.resolve()
      .then(() => candidatesApi.getMatchings(candidateId))
      .then(res => { if (active) setEntries(res?.data || []) })
      .catch(() => { if (active) { setEntries([]); setError(true) } })
    return () => { active = false }
  }, [candidateId])

  const formatDateTime = (value) => {
    const date = new Date(value)
    if (Number.isNaN(date.getTime())) return ''
    return date.toLocaleString(localeTag(locale), { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit' })
  }

  return (
    <section aria-labelledby="candidate-matchings-title" className="bg-white dark:bg-[#1c1c1e] rounded-[20px] sm:rounded-[32px] shadow-[0_8px_30px_rgba(0,0,0,0.04)] border border-gray-100/80 dark:border-gray-700/80 p-5 sm:p-10 mb-6 sm:mb-8">
      <div className="flex items-center gap-3 mb-2">
        <Target className="w-5 h-5 text-[#0071e3]" aria-hidden="true" />
        <h2 id="candidate-matchings-title" className="text-[22px] font-semibold text-black dark:text-white">{t('detail.matchings_title')}</h2>
        {entries?.length > 0 && <span className="px-2.5 py-0.5 rounded-full bg-[#0071e3]/10 text-[#0071e3] text-[13px] font-semibold">{entries.length}</span>}
      </div>
      <p className="text-[14px] text-gray-500 dark:text-gray-400 mb-6">{t('detail.matchings_hint')}</p>

      {entries === null && <p className="text-[14px] text-gray-500 dark:text-gray-400">{t('common.loading')}</p>}
      {error && <p role="alert" className="text-[14px] text-[#ff3b30]">{t('detail.matchings_error')}</p>}
      {entries?.length === 0 && !error && <p className="text-[15px] text-gray-500 dark:text-gray-400">{t('detail.matchings_empty')}</p>}
      {entries?.length > 0 && (
        <div className="space-y-4">
          {entries.map(entry => <MatchingEntry key={entry.jobId} entry={entry} t={t} formatDateTime={formatDateTime} />)}
        </div>
      )}
    </section>
  )
}
