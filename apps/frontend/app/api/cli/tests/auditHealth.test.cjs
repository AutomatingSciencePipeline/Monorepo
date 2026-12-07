const test = require('node:test');
const assert = require('node:assert/strict');
const { loadSource, fakeAgentAudit } = require('./helpers.cjs');

const OWNER = '507f1f77bcf86cd799439011';
const TOKEN = 'secret-token-value';

// Loads the real route with authentication and the audit log mocked. The health check itself
// (a durable heartbeat write) is covered by tests/agentAudit.test.mjs.
function harness(options = {}) {
  const calls = { auth: [], errors: [] };
  const audit = fakeAgentAudit({ health: options.health });
  const route = loadSource('app/api/cli/auditHealth/route.ts', {
    '../../../../tokenAuth': {
      tokenBasedAuth: async (token, registerUser) => {
        calls.auth.push({ token, registerUser });
        if (options.authStatus) return Response.json({ response: 'Missing User' }, { status: options.authStatus });
        return Response.json({ _id: OWNER, email: 'owner@example.test', role: 'user' });
      },
    },
    '../../../../lib/agentAudit': audit.module,
  }, { console: { ...console, error: (...args) => calls.errors.push(args) } });
  return { post: route.POST, calls, audits: audit.audits };
}

function jsonRequest(body) {
  return new Request('http://localhost/api/cli/auditHealth', {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: typeof body === 'string' ? body : JSON.stringify(body),
  });
}

test('auditHealth: a writable audit log returns 200 healthy', async () => {
  const { post, audits } = harness();
  const response = await post(jsonRequest({ token: TOKEN }));
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { success: true, healthy: true });
  assert.equal(audits.length, 1);
});

test('auditHealth: an unwritable audit log returns 503 unhealthy without the reason', async () => {
  const { post, calls } = harness({ health: { healthy: false, reason: `replication timed out for ${TOKEN}` } });
  const response = await post(jsonRequest({ token: TOKEN }));
  assert.equal(response.status, 503);
  const text = await response.text();
  assert.deepEqual(JSON.parse(text), { success: true, healthy: false });
  assert.doesNotMatch(text, /replication|secret-token/);
  assert.equal(calls.errors.length, 1, 'the reason belongs in the server log');
});

test('auditHealth: the agent marker is accepted and ignored, since the check changes no user data', async () => {
  const { post } = harness();
  assert.equal((await post(jsonRequest({ token: TOKEN, agent: 'glados-mcp' }))).status, 200);
});

test('auditHealth: authentication never registers a new account', async () => {
  const { post, calls } = harness();
  await post(jsonRequest({ token: TOKEN }));
  assert.deepEqual(calls.auth, [{ token: TOKEN, registerUser: false }]);
});

test('auditHealth: failed authentication returns 401 auth_error before the check runs', async () => {
  const { post, audits } = harness({ authStatus: 401 });
  const response = await post(jsonRequest({ token: TOKEN }));
  assert.equal(response.status, 401);
  const text = await response.text();
  assert.equal(JSON.parse(text).error, 'auth_error');
  assert.doesNotMatch(text, /secret-token/);
  assert.deepEqual(audits, []);
});

for (const [label, body] of [
  ['malformed JSON', '{not json'],
  ['a JSON array', '[]'],
  ['a missing token', {}],
  ['an empty token', { token: '  ' }],
  ['an object token', { token: { $ne: null } }],
]) {
  test(`auditHealth: ${label} returns 400 before authentication`, async () => {
    const { post, calls, audits } = harness();
    assert.equal((await post(jsonRequest(body))).status, 400);
    assert.deepEqual(calls.auth, []);
    assert.deepEqual(audits, []);
  });
}
