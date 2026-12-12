import { NextResponse } from 'next/server';
import { checkAuditHealth } from '../../../../lib/agentAudit';
import { authenticateCli, invalidArguments, isNonEmptyString, readJsonObject } from '../request';

export const runtime = 'nodejs';
export const dynamic = 'force-dynamic';

// Reports whether the agent audit log can be written to (Agentic Implementation Plan §4.2). The
// facade calls this before every mutating tool and refuses the tool with DEGRADED while it is
// unhealthy. The check is a durable test insert, not just a ping, because a ping can succeed
// while majority writes still fail.
export async function POST(req: Request) {
    const body = await readJsonObject(req);
    if (!body || !isNonEmptyString(body.token)) {
        return invalidArguments();
    }

    // The check runs before authentication. In a MongoDB outage the token lookup would wait for the
    // driver's timeout and then fail as auth_error, so the facade would never learn about the
    // outage. Answering "unhealthy" without a verified token reveals only that the audit log is down.
    const health = await checkAuditHealth();
    if (!health.healthy) {
        console.error(`Agent audit log unhealthy: ${health.reason}`);
        // success means the check ran; healthy is its answer. 503 lets monitoring see the state
        // without parsing the body. Failure details stay in the server log.
        return NextResponse.json({ success: true, healthy: false }, { status: 503 });
    }

    // Registers a first-time user like the other CLI routes, so that a new user's first agent
    // action is not refused here.
    const auth = await authenticateCli(body.token);
    if (!auth.user) return auth.response;
    return NextResponse.json({ success: true, healthy: true });
}
