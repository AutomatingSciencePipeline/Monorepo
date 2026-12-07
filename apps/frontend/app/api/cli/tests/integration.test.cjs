const assert = require('node:assert/strict');
const test = require('node:test');
const { loadSource, frontendRequire, fakeAgentAudit } = require('./helpers.cjs');

const { ObjectId } = frontendRequire('mongodb');
const USER_ID = '507f1f77bcf86cd799439011';
const EXPERIMENT_ID = '507f1f77bcf86cd799439012';
const FILE_ID = '507f1f77bcf86cd799439013';

function equal(actual, expected) {
  if (actual instanceof ObjectId || expected instanceof ObjectId) {
    return actual instanceof ObjectId && expected instanceof ObjectId && actual.equals(expected);
  }
  return actual != null && actual === expected;
}

function matches(document, query) {
  return Object.entries(query).every(([key, value]) => {
    if (key === '$and') return value.every((part) => matches(document, part));
    if (key === '$or') return value.some((part) => matches(document, part));
    if (value && typeof value === 'object' && '$in' in value) {
      if (value.$type === 'array' && !Array.isArray(document[key])) return false;
      return Array.isArray(document[key]) && document[key].some((item) => value.$in.some((expected) => equal(item, expected)));
    }
    return equal(document[key], value);
  });
}

function setup({ githubStatus = 200 } = {}) {
  const documents = { users: [], accounts: [] };
  const calls = { experiments: 0, submissions: [] };
  const clientPromise = Promise.resolve({
    db: () => ({
      collection: (name) => {
        if (name === 'fileBucket.files') {
          return { findOne: async (query) => matches({
            _id: new ObjectId(FILE_ID), 'metadata.userId': USER_ID,
          }, query) ? { _id: new ObjectId(FILE_ID) } : null };
        }
        if (name === 'experiments') {
          return {
            insertOne: async (document) => {
              calls.submissions.push(document);
              return { acknowledged: true, insertedId: new ObjectId(EXPERIMENT_ID) };
            },
            findOne: async (query) => {
              calls.experiments++;
              const experiment = {
                _id: new ObjectId(EXPERIMENT_ID), creator: USER_ID, sharedUsers: [],
                status: 'RUNNING', passes: 2, fails: 1, totalExperimentRuns: 8,
              };
              return matches(experiment, query) ? experiment : null;
            },
          };
        }
        return {
          findOne: async (query) => documents[name].find((document) => matches(document, query)) ?? null,
          insertOne: async (document) => {
            const insertedId = document._id ?? new ObjectId(USER_ID);
            documents[name].push({ ...document, _id: insertedId });
            return { acknowledged: true, insertedId };
          },
        };
      },
    }),
  });
  const mongodb = {
    __esModule: true, default: clientPromise,
    DB_NAME: 'test-db', COLLECTION_EXPERIMENTS: 'experiments',
  };
  const auth = loadSource('tokenAuth.ts', { './lib/mongodb': mongodb }, {
    fetch: async () => Response.json(githubStatus === 200
      ? { id: 123, login: 'new-user', email: 'new@example.test', avatar_url: '' }
      : { message: 'Bad credentials' }, { status: githubStatus }),
  });
  function route(name) {
    return loadSource(`app/api/cli/${name}/route.ts`, {
      '../../../../tokenAuth': auth,
      '../../../../lib/mongodb': mongodb,
      // These requests carry no agent marker, so the audit log is never used.
      '../../../../lib/agentAudit': fakeAgentAudit({ auditError: true }).module,
    }).POST;
  }
  return { route, calls, documents };
}

function statusRequest() {
  return new Request('http://localhost/api/cli/status', {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ token: 'synthetic-token', eid: EXPERIMENT_ID }),
  });
}

function submitRequest() {
  const form = new FormData();
  form.set('userToken', 'synthetic-token');
  form.set('file', new Blob(['name: New experiment\n']), 'experiment.yaml');
  form.set('execFileID', FILE_ID);
  return new Request('http://localhost/api/cli/submitExp', { method: 'POST', body: form });
}

test('real authentication and status preserve the new user identity on the first and second request', async () => {
  const { route, documents, calls } = setup();
  const post = route('status');
  for (let attempt = 0; attempt < 2; attempt++) {
    const response = await post(statusRequest());
    assert.equal(response.status, 200);
    assert.deepEqual(await response.json(), {
      success: true, status: 'RUNNING', current_permutation: 3, total_permutations: 8,
    });
  }
  assert.equal(documents.users.length, 1);
  assert.equal(documents.accounts.length, 1);
  assert.equal(calls.experiments, 2);
});

test('real first-time login preserves the identity in subsequent experiment submission', async () => {
  const { route, calls } = setup();
  const login = new Request('http://localhost/api/cli/tokenAuth', {
    method: 'POST', headers: { 'content-type': 'application/json' },
    body: JSON.stringify({ token: 'synthetic-token' }),
  });
  assert.equal((await route('tokenAuth')(login)).status, 200);
  const response = await route('submitExp')(submitRequest());
  assert.equal(response.status, 200);
  assert.deepEqual(await response.json(), { success: true, expId: EXPERIMENT_ID });
  assert.equal(calls.submissions.length, 1);
  assert.equal(calls.submissions[0].creator, USER_ID);
  assert.equal(calls.submissions[0].creatorEmail, 'new@example.test');
  assert.equal(calls.submissions[0].creatorRole, 'user');
  assert.equal(calls.submissions[0].file, FILE_ID);
});

test('an unregistered token cannot create accounts during a rejected experiment submission', async () => {
  const { route, documents, calls } = setup();
  const response = await route('submitExp')(submitRequest());
  assert.equal(response.status, 401);
  assert.equal(documents.users.length, 0);
  assert.equal(documents.accounts.length, 0);
  assert.equal(calls.submissions.length, 0);
});

test('real invalid-token authentication stops both status queries and submissions', async () => {
  const { route, documents, calls } = setup({ githubStatus: 401 });
  assert.equal((await route('status')(statusRequest())).status, 401);
  assert.equal((await route('submitExp')(submitRequest())).status, 401);
  assert.equal(calls.experiments, 0);
  assert.equal(calls.submissions.length, 0);
  assert.equal(documents.users.length, 0);
  assert.equal(documents.accounts.length, 0);
});
