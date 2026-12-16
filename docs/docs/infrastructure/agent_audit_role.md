# Agent Audit Log: Database Role and Outage Test

The agent audit log (`agent_audit`) must be append-only: no part of GLADOS may edit or delete its records (agentic plan S-8). The frontend code has no update or delete path for it. This page covers the database side: a MongoDB role for the frontend that cannot update, delete or drop audit records, and the manual outage test from plan §8.3.

## The `gladosFrontend` role

`helm_packages/mongodb-helm/frontend-role.js` creates the role `gladosFrontend` and the user `glados-frontend`. MongoDB privileges only add up, so the role cannot grant "everything except `agent_audit`". Instead it grants:

| Collections | Allowed actions |
|-------------|-----------------|
| Every `gladosdb` collection, including `agent_audit` | `find`, `insert`, `createCollection`, `createIndex`, `listCollections`, `listIndexes`, `changeStream`, `collStats` |
| The collections in `WRITABLE_COLLECTIONS` (experiments, users, accounts, sessions, share links, files and the GridFS buckets) | `update`, `remove` |
| Any collection | No `dropCollection`, `dropDatabase` or `renameCollection` |

When frontend code starts updating or deleting in a new collection, add that collection to `WRITABLE_COLLECTIONS` and run the script again. Without it, those writes fail with `Unauthorized`. The script refuses to add `agent_audit` or `agent_audit_heartbeat`.

The backend and the root user are not covered by this role: they keep their own logins. The root user can still change anything, and access to it should stay with cluster administrators.

## How it is set in the Helm values

`helm_packages/mongodb-helm/values.yaml` sets two values:

- `initdbScriptsConfigMap: glados-mongodb-initdb`: the chart runs `frontend-role.js` once, the first time the database starts with an empty data directory.
- `extraEnvVarsSecret: glados-mongodb-frontend-auth`: provides `GLADOS_FRONTEND_PASSWORD` to that script.

`deploy.sh` creates the Secret (asking for the password if `GLADOS_FRONTEND_PASSWORD` is not set) and the ConfigMap before `helm install`. Both must exist before any `helm install` or `helm upgrade` with these values, or the MongoDB pods will not start.

## Applying it to an existing database

Init scripts do not run on a database that already has data, so on the current cluster run the script once by hand:

```bash
kubectl create secret generic glados-mongodb-frontend-auth --from-literal=GLADOS_FRONTEND_PASSWORD='<new password>'
kubectl create configmap glados-mongodb-initdb --from-file=helm_packages/mongodb-helm/frontend-role.js
kubectl cp helm_packages/mongodb-helm/frontend-role.js glados-mongodb-0:/tmp/frontend-role.js
kubectl exec -it glados-mongodb-0 -- env GLADOS_FRONTEND_PASSWORD='<new password>' \
  mongosh -u adminuser -p --authenticationDatabase admin /tmp/frontend-role.js
```

Run it against the primary. Then switch the frontend to the new login: set `MONGODB_USERNAME=glados-frontend` and `MONGODB_PASSWORD=<new password>` in the frontend's `secret-env`. The backend reads the same Secret, so give the frontend its own keys or its own Secret before changing them. Then restart the frontend Deployment.

## Checking the role

Connect as `glados-frontend` and confirm that audit records cannot be changed:

```javascript
db.agent_audit.insertOne({ check: true })   // allowed
db.agent_audit.deleteOne({ check: true })   // must fail: not authorized
db.agent_audit.updateOne({}, { $set: { x: 1 } })   // must fail: not authorized
db.agent_audit.drop()   // must fail: not authorized
db.experiments.updateOne({ _id: null }, { $set: { x: 1 } })   // allowed (matches nothing)
```

After switching the frontend, run `npm test` in `apps/frontend` and click through the main flows (login, submit, start, cancel, download, share) on the dev cluster. A `not authorized` error in the frontend log names a collection missing from `WRITABLE_COLLECTIONS`.

## Outage test (plan §8.3)

`development_scripts/agent_audit_outage_test.sh` checks the whole degraded-mode path on the dev cluster:

1. The audit log reports healthy.
2. MongoDB is scaled to zero.
3. `auditHealth` reports unhealthy, and agent-marked `uploadFile`, `submitExp`, `start` and `cancelExp` requests all return 503 `degraded`.
4. MongoDB is scaled back up.
5. Once `auditHealth` is healthy again, a `degraded_mode` record covering the outage exists in `agent_audit`.

```bash
GLADOS_URL=https://<dev frontend> GLADOS_TOKEN=<test account CLI token> development_scripts/agent_audit_outage_test.sh
```

It needs `kubectl` pointed at the dev cluster, `curl` and `jq`, and asks for confirmation before taking MongoDB down. Never run it against production. The gap record is kept in the frontend's memory until the database recovers, so a frontend restart during the test loses it.
