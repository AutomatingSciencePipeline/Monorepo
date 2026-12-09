import { AuditUnavailableError, manualAgentAuditRequest, withAudit } from '../../../../lib/agentAudit';
import { submitExperimentForUser } from '../../../../lib/experimentSubmission';
import { refuseUnauthenticated } from '../agentAuth';
import { AGENT_FIELD, authenticateCli, degraded, invalidArguments, isNonEmptyString, isObjectId, readAgentMarker } from '../request';
import * as yaml from "js-yaml";
import { NextResponse } from "next/server";

export const runtime = "nodejs";
export const dynamic = "force-dynamic";

const SUBMIT_AUDIT_ACTION = "submit_experiment";

export async function POST(req: Request) {
  let formVals: FormData;
  try {
    formVals = await req.formData();
  } catch {
    return invalidArguments();
  }

  const userToken = formVals.get("userToken");
  const fileId = formVals.get("execFileID");
  const file = formVals.get("file");
  const agentFields = formVals.getAll(AGENT_FIELD);
  // A repeated marker field is ambiguous, so it is rejected rather than reduced to its first value.
  const agentId = agentFields.length > 1 ? undefined : readAgentMarker(agentFields[0]);

  if (!isNonEmptyString(userToken) || !isObjectId(fileId) || agentId === undefined
      || !file || typeof file !== 'object' || typeof file.text !== 'function') {
    return invalidArguments();
  }

  // An executable owner must already have an account from login or upload.
  const auth = await authenticateCli(userToken, false);
  if (!auth.user) return refuseUnauthenticated(auth, agentId);

  try {
    const user = auth.user;
    const yamlText = await file.text();

    let parsed: any;
    try {
        parsed = yaml.load(yamlText);
        if (Object.prototype.toString.call(parsed) !== '[object Object]') {
        throw new Error("YAML did not produce a mapping");
        }
    } catch {
        return NextResponse.json({ error: 'Invalid YAML' }, { status: 400 });
    }

    const submit = () => submitExperimentForUser(parsed, user, fileId);
    // An agent's submission is written to agent_audit before anything touches the database (S-8).
    // A missing executable is a refusal, so it is recorded as a failure outcome.
    const expId = agentId === null
      ? await submit()
      : await withAudit(
        manualAgentAuditRequest(String(user._id), SUBMIT_AUDIT_ACTION, agentId),
        submit,
        { isFailure: (id) => id === null },
      );
    if (expId === null) {
      return NextResponse.json({ response: 'File not found' }, { status: 404 });
    }

    return NextResponse.json({
      success: true,
      expId: expId,
    });

  } catch (error) {
    if (error instanceof AuditUnavailableError) {
      // Fail closed: the audit record could not be written, so no experiment was created.
      return degraded();
    }
    return NextResponse.json({ response: 'Failed to submit experiment!' }, { status: 500 });
  }
}
