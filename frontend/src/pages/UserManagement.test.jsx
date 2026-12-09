import { render, screen, fireEvent, waitFor } from '@testing-library/react'
import { vi } from 'vitest'
import UserManagement from './UserManagement'
import { authApi, jobsApi } from '../api'
import { useConfirm } from '../components/ConfirmDialog'

vi.mock('../AuthContext', () => ({
  useAuth: () => ({ user: { id: 1 }, isAdmin: true }),
}))
vi.mock('../api', () => ({
  authApi: { getUsers: vi.fn(), createUser: vi.fn(), createLoginToken: vi.fn(), revokeLoginToken: vi.fn() },
  jobsApi: { getAll: vi.fn() },
}))
vi.mock('../components/Toast', () => ({ useToast: () => ({ success: vi.fn() }) }))
vi.mock('../components/ConfirmDialog', () => ({ useConfirm: vi.fn() }))
vi.mock('../hooks/useRevealOnOpen', () => ({ default: () => ({ current: null }) }))

const user = { id: 2, username: 'anna', display_name: 'Anna', role: 'recruiter', has_login_token: false }
const confirm = vi.fn()

beforeEach(() => {
  vi.clearAllMocks()
  authApi.getUsers.mockResolvedValue({ data: [user] })
  jobsApi.getAll.mockResolvedValue({ data: [] })
  useConfirm.mockReturnValue(confirm)
  confirm.mockResolvedValue(true)
})

test('optional token creation shows the one-time link and sends the selected flag', async () => {
  authApi.createUser.mockResolvedValue({ ...user, login_token: 'new-secret' })
  render(<UserManagement />)
  fireEvent.click(await screen.findByRole('button', { name: /Neuer Benutzer/ }))
  fireEvent.change(screen.getByLabelText('Benutzername'), { target: { value: 'anna' } })
  fireEvent.change(screen.getByLabelText('Passwort'), { target: { value: 'Strong-Password123!' } })
  fireEvent.change(screen.getByLabelText('Anzeigename'), { target: { value: 'Anna' } })
  fireEvent.click(screen.getByLabelText(/Unbefristeten Login-Link erstellen/))
  fireEvent.click(screen.getByRole('button', { name: 'Erstellen' }))
  expect(await screen.findByLabelText('Persönlicher Login-Link')).toHaveValue(`${window.location.origin}/login#login_token=new-secret`)
  expect(authApi.createUser).toHaveBeenCalledWith(expect.objectContaining({ create_login_token: true }))
  fireEvent.click(screen.getByRole('button', { name: 'Schließen' }))
  expect(screen.queryByLabelText('Persönlicher Login-Link')).not.toBeInTheDocument()
});

test('existing user token is replaced or revoked only after confirmation', async () => {
  authApi.getUsers.mockResolvedValue({ data: [{ ...user, has_login_token: true }] })
  authApi.createLoginToken.mockResolvedValue({ login_token: 'replacement' })
  authApi.revokeLoginToken.mockResolvedValue({ has_login_token: false })
  render(<UserManagement />)
  const replace = await screen.findByRole('button', { name: 'Login-Token ersetzen (anna)' })
  confirm.mockResolvedValueOnce(false)
  fireEvent.click(replace)
  await waitFor(() => expect(confirm).toHaveBeenCalledTimes(1))
  expect(authApi.createLoginToken).not.toHaveBeenCalled()
  fireEvent.click(replace)
  expect(await screen.findByLabelText('Persönlicher Login-Link')).toHaveValue(`${window.location.origin}/login#login_token=replacement`)
  await waitFor(() => expect(replace).not.toBeDisabled())
  fireEvent.click(screen.getByRole('button', { name: 'Login-Token widerrufen (anna)' }))
  await waitFor(() => expect(authApi.revokeLoginToken).toHaveBeenCalledWith(2))
  await waitFor(() => expect(screen.queryByLabelText('Persönlicher Login-Link')).not.toBeInTheDocument())
});
