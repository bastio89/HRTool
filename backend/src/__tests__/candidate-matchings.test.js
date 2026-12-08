/**
 * Matching-Ergebnisse auf der Bewerberseite: GET /api/candidates/:id/matchings
 * liefert je Stelle das letzte Skill- und KI-Ergebnis aus
 * matching_pair_results. Laeuft gegen DATABASE_URL wie in CI.
 */
const express = require('express');
const request = require('supertest');

const db = require('../database');
const candidatesRouter = require('../routes/candidates');
const { ensureMatchingPairSchema } = require('../matchingPairs');

const marker = `cand-matchings-${Date.now()}`;
let userId;
let candidateId;
let otherCandidateId;
const jobs = {};

function app(role = 'admin') {
  const instance = express();
  instance.use(express.json());
  instance.use((req, res, next) => {
    req.user = { id: userId, username: role, role };
    next();
  });
  instance.use('/api/candidates', candidatesRouter);
  return instance;
}

beforeAll(() => {
  ensureMatchingPairSchema(db);
  userId = db.prepare(`
    INSERT INTO users (username, password_hash, display_name, role)
    VALUES (?, 'test-only', 'Matching Test', 'fachbereich')
  `).run(marker).lastInsertRowid;
  candidateId = db.prepare('INSERT INTO candidates (name) VALUES (?)').run(`Sercan Test ${marker}`).lastInsertRowid;
  otherCandidateId = db.prepare('INSERT INTO candidates (name) VALUES (?)').run(`Ohne Matching ${marker}`).lastInsertRowid;
  const job = (title) => db.prepare("INSERT INTO jobs (title, company, location, status) VALUES (?, 'Bank AG', 'Lenzburg', 'Aktiv')")
    .run(`${title} ${marker}`).lastInsertRowid;
  jobs.analyst = job('Business Analyst');
  jobs.lead = job('Projektleitung');
  jobs.hidden = job('Fremde Stelle');

  const pair = db.prepare(`
    INSERT INTO matching_pair_results
      (method, candidate_id, job_id, score, hard_skill_score, soft_skill_score, qualified, summary, strengths, weaknesses, model, matched_at)
    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?) RETURNING id
  `);
  pair.run('vector', candidateId, jobs.analyst, 13, 16, 0, false, 'Deckt 2/13 Skills ab.', null, null, 'skill-model', '2026-12-08T19:36:31Z');
  pair.run('ai', candidateId, jobs.analyst, 64, null, null, null, 'Passung mittel bis gut.', JSON.stringify(['Bankpraxis']), JSON.stringify(['Kein IREB']), 'ki-model', '2026-12-08T19:40:00Z');
  pair.run('vector', candidateId, jobs.lead, 87.5, null, null, true, null, null, null, 'skill-model', '2026-12-01T10:00:00Z');
  pair.run('vector', candidateId, jobs.hidden, 50, null, null, null, null, null, null, 'skill-model', '2026-12-09T10:00:00Z');
  db.prepare('INSERT INTO user_job_access (user_id, job_id) VALUES (?, ?)').run(userId, jobs.analyst);
  db.prepare('INSERT INTO user_job_access (user_id, job_id) VALUES (?, ?)').run(userId, jobs.lead);
});

afterAll(() => {
  const jobIds = Object.values(jobs);
  db.prepare(`DELETE FROM matching_pair_results WHERE candidate_id IN (?, ?)`).run(candidateId, otherCandidateId);
  db.prepare('DELETE FROM user_job_access WHERE user_id = ?').run(userId);
  db.prepare(`DELETE FROM jobs WHERE id IN (${jobIds.map(() => '?').join(',')})`).run(...jobIds);
  db.prepare('DELETE FROM candidates WHERE id IN (?, ?)').run(candidateId, otherCandidateId);
  db.prepare('DELETE FROM users WHERE id = ?').run(userId);
});

test('lists skill and AI results per job, newest first, missing results as null', async () => {
  const res = await request(app()).get(`/api/candidates/${candidateId}/matchings`);
  expect(res.status).toBe(200);
  expect(res.body.data.map(entry => entry.jobId)).toEqual([jobs.hidden, jobs.analyst, jobs.lead]);

  const analyst = res.body.data.find(entry => entry.jobId === jobs.analyst);
  expect(analyst).toMatchObject({
    jobTitle: `Business Analyst ${marker}`, jobCompany: 'Bank AG', jobLocation: 'Lenzburg', jobStatus: 'Aktiv',
    skill: { score: 13, hardSkillScore: 16, softSkillScore: 0, qualified: false, summary: 'Deckt 2/13 Skills ab.' },
    ai: { score: 64, summary: 'Passung mittel bis gut.', strengths: ['Bankpraxis'], weaknesses: ['Kein IREB'], model: 'ki-model' },
  });
  expect(new Date(analyst.ai.matchedAt).toISOString()).toBe('2026-12-08T19:40:00.000Z');

  const lead = res.body.data.find(entry => entry.jobId === jobs.lead);
  expect(lead.skill).toMatchObject({ score: 87.5, qualified: true, hardSkillScore: null });
  expect(lead.ai).toBeNull();
});

test('department users only see results for jobs assigned to them', async () => {
  const res = await request(app('fachbereich')).get(`/api/candidates/${candidateId}/matchings`);
  expect(res.status).toBe(200);
  expect(res.body.data.map(entry => entry.jobId)).toEqual([jobs.analyst, jobs.lead]);
});

test('returns an empty list for a candidate without matchings and 404/400 for unknown or invalid ids', async () => {
  expect((await request(app()).get(`/api/candidates/${otherCandidateId}/matchings`)).body).toEqual({ data: [] });
  expect((await request(app()).get('/api/candidates/999999999/matchings')).status).toBe(404);
  expect((await request(app()).get('/api/candidates/abc/matchings')).status).toBe(400);
});
