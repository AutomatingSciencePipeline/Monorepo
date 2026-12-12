import assert from "node:assert/strict";
import { readdirSync, readFileSync, statSync } from "node:fs";
import { join } from "node:path";
import { test } from "node:test";
import { fileURLToPath } from "node:url";
import {
  AGENT_AUDIT_COLLECTION,
  AGENT_AUDIT_HEARTBEAT_COLLECTION,
  AuditUnavailableError,
  checkAuditHealth,
  DEGRADED_MODE_ACTION,
  manualAgentAuditRequest,
  withAudit,
  writeAuditRecord,
} from "../lib/agentAuditCore.mjs";

// Minimal stand-in for the parts of mongodb's Db that agentAuditCore uses. No database needed.
function fakeDb(opts = {}) {
  const events = [];
  const inserted = [];
  const heartbeats = [];
  const collections = new Map();
  if (opts.existsUncapped) collections.set(AGENT_AUDIT_COLLECTION, { capped: false });
  let insertCount = 0;

  const auditCollection = {
    async insertOne(doc, options) {
      insertCount++;
      events.push(doc.action_type === DEGRADED_MODE_ACTION ? "insert:degraded_mode" : `insert:${doc.action_result}`);
      if (opts.insertError || opts.failOnInsertNumber === insertCount) {
        throw opts.insertError ?? new Error("insert failed");
      }
      inserted.push({ doc: structuredClone(doc), options });
      return { acknowledged: opts.acknowledged ?? true, insertedId: "id" };
    },
  };
  const heartbeatCollection = {
    async insertOne(_doc, options) {
      if (opts.heartbeatError) throw opts.heartbeatError;
      heartbeats.push({ options });
      return { acknowledged: true, insertedId: "id" };
    },
  };

  const db = {
    async createCollection(name, options) {
      if (collections.has(name)) {
        throw Object.assign(new Error("exists"), { code: 48, codeName: "NamespaceExists" });
      }
      collections.set(name, options);
    },
    listCollections(filter) {
      const options = collections.get(filter.name);
      return { toArray: async () => (options ? [{ name: filter.name, options }] : []) };
    },
    collection(name) {
      if (name === AGENT_AUDIT_COLLECTION) return auditCollection;
      if (name === AGENT_AUDIT_HEARTBEAT_COLLECTION) return heartbeatCollection;
      throw new Error(`unexpected collection ${name}`);
    },
  };
  // A fresh object per test also gives a fresh ensureAuditCollection cache entry.
  const deps = { getDb: async () => db };
  // `opts` is returned so a test can change the failure mode between calls, e.g. to simulate recovery.
  return { deps, opts, events, inserted, heartbeats, getCollectionOptions: (name = AGENT_AUDIT_COLLECTION) => collections.get(name) };
}

const DURABLE = { writeConcern: { w: "majority", j: true, wtimeoutMS: 5000 } };
const request = { ...manualAgentAuditRequest("user-1", "experiment_start", "chell-v1") };
const unreachable = { getDb: async () => { throw new Error("no connection"); } };

test("audit insert failure refuses the action", async () => {
  const { deps, events } = fakeDb({ insertError: new Error("mongo down") });
  let ran = false;
  await assert.rejects(
    withAudit(request, () => { ran = true; }, deps),
    (error) => error instanceof AuditUnavailableError && error.cause.message === "mongo down",
  );
  assert.equal(ran, false);
  assert.deepEqual(events, ["insert:pending"]);
});

test("unacknowledged audit insert refuses the action", async () => {
  const { deps } = fakeDb({ acknowledged: false });
  let ran = false;
  await assert.rejects(withAudit(request, () => { ran = true; }, deps), AuditUnavailableError);
  assert.equal(ran, false);
});

test("failure to get the database refuses the action", async () => {
  let ran = false;
  await assert.rejects(withAudit(request, () => { ran = true; }, unreachable), AuditUnavailableError);
  assert.equal(ran, false);
});

