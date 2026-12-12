import clientPromise, { DB_NAME } from '../../../../lib/mongodb';
import { GridFSBucket } from 'mongodb';
import formidable, { Files, Fields } from 'formidable';
import { Readable } from 'stream';
import fs from 'fs';
import { NextResponse } from 'next/server';
import { AuditUnavailableError, manualAgentAuditRequest, withAudit } from '../../../../lib/agentAudit';
import { refuseUnauthenticated } from '../agentAuth';
import { AGENT_FIELD, authenticateCli, degraded, isNonEmptyString, readAgentMarker } from '../request';

export const runtime = 'nodejs';
export const dynamic = 'force-dynamic';

const UPLOAD_AUDIT_ACTION = 'upload_file';

type UploadedFile = { filepath: string; originalFilename?: string | null; hash?: string | null };

// Stores the file for `userId`, or returns the file that user already uploaded with the same hash.
async function storeFile(userId: string, file: UploadedFile) {
  const client = await clientPromise;
  const db = client.db(DB_NAME);
  const bucket = new GridFSBucket(db, { bucketName: 'fileBucket' });

  const existing = await bucket
    .find({ 'metadata.hash': file.hash, 'metadata.userId': userId })
    .toArray();

  if (existing.length > 0) {
    const match = existing[0];
    return {
      message: 'Reusing file in database!',
      fileId: match._id,
      fileName: match.filename,
      reuse: true,
    };
  }

  const fileStream = fs.createReadStream(file.filepath);

  const uploadStream = bucket.openUploadStream(
    file.originalFilename || "uploadedFile",
    {
      metadata: {
        userId,
        hash: file.hash,
        lastUsedDate: new Date(),
      },
    }
  );

  await new Promise<void>((resolve, reject) => {
    fileStream
      .pipe(uploadStream)
      .on("finish", resolve)
      .on("error", reject);
  });

  return {
    message: "Upload successful",
    fileId: uploadStream.id,
    fileName: uploadStream.filename,
    reuse: false,
  };
}

export async function POST(req: Request) {
  let fields: Fields;
  let files: Files;

  try {
    ({ fields, files } = await parseForm(req));
  } catch (err) {
    return NextResponse.json(
      { message: "Failed to parse upload form" },
      { status: 400 }
    );
  }

  const userToken = Array.isArray(fields.userToken) ? fields.userToken[0] : fields.userToken;
  const file = Array.isArray(files.file) ? files.file[0] : files.file;
  const agentField = fields[AGENT_FIELD];
  // A repeated marker field is ambiguous, so it is rejected rather than reduced to its first value.
  const agentId = Array.isArray(agentField) && agentField.length > 1
    ? undefined
    : readAgentMarker(Array.isArray(agentField) ? agentField[0] : agentField);

  if (!file || !isNonEmptyString(file.filepath) || !isNonEmptyString(userToken)) {
    return NextResponse.json(
      { message: "File or userToken missing" },
      { status: 400 }
    );
  }
  if (agentId === undefined) {
    return NextResponse.json({ message: "Invalid agent field" }, { status: 400 });
  }

  const auth = await authenticateCli(userToken);
  if (!auth.user) return refuseUnauthenticated(auth, agentId);

  try {
    const userId = String(auth.user._id);
    // An agent's upload is written to agent_audit before anything touches the database (S-8).
    // Reusing an existing file is audited too: to the agent it is the same mutating call.
    const result = agentId === null
      ? await storeFile(userId, file)
      : await withAudit(
        manualAgentAuditRequest(userId, UPLOAD_AUDIT_ACTION, agentId),
        () => storeFile(userId, file),
      );
    return NextResponse.json(result);
  } catch (error) {
    if (error instanceof AuditUnavailableError) {
      // Fail closed: the audit record could not be written, so nothing was stored.
      return degraded();
    }
    return NextResponse.json(
      { message: "Failed to upload file" },
      { status: 500 }
    );
  }
}

async function parseForm(
  req: Request
): Promise<{ fields: Fields; files: Files }> {
  const contentType = req.headers.get("content-type") || "";
  if (!contentType.startsWith("multipart/form-data")) {
    throw new Error("Invalid content-type");
  }

  const form = formidable({
    keepExtensions: true,
    hashAlgorithm: "sha256",
    multiples: false,
  });

  const bodyBuf = Buffer.from(await req.arrayBuffer());
  const incoming = Readable.from(bodyBuf) as any;

  incoming.headers = Object.fromEntries(req.headers.entries());
  incoming.method = "POST";
  incoming.url = "/";

  return new Promise((resolve, reject) => {
    form.parse(incoming, (err, fields, files) => {
      if (err) reject(err);
      else resolve({ fields, files });
    });
  });
}
