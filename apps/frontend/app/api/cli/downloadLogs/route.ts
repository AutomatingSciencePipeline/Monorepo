import { GridFSBucket, ObjectId } from 'mongodb';
import clientPromise, { COLLECTION_EXPERIMENTS, DB_NAME } from '../../../../lib/mongodb';
import { NextRequest, NextResponse } from 'next/server';
import { authenticateCli, invalidArguments, isNonEmptyString, isObjectId, readJsonObject } from '../request';

export async function POST(req: NextRequest) {
    const experiment_req = await readJsonObject(req);

    if (!experiment_req || !isNonEmptyString(experiment_req.token) || !isObjectId(experiment_req.expID)) {
        return invalidArguments();
    }
    
    const auth = await authenticateCli(experiment_req.token);
    if (!auth.user) return auth.response;
    const uid = auth.user._id;

    const expID = experiment_req["expID"];

    try {
        const client = await clientPromise;
        const db = client.db(DB_NAME);

        const experiment = await db
            .collection(COLLECTION_EXPERIMENTS )
            .findOne({ _id: new ObjectId(expID) });

        if (!experiment) {
            return NextResponse.json(
                {
                    response: `not_found`,
                },
                { status: 404 }
            );
        }

        if (
            uid !== experiment.creator &&
            (!Array.isArray(experiment.sharedUsers) || !experiment.sharedUsers.includes(uid))
        ) {
            return NextResponse.json(
                {
                    response: `not_found`,
                },
                { status: 404 }
            );
        }

        const logsBucket = new GridFSBucket(db, { bucketName: 'logsBucket' });

        const results = await logsBucket
            .find({ 'metadata.experimentId': experiment._id.toHexString() })
            .toArray();

        if (results.length !== 1) {
            return NextResponse.json(
                {
                    response: `not_found`,
                },
                { status: 404 }
            );
        }

        const downloadStream = logsBucket.openDownloadStream(results[0]._id);
        const chunks: Buffer[] = [];

        const contents = await new Promise<string>((resolve, reject) => {
            downloadStream.on('data', (chunk) => chunks.push(chunk));
            downloadStream.on('end', () => {
                resolve(Buffer.concat(chunks as unknown as Uint8Array[]).toString('utf-8'));
            });
            downloadStream.on('error', (err) => reject(err));
        });

        const body = contents || `Experiment Log '${expID}' was empty.`;
        return new NextResponse(body, {
            status: 200,
            headers: {
                'Content-Type': 'text/plain; charset=utf-8',
                'Content-Length': Buffer.byteLength(body, 'utf8').toString(),
                'Cache-Control': 'no-store, no-transform',
            },
        });

    } catch (error) {
        return NextResponse.json({ response: 'not_found' }, { status: 500 });
    }
}
