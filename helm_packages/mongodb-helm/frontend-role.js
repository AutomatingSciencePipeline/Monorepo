// Creates the restricted MongoDB role and user for the GLADOS frontend (agentic plan S-8).
//
// The frontend writes agent_audit, and S-8 requires that audit records cannot be modified or
// deleted through any system interface. MongoDB privileges only add up, so "everything except
// agent_audit" cannot be granted directly. Instead the role:
//   - may find and insert in every gladosdb collection (this covers agent_audit), and
//   - may update and remove only in the collections listed in WRITABLE_COLLECTIONS.
// It has no dropCollection, dropDatabase or renameCollection privilege anywhere, so agent_audit
// cannot be dropped or replaced either.
//
// Run with mongosh as the root user. It is safe to run again: an existing role or user is updated.
// The frontend password is read from the GLADOS_FRONTEND_PASSWORD environment variable.
//   - Fresh install: deploy.sh puts this file in the glados-mongodb-initdb ConfigMap, and the chart
//     runs it once on first start (initdbScriptsConfigMap in values.yaml).
//   - Existing database: run it once by hand, see docs/docs/infrastructure/agent_audit_role.md.

const DB_NAME = "gladosdb";
const ROLE_NAME = "gladosFrontend";
const USER_NAME = process.env.GLADOS_FRONTEND_USERNAME || "glados-frontend";
const PASSWORD = process.env.GLADOS_FRONTEND_PASSWORD;

// Collections the frontend updates or deletes from. Add a collection here when frontend code
// starts updating or deleting in it; never add agent_audit or agent_audit_heartbeat.
const WRITABLE_COLLECTIONS = [
  "experiments",
  "users",
  "accounts",
  "sessions",
  "shareLinks",
  "logs",
  "zips",
  "results",
  "files",
  // GridFS buckets keep each file in two collections
  "fileBucket.files", "fileBucket.chunks",
  "resultsBucket.files", "resultsBucket.chunks",
  "zipsBucket.files", "zipsBucket.chunks",
  "logsBucket.files", "logsBucket.chunks",
];
const APPEND_ONLY_COLLECTIONS = ["agent_audit", "agent_audit_heartbeat"];

if (!PASSWORD) {
  throw new Error("Set GLADOS_FRONTEND_PASSWORD before running this script");
}
for (const name of APPEND_ONLY_COLLECTIONS) {
  if (WRITABLE_COLLECTIONS.includes(name)) {
    throw new Error(`${name} must stay append-only and cannot be in WRITABLE_COLLECTIONS`);
  }
}

const privileges = [
  {
    resource: { db: DB_NAME, collection: "" },
    actions: [
      "find", "insert", "createCollection", "createIndex",
      "listCollections", "listIndexes", "changeStream", "collStats",
    ],
  },
  ...WRITABLE_COLLECTIONS.map((collection) => ({
    resource: { db: DB_NAME, collection },
    actions: ["update", "remove"],
  })),
];

const admin = db.getSiblingDB("admin");

if (admin.getRole(ROLE_NAME)) {
  admin.updateRole(ROLE_NAME, { privileges, roles: [] });
  print(`Updated role ${ROLE_NAME}`);
} else {
  admin.createRole({ role: ROLE_NAME, privileges, roles: [] });
  print(`Created role ${ROLE_NAME}`);
}

if (admin.getUser(USER_NAME)) {
  admin.updateUser(USER_NAME, { pwd: PASSWORD, roles: [{ role: ROLE_NAME, db: "admin" }] });
  print(`Updated user ${USER_NAME}`);
} else {
  admin.createUser({ user: USER_NAME, pwd: PASSWORD, roles: [{ role: ROLE_NAME, db: "admin" }] });
  print(`Created user ${USER_NAME}`);
}