test("a pre-existing non-capped agent_audit collection refuses the action", async () => {
  const { deps } = fakeDb({ existsUncapped: true });
  let ran = false;
  await assert.rejects(withAudit(request, () => { ran = true; }, deps), AuditUnavailableError);
  assert.equal(ran, false);
});

test("invalid record fields refuse the action", async () => {
  const { deps, events } = fakeDb();
  let ran = false;
  await assert.rejects(withAudit({ ...request, user_id: "" }, () => { ran = true; }, deps), AuditUnavailableError);
  assert.equal(ran, false);
  assert.deepEqual(events, []);
});

test("successful insert runs the action after the record is written, with the §4.2 and §5.7 fields", async () => {
  const { deps, events, inserted, getCollectionOptions } = fakeDb();
  const result = await withAudit(request, (record) => {
    events.push("action");
    return `ran ${record.event_id}`;
  }, deps);

  assert.deepEqual(events, ["insert:pending", "action", "insert:success"]);
  assert.equal(getCollectionOptions()?.capped, true);

  const pending = inserted[0].doc;
  assert.equal(result, `ran ${pending.event_id}`);
  for (const field of ["event_id", "user_id", "timestamp", "action_type", "action_result", "agent_id"]) {
    assert.ok(pending[field] != null, `missing ${field}`);
  }
  assert.match(pending.event_id, /^[0-9a-f-]{36}$/);
  assert.ok(pending.timestamp instanceof Date);
  assert.equal(pending.user_id, "user-1");
  assert.equal(pending.action_type, "experiment_start");
  assert.equal(pending.agent_id, "chell-v1");
  assert.equal(pending.action_result, "pending");
  assert.equal(pending.mode, "manual");
  assert.equal(pending.approved_by, "user");
  // Nullable until auto sessions exist (Phase 2), but always present so the schema is uniform.
  assert.ok(Object.hasOwn(pending, "session_id") && pending.session_id === null);
  assert.ok(Object.hasOwn(pending, "template_experiment_id") && pending.template_experiment_id === null);
  assert.deepEqual(inserted[0].options, DURABLE);

  const outcome = inserted[1].doc;
  assert.equal(outcome.action_result, "success");
  assert.equal(outcome.parent_event_id, pending.event_id);
  assert.notEqual(outcome.event_id, pending.event_id);
  assert.equal(outcome.mode, "manual");
  assert.equal(outcome.approved_by, "user");
});

test("a refusal returned by the action is recorded as a failure outcome", async () => {
  const { deps, inserted } = fakeDb();
  const result = await withAudit(request, () => null, deps, { isFailure: (value) => value === null });
  assert.equal(result, null);
  assert.deepEqual(inserted.map((i) => i.doc.action_result), ["pending", "failure"]);
});

for (const [field, value] of [
  ["mode", undefined], ["mode", "manual-ish"], ["approved_by", undefined], ["approved_by", "agent"],
  ["session_id", ""], ["template_experiment_id", 42],
]) {
  test(`an invalid ${field} (${JSON.stringify(value)}) refuses the action`, async () => {
    const { deps, events } = fakeDb();
    let ran = false;
    await assert.rejects(withAudit({ ...request, [field]: value }, () => { ran = true; }, deps), AuditUnavailableError);
    assert.equal(ran, false);
    assert.deepEqual(events, []);
  });
}

test("an auto-mode record keeps its session and template ids", async () => {
  const { deps, inserted } = fakeDb();
  await withAudit({ ...request, mode: "auto", approved_by: "auto", session_id: "s-1", template_experiment_id: "t-1" }, () => {}, deps);
  assert.deepEqual(
    [inserted[0].doc.mode, inserted[0].doc.approved_by, inserted[0].doc.session_id, inserted[0].doc.template_experiment_id],
    ["auto", "auto", "s-1", "t-1"],
  );
});

test("a throwing action is recorded as a failure and the error propagates", async () => {
  const { deps, inserted } = fakeDb();
  await assert.rejects(withAudit(request, () => { throw new Error("boom"); }, deps), /boom/);
  assert.deepEqual(inserted.map((i) => i.doc.action_result), ["pending", "failure"]);
});

