// app/api/start/[expIdToStart]/route.ts
import { NextRequest, NextResponse } from 'next/server';
import { ObjectId } from 'mongodb';
import { auth } from '../../../../../auth';
import { backendAuthHeaders } from '../../../../../lib/backendAuth';
import { AuditUnavailableError, manualAgentAuditRequest, withAudit } from '../../../../../lib/agentAudit';
import clientPromise, { DB_NAME, COLLECTION_EXPERIMENTS } from '../../../../../lib/mongodb';
import { refuseUnauthenticated } from '../../../cli/agentAuth';
import { authenticateCli, degraded, isNonEmptyString, isObjectId, readAgentMarker, readJsonObject } from '../../../cli/request';

const BACKEND_PORT = process.env.BACKEND_PORT || 5050;

const START_AUDIT_ACTION = 'start_experiment';

export async function POST(
  req: NextRequest,
  { params }: { params: Promise<{ expIdToStart: string }> }
) {
  const { expIdToStart } = await params;

  if (!isObjectId(expIdToStart)) {
    return NextResponse.json({ response: 'Invalid experiment ID' }, { status: 400 });
  }

  const body = await readJsonObject(req);
  if (!body) {
    return NextResponse.json({ response: 'Invalid JSON body' }, { status: 400 });
  }
  if ((body.id !== undefined && (!isObjectId(body.id)
      || !new ObjectId(body.id).equals(new ObjectId(expIdToStart))))
      || (body.key !== undefined && typeof body.key !== 'string')) {
    return NextResponse.json({ response: 'Invalid arguments' }, { status: 400 });
  }
  // The MCP facade marks its requests so they are written to agent_audit first (S-8). An agent only
  // ever authenticates with a CLI token, so a marker without one is rejected rather than ignored.
  const agentId = readAgentMarker(body.agent);
  if (agentId === undefined || (agentId !== null && !('token' in body))) {
    return NextResponse.json({ response: 'Invalid arguments' }, { status: 400 });
  }

  try {
    let userId: string | undefined;
    if ('token' in body) {
      if (!isNonEmptyString(body.token)) {
        return NextResponse.json({ response: 'Invalid token' }, { status: 400 });
      }
      // Starting an experiment must not provision a new account.
      const cliAuth = await authenticateCli(body.token, false);
      if (!cliAuth.user) return refuseUnauthenticated(cliAuth, agentId);
      userId = cliAuth.user._id;
    } else {
      const session = await auth();
      userId = session?.user?.id;
    }
    if (!userId) {
      return NextResponse.json({ response: 'User is not authenticated' }, { status: 401 });
    }

    const startOwnExperiment = async (): Promise<'started' | 'not_found'> => {
      const client = await clientPromise;
      const experiment = await client.db(DB_NAME).collection(COLLECTION_EXPERIMENTS).findOne({
        _id: new ObjectId(expIdToStart), creator: userId,
      });
      if (!experiment) {
        return 'not_found';
      }

      const url = `http://glados-service-backend:${BACKEND_PORT}/experiment`;
      const backendResponse = await fetch(url, {
        method: 'POST',
        headers: {
          'Content-Type': 'application/json',
          ...(await backendAuthHeaders()),
        },
        body: JSON.stringify({ experiment: { id: new ObjectId(expIdToStart).toHexString(), key: body.key } }),
      });

      if (!backendResponse.ok) {
        throw new Error(`Fetch failed: ${backendResponse.status}`);
      }
      return 'started';
    };

    // An agent's start is written to agent_audit before the experiment is looked up or started (S-8).
    // An unknown experiment is a refusal, so it is recorded as a failure outcome.
    const outcome = agentId === null
      ? await startOwnExperiment()
      : await withAudit(
        manualAgentAuditRequest(String(userId), START_AUDIT_ACTION, agentId),
        startOwnExperiment,
        { isFailure: (result) => result === 'not_found' },
      );
    if (outcome === 'not_found') {
      return NextResponse.json({ response: 'Experiment not found' }, { status: 404 });
    }

    return NextResponse.json({ response: 'Experiment start requested' });
  } catch (error) {
    if (error instanceof AuditUnavailableError) {
      // Fail closed: the audit record could not be written, so the experiment was not started.
      return degraded();
    }
    console.warn('Error contacting server: ', error);
    return NextResponse.json(
      { response: 'Could not reach the server to request start of the experiment' },
      { status: 500 }
    );
  }
}
