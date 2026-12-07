// Core of the remote agent audit log (Agentic Implementation Plan §4.2, invariant S-8).
// The database is injected so this file has no connection side effects and can be tested under
// plain Node; application code should import the bound versions from ./agentAudit instead.
//
// This module intentionally exposes no update/delete helpers for the audit collection.
// Corrections are made by appending new records, never by editing old ones.
import { randomUUID } from "node:crypto";

export const AGENT_AUDIT_COLLECTION = "agent_audit";
// Capped collections overwrite the oldest entries once full, so size this generously.
export const AGENT_AUDIT_MAX_BYTES = 256 * 1024 * 1024;
// Health probes write here instead of agent_audit so they never evict real audit records.
export const AGENT_AUDIT_HEARTBEAT_COLLECTION = "agent_audit_heartbeat";
const HEARTBEAT_MAX_BYTES = 4096;
const AUDIT_WRITE_TIMEOUT_MS = 5000;
const HEALTH_CHECK_TIMEOUT_MS = 8000;

// Majority-acknowledged and journaled, so "written" means it survives a primary failover.
// The timeout matters: with a primary but no majority of data-bearing members (e.g. one data
// node down in a primary-secondary-arbiter set), a majority write would otherwise block forever.
const DURABLE_WRITE = { writeConcern: { w: "majority", j: true, wtimeoutMS: AUDIT_WRITE_TIMEOUT_MS } };

export const AUDIT_ACTION_RESULTS = ["pending", "success", "failure"];
// Auto mode proposal §5.7. "manual" is the only mode until auto sessions exist (Phase 2).
export const AUDIT_MODES = ["manual", "auto"];
export const AUDIT_APPROVERS = ["user", "auto"];

// Records written by the server itself rather than on behalf of a user's agent action.
export const SYSTEM_ACTOR = "system";
// Appended when audit writes recover after failing, so the outage is itself in the log (S-8).
export const DEGRADED_MODE_ACTION = "degraded_mode";

/**
 * @typedef {"pending" | "success" | "failure"} AuditActionResult
 * @typedef {"manual" | "auto"} AuditMode
 * @typedef {"user" | "auto"} AuditApprover
 *
 * @typedef {object} AuditRequest  What a caller supplies; event_id and timestamp are generated here.
 * @property {string} user_id
 * @property {string} action_type
 * @property {string} agent_id
 * @property {AuditMode} mode
 * @property {AuditApprover} approved_by
 * @property {string | null} [session_id]  Auto session the action ran in; null until Phase 2.
 * @property {string | null} [template_experiment_id]  Template of that session; null until Phase 2.
 *
 * @typedef {object} AuditRecord
 * @property {string} event_id
 * @property {string} user_id
 * @property {Date} timestamp
 * @property {string} action_type
 * @property {AuditActionResult} action_result
 * @property {string} agent_id
 * @property {AuditMode | null} mode  Null only on system records (degraded_mode).
 * @property {AuditApprover | null} approved_by  Null only on system records (degraded_mode).
 * @property {string | null} session_id
 * @property {string | null} template_experiment_id
 * @property {string} [parent_event_id]  Set on outcome records, pointing at the original 'pending' record.
 * @property {Date} [degraded_from]  degraded_mode records only: first failed audit write of the gap.
 * @property {Date} [degraded_until]  degraded_mode records only: when writes were seen working again.
 * @property {number} [failed_writes]  degraded_mode records only: failed writes this instance saw in the gap.
 *
 * @typedef {object} WithAuditOptions
 * @property {(result: any) => boolean} [isFailure]  Records a returned (not thrown) result as a failure outcome.
 *
 * @typedef {object} AuditDeps
 * @property {() => Promise<import("mongodb").Db>} getDb
 *
 * @typedef {object} AuditHealth
 * @property {boolean} healthy
 * @property {string} [reason]
 */

export class AuditUnavailableError extends Error {
  /**
   * @param {string} message
   * @param {{ cause?: unknown }} [options]
   */
  constructor(message, options) {
    super(message, options);
    this.name = "AuditUnavailableError";
  }
}

async function createCappedCollection(db, name, size) {
  try {
    await db.createCollection(name, { capped: true, size });
  } catch (error) {
    // Another instance may have created it first; that's fine as long as it's capped (checked below).
    if (error?.codeName !== "NamespaceExists" && error?.code !== 48) {
      throw error;
    }
  }
  const [info] = await db.listCollections({ name }).toArray();
  if (!info?.options?.capped) {
    throw new Error(`${name} exists but is not a capped collection`);
  }
}

