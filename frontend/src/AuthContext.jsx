import { createContext, useContext, useState, useEffect, useRef } from 'react'
import { useI18n } from './I18nContext'

const AuthContext = createContext(null)

export function AuthProvider({ children }) {
  const { t } = useI18n()
  const [startupToken, setStartupToken] = useState(() => new URLSearchParams(window.location.hash.slice(1)).get('login_token'))
  const startupRequest = useRef(null)
  const [authError, setAuthError] = useState('')
  const [user, setUser] = useState(null)
  const [token, setToken] = useState(() => localStorage.getItem('hrtool_token'))
  const [loading, setLoading] = useState(true)

  useEffect(() => {
    if (startupToken !== null) {
      let active = true
      // Remove the credential before issuing any request; keep only the session JWT.
      const fragment = new URLSearchParams(window.location.hash.slice(1))
      fragment.delete('login_token')
      window.history.replaceState(window.history.state, '', `${window.location.pathname}${window.location.search}${fragment.size ? `#${fragment}` : ''}`)
      if (!startupRequest.current) {
        startupRequest.current = fetch('/api/auth/token-login', {
          method: 'POST',
          headers: { 'Content-Type': 'application/json' },
          body: JSON.stringify({ login_token: startupToken }),
        }).then(async res => {
          if (!res.ok) {
            const data = await res.json().catch(() => ({}))
            throw new Error(data.error || t('auth.token_login_failed'))
          }
          return res.json()
        })
      }
      startupRequest.current
        .then(data => {
          if (!active) return
          localStorage.setItem('hrtool_token', data.token)
          setToken(data.token)
          setUser(data.user)
          setAuthError('')
        })
        .catch(err => {
          if (!active) return
          localStorage.removeItem('hrtool_token')
          setToken(null)
          setUser(null)
          setAuthError(err.message || t('auth.token_login_failed'))
        })
        .finally(() => {
          if (!active) return
          setStartupToken(null)
          setLoading(false)
        })
      return () => { active = false }
    }
    if (token) {
      // Validate token by fetching current user
      fetch('/api/auth/me', {
        headers: { Authorization: `Bearer ${token}` }
      })
        .then(res => {
          if (!res.ok) throw new Error('Token invalid')
          return res.json()
        })
        .then(u => {
          setUser(u)
          // Load assigned job IDs for fachbereich
          if (u.role === 'fachbereich') {
            fetch('/api/auth/users', {
              headers: { Authorization: `Bearer ${token}` }
            })
              .then(r => r.ok ? r.json() : null)
              .then(d => {
                if (d?.data) {
                  const me = d.data.find(x => x.id === u.id)
                  if (me?.job_ids) setUser(prev => ({ ...prev, job_ids: me.job_ids }))
                }
              })
              .catch(() => {})
          }
        })
        .catch(() => {
          localStorage.removeItem('hrtool_token')
          setToken(null)
          setUser(null)
        })
        .finally(() => setLoading(false))
    } else {
      setLoading(false)
    }
  }, [token, startupToken])

  const login = async (username, password) => {
    const res = await fetch('/api/auth/login', {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify({ username, password }),
    })
    if (!res.ok) {
      const err = await res.json().catch(() => ({ error: 'Anmeldung fehlgeschlagen' }))
      throw new Error(err.error)
    }
    const data = await res.json()
    localStorage.setItem('hrtool_token', data.token)
    setToken(data.token)
    setUser(data.user)
    setAuthError('')
    return data.user
  }

  const logout = () => {
    localStorage.removeItem('hrtool_token')
    setToken(null)
    setUser(null)
  }

  return (
    <AuthContext.Provider value={{
      user,
      token,
      login,
      logout,
      loading,
      authError,
      isAdmin: user?.role === 'admin',
      isRecruiter: user?.role === 'recruiter',
      isRevisor: user?.role === 'revisor',
      isFachbereich: user?.role === 'fachbereich',
      assignedJobIds: user?.job_ids || [],
    }}>
      {children}
    </AuthContext.Provider>
  )
}

export function useAuth() {
  return useContext(AuthContext)
}
