const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const { createRequire } = require('node:module');

const frontendRoot = path.resolve(__dirname, '../../../..');
const frontendRequire = createRequire(path.join(frontendRoot, 'package.json'));
const ts = frontendRequire('typescript');
const allowedDependencies = new Set(['next/server', 'mongodb', 'js-yaml']);

function loadSource(relativePath, mocks = {}, globals = {}) {
  const filename = path.join(frontendRoot, relativePath);
  const canonical = (value) => value.replace(/\.(?:[cm]?js|tsx?)$/, '');
  const resolvedMocks = new Map(Object.entries(mocks)
    .filter(([name]) => name.startsWith('.'))
    .map(([name, value]) => [canonical(path.resolve(path.dirname(filename), name)), value]));
  const cache = new Map();
  return loadFile(filename);

  function loadFile(filename) {
    if (cache.has(filename)) return cache.get(filename).exports;
    const source = fs.readFileSync(filename, 'utf8');
    const compiled = ts.transpileModule(source, {
      fileName: filename.replace(/\.mjs$/, '.ts'),
      compilerOptions: {
        target: ts.ScriptTarget.ES2020,
        module: ts.ModuleKind.CommonJS,
        esModuleInterop: true,
      },
    }).outputText;
    const loadedModule = { exports: {} };
    cache.set(filename, loadedModule);
    function requireMock(name) {
      if (Object.prototype.hasOwnProperty.call(mocks, name)) return mocks[name];
      if (name === 'server-only') return {};
      if (allowedDependencies.has(name)) return frontendRequire(name);
      if (name.startsWith('.')) {
        const resolved = path.resolve(path.dirname(filename), name);
        if (resolvedMocks.has(canonical(resolved))) return resolvedMocks.get(canonical(resolved));
        const cliRoot = path.join(frontendRoot, 'app', 'api', 'cli') + path.sep;
        const sharedHelpers = ['experimentSubmission', 'serverUtils'].map(
          name => path.join(frontendRoot, 'lib', name),
        );
        if (resolved.startsWith(cliRoot) || sharedHelpers.includes(canonical(resolved))) {
          for (const candidate of [resolved, resolved + '.ts', resolved + '.js']) {
            if (fs.existsSync(candidate) && fs.statSync(candidate).isFile()) return loadFile(candidate);
          }
        }
      }
      throw new Error(`Unmocked dependency: ${name}`);
    }
    const context = {
      Response, Request, Headers, FormData, Blob, Buffer, URL,
      console,
      fetch: async () => { throw new Error('Unexpected network request'); },
      ...globals,
    };
    const execute = vm.runInNewContext(
      '(function(require, module, exports, __filename, __dirname) {\n' + compiled + '\n})',
      context,
      { filename },
    );
    execute(requireMock, loadedModule, loadedModule.exports, filename, path.dirname(filename));
    return loadedModule.exports;
  }
}

// Stand-in for lib/agentAudit in route tests. It follows withAudit's contract (the pending record is
// written before the action runs; if that write fails the action never runs) and records each
// audited call in `audits`. The real implementation is covered by tests/agentAudit.test.mjs.
class AuditUnavailableError extends Error {}

function fakeAgentAudit(options = {}) {
  const audits = [];
  const auditModule = {
    AuditUnavailableError,
    manualAgentAuditRequest: (user_id, action_type, agent_id) => ({
      user_id, action_type, agent_id, mode: 'manual', approved_by: 'user', session_id: null, template_experiment_id: null,
    }),
    withAudit: async (request, action, auditOptions = {}) => {
      const entry = { request, outcome: null };
      audits.push(entry);
      if (options.auditError) throw new AuditUnavailableError('Audit log is unavailable; action refused');
      try {
        const result = await action();
        entry.outcome = auditOptions.isFailure?.(result) ? 'failure' : 'success';
        return result;
      } catch (error) {
        entry.outcome = 'failure';
        throw error;
      }
    },
    checkAuditHealth: async () => {
      audits.push({ health: true });
      return options.health ?? { healthy: true };
    },
  };
  return { audits, module: auditModule };
}

module.exports = { loadSource, frontendRequire, frontendRoot, fakeAgentAudit, AuditUnavailableError };