test("a lost outcome record does not fail an action that already ran", async (t) => {
  const { deps } = fakeDb({ failOnInsertNumber: 2 });
  t.mock.method(console, "error", () => {});
  assert.equal(await withAudit(request, () => 42, deps), 42);
});

test("writeAuditRecord rejects unknown action_result values", async () => {
  const { deps } = fakeDb();
  await assert.rejects(writeAuditRecord({ ...request, action_result: "deleted" }, deps), AuditUnavailableError);
});

test("health check does a durable heartbeat write without touching agent_audit", async () => {
  const { deps, inserted, heartbeats, getCollectionOptions } = fakeDb();
  assert.deepEqual(await checkAuditHealth(deps), { healthy: true });
  assert.equal(getCollectionOptions()?.capped, true);
  assert.equal(getCollectionOptions(AGENT_AUDIT_HEARTBEAT_COLLECTION)?.capped, true);
  assert.deepEqual(heartbeats, [{ options: DURABLE }]);
  assert.deepEqual(inserted, []);
});

test("health check is unhealthy when a majority write cannot be acknowledged", async () => {
  const writeConcernTimeout = Object.assign(new Error("waiting for replication timed out"), { code: 64 });
  const { deps } = fakeDb({ heartbeatError: writeConcernTimeout });
  assert.deepEqual(await checkAuditHealth(deps), { healthy: false, reason: "waiting for replication timed out" });
});

test("health check is unhealthy when agent_audit exists but is not capped", async () => {
  const { deps, heartbeats } = fakeDb({ existsUncapped: true });
  assert.equal((await checkAuditHealth(deps)).healthy, false);
  assert.deepEqual(heartbeats, []);
});

test("health check is unhealthy when the database is unreachable", async () => {
  assert.equal((await checkAuditHealth(unreachable)).healthy, false);
});

// S-8 "no silent gaps": an outage must itself appear in the log once writes work again.
test("the first successful write after failures appends one degraded_mode record before its own", async () => {
  const { deps, opts, events, inserted } = fakeDb({ insertError: new Error("mongo down") });
  for (let i = 0; i < 3; i++) {
    await assert.rejects(withAudit(request, () => {}, deps), AuditUnavailableError);
  }
  delete opts.insertError;
  events.length = 0;

  await withAudit(request, () => events.push("action"), deps);
  assert.deepEqual(events, ["insert:degraded_mode", "insert:pending", "action", "insert:success"]);

  const gap = inserted[0].doc;
  assert.equal(gap.action_type, DEGRADED_MODE_ACTION);
  assert.equal(gap.action_result, "failure");
  assert.equal(gap.user_id, "system");
  assert.equal(gap.failed_writes, 3);
  assert.ok(gap.degraded_from instanceof Date && gap.degraded_until instanceof Date);
  assert.ok(gap.degraded_from <= gap.degraded_until);
  assert.match(gap.event_id, /^[0-9a-f-]{36}$/);
  assert.deepEqual(inserted[0].options, DURABLE);

  // The gap is closed, so later writes don't repeat it.
  events.length = 0;
  await withAudit(request, () => {}, deps);
  assert.deepEqual(events, ["insert:pending", "insert:success"]);
});

test("a failed health check opens a gap that the next healthy check records", async () => {
  const { deps, opts, events, inserted } = fakeDb({ heartbeatError: new Error("no primary") });
  assert.equal((await checkAuditHealth(deps)).healthy, false);
  assert.equal((await checkAuditHealth(deps)).healthy, false);
  delete opts.heartbeatError;

  assert.deepEqual(await checkAuditHealth(deps), { healthy: true });
  assert.deepEqual(events, ["insert:degraded_mode"]);
  assert.equal(inserted[0].doc.failed_writes, 2);

  assert.deepEqual(await checkAuditHealth(deps), { healthy: true });
  assert.equal(inserted.length, 1);
});