// Caches one in-flight or successful creation per (Db, collection name); a failure is not cached.
const ensuredCollections = new WeakMap();

function ensureCappedCollection(db, name, size) {
  let byName = ensuredCollections.get(db);
  if (!byName) {
    byName = new Map();
    ensuredCollections.set(db, byName);
  }
  let pending = byName.get(name);
  if (!pending) {
    pending = createCappedCollection(db, name, size);
    byName.set(name, pending);
    const cache = byName;
    pending.catch(() => cache.delete(name));
  }
  return pending;
}

/**
 * Creates the capped agent_audit collection if it doesn't exist.
 * @param {import("mongodb").Db} db
 * @returns {Promise<import("mongodb").Collection<AuditRecord>>}
 */
export async function ensureAuditCollection(db) {
  await ensureCappedCollection(db, AGENT_AUDIT_COLLECTION, AGENT_AUDIT_MAX_BYTES);
  return db.collection(AGENT_AUDIT_COLLECTION);
}

function requireNonEmpty(value, field) {
  if (typeof value !== "string" || value.trim() === "") {
    throw new AuditUnavailableError(`Audit record field "${field}" must be a non-empty string`);
  }
  return value;
}

function requireOneOf(value, allowed, field) {
  if (!allowed.includes(value)) {
    throw new AuditUnavailableError(`Audit record field "${field}" must be one of ${allowed.join(", ")}`);
  }
  return value;
}

function optionalId(value, field) {
  return value === undefined || value === null ? null : requireNonEmpty(value, field);
}

/**
 * Audit request for an agent action outside an auto session, which in Phase 1 is every agent action.
 * Outside a session the agent runs in manual mode, where the user approves each tool call in their
 * MCP client, so approved_by is "user".
 * @param {string} userId
 * @param {string} actionType
 * @param {string} agentId
 * @returns {AuditRequest}
 */
export function manualAgentAuditRequest(userId, actionType, agentId) {
  return {
    user_id: userId,
    action_type: actionType,
    agent_id: agentId,
    mode: "manual",
    approved_by: "user",
    session_id: null,
    template_experiment_id: null,
  };
}

// Outage state per AuditDeps, so S-8's "no silent gaps" holds: every failed write opens or extends a
// gap, and the first durable write after it appends one degraded_mode record covering it.
//
// The state is in memory, so each frontend instance records the gaps it saw itself, and a gap is
// lost if the instance restarts before the database recovers. The database can't hold it, because
// the database is what is down.
const degradedStates = new WeakMap();

function noteAuditFailure(deps) {
  const now = new Date();
  const state = degradedStates.get(deps);
  if (state) {
    state.failedWrites += 1;
    state.lastFailure = now;
  } else {
    degradedStates.set(deps, { since: now, lastFailure: now, failedWrites: 1, closing: null });
  }
}

/**
 * Appends the degraded_mode record for an open gap, if there is one. Throws if it can't be written,
 * which leaves the gap open. Concurrent callers share one write, so a gap is recorded once.
 */
async function closeDegradedGap(deps, collection) {
  const state = degradedStates.get(deps);
  if (!state) return;
  if (!state.closing) {
    const covered = state.failedWrites;
    /** @type {AuditRecord} */
    const record = {
      event_id: randomUUID(),
      user_id: SYSTEM_ACTOR,
      timestamp: new Date(),
      action_type: DEGRADED_MODE_ACTION,
      // Audit writes failed during the gap, and mutating agent actions were refused.
      action_result: "failure",
      agent_id: SYSTEM_ACTOR,
      mode: null,
      approved_by: null,
      session_id: null,
      template_experiment_id: null,
      degraded_from: state.since,
      degraded_until: new Date(),
      failed_writes: covered,
    };
    state.closing = (async () => {
      try {
        const result = await collection.insertOne(record, DURABLE_WRITE);
        if (!result.acknowledged) {
          throw new Error("Degraded-mode record was not acknowledged");
        }
        if (state.failedWrites === covered) {
          degradedStates.delete(deps);
        } else {
          // Writes that failed while this record was in flight start the next gap.
          state.failedWrites -= covered;
          state.since = record.degraded_until;
        }
      } finally {
        state.closing = null;
      }
    })();
  }
  await state.closing;
}

/**
 * Durably writes one audit record. Throws AuditUnavailableError if the record could not be written.
 * If an earlier write failed, the degraded_mode record for that gap is written first.
 * @param {AuditRequest & { action_result: AuditActionResult, parent_event_id?: string }} request
 * @param {AuditDeps} deps
 * @returns {Promise<AuditRecord>}
 */
