import { StrictMode } from 'react'
import { render, screen, waitFor, cleanup, fireEvent } from '@testing-library/react'
import { vi } from 'vitest'
import { AuthProvider, useAuth } from './AuthContext'
import Login from './pages/Login'

const user = { id: 8, username: 'recruiter', display_name: 'Recruiter', role: 'recruiter' }

function Session() {
  const { user, loading, token, logout } = useAuth()
  if (loading) return <p>Loading</p>
  return user
    ? <><p>{user.display_name}:{token}</p><button onClick={logout}>Logout</button></>
    : <Login />
}

beforeEach(() => {
  localStorage.clear()
  window.history.replaceState({}, '', '/login')
})

afterEach(() => {
  cleanup()
  vi.unstubAllGlobals()
})

test('startup link overrides a saved session, removes the secret and exchanges it only once in StrictMode', async () => {
  window.history.replaceState({}, '', '/login#login_token=permanent-secret')
  localStorage.setItem('hrtool_token', 'previous-user-session')
  const fetchMock = vi.fn(async (url, options) => {
    expect(window.location.hash).toBe('')
    if (url === '/api/auth/token-login') {
      expect(JSON.parse(options.body)).toEqual({ login_token: 'permanent-secret' })
      return { ok: true, json: async () => ({ token: 'new-session', user }) }
    }
    expect(options.headers.Authorization).toBe('Bearer new-session')
    return { ok: true, json: async () => user }
  })
  vi.stubGlobal('fetch', fetchMock)
  render(<StrictMode><AuthProvider><Session /></AuthProvider></StrictMode>)
  expect(await screen.findByText('Recruiter:new-session')).toBeInTheDocument()
  expect(fetchMock.mock.calls.filter(([url]) => url === '/api/auth/token-login')).toHaveLength(1)
  expect(localStorage.getItem('hrtool_token')).toBe('new-session')
  expect(JSON.stringify(localStorage)).not.toContain('permanent-secret')
  fireEvent.click(screen.getByText('Logout'))
  await screen.findByLabelText('Benutzername')
  expect(localStorage.getItem('hrtool_token')).toBeNull()
});

test('invalid link removes a previous session, cleans the URL and shows a login error with password fallback', async () => {
  window.history.replaceState({}, '', '/login?next=home#login_token=revoked&section=help')
  localStorage.setItem('hrtool_token', 'previous-user-session')
  vi.stubGlobal('fetch', vi.fn().mockResolvedValue({
    ok: false, json: async () => ({ error: 'Login-Token ungültig oder widerrufen' }),
  }))
  render(<AuthProvider><Session /></AuthProvider>)
  expect(await screen.findByText('Login-Token ungültig oder widerrufen')).toBeInTheDocument()
  expect(screen.getByLabelText('Benutzername')).toBeInTheDocument()
  expect(localStorage.getItem('hrtool_token')).toBeNull()
  expect(window.location.search).toBe('?next=home')
  expect(window.location.hash).toBe('#section=help')
});

test('network failure is visible and an empty token is not ignored', async () => {
  window.history.replaceState({}, '', '/login#login_token=')
  vi.stubGlobal('fetch', vi.fn().mockRejectedValue(new Error('Network unavailable')))
  render(<AuthProvider><Session /></AuthProvider>)
  expect(await screen.findByText('Network unavailable')).toBeInTheDocument()
  expect(window.location.hash).toBe('')
});

test('normal saved-session login does not perform a token exchange', async () => {
  localStorage.setItem('hrtool_token', 'saved-session')
  const fetchMock = vi.fn().mockResolvedValue({ ok: true, json: async () => user })
  vi.stubGlobal('fetch', fetchMock)
  render(<AuthProvider><Session /></AuthProvider>)
  expect(await screen.findByText('Recruiter:saved-session')).toBeInTheDocument()
  await waitFor(() => expect(fetchMock).toHaveBeenCalledTimes(1))
  expect(fetchMock).toHaveBeenCalledWith('/api/auth/me', { headers: { Authorization: 'Bearer saved-session' } })
});
