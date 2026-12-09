import { checkAuditHealth } from '../../../lib/agentAudit';
import { degraded } from './request';
import type { AuthFailure } from './request';

/**
 * The response for a mutating request that could not be authenticated.
 *
 * In a MongoDB outage the token lookup fails before the audit write is ever attempted, so without
 * this an agent would see auth_error instead of degraded. A request carrying the agent marker whose
 * authentication failed on the server side therefore gets 503 degraded, but only if the audit log
 * really is down; otherwise (e.g. GitHub did not answer) it keeps the 401. The failed health check
 * also opens the outage gap, so a degraded_mode record is written once the database is back (S-8).
 * A rejected token never triggers the check.
 */
export async function refuseUnauthenticated(auth: AuthFailure, agentId: string | null): Promise<Response> {
    if (agentId !== null && auth.unavailable && !(await checkAuditHealth()).healthy) {
        return degraded();
    }
    return auth.response;
}