export async function writeAuditRecord(request, deps) {
  if (!AUDIT_ACTION_RESULTS.includes(request.action_result)) {
    throw new AuditUnavailableError(`Invalid audit action_result "${request.action_result}"`);
  }
  /** @type {AuditRecord} */
  const record = {
    event_id: randomUUID(),
    user_id: requireNonEmpty(request.user_id, "user_id"),
    timestamp: new Date(),
    action_type: requireNonEmpty(request.action_type, "action_type"),
    action_result: request.action_result,
    agent_id: requireNonEmpty(request.agent_id, "agent_id"),
    mode: requireOneOf(request.mode, AUDIT_MODES, "mode"),
    approved_by: requireOneOf(request.approved_by, AUDIT_APPROVERS, "approved_by"),
    session_id: optionalId(request.session_id, "session_id"),
    template_experiment_id: optionalId(request.template_experiment_id, "template_experiment_id"),
  };
  if (request.parent_event_id) {
    record.parent_event_id = request.parent_event_id;
  }

  try {
    const collection = await ensureAuditCollection(await deps.getDb());
    await closeDegradedGap(deps, collection);
    const result = await collection.insertOne(record, DURABLE_WRITE);
    if (!result.acknowledged) {
      throw new Error("Audit insert was not acknowledged");
    }
  } catch (error) {
    // Invalid fields are rejected above and never reach this point, so they don't open a gap.
    noteAuditFailure(deps);
    throw new AuditUnavailableError("Audit log is unavailable; action refused", { cause: error });
  }
  return record;
}

async function appendOutcome(record, outcome, deps) {
  try {
    await writeAuditRecord({ ...record, action_result: outcome, parent_event_id: record.event_id }, deps);
  } catch (error) {
    // The action has already happened and its 'pending' record is durable, so S-8 holds.
    // Losing the outcome record is worth surfacing, but not worth failing the caller over.
    console.error(`Failed to append ${outcome} outcome for audit event ${record.event_id}`, error);
  }
}

/**
 * Runs `action` only after its audit record is durably written. If the audit write fails the
 * action is refused with AuditUnavailableError and never runs (S-8, fail closed). The outcome
 * (success/failure) is appended as a separate record once the action settles: failure if it throws
 * or if `options.isFailure` says its result is a refusal, success otherwise.
 * @template T
 * @param {AuditRequest} request
 * @param {(record: AuditRecord) => Promise<T> | T} action
 * @param {AuditDeps} deps
 * @param {WithAuditOptions} [options]
 * @returns {Promise<T>}
 */
export async function withAudit(request, action, deps, options = {}) {
  const record = await writeAuditRecord({ ...request, action_result: "pending" }, deps);
  let result;
  try {
    result = await action(record);
  } catch (error) {
    await appendOutcome(record, "failure", deps);
    throw error;
  }
  await appendOutcome(record, options.isFailure?.(result) ? "failure" : "success", deps);
  return result;
}

async function probeAuditWritable(deps) {
  const db = await deps.getDb();
  await ensureAuditCollection(db);
  // A real write with the same durability requirements as audit records; anything weaker (e.g. a
  // ping, or checking for a primary) reports healthy while majority writes would still fail.
  await ensureCappedCollection(db, AGENT_AUDIT_HEARTBEAT_COLLECTION, HEARTBEAT_MAX_BYTES);
  const result = await db.collection(AGENT_AUDIT_HEARTBEAT_COLLECTION).insertOne({ checked_at: new Date() }, DURABLE_WRITE);
  if (!result.acknowledged) {
    throw new Error("Audit heartbeat write was not acknowledged");
  }
  // The facade checks health before every mutating call, so during an outage the routes may never
  // see a failed write. Recording the gap here is what keeps such an outage out of "silent".
  await closeDegradedGap(deps, db.collection(AGENT_AUDIT_COLLECTION));
}

/**
 * Reports whether agent_audit can currently be written to. Never throws. An unhealthy result opens
 * (or extends) a degraded gap, and a healthy one closes it with a degraded_mode record.
 * @param {AuditDeps} deps
 * @returns {Promise<AuditHealth>}
 */
export async function checkAuditHealth(deps) {
  let timer;
  const timeout = new Promise((_, reject) => {
    timer = setTimeout(() => reject(new Error("Audit health check timed out")), HEALTH_CHECK_TIMEOUT_MS);
  });
  try {
    await Promise.race([probeAuditWritable(deps), timeout]);
    return { healthy: true };
  } catch (error) {
    noteAuditFailure(deps);
    return { healthy: false, reason: error instanceof Error ? error.message : String(error) };
  } finally {
    clearTimeout(timer);
  }
}