test("health stays unhealthy while the degraded_mode record itself can't be written", async () => {
  const { deps, opts, inserted } = fakeDb({ heartbeatError: new Error("no primary") });
  await checkAuditHealth(deps);
  delete opts.heartbeatError;
  opts.insertError = new Error("agent_audit still read-only");

  assert.equal((await checkAuditHealth(deps)).healthy, false);
  delete opts.insertError;
  assert.equal((await checkAuditHealth(deps)).healthy, true);
  // One record covering the whole outage, including the failed attempt to close it.
  assert.equal(inserted.length, 1);
  assert.equal(inserted[0].doc.failed_writes, 2);
});

test("an action is refused while its gap record can't be written, and the gap stays open", async () => {
  const { deps, opts, events, inserted } = fakeDb({ insertError: new Error("down") });
  await assert.rejects(withAudit(request, () => {}, deps), AuditUnavailableError);
  delete opts.insertError;
  opts.failOnInsertNumber = 2; // the gap record (insert 2) fails, so no pending record follows

  let ran = false;
  await assert.rejects(withAudit(request, () => { ran = true; }, deps), AuditUnavailableError);
  assert.equal(ran, false);
  assert.deepEqual(events, ["insert:pending", "insert:degraded_mode"]);

  await withAudit(request, () => {}, deps);
  assert.equal(inserted[0].doc.action_type, DEGRADED_MODE_ACTION);
  assert.equal(inserted[0].doc.failed_writes, 2);
});

test("concurrent writes after an outage record the gap once", async () => {
  const { deps, opts, events } = fakeDb({ insertError: new Error("down") });
  await assert.rejects(withAudit(request, () => {}, deps), AuditUnavailableError);
  delete opts.insertError;
  events.length = 0;

  await Promise.all([1, 2, 3].map(() => withAudit(request, () => {}, deps)));
  assert.equal(events.filter((event) => event === "insert:degraded_mode").length, 1);
  assert.equal(events[0], "insert:degraded_mode");
});

test("a lost outcome record opens a gap too", async (t) => {
  const { deps, events } = fakeDb({ failOnInsertNumber: 2 });
  t.mock.method(console, "error", () => {});
  await withAudit(request, () => {}, deps);
  events.length = 0;
  await withAudit(request, () => {}, deps);
  assert.deepEqual(events, ["insert:degraded_mode", "insert:pending", "insert:success"]);
});

test("invalid fields do not open a gap, since the audit log itself is fine", async () => {
  const { deps, events } = fakeDb();
  await assert.rejects(withAudit({ ...request, user_id: "" }, () => {}, deps), AuditUnavailableError);
  await withAudit(request, () => {}, deps);
  assert.deepEqual(events, ["insert:pending", "insert:success"]);
});

// S-8: records must not be modifiable or deletable through any system interface.
test("no frontend code calls update or delete operations on agent_audit", () => {
  const root = fileURLToPath(new URL("..", import.meta.url));
  // `cache` and `degradedStates` are agentAuditCore's in-memory maps (created collections and open
  // outage gaps), not database handles.
  const mutating = /(?<!cache|degradedStates)\.(update(One|Many)?|delete(One|Many)?|replaceOne|findOneAnd\w+|bulkWrite|drop|rename)\s*\(/;
  const offenders = [];
  const walk = (dir) => {
    for (const entry of readdirSync(dir)) {
      if (entry === "node_modules" || entry.startsWith(".")) continue;
      const path = join(dir, entry);
      if (statSync(path).isDirectory()) {
        walk(path);
      } else if (/\.(ts|tsx|mts|js|mjs)$/.test(entry)) {
        const source = readFileSync(path, "utf8");
        const touchesAudit = source.includes(AGENT_AUDIT_COLLECTION) || source.includes("agentAudit");
        if (touchesAudit && mutating.test(source)) offenders.push(path);
      }
    }
  };
  for (const dir of ["app", "lib", "utils"]) walk(join(root, dir));
  assert.deepEqual(offenders, []);
});
