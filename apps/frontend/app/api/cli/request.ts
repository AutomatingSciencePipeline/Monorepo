import { NextResponse } from 'next/server';
import { tokenBasedAuth } from '../../../tokenAuth';
import { isObjectId } from '../../../lib/serverUtils';

export { isObjectId } from '../../../lib/serverUtils';

type CliUser = { _id: string; [key: string]: any };

export async function readJsonObject(req: Request): Promise<Record<string, unknown> | null> {
    try {
        const value: unknown = await req.json();
        return value !== null && typeof value === 'object' && !Array.isArray(value)
            ? value as Record<string, unknown>
            : null;
    } catch {
        return null;
    }
}

export function isNonEmptyString(value: unknown): value is string {
    return typeof value === 'string' && value.trim().length > 0;
}

export function invalidArguments(): Response {
    return NextResponse.json({ error: 'Other' }, { status: 400 });
}

// The MCP facade adds this fixed field to every state-changing request (S-8). A marked request is
// written to agent_audit before it acts; an unmarked one is ordinary CLI use and is not audited.
export const AGENT_FIELD = 'agent';
export const AGENT_MARKER = 'glados-mcp';

/**
 * Reads the agent marker from a request field. Returns the agent id for a marked request, null for
 * an unmarked one, and undefined for any other value, which callers must reject: an unrecognized
 * marker could be an agent the audit trigger doesn't know about, so it is not treated as unmarked.
 */
export function readAgentMarker(value: unknown): string | null | undefined {
    if (value === undefined || value === null) return null;
    return value === AGENT_MARKER ? AGENT_MARKER : undefined;
}

/** S-8 fail closed: the audit record could not be written, so the route did nothing. */
export function degraded(): Response {
    return NextResponse.json({ success: false, error: 'degraded' }, { status: 503 });
}

/**
 * A failed authentication. `unavailable` is true when the server could not finish checking the
 * token (an exception or a 5xx from tokenBasedAuth, e.g. MongoDB or GitHub did not answer), as
 * opposed to the token being rejected. The response is the same 401 either way.
 */
export type AuthFailure = { user: null; response: Response; unavailable: boolean };

export async function authenticateCli(token: string, registerUser = true): Promise<
    { user: CliUser; response: null } | AuthFailure
> {
    let unavailable = false;
    try {
        const response = await tokenBasedAuth(token, registerUser);
        if (response.ok) {
            const user: unknown = await response.json();
            if (user !== null && typeof user === 'object' && !Array.isArray(user)
                && isObjectId((user as CliUser)._id)
                && !(user as Record<string, unknown>).response) {
                return { user: user as CliUser, response: null };
            }
        }
        unavailable = response.status >= 500;
    } catch {
        // Authentication must finish successfully before any experiment or file access.
        unavailable = true;
    }
    return {
        user: null,
        unavailable,
        response: NextResponse.json({
            success: false,
            error: 'auth_error',
            message: 'Authentication failed',
        }, { status: 401 }),
    };
}
