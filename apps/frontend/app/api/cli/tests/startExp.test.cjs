// Agent audit (S-8) for the experiment start route. The route lives under app/api/experiments, but an
// agent reaches it through the MCP facade with a CLI token, so it follows the CLI routes' audit rules.
const test = require('node:test');
const assert = require('node:assert/strict');
const { loadSource, frontendRequire, fakeAgentAudit } = require('./helpers.cjs');

const mongodb = frontendRequire('mongodb');
const OWNER = '507f1f77bcf86cd799439011';
const EID = '507f1f77bcf86cd799439014';
const AGENT = 'glados-mcp';
const AUDIT_REQUEST = {
  user_id: OWNER, action_type: 'start_experiment', agent_id: AGENT,
  mode: 'manual', approved_by: 'user', session_id: null, template_experiment_id: null,
};
const SERVER_AUTH_FAILURE = { authStatus: 500, authBody: { error: 'Authentication failed' } };
const AUDIT_DOWN = { healthy: false, reason: 'no primary' };

function harness(options = {}) {
  const calls = { auth: [], session: 0, queries: [], backend: [] };
  const audit = fakeAgentAudit({ auditError: options.auditError, health: options.health });
  calls.audits = audit.audits;
  const experiments = options.experiments ?? [{ _id: new mongodb.ObjectId(EID), creator: OWNER }];
  const client = {
    db: () => ({
      collection: () => ({
        findOne: async (query) => {
          calls.queries.push(query);
          return experiments.find((doc) => doc._id.equals(query._id) && doc.creator === query.creator) ?? null;
        },
      }),
    }),
  };
  const route = loadSource('app/api/experiments/start/[expIdToStart]/route.tsx', {
    '../../../../../auth': {
      auth: async () => { calls.session += 1; return options.session ?? null; },
    },
    '../../../../../lib/backendAuth': { backendAuthHeaders: async () => ({}) },
    '../../../../../lib/mongodb': {
      __esModule: true, default: Promise.resolve(client),
      DB_NAME: 'test-db', COLLECTION_EXPERIMENTS: 'experiments',
    },
    '../../../../../lib/agentAudit': audit.module,
    '../../../../../tokenAuth': {
      tokenBasedAuth: async (token) => {
        calls.auth.push(token);
        return Response.json(options.authBody ?? { _id: OWNER, email: 'owner@example.test' }, { status: options.authStatus ?? 200 });
      },
    },
  }, {
    console: { ...console, warn: () => {} },
    process: { env: {} },
    fetch: async (url, init) => {
      calls.backend.push({ url, body: JSON.parse(init.body) });
      return new Response('{}', { status: options.backendStatus ?? 200 });
    },
  });
  const post = (body) => route.POST(
    new Request(`http://localhost/api/experiments/start/${EID}`, {
      method: 'POST', headers: { 'content-type': 'application/json' }, body: JSON.stringify(body),
    }),
    { params: Promise.resolve({ expIdToStart: EID }) },
  );
  return { post, calls };
}

test('start: an unmarked CLI start is not audited', async () => {
  const { post, calls } = harness();
  assert.equal((await post({ token: 'valid-token' })).status, 200);
  assert.equal(calls.backend.length, 1);
  assert.deepEqual(calls.audits, []);
});

test('start: a web UI start is not audited', async () => {
  const { post, calls } = harness({ session: { user: { id: OWNER } } });
  assert.equal((await post({})).status, 200);
  assert.equal(calls.session, 1);
  assert.deepEqual(calls.audits, []);
});

test('start: a marked start is audited before the experiment is started', async () => {
  const { post, calls } = harness();
  assert.equal((await post({ token: 'valid-token', agent: AGENT })).status, 200);
  assert.equal(calls.backend.length, 1);
  assert.equal(calls.backend[0].body.experiment.id, EID);
  assert.deepEqual(calls.audits, [{ request: AUDIT_REQUEST, outcome: 'success' }]);
});

test('start: audit unavailable returns 503 degraded and starts nothing', async () => {
  const { post, calls } = harness({ auditError: true });
  const response = await post({ token: 'valid-token', agent: AGENT });
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), { success: false, error: 'degraded' });
  assert.equal(calls.queries.length, 0, 'a refused start must not look up the experiment either');
  assert.equal(calls.backend.length, 0);
});

test('start: a marked start of an unknown experiment is audited as a failure', async () => {
  const { post, calls } = harness({ experiments: [] });
  assert.equal((await post({ token: 'valid-token', agent: AGENT })).status, 404);
  assert.equal(calls.audits[0].outcome, 'failure');
  assert.equal(calls.backend.length, 0);
});

test('start: a marked start the backend rejects is audited as a failure', async () => {
  const { post, calls } = harness({ backendStatus: 502 });
  assert.equal((await post({ token: 'valid-token', agent: AGENT })).status, 500);
  assert.equal(calls.audits[0].outcome, 'failure');
});

for (const [label, body] of [
  ['an unknown agent marker', { token: 'valid-token', agent: 'other-agent' }],
  ['an empty agent marker', { token: 'valid-token', agent: '' }],
  ['an agent marker without a CLI token', { agent: AGENT }],
]) {
  test(`start: ${label} returns 400 before authentication`, async () => {
    const { post, calls } = harness({ session: { user: { id: OWNER } } });
    assert.equal((await post(body)).status, 400);
    assert.equal(calls.auth.length, 0);
    assert.equal(calls.session, 0);
    assert.deepEqual(calls.audits, []);
    assert.equal(calls.backend.length, 0);
  });
}

test('start: a marked start whose authentication fails in an outage returns 503 degraded', async () => {
  const { post, calls } = harness({ ...SERVER_AUTH_FAILURE, health: AUDIT_DOWN });
  const response = await post({ token: 'valid-token', agent: AGENT });
  assert.equal(response.status, 503);
  assert.deepEqual(await response.json(), { success: false, error: 'degraded' });
  assert.deepEqual(calls.audits, [{ health: true }]);
  assert.equal(calls.queries.length, 0);
});

test('start: an unmarked start whose authentication fails in an outage keeps 401', async () => {
  const { post, calls } = harness({ ...SERVER_AUTH_FAILURE, health: AUDIT_DOWN });
  assert.equal((await post({ token: 'valid-token' })).status, 401);
  assert.deepEqual(calls.audits, []);
});
