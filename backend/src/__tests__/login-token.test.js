const express = require('express');
const request = require('supertest');
const crypto = require('crypto');
const jwt = require('jsonwebtoken');
const db = require('../database');
const authRouter = require('../routes/auth');
const authMiddleware = require('../middleware/auth');
const { JWT_SECRET } = require('../routes/auth');

const app = express();
app.use(express.json());
app.use(authMiddleware);
app.use('/api/auth', authRouter);
const adminToken = jwt.sign({ id: -1, username: 'test-admin', role: 'admin' }, JWT_SECRET);
const recruiterToken = jwt.sign({ id: -2, username: 'test-recruiter', role: 'recruiter' }, JWT_SECRET);
const marker = `login-token-${crypto.randomBytes(6).toString('hex')}`;
const userIds = [];
let sequence = 0;

async function createUser(withToken = true) {
  const res = await request(app).post('/api/auth/users')
    .auth(adminToken, { type: 'bearer' })
    .send({
      username: `${marker}-${++sequence}`,
      display_name: 'Token Test',
      password: 'Test-Password123!',
      role: 'fachbereich',
      create_login_token: withToken,
    });
  expect(res.status).toBe(201);
  userIds.push(res.body.id);
  return res.body;
}

const exchange = login_token => request(app).post('/api/auth/token-login').send({ login_token });
const me = token => request(app).get('/api/auth/me').auth(token, { type: 'bearer' });

afterAll(() => {
  for (const id of userIds) {
    db.prepare("DELETE FROM audit_log WHERE entity_type = 'User' AND entity_id = ?").run(id);
    db.prepare('DELETE FROM users WHERE id = ?').run(id);
  }
});

test('optional permanent token is hashed, returned once, and exchanges for a normal session with the correct role', async () => {
  const user = await createUser();
  expect(user.login_token).toMatch(/^hrtool_[a-f0-9]{64}$/);
  const stored = db.prepare('SELECT login_token_hash FROM users WHERE id = ?').get(user.id);
  expect(stored.login_token_hash).toBe(crypto.createHash('sha256').update(user.login_token).digest('hex'));
  const result = await exchange(user.login_token);
  expect(result.status).toBe(200);
  expect(result.headers['cache-control']).toBe('no-store');
  expect(result.body.user).toMatchObject({ id: user.id, role: 'fachbereich' });
  expect((await me(result.body.token)).status).toBe(200);
  const decoded = jwt.verify(result.body.token, JWT_SECRET);
  expect(decoded.exp - decoded.iat).toBe(7 * 86400);

  const list = await request(app).get('/api/auth/users').auth(adminToken, { type: 'bearer' });
  expect(list.body.data.find(u => u.id === user.id)).toMatchObject({ has_login_token: true });
  expect(JSON.stringify(list.body)).not.toContain(user.login_token);
  expect(JSON.stringify(list.body)).not.toContain(stored.login_token_hash);
  const audit = db.prepare('SELECT * FROM audit_log WHERE entity_id = ?').all(user.id);
  expect(JSON.stringify(audit)).not.toContain(user.login_token);
  expect(JSON.stringify(audit)).not.toContain(stored.login_token_hash);
});

test('password-only creation and password login remain available', async () => {
  const user = await createUser(false);
  expect(user.has_login_token).toBe(false);
  expect(user.login_token).toBeUndefined();
  const result = await request(app).post('/api/auth/login')
    .send({ username: user.username, password: 'Test-Password123!' });
  expect(result.status).toBe(200);
  expect(jwt.verify(result.body.token, JWT_SECRET).login_token_hash).toBeUndefined();
  expect((await me(result.body.token)).status).toBe(200);
});

test('replacement and revocation immediately invalidate old links and their sessions, but not password sessions', async () => {
  const user = await createUser();
  const first = await exchange(user.login_token);
  const passwordSession = await request(app).post('/api/auth/login')
    .send({ username: user.username, password: 'Test-Password123!' });
  const replacement = await request(app).post(`/api/auth/users/${user.id}/login-token`)
    .auth(adminToken, { type: 'bearer' });
  expect(replacement.status).toBe(200);
  expect(replacement.body.login_token).not.toBe(user.login_token);
  expect((await exchange(user.login_token)).status).toBe(401);
  expect((await me(first.body.token)).status).toBe(401);
  const second = await exchange(replacement.body.login_token);
  expect(second.status).toBe(200);
  const revoked = await request(app).delete(`/api/auth/users/${user.id}/login-token`)
    .auth(adminToken, { type: 'bearer' });
  expect(revoked.status).toBe(200);
  expect((await exchange(replacement.body.login_token)).status).toBe(401);
  expect((await me(second.body.token)).status).toBe(401);
  expect((await me(passwordSession.body.token)).status).toBe(200);
});

test('tokens persist without an expiry and sessions respect current roles and deletion', async () => {
  const user = await createUser();
  const future = jest.spyOn(Date, 'now').mockReturnValue(Date.now() + 10 * 365 * 86400000);
  let session;
  try {
    session = await exchange(user.login_token);
    expect(session.status).toBe(200);
  } finally {
    future.mockRestore();
  }
  db.prepare("UPDATE users SET role = 'revisor' WHERE id = ?").run(user.id);
  expect((await me(session.body.token)).body.role).toBe('revisor');
  const deleted = await request(app).delete(`/api/auth/users/${user.id}`).auth(adminToken, { type: 'bearer' });
  expect(deleted.status).toBe(200);
  expect((await me(session.body.token)).status).toBe(401);
  expect((await exchange(user.login_token)).status).toBe(401);
});

test('only admins can manage login tokens, including for existing password-only users', async () => {
  const user = await createUser(false);
  for (const method of ['post', 'delete']) {
    const url = `/api/auth/users/${user.id}/login-token`;
    expect((await request(app)[method](url)).status).toBe(401);
    expect((await request(app)[method](url).auth(recruiterToken, { type: 'bearer' })).status).toBe(403);
    expect((await request(app)[method]('/api/auth/users/-99999/login-token').auth(adminToken, { type: 'bearer' })).status).toBe(404);
  }
  const created = await request(app).post(`/api/auth/users/${user.id}/login-token`)
    .auth(adminToken, { type: 'bearer' });
  expect(created.status).toBe(200);
  expect((await exchange(created.body.login_token)).status).toBe(200);
});

test('invalid inputs fail without exposing token details, and raw tokens cannot authenticate API calls', async () => {
  for (const value of [undefined, null, {}, [], '', 'wrong', `hrtool_${'0'.repeat(64)}`]) {
    const result = await exchange(value);
    expect(result.status).toBe(401);
    expect(result.body.error).toBe('Login-Token ungültig oder widerrufen');
  }
  const user = await createUser();
  expect((await me(user.login_token)).status).toBe(401);
  expect((await request(app).get(`/api/auth/me?token=${user.login_token}`)).status).toBe(401);
});
