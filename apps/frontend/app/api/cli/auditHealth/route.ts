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

    // A health check never creates an account.
    const auth = await authenticateCli(body.token, false);
    if (!auth.user) return auth.response;

    const health = await checkAuditHealth();
    if (!health.healthy) {
        console.error(`Agent audit log unhealthy: ${health.reason}`);
    }
    // success means the check ran; healthy is its answer. 503 lets monitoring see the state without
    // parsing the body. Failure details stay in the server log rather than being exposed to callers.
    return NextResponse.json(
        { success: true, healthy: health.healthy },
        { status: health.healthy ? 200 : 503 },
    );
}
